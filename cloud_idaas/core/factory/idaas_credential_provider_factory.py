"""
IDaaS Python SDK - IDaaS Credential Provider Factory
"""

import logging
import math
import random
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial, wraps
from typing import Callable, Optional, TypeVar, Union, cast

from cloud_idaas.core._safe_exception import _REQUEST_ID, _normalize_bounded_code, wrap_safe_exception
from cloud_idaas.core.config import HttpConfiguration, IDaaSClientConfig
from cloud_idaas.core.constants import (
    AuthenticationIdentityEnum,
    ErrorCode,
)
from cloud_idaas.core.error_classifier import classify_error, extract_retry_after_seconds
from cloud_idaas.core.exceptions import CacheException, ConfigException
from cloud_idaas.core.http._deadline_request import cancel_requests_on
from cloud_idaas.core.http._retry_hint import CoolingDown, attach_cooldown
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.implementation.authentication.oidc.human_federated_oidc_token_provider import (
    HumanFederatedOidcTokenProvider,
)
from cloud_idaas.core.provider import IDaaSCredentialProvider, IDaaSTokenExchangeCredentialProvider, OidcTokenProvider
from cloud_idaas.core.util import JSONUtil, NormalizeUtil, ScopeUtil, TokenAuthnMethod, ValidatorUtil
from cloud_idaas.core.util.config_reader import ConfigReader

logger = logging.getLogger(__name__)
_Method = TypeVar("_Method", bound=Callable[..., object])
_Provider = TypeVar("_Provider", IDaaSCredentialProvider, IDaaSTokenExchangeCredentialProvider)
_ProviderResult = Union[IDaaSCredentialProvider, IDaaSTokenExchangeCredentialProvider]
_WARMUP_RETRY_BASES: tuple[float, ...] = (0.5, 1.0, 2.0)
_WARMUP_MAX_RETRY_AFTER_SECONDS = 5.0
_BUILTIN_SLEEP = time.sleep


def _synchronized(method: _Method) -> _Method:
    @wraps(method)
    def call(cls, *args, **kwargs):
        with cls._lock:
            return method(cls, *args, **kwargs)

    return cast(_Method, call)


class _Initialization:
    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.done: Future[None] = Future()
        self.cancelled = threading.Event()
        self.config: Optional[IDaaSClientConfig] = None
        self.source: Optional[HumanFederatedOidcTokenProvider] = None

    def uses_plugin(self) -> bool:
        auth = self.config.authn_configuration if self.config is not None else None
        return auth is not None and auth.authn_method == TokenAuthnMethod.PLUGIN


class IDaaSCredentialProviderFactory:
    """
    Factory for creating IDaaS credential providers.
    """

    _idaas_client_config: IDaaSClientConfig = IDaaSClientConfig()
    _lock = threading.RLock()
    _initialization: Optional[_Initialization] = None
    _identity_context: ContextVar[Optional[_Initialization]] = ContextVar("idaas_factory_identity", default=None)
    _plugin_calls: dict[_Initialization, int] = {}
    _initialized: bool = False
    _human_federate_credential_oidc_token_provider: Optional[HumanFederatedOidcTokenProvider] = None
    _credential_providers: dict[str, IDaaSCredentialProvider] = {}
    _token_exchange_providers: dict[str, IDaaSTokenExchangeCredentialProvider] = {}
    _provider_creations: dict[tuple[bool, str], tuple[Future[_ProviderResult], int]] = {}
    _scope_limits: dict[str, tuple[float, CacheException]] = {}
    _generation: object = object()
    _warmup_sleeper: Optional[Callable[[float], None]] = None
    _warmup_random: Optional[Callable[[], float]] = None

    @classmethod
    def is_initialized(cls) -> bool:
        """Return True when the factory has completed warmup and is ready."""
        with cls._lock:
            return cls._initialized

    @classmethod
    def init(
        cls,
        config_path: Optional[str] = None,
        *,
        user_code_handler: Optional[Callable[[str, str], None]] = None,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ) -> None:
        """Load a configuration file and warm the default scope."""

        def load() -> IDaaSClientConfig:
            try:
                return JSONUtil.parse_object(ConfigReader.get_config_as_string(config_path), IDaaSClientConfig)
            except Exception as error:
                raise ConfigException(
                    ErrorCode.IDAAS_CREDENTIAL_PROVIDER_FACTORY_NOT_INIT, "Failed to load IDaaS configuration"
                ) from error

        cls._initialize(load, user_code_handler, sleeper=sleeper, random_source=random_source)

    @classmethod
    def init_with_config(
        cls,
        authentication_config: IDaaSClientConfig,
        *,
        user_code_handler: Optional[Callable[[str, str], None]] = None,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ) -> None:
        """Publish the configuration and provider together after successful warmup."""
        cls._initialize(lambda: authentication_config, user_code_handler, sleeper=sleeper, random_source=random_source)

    @classmethod
    def _initialize(
        cls,
        load: Callable[[], IDaaSClientConfig],
        user_code_handler: Optional[Callable[[str, str], None]],
        *,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ) -> None:
        with cls._lock:
            if cls._initialized:
                logger.info("Factory already initialized", extra={"event": "factory_already_initialized"})
                return
            attempt = cls._initialization
            leader = attempt is None
            if attempt is None:
                if cls._plugin_calls:
                    raise ConfigException(
                        "PreviousPluginCallActive", "Retry initialization after the previous plugin call finishes"
                    )
                attempt = cls._initialization = _Initialization()
            elif attempt.owner == threading.get_ident():
                raise ConfigException("RecursiveInitialization", "Factory initialization re-entered itself")
        if not leader:
            attempt.done.result()
            return
        binding = cls._identity_context.set(attempt)
        try:
            cls._warmup(attempt, load(), user_code_handler, sleeper=sleeper, random_source=random_source)
        except BaseException as error:
            with cls._lock:
                if cls._initialization is attempt:
                    cls._initialization = None
                    if not attempt.done.done():
                        attempt.done.set_exception(error)
            raise
        finally:
            cls._identity_context.reset(binding)

    @classmethod
    def _sample_warmup_random(cls, random_source: Optional[Callable[[], float]] = None) -> float:
        fn = random_source or cls._warmup_random
        raw = fn() if fn is not None else random.random()
        if type(raw) not in (int, float) or not math.isfinite(raw) or raw < 0.0:
            return 0.0
        return 1.0 if raw > 1.0 else float(raw)

    @classmethod
    def _sleep_warmup(
        cls, attempt: _Initialization, delay: float, sleeper: Optional[Callable[[float], None]] = None
    ) -> None:
        fn = sleeper or cls._warmup_sleeper
        if fn is not None:
            fn(delay)
            return
        if time.sleep is not _BUILTIN_SLEEP:
            time.sleep(delay)
            return
        attempt.cancelled.wait(delay)

    @classmethod
    def _warm_default_provider(
        cls,
        attempt: _Initialization,
        scope: str,
        candidate: IDaaSClientConfig,
        source: Optional[HumanFederatedOidcTokenProvider],
        user_code_handler: Optional[Callable[[str, str], None]],
        *,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ) -> tuple[IDaaSCredentialProvider, Optional[HumanFederatedOidcTokenProvider]]:
        for retry_index in range(len(_WARMUP_RETRY_BASES) + 1):
            try:
                with cancel_requests_on(attempt.cancelled) if source is not None else nullcontext():
                    provider = cls._create_credential_provider(scope, candidate, source)
                return provider, source
            except Exception as exc:
                if attempt.cancelled.is_set() or cls._initialization is not attempt:
                    raise
                error = classify_error(exc)
                if retry_index >= len(_WARMUP_RETRY_BASES) or not error.is_retryable:
                    raise
                retry_after = extract_retry_after_seconds(exc)
                if retry_after is not None and retry_after > _WARMUP_MAX_RETRY_AFTER_SECONDS:
                    raise
                base = _WARMUP_RETRY_BASES[retry_index]
                delay = 0.5 * base + 0.5 * base * cls._sample_warmup_random(random_source)
                if retry_after is not None and retry_after > delay:
                    delay = retry_after
                if source is not None and source._needs_warmup_retry():
                    cls._close_provider(source)
                    source = cls._init_human_source(candidate, user_code_handler)
                    with cls._lock:
                        cls._check_attempt(attempt)
                        attempt.source = source
                request_id = error.request_id or ""
                logger.warning(
                    "Credential warmup failed attempt=%d maxAttempts=%d errorCode=%s requestId=%s nextBackoffMs=%d",
                    retry_index + 1,
                    len(_WARMUP_RETRY_BASES) + 1,
                    _normalize_bounded_code(error.error_code) or "-",
                    request_id if _REQUEST_ID.fullmatch(request_id) else "-",
                    round(delay * 1000),
                )
                cls._sleep_warmup(attempt, delay, sleeper)
                with cls._lock:
                    cls._check_attempt(attempt)
        raise AssertionError("Unreachable warmup retry loop exit")

    @classmethod
    def _warmup(
        cls,
        attempt: _Initialization,
        config: IDaaSClientConfig,
        user_code_handler: Optional[Callable[[str, str], None]],
        *,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ) -> None:
        if not isinstance(config, IDaaSClientConfig):
            raise ConfigException("InvalidConfiguration", "Expected IDaaSClientConfig")
        candidate = IDaaSClientConfig()
        candidate.assign(config)
        cls._validate_client_config(candidate)
        cls._validate_http_config(candidate.http_configuration)
        cls._normalize_config(candidate)
        scope = ScopeUtil.canonical_scope(candidate.scope or "")
        candidate.scope = scope
        context = HttpClientFactory._configuration_context(candidate.http_configuration)
        provider = None
        source = None
        try:
            with HttpClientFactory._use_context(context):
                source = cls._init_human_source(candidate, user_code_handler)
                with cls._lock:
                    cls._check_attempt(attempt)
                    attempt.config = candidate
                    attempt.source = source
                provider, source = cls._warm_default_provider(
                    attempt,
                    scope,
                    candidate,
                    source,
                    user_code_handler,
                    sleeper=sleeper,
                    random_source=random_source,
                )
            with cls._lock:
                cls._check_attempt(attempt)
                previous = cls._idaas_client_config
                try:
                    with HttpClientFactory._publish_context(
                        candidate.http_configuration, context.transport, attempt.done.done
                    ):
                        cls._idaas_client_config = candidate
                        cls._credential_providers[scope] = provider
                        cls._human_federate_credential_oidc_token_provider = source
                        cls._initialized = True
                        cls._generation = attempt
                        attempt.done.set_result(None)
                except BaseException:
                    if not attempt.done.done():
                        cls._idaas_client_config = previous
                        cls._credential_providers.pop(scope, None)
                        cls._human_federate_credential_oidc_token_provider = None
                        cls._initialized = False
                        cls._generation = object()
                    raise
                finally:
                    if attempt.done.done():
                        cls._initialization = None
        except BaseException:
            if not attempt.done.done() or attempt.done.exception() is not None:
                cls._close_provider(provider)
                cls._close_provider(source)
            raise
        logger.info("IDaaS Credential Provider Factory initialized", extra={"event": "factory_initialized"})

    @classmethod
    def _check_attempt(cls, attempt: _Initialization) -> None:
        if cls._initialization is not attempt:
            raise ConfigException("CredentialProviderClosed", "Factory was reset during initialization")

    @classmethod
    def _init_human_source(
        cls, config: IDaaSClientConfig, user_code_handler: Optional[Callable[[str, str], None]]
    ) -> Optional[HumanFederatedOidcTokenProvider]:
        auth = config.authn_configuration
        if auth is None or auth.identity_type != AuthenticationIdentityEnum.HUMAN:
            return None
        return HumanFederatedOidcTokenProvider(
            auth.human_authenticate_client_id,
            config.token_endpoint or "",
            config.device_authorization_endpoint or "",
            idaas_instance_id=config.idaas_instance_id or "",
            failure_mode=config.failure_mode,
            user_code_handler=user_code_handler,
        )

    @classmethod
    def _validate_client_config(cls, client_config: IDaaSClientConfig) -> None:
        """
        Validate client configuration.

        Args:
            client_config: The client configuration to validate.
        """
        ValidatorUtil.validate_base_config(client_config)
        ValidatorUtil.validate_client_config(client_config)
        auth = client_config.authn_configuration
        if auth is not None and auth.identity_type == AuthenticationIdentityEnum.HUMAN:
            ValidatorUtil.validate_human_config(client_config)

    @classmethod
    def _validate_http_config(cls, http_configuration: Optional[HttpConfiguration]) -> None:
        """Validate HTTP configuration before constructing a transport."""
        ValidatorUtil.validate_http_config(http_configuration)

    @classmethod
    def _normalize_config(cls, client_config: IDaaSClientConfig) -> None:
        """Derive optional endpoints on the candidate configuration."""
        NormalizeUtil.normalize_endpoints(client_config)

    @classmethod
    def get_idaas_credential_provider(cls) -> IDaaSCredentialProvider:
        """Return the warmed provider for the configured scope."""
        return cls._get_or_create(None, cls._credential_providers, cls._create_credential_provider, default_scope=True)

    @classmethod
    def get_idaas_credential_provider_by_scope(cls, scope: str) -> IDaaSCredentialProvider:
        """Return the shared provider for an explicit scope."""
        return cls._get_or_create(scope, cls._credential_providers, cls._create_credential_provider)

    @classmethod
    def get_idaas_token_exchange_credential_provider(cls) -> IDaaSTokenExchangeCredentialProvider:
        """Return the exchange provider for the configured scope."""
        return cls._get_or_create(
            None, cls._token_exchange_providers, cls._create_token_exchange_credential_provider, default_scope=True
        )

    @classmethod
    def get_idaas_token_exchange_credential_provider_by_scope(cls, scope: str) -> IDaaSTokenExchangeCredentialProvider:
        """Return the shared exchange provider for an explicit scope."""
        return cls._get_or_create(scope, cls._token_exchange_providers, cls._create_token_exchange_credential_provider)

    @classmethod
    def _check_scope_limit(cls, key: tuple[bool, str]) -> None:
        exchange, scope = key
        if exchange:
            return
        limit = cls._scope_limits.get(scope)
        if limit is None:
            return
        until, snapshot = limit
        if time.monotonic() >= until:
            del cls._scope_limits[scope]
            return
        # Never raise the stored snapshot: tracebacks and caller mutations must stay local.
        failure = wrap_safe_exception(snapshot, CacheException, "Credential scope is cooling down")
        attach_cooldown(failure, CoolingDown(until, until))
        raise failure

    @classmethod
    def _remember_scope_limit(cls, key: tuple[bool, str], generation: object, error: BaseException) -> None:
        exchange, scope = key
        if exchange or generation is not cls._generation or type(error) is not CacheException:
            return
        cooling = getattr(error, "_cooling_down", None)
        now = time.monotonic()
        if type(cooling) is not CoolingDown or cooling.server_until <= now:
            return
        # Discard the provider, its credentials and its local backoff on failed creation.
        snapshot = wrap_safe_exception(error, CacheException, "Credential scope is cooling down")
        cls._scope_limits = {key: value for key, value in cls._scope_limits.items() if value[0] > now}
        cls._scope_limits[scope] = (cooling.server_until, snapshot)

    @classmethod
    def _get_or_create(
        cls,
        scope: Optional[str],
        providers: dict[str, _Provider],
        create: Callable[[str, IDaaSClientConfig, Optional[OidcTokenProvider]], _Provider],
        *,
        default_scope: bool = False,
    ) -> _Provider:
        with cls._lock:
            cls._check_identity_reader()
            if not cls._initialized:
                raise ConfigException(
                    ErrorCode.IDAAS_CREDENTIAL_PROVIDER_FACTORY_NOT_INIT,
                    "IDaaS Credential Provider Factory has not been initialized.",
                )
            scope = ScopeUtil.canonical_scope((cls._idaas_client_config.scope if default_scope else scope) or "")
            if scope in providers:
                return providers[scope]
            key = (providers is cls._token_exchange_providers, scope)
            cls._check_scope_limit(key)
            pending = cls._provider_creations.get(key)
            if pending is not None and pending[1] == threading.get_ident():
                raise ConfigException("RecursiveCredentialCreation", "Credential source re-entered its own scope")
            leader = pending is None
            if pending is None:
                config = IDaaSClientConfig()
                config.assign(cls._idaas_client_config)
                context = HttpClientFactory._capture_context()
                source = cls._human_federate_credential_oidc_token_provider
                generation = cls._generation
                future: Future[_ProviderResult] = Future()
                cls._provider_creations[key] = (future, threading.get_ident())
            else:
                future = pending[0]
        if not leader:
            return cast(_Provider, future.result())
        binding = cls._identity_context.set(generation if isinstance(generation, _Initialization) else None)
        try:
            with HttpClientFactory._use_context(context):
                provider = create(scope, config, source)
            with cls._lock:
                if generation is cls._generation:
                    providers[scope] = provider
                    future.set_result(provider)
                    return provider
            cls._close_provider(provider)
            raise ConfigException("CredentialProviderClosed", "Factory was reset during credential creation")
        except BaseException as error:
            with cls._lock:
                if not future.done():
                    future.set_exception(error)
                    cls._remember_scope_limit(key, generation, error)
            raise
        finally:
            cls._identity_context.reset(binding)
            with cls._lock:
                if cls._provider_creations.get(key, (None,))[0] is future:
                    del cls._provider_creations[key]

    @classmethod
    def _create_credential_provider(
        cls, scope: str, config: Optional[IDaaSClientConfig] = None, source: Optional[OidcTokenProvider] = None
    ) -> IDaaSCredentialProvider:
        from cloud_idaas.core.cache.stale_value_behavior import StaleValueBehavior
        from cloud_idaas.core.factory._authentication_builder import configure_builder
        from cloud_idaas.core.implementation.idaas_machine_credential_provider import (
            IDaaSMachineCredentialProviderBuilder,
        )

        config = config or cls._idaas_client_config
        builder = configure_builder(config, scope, IDaaSMachineCredentialProviderBuilder(), source)
        builder.stale_value_behavior(StaleValueBehavior(config.stale_value_behavior))
        provider = builder.build()
        generation = cls._identity_context.get()
        if generation is not None and generation.uses_plugin():
            provider._plugin_context = partial(cls._plugin_call, generation)
        try:
            provider.get_credential()
        except BaseException:
            provider.close()
            raise
        return provider

    @classmethod
    def _create_token_exchange_credential_provider(
        cls, scope: str, config: Optional[IDaaSClientConfig] = None, source: Optional[OidcTokenProvider] = None
    ) -> IDaaSTokenExchangeCredentialProvider:
        from cloud_idaas.core.factory._authentication_builder import configure_builder
        from cloud_idaas.core.implementation.idaas_machine_token_exchange_credential_provider import (
            IDaaSMachineTokenExchangeCredentialProviderBuilder,
        )

        config = config or cls._idaas_client_config
        auth = config.authn_configuration
        if auth is not None and auth.authn_method == TokenAuthnMethod.PLUGIN:
            raise ConfigException(
                ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD, "PLUGIN does not implement token exchange"
            )
        return configure_builder(config, scope, IDaaSMachineTokenExchangeCredentialProviderBuilder(), source).build()

    @classmethod
    @contextmanager
    def _plugin_call(cls, generation: _Initialization) -> Iterator[None]:
        with cls._lock:
            if generation is not cls._initialization and generation is not cls._generation:
                raise ConfigException("CredentialProviderClosed", "Plugin identity is no longer active")
            cls._plugin_calls[generation] = cls._plugin_calls.get(generation, 0) + 1
        binding = cls._identity_context.set(generation)
        try:
            yield
        finally:
            cls._identity_context.reset(binding)
            with cls._lock:
                cls._plugin_calls[generation] -= 1
                if cls._plugin_calls[generation] == 0:
                    del cls._plugin_calls[generation]

    @classmethod
    def _check_identity_reader(cls) -> Optional[_Initialization]:
        bound = cls._identity_context.get()
        if bound is not None:
            if bound is not cls._initialization and bound is not cls._generation:
                raise ConfigException("CredentialProviderClosed", "Factory identity is no longer active")
        elif any(call is not cls._initialization and call is not cls._generation for call in cls._plugin_calls):
            # A worker without a context could belong to the retired plugin or the new identity.
            raise ConfigException("AmbiguousPluginContext", "Use the configuration snapshot from the plugin callback")
        return bound

    @classmethod
    def _readable_config(cls) -> IDaaSClientConfig:
        bound = cls._check_identity_reader()
        if bound is not None and bound.config is not None:
            return bound.config
        if cls._initialized:
            return cls._idaas_client_config
        attempt = cls._initialization
        if attempt is not None and attempt.config is not None and attempt.uses_plugin():
            return attempt.config
        raise ConfigException(
            ErrorCode.IDAAS_CREDENTIAL_PROVIDER_FACTORY_NOT_INIT, "IDaaS Credential Provider Factory is not initialized"
        )

    @classmethod
    @_synchronized
    def get_developer_api_endpoint(cls) -> Optional[str]:
        """Return the configured Developer API endpoint."""
        return cls._readable_config().developer_api_endpoint

    @classmethod
    @_synchronized
    def get_openapi_endpoint(cls) -> Optional[str]:
        """Return the configured OpenAPI endpoint."""
        return cls._readable_config().openapi_endpoint

    @classmethod
    @_synchronized
    def get_idaas_instance_id(cls) -> str:
        """Return the configured IDaaS instance ID."""
        return cls._readable_config().idaas_instance_id or ""

    @classmethod
    @_synchronized
    def get_client_id(cls) -> str:
        """Return the configured client ID."""
        return cls._readable_config().client_id or ""

    @classmethod
    @_synchronized
    def get_http_config(cls) -> Optional[HttpConfiguration]:
        """Return a snapshot of the configured HTTP options."""
        http = cls._readable_config().http_configuration
        return HttpConfiguration.copy(http) if http is not None else None

    @staticmethod
    def _close_provider(provider: object) -> None:
        close = getattr(provider, "close", None)
        if callable(close):
            close()

    @classmethod
    @_synchronized
    def get_client_config(cls) -> IDaaSClientConfig:
        """Return a configuration snapshot. Pass it to plugin work that outlives the callback."""
        config = IDaaSClientConfig()
        config.assign(cls._readable_config())
        return config

    @classmethod
    def reset(cls) -> None:
        """Retire this generation, including pending warmup and scope creation."""
        with cls._lock:
            cls._generation = object()
            attempt = cls._initialization
            cls._initialization = None
            if attempt is not None:
                attempt.cancelled.set()
                attempt.done.set_exception(ConfigException("CredentialProviderClosed", "Factory was reset"))
            for future, _ in cls._provider_creations.values():
                if not future.done():
                    future.set_exception(ConfigException("CredentialProviderClosed", "Factory was reset"))
            cls._provider_creations.clear()
            cls._scope_limits.clear()
            providers = [
                *cls._credential_providers.values(),
                *cls._token_exchange_providers.values(),
                cls._human_federate_credential_oidc_token_provider,
                attempt.source if attempt else None,
            ]
            cls._initialized = False
            cls._human_federate_credential_oidc_token_provider = None
            cls._idaas_client_config = IDaaSClientConfig()
            cls._credential_providers.clear()
            cls._token_exchange_providers.clear()
        for provider in providers:
            cls._close_provider(provider)
