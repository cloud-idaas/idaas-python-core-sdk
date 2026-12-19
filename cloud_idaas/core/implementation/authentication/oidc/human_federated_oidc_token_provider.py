"""Device authorization sessions usable as sources for OIDC client authentication."""

import hashlib
import logging
import math
import sys
import threading
import time
import uuid
from asyncio import CancelledError
from concurrent.futures import CancelledError as FutureCancelledError
from copy import copy
from datetime import datetime, timezone
from typing import Callable, NamedTuple, Optional
from urllib.parse import urlsplit
from weakref import WeakSet, WeakValueDictionary

from cloud_idaas.core.cache import RefreshResult, StaleValueBehavior
from cloud_idaas.core.cache._refresh_failure import RefreshFailure, _FallbackRefreshResult
from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.error_classifier import is_retryable_error
from cloud_idaas.core.exceptions import (
    ClientException,
    ConfigException,
    CredentialException,
    HttpException,
    ServerException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http._deadline_request import cancel_requests_on
from cloud_idaas.core.http._diagnostics import copy_http_error
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.oauth2_token_util import OAuth2TokenUtil
from cloud_idaas.core.implementation.abstract_refreshed_credential_provider import AbstractRefreshedCredentialProvider
from cloud_idaas.core.implementation.authentication.oidc._human_session_cache import HumanSessionCache, SessionSnapshot
from cloud_idaas.core.provider import IDaaSCredentialProvider
from cloud_idaas.core.util._safe_text import safe_text

logger = logging.getLogger(__name__)


class _SessionRefresh(NamedTuple):
    token: IDaaSTokenResponse
    failure: Optional[RefreshFailure] = None
    retained: bool = False


class _TargetMarker(threading.Event):
    def __init__(self, application: str, scope: str, owner: threading.Event):
        super().__init__()
        self.application = application
        self.scope = scope
        self.owner = owner


class _Login:
    """Only revocation signals are shared. Providers own their cache and lifecycle."""

    def __init__(self) -> None:
        self.revoked = threading.Event()
        self.targets: WeakSet[_TargetMarker] = WeakSet()
        self.rejected: set[bytes] = set()


_login_lock = threading.Lock()
_logins: WeakValueDictionary[tuple[tuple[tuple[str, str], ...], str], _Login] = WeakValueDictionary()


def _generation(token: IDaaSTokenResponse) -> bytes:
    return hashlib.sha256((token.refresh_token or token.access_token or "").encode()).digest()


def _require_terminal() -> None:
    if sys.stdout is None or not sys.stdout.isatty():
        raise _DeviceAuthorizationInteractionRequired()


def _display(verification_uri: str, user_code: str) -> None:
    _require_terminal()
    print(f"Open {verification_uri} in your browser and enter code {user_code}", flush=True)


def _device_error_code(error: ClientException) -> Optional[str]:
    if error.status_code not in (None, 400):
        return None
    return str(error.error_code) if error.error_code is not None else None


class HumanFederatedOidcTokenProvider(AbstractRefreshedCredentialProvider[IDaaSTokenResponse], IDaaSCredentialProvider):
    """Own a device-flow session; construction performs no network or cache I/O.

    The prompt callback receives only a verification URI and user code. Close the
    provider to stop polling and background refresh. Persisted sessions are reused
    only on platforms where private POSIX file ownership and modes can be checked.
    """

    def __init__(
        self,
        client_id: str,
        token_endpoint: str,
        device_authorization_endpoint: str,
        *,
        idaas_instance_id: str = "",
        cache_path: Optional[str] = None,
        user_code_handler: Optional[Callable[[str, str], None]] = None,
        failure_mode: str = "LENIENT",
    ):
        if not isinstance(client_id, str) or not client_id.strip():
            raise ConfigException("HumanAuthenticateClientIdNotFound", "Human client ID is required")
        OAuth2TokenUtil.validate_token_endpoint(token_endpoint)
        OAuth2TokenUtil.validate_token_endpoint(device_authorization_endpoint)
        if user_code_handler is not None and not callable(user_code_handler):
            raise ConfigException("InvalidConfiguration", "Device prompt must be callable")
        if failure_mode not in ("STRICT", "LENIENT"):
            raise ConfigException("InvalidFailureMode", "Failure policy must be STRICT or LENIENT")
        self._client_id = client_id
        self._idaas_instance_id = idaas_instance_id
        self._token_endpoint = token_endpoint
        self._device_authorization_endpoint = device_authorization_endpoint
        self._stopped = threading.Event()
        self._http_context = HttpClientFactory._capture_context(require_verified_tls=True)
        self._prompt_lock = threading.Lock()
        self._prompt = _display if user_code_handler is None else user_code_handler
        self._last_token: Optional[IDaaSTokenResponse] = None
        self._persisted_session: Optional[SessionSnapshot] = None
        self._session_id: Optional[str] = None
        self._rejected_refresh: Optional[str] = None
        self._loaded = False
        self._login = _Login()
        self._session = HumanSessionCache(
            {
                "instanceId": idaas_instance_id,
                "clientId": client_id,
                "tokenEndpoint": token_endpoint,
                "deviceAuthorizationEndpoint": device_authorization_endpoint,
                "scope": "openid offline_access",
            },
            cache_path,
            cancelled=self._stopped,
        )
        super().__init__(stale_value_behavior=StaleValueBehavior(failure_mode), share_refresh=True)
        self._cached_result_supplier._enable_failure_backoff()

    @property
    def client_id(self) -> str:
        return self._client_id

    @property
    def idaas_instance_id(self) -> str:
        return self._idaas_instance_id

    @property
    def token_endpoint(self) -> str:
        return self._token_endpoint

    @property
    def device_authorization_endpoint(self) -> str:
        return self._device_authorization_endpoint

    def get_credential(self) -> IDaaSTokenResponse:
        """Return an independent, unexpired session snapshot; reject after close."""
        self._ensure_open()
        token = self._cached_result_supplier.get()
        self._ensure_open()
        if token.expires_at is None or token.expires_at <= time.time():
            raise CredentialException("ExpiredHumanCredential", "Human session has expired")
        return copy(token)

    def close(self) -> None:
        """Stop polling and refresh; idempotent and safe during device authorization."""
        self._stopped.set()
        with _login_lock:
            for target in list(self._login.targets):
                if target.owner is self._stopped:
                    target.set()
        super().close()

    def _bind_login(self, snapshot: SessionSnapshot) -> None:
        token, session_id = snapshot
        key = (tuple(sorted(self._session.identity.items())), session_id)
        with _login_lock:
            state = _logins.get(key)
            # A late rotation can restore the login, never its previously issued targets.
            if state is None or (state.revoked.is_set() and _generation(token) not in state.rejected):
                state = _logins[key] = _Login()
            self._login = state
            self._session_id = session_id

    def _target_revocation(self, application: str, scope: str) -> threading.Event:
        """Associate cached and in-flight target tokens with the active login."""
        with _login_lock:
            self._ensure_open()
            if self._login.revoked.is_set():
                raise CredentialException("HumanLoginRequired", "Human authentication required")
            marker = _TargetMarker(application, scope, self._stopped)
            self._login.targets.add(marker)
            return marker

    def _deny_target(self, application: str, scope: str, marker: threading.Event, error: ClientException) -> None:
        denial = (error.status_code, error.error_code)
        with _login_lock:
            if marker.is_set() or marker not in self._login.targets:
                return
            for target in list(self._login.targets):
                if target.application != application:
                    continue
                if denial == (403, "application_disabled") or (
                    denial == (404, "scope_not_found") and target.scope == scope
                ):
                    target.set()

    def _retire_login(self) -> None:
        persisted = self._persisted_session
        if persisted and persisted[1] != self._session_id:
            # A previous login may still be on disk after a failed cache write.
            persisted = None
        with _login_lock:
            if self._last_token is not None:
                self._login.rejected.add(_generation(self._last_token))
            if persisted:
                self._login.rejected.add(_generation(persisted[0]))
            self._login.revoked.set()
            for target in list(self._login.targets):
                target.set()
        if persisted:
            self._session.discard(persisted)

    def _ensure_open(self) -> None:
        if self._stopped.is_set():
            raise CredentialException("CredentialProviderClosed", "Human credential provider is closed")

    def _refresh_credential(self) -> RefreshResult[IDaaSTokenResponse]:
        self._ensure_open()
        with cancel_requests_on(self._stopped), HttpClientFactory._use_context(self._http_context):
            try:
                acquired = self._acquire()
            except Exception as error:
                if self._rejected_refresh is not None:
                    # Recovery can fail independently of the rejected session.
                    vars(error)["_rejected_cached_value"] = True
                raise
        token = acquired.token
        self._ensure_open()
        self._last_token = copy(token)
        if token.refresh_token != self._rejected_refresh:
            self._rejected_refresh = None
        expiry = token.expires_at
        if expiry is None:
            raise CredentialException("InvalidTokenResponse", "Human session has no expiration")
        lifetime = token.expires_in
        result = RefreshResult(
            token,
            datetime.fromtimestamp(expiry - lifetime / 5, timezone.utc),
            datetime.fromtimestamp(expiry - lifetime / 3, timezone.utc),
            datetime.fromtimestamp(expiry, timezone.utc),
        )
        if acquired.failure is not None:
            result = _FallbackRefreshResult(result, acquired.failure)
        result._retained_rotation = acquired.retained
        result._revocation = self._login.revoked
        return result

    def _acquire(self) -> _SessionRefresh:
        from_disk = not self._loaded
        if from_disk:
            snapshot = self._session.read()
            if snapshot:
                self._bind_login(snapshot)
                self._last_token = snapshot[0]
                self._persisted_session = snapshot
            self._loaded = True
            if self._last_token and not self._login.revoked.is_set() and self._is_fresh(self._last_token):
                return _SessionRefresh(self._last_token)
        previous = self._last_token
        if previous and previous.refresh_token:
            if self._login.revoked.is_set():
                self._rejected_refresh = previous.refresh_token
            if self._rejected_refresh != previous.refresh_token:
                try:
                    return self._refresh_session(previous, from_disk=from_disk)
                except ClientException as error:
                    if _device_error_code(error) != "invalid_grant":
                        raise
                    self._rejected_refresh = previous.refresh_token
            latest = self._recover_rotation(previous)
            if latest:
                return latest
            self._retire_login()
        return _SessionRefresh(self._new_login())

    def _new_login(self) -> IDaaSTokenResponse:
        token = self._authorize()
        self._ensure_open()
        self._rejected_refresh = None
        session_id = uuid.uuid4().hex
        self._bind_login((token, session_id))
        if self._session.write(token, session_id):
            self._persisted_session = (token, session_id)
        return token

    def _recover_rotation(self, previous: IDaaSTokenResponse) -> Optional[_SessionRefresh]:
        snapshot = self._session.read()
        if not snapshot or snapshot[1] != self._session_id:
            return None
        latest = snapshot[0]
        if not latest.refresh_token or latest.refresh_token == previous.refresh_token:
            return None
        if (
            self._persisted_session
            and snapshot[1] == self._persisted_session[1]
            and latest.refresh_token == self._persisted_session[0].refresh_token
        ):
            return None
        previously_revoked = self._login.revoked.is_set()
        self._bind_login(snapshot)
        if self._login.revoked.is_set():
            return None
        self._persisted_session = snapshot
        fresh = self._is_fresh(latest)
        recovered = _SessionRefresh(latest)
        if not previously_revoked:
            recovered = self._preserve_longer_assertion(previous, latest)
            latest = recovered.token
            if latest is not snapshot[0] and self._session.write(latest, snapshot[1], snapshot):
                self._persisted_session = (latest, snapshot[1])
        if fresh:
            return recovered
        self._last_token = latest
        try:
            return self._refresh_session(latest, from_disk=True)
        except ClientException as error:
            if _device_error_code(error) != "invalid_grant":
                raise
            self._rejected_refresh = latest.refresh_token
            return None

    @staticmethod
    def _preserve_longer_assertion(previous: IDaaSTokenResponse, token: IDaaSTokenResponse) -> _SessionRefresh:
        # Rotation and assertion lifetime are independent within the same login.
        if previous.expires_at is not None and token.expires_at is not None:
            # A recovered refresh token remains usable even if the assertion
            # stored alongside it has expired. Keep the active assertion as
            # the comparison point for the ensuing refresh.
            if token.expires_at < previous.expires_at and time.time() < previous.expires_at:
                retained = copy(previous)
                retained.refresh_token = token.refresh_token
                return _SessionRefresh(retained, retained=True)
        return _SessionRefresh(token)

    def _refresh_session(self, previous: IDaaSTokenResponse, *, from_disk: bool) -> _SessionRefresh:
        if not previous.refresh_token:
            raise CredentialException("InvalidTokenResponse", "Missing session refresh token")
        try:
            token = OAuth2TokenUtil.refresh_token(self.client_id, previous.refresh_token, self.token_endpoint)
        except (ServerException, ClientException, HttpException) as error:
            if from_disk and self._can_use_disk_fallback(previous, error):
                logger.info("Retaining persisted human session deadline after a transient refresh failure")
                return _SessionRefresh(previous, RefreshFailure.from_error(error))
            raise
        self._validate_token(token)
        if token.expires_at is None or token.expires_at <= time.time():
            raise CredentialException("InvalidTokenResponse", "Human session refresh has expired")
        if token.refresh_token is None:
            token.refresh_token = previous.refresh_token
        refreshed = self._preserve_longer_assertion(previous, token)
        token = refreshed.token
        self._ensure_open()
        self._rejected_refresh = None
        # A missed write leaves the disk generation behind the in-memory refresh token.
        assert self._session_id is not None  # Assigned by device login or cache restoration.
        if self._session.write(
            token, self._session_id, self._persisted_session, only_if_missing=self._persisted_session is None
        ):
            self._persisted_session = (token, self._session_id)
        return refreshed

    @staticmethod
    def _can_use_disk_fallback(token: IDaaSTokenResponse, error: Exception) -> bool:
        # The coordinator retains the deadline even in STRICT mode. It rejects expired
        # values before commit and checks the delivery policy separately on each read.
        return token.expires_at is not None and is_retryable_error(error)

    def _needs_warmup_retry(self) -> bool:
        cache = self.get_cached_result_supplier()
        coordinator = cache._refresh_coordinator
        return cache._cached_value is None or (
            self._stale_value_behavior == StaleValueBehavior.STRICT
            and coordinator is not None
            and coordinator.is_cooling()
        )

    @staticmethod
    def _is_fresh(token: IDaaSTokenResponse) -> bool:
        refresh_window = token.expires_in / 3 if token.refresh_token else 0
        return token.expires_at is not None and token.expires_at > time.time() + refresh_window

    def _authorize(self) -> IDaaSTokenResponse:
        if self._prompt is _display:
            _require_terminal()
        started = time.monotonic()
        deadline = started + 180
        try:
            device = OAuth2TokenUtil.get_device_code(
                self.client_id,
                "openid offline_access",
                self.device_authorization_endpoint,
                timeout_seconds=self._remaining(deadline),
            )
        except Exception:
            self._remaining(deadline)
            raise
        self._remaining(deadline)
        interval, duration, verification_uri, user_code = self._validate_device(device)
        assert device.device_code is not None  # Validated before prompting.
        deadline = min(deadline, started + duration)
        if device.expires_at is not None:
            deadline = min(deadline, time.monotonic() + device.expires_at - time.time())
        self._remaining(deadline)
        self._show_prompt(verification_uri, user_code, deadline)
        while True:
            self._wait(interval, deadline)
            try:
                token = OAuth2TokenUtil.get_token_by_device_code(
                    self.client_id,
                    device.device_code,
                    self.token_endpoint,
                    raise_polling_errors=True,
                    timeout_seconds=self._remaining(deadline),
                )
            except ClientException as error:
                self._remaining(deadline)
                code = _device_error_code(error)
                if code == "slow_down":
                    interval += 5
                elif code != "authorization_pending":
                    raise
                continue
            except Exception:
                self._remaining(deadline)
                raise
            self._remaining(deadline)
            if token is None:
                raise CredentialException("InvalidTokenResponse", "Device token response is empty")
            self._validate_token(token)
            return token

    @staticmethod
    def _validate_token(token: IDaaSTokenResponse) -> None:
        if not isinstance(token, IDaaSTokenResponse):
            raise CredentialException("InvalidTokenResponse", "Invalid human token response")
        for field in ("refresh_token", "id_token"):
            value = getattr(token, field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise CredentialException("InvalidTokenResponse", "Invalid human token response")

    def _show_prompt(self, uri: str, code: str, deadline: float) -> None:
        if not self._prompt_lock.acquire(blocking=False):
            raise CredentialException("DeviceAuthorizationPromptBusy", "Previous device prompt is still active")
        done = threading.Event()
        errors: list[BaseException] = []

        def display():
            try:
                self._remaining(deadline)
                self._prompt(uri, code)
            except (ClientException, ServerException) as error:
                errors.append(copy_http_error(error, (uri, code)))
            except (KeyboardInterrupt, CancelledError, FutureCancelledError, GeneratorExit) as interrupt:
                errors.append(type(interrupt)())
            except SystemExit as exit_error:
                errors.append(SystemExit(exit_error.code if type(exit_error.code) is int else None))
            except BaseException as error:
                description = error.args[0] if len(error.args) == 1 else getattr(error, "strerror", None)
                message = safe_text(description, (uri, code)) or "Device prompt failed"
                errors.append(CredentialException("DeviceAuthorizationPromptFailed", message))
            finally:
                self._prompt_lock.release()
                done.set()

        worker = threading.Thread(target=display, name="idaas-device-prompt", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self._prompt_lock.release()
            raise
        while not done.wait(min(0.05, self._remaining(deadline))):
            pass
        self._remaining(deadline)
        if errors:
            raise errors[0]

    def _remaining(self, deadline: float) -> float:
        self._ensure_open()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CredentialException("DeviceAuthorizationTimeout", "Device authorization expired")
        return remaining

    def _wait(self, interval: float, deadline: float) -> None:
        remaining = self._remaining(deadline)
        if self._stopped.wait(min(interval, remaining)):
            self._ensure_open()

    @staticmethod
    def _validate_device(device) -> tuple[float, float, str, str]:
        verification = device.verification_uri_complete or device.verification_uri
        fields = [device.device_code, verification]
        if device.user_code is not None or not device.verification_uri_complete:
            fields.append(device.user_code)
        for value in fields:
            if not isinstance(value, str) or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise CredentialException("InvalidDeviceCodeResponse", "Invalid device authorization response")
        HumanFederatedOidcTokenProvider._validate_verification_uris(
            device.verification_uri, device.verification_uri_complete
        )
        interval = 5 if device.interval is None else device.interval
        duration = 180 if device.expires_in is None else device.expires_in
        for value in (interval, duration):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise CredentialException("InvalidDeviceCodeResponse", "Invalid device authorization timing")
        if device.expires_at is not None:
            if (
                type(device.expires_at) not in (int, float)
                or not math.isfinite(device.expires_at)
                or device.expires_at <= time.time()
            ):
                raise CredentialException("InvalidDeviceCodeResponse", "Device authorization response already expired")
        return interval, duration, verification, device.user_code or ""

    @staticmethod
    def _validate_verification_uris(*values: Optional[str]) -> None:
        for value in values:
            if value is None:
                continue
            try:
                if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
                    raise ValueError()
                uri = urlsplit(value)
                if uri.scheme != "https" or not uri.hostname or uri.username or uri.password:
                    raise ValueError()
            except ValueError:
                raise CredentialException("InvalidDeviceCodeResponse", "Invalid device verification URI") from None
