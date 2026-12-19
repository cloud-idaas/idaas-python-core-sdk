"""
IDaaS Python SDK - IDaaS Machine Credential Provider

This module provides the main machine credential provider for IDaaS.
It supports multiple authentication methods including client secret,
JWT assertion, PKCS7, OIDC, and PCA.
"""

import os
import time
from contextlib import AbstractContextManager, nullcontext
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from cloud_idaas.core.cache import cached_result_supplier
from cloud_idaas.core.cache._refresh_failure import refresh_configuration_error as _refresh_configuration_error
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.cache.stale_value_behavior import StaleValueBehavior
from cloud_idaas.core.constants import ErrorCode, TokenAuthnMethod
from cloud_idaas.core.credential import IDaaSCredential, IDaaSTokenResponse
from cloud_idaas.core.exceptions import ClientException, CredentialException
from cloud_idaas.core.http._diagnostics import read_credential_source
from cloud_idaas.core.http._retry_hint import skip_credential_backoff
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_client import HttpClient
from cloud_idaas.core.http.oauth2_token_util import OAuth2TokenUtil
from cloud_idaas.core.implementation.abstract_refreshed_credential_provider import AbstractRefreshedCredentialProvider
from cloud_idaas.core.implementation.authentication.oidc.human_federated_oidc_token_provider import (
    HumanFederatedOidcTokenProvider,
)
from cloud_idaas.core.provider.idaas_credential_provider import IDaaSCredentialProvider
from cloud_idaas.core.provider.jwt_client_assertion_provider import JwtClientAssertionProvider
from cloud_idaas.core.provider.oidc_token_provider import OidcTokenProvider
from cloud_idaas.core.provider.pkcs7_attested_document_provider import Pkcs7AttestedDocumentProvider
from cloud_idaas.core.util._authentication_validation import validate_private_key_assertion
from cloud_idaas.core.util.string_util import StringUtil


@dataclass(frozen=True, repr=False)
class _AuthenticationSettings:
    method: TokenAuthnMethod
    secret_supplier: Optional[Callable[[], str]]
    assertion_provider: Optional[JwtClientAssertionProvider]
    federated_credential_name: Optional[str]
    document_provider: Optional[Pkcs7AttestedDocumentProvider]
    oidc_provider: Optional[OidcTokenProvider]
    certificate: Optional[str]
    certificate_chain: Optional[str]
    plugin_name: Optional[str]


class IDaaSMachineCredentialProvider(AbstractRefreshedCredentialProvider[IDaaSCredential], IDaaSCredentialProvider):
    """
    Machine credential provider for IDaaS.

    Supports client secrets (Basic, POST and JWT), private-key JWT,
    PKCS7 instance documents, OIDC tokens and PCA assertions.
    """

    def __init__(
        self,
        client_id: str,
        scope: str,
        token_endpoint: str,
        authn_method: TokenAuthnMethod = TokenAuthnMethod.CLIENT_SECRET_POST,
        client_secret_supplier: Optional[Callable[[], str]] = None,
        client_assertion_provider: Optional[JwtClientAssertionProvider] = None,
        application_federated_credential_name: Optional[str] = None,
        attested_document_provider: Optional[Pkcs7AttestedDocumentProvider] = None,
        oidc_token_provider: Optional[OidcTokenProvider] = None,
        client_x509_certificate: Optional[str] = None,
        x509_cert_chains: Optional[str] = None,
        async_credential_update_enabled: bool = True,
        stale_value_behavior: StaleValueBehavior = StaleValueBehavior.LENIENT,
        plugin_name: Optional[str] = None,
        clock: Optional[Callable[[], datetime]] = None,
        http_client: Optional[HttpClient] = None,
    ):
        """
        Initialize the IDaaS machine credential provider.

        Args:
            client_id: The client ID.
            scope: The OAuth scope.
            token_endpoint: The token endpoint URL.
            authn_method: The authentication method.
            client_secret_supplier: Function to get client secret.
            client_assertion_provider: JWT client assertion provider.
            application_federated_credential_name: Application federated credential name.
            attested_document_provider: PKCS7 attested document provider.
            oidc_token_provider: OIDC token provider.
            client_x509_certificate: Client X509 certificate (for PCA).
            x509_cert_chains: X509 certificate chains (for PCA).
            async_credential_update_enabled: Whether to enable async credential update.
            stale_value_behavior: Behavior when cached value is stale.
            plugin_name: The plugin name (for PLUGIN authentication method).
        """
        if StringUtil.is_blank(client_id):
            raise ValueError("clientId is blank")
        if StringUtil.is_blank(scope):
            raise ValueError("scope is blank")
        if authn_method != TokenAuthnMethod.PLUGIN and StringUtil.is_blank(token_endpoint):
            raise ValueError("tokenEndpoint is blank")
        if authn_method != TokenAuthnMethod.PLUGIN:
            OAuth2TokenUtil.validate_token_endpoint(token_endpoint)

        super().__init__(
            async_credential_update_enabled,
            stale_value_behavior,
            clock,
            shared_refresh_wait=cached_result_supplier.BLOCKING_REFRESH_MAX_WAIT,
        )
        self._cached_result_supplier._enable_failure_backoff()

        self._authn_method = authn_method
        self._client_id = client_id
        self._scope = scope
        self._token_endpoint = token_endpoint
        self._client_secret_supplier = client_secret_supplier
        self._client_assertion_provider = client_assertion_provider
        self._application_federated_credential_name = application_federated_credential_name
        self._attested_document_provider = attested_document_provider
        self._oidc_token_provider = oidc_token_provider
        self._client_x509_certificate = client_x509_certificate
        self._x509_cert_chains = x509_cert_chains
        self._plugin_name = plugin_name
        self._plugin_context: Callable[[], AbstractContextManager[None]] = nullcontext
        self._clock = clock
        self._http_context = HttpClientFactory._capture_context(http_client=http_client)

    @property
    def authn_method(self) -> TokenAuthnMethod:
        """Get the authentication method."""
        return self._authn_method

    @authn_method.setter
    def authn_method(self, value: TokenAuthnMethod) -> None:
        """Set the authentication method."""
        self._set_authentication_setting("_authn_method", value)

    @property
    def client_id(self) -> str:
        """Get the client ID."""
        return self._client_id

    @property
    def scope(self) -> str:
        """Get the OAuth scope."""
        return self._scope

    @property
    def token_endpoint(self) -> str:
        """Get the token endpoint."""
        return self._token_endpoint

    @property
    def client_secret_supplier(self) -> Optional[Callable[[], str]]:
        """Get the client secret supplier."""
        return self._client_secret_supplier

    @client_secret_supplier.setter
    def client_secret_supplier(self, value: Callable[[], str]) -> None:
        """Set the client secret supplier."""
        self._set_authentication_setting(
            "_client_secret_supplier", value, TokenAuthnMethod.CLIENT_SECRET_BASIC, TokenAuthnMethod.CLIENT_SECRET_POST
        )

    @property
    def client_assertion_provider(self) -> Optional[JwtClientAssertionProvider]:
        """Get the client assertion provider."""
        return self._client_assertion_provider

    @client_assertion_provider.setter
    def client_assertion_provider(self, value: JwtClientAssertionProvider) -> None:
        """Set the client assertion provider."""
        self._set_authentication_setting(
            "_client_assertion_provider",
            value,
            TokenAuthnMethod.CLIENT_SECRET_JWT,
            TokenAuthnMethod.PRIVATE_KEY_JWT,
            TokenAuthnMethod.PCA,
        )

    @property
    def application_federated_credential_name(self) -> Optional[str]:
        """Get the application federated credential name."""
        return self._application_federated_credential_name

    @application_federated_credential_name.setter
    def application_federated_credential_name(self, value: str) -> None:
        """Set the application federated credential name."""
        self._set_authentication_setting(
            "_application_federated_credential_name",
            value,
            TokenAuthnMethod.OIDC,
            TokenAuthnMethod.PKCS7,
            TokenAuthnMethod.PCA,
        )

    @property
    def attested_document_provider(self) -> Optional[Pkcs7AttestedDocumentProvider]:
        """Get the attested document provider."""
        return self._attested_document_provider

    @attested_document_provider.setter
    def attested_document_provider(self, value: Pkcs7AttestedDocumentProvider) -> None:
        """Set the attested document provider."""
        self._set_authentication_setting("_attested_document_provider", value, TokenAuthnMethod.PKCS7)

    @property
    def oidc_token_provider(self) -> Optional[OidcTokenProvider]:
        """Get the OIDC token provider."""
        return self._oidc_token_provider

    @oidc_token_provider.setter
    def oidc_token_provider(self, value: OidcTokenProvider) -> None:
        """Set the OIDC token provider."""

        self._set_authentication_setting("_oidc_token_provider", value, TokenAuthnMethod.OIDC)

    @property
    def client_x509_certificate(self) -> Optional[str]:
        """Get the client X509 certificate."""
        return self._client_x509_certificate

    @client_x509_certificate.setter
    def client_x509_certificate(self, value: str) -> None:
        """Set the client X509 certificate."""
        self._set_authentication_setting("_client_x509_certificate", value, TokenAuthnMethod.PCA)

    @property
    def x509_cert_chains(self) -> Optional[str]:
        """Get the X509 certificate chains."""
        return self._x509_cert_chains

    @x509_cert_chains.setter
    def x509_cert_chains(self, value: str) -> None:
        """Set the X509 certificate chains."""
        self._set_authentication_setting("_x509_cert_chains", value, TokenAuthnMethod.PCA)

    @property
    def plugin_name(self) -> Optional[str]:
        """Get the plugin name."""
        return self._plugin_name

    @plugin_name.setter
    def plugin_name(self, value: str) -> None:
        """Set the plugin name."""
        self._set_authentication_setting("_plugin_name", value, TokenAuthnMethod.PLUGIN)

    def _set_authentication_setting(self, name: str, value: object, *methods: TokenAuthnMethod) -> None:
        def update() -> bool:
            previous = getattr(self, name)
            if previous is value or (type(previous) is str and type(value) is str and previous == value):
                return False
            setattr(self, name, value)
            return not methods or self._authn_method in methods

        self._cached_result_supplier._replace_refresh_source(update)

    def get_credential(self) -> IDaaSCredential:
        """Return an independent snapshot of the current credential."""
        credential = copy(self.get_cached_result_supplier().get())
        now = self._clock().timestamp() if self._clock is not None else time.time()
        if (
            isinstance(credential, IDaaSTokenResponse)
            and credential.expires_at is not None
            and credential.expires_at <= now
        ):
            raise CredentialException("ExpiredCredential", "Cached token is expired")
        return credential

    def _get_token_from_idaas(self) -> IDaaSTokenResponse:
        settings = self._cached_result_supplier._snapshot_refresh_source(self._authentication_settings)
        handlers = (
            (TokenAuthnMethod.CLIENT_SECRET_BASIC, self._token_with_secret),
            (TokenAuthnMethod.CLIENT_SECRET_POST, self._token_with_secret),
            (TokenAuthnMethod.CLIENT_SECRET_JWT, self._token_with_assertion),
            (TokenAuthnMethod.PRIVATE_KEY_JWT, self._token_with_assertion),
            (TokenAuthnMethod.PKCS7, self._token_with_pkcs7),
            (TokenAuthnMethod.OIDC, self._token_with_oidc),
            (TokenAuthnMethod.PCA, self._token_with_pca),
            (TokenAuthnMethod.PLUGIN, self._token_with_plugin),
        )
        for method, handler in handlers:
            if settings.method == method:
                return handler(settings)
        raise CredentialException(
            ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD, f"Unsupported authentication method: {settings.method}"
        )

    def _authentication_settings(self) -> _AuthenticationSettings:
        return _AuthenticationSettings(
            self._authn_method,
            self._client_secret_supplier,
            self._client_assertion_provider,
            self._application_federated_credential_name,
            self._attested_document_provider,
            self._oidc_token_provider,
            self._client_x509_certificate,
            self._x509_cert_chains,
            self._plugin_name,
        )

    def _request_token(self, request: Callable[..., IDaaSTokenResponse], *args: str) -> IDaaSTokenResponse:
        self._cached_result_supplier._snapshot_refresh_source(lambda: None)
        return request(*args)

    def _token_with_secret(self, settings: _AuthenticationSettings) -> IDaaSTokenResponse:
        if settings.secret_supplier is None:
            client_secret = os.getenv("ALIBABA_CLOUD_EIAM_APP_CLIENT_SECRET")
            if not client_secret or not client_secret.strip():
                raise _refresh_configuration_error("clientSecret is blank")
        else:
            client_secret = read_credential_source(settings.secret_supplier)
        request = (
            OAuth2TokenUtil.get_token_with_client_secret_basic
            if settings.method == TokenAuthnMethod.CLIENT_SECRET_BASIC
            else OAuth2TokenUtil.get_token_with_client_secret_post
        )
        return self._request_token(request, self._client_id, client_secret, self._token_endpoint, self._scope)

    def _token_with_assertion(self, settings: _AuthenticationSettings) -> IDaaSTokenResponse:
        provider = settings.assertion_provider
        if provider is None:
            raise _refresh_configuration_error("clientAssertionProvider is null")
        assertion = read_credential_source(provider.get_client_assertion)
        if settings.method == TokenAuthnMethod.PRIVATE_KEY_JWT:
            try:
                if getattr(provider, "rsa_pss_key", False):
                    raise CredentialException(
                        "UnsupportedPrivateKeyJwtAlgorithm", "PRIVATE_KEY_JWT requires an RSA assertion"
                    )
                assertion = validate_private_key_assertion(assertion)
            except CredentialException as error:
                skip_credential_backoff(error)
                raise
        return self._request_token(
            OAuth2TokenUtil.get_token_with_client_assertion,
            self._client_id,
            assertion,
            self._token_endpoint,
            self._scope,
        )

    def _token_with_pkcs7(self, settings: _AuthenticationSettings) -> IDaaSTokenResponse:
        name = settings.federated_credential_name
        if not name or not name.strip():
            raise _refresh_configuration_error("applicationFederatedCredentialName is blank")
        provider = settings.document_provider
        if provider is None:
            raise _refresh_configuration_error("attestedDocumentProvider is null")

        def read_document() -> str:
            document = provider.get_attested_document()
            if not document or not document.strip():
                raise CredentialException("EmptyAttestedDocument", "Attested document is empty")
            return document

        document = read_credential_source(read_document)
        return self._request_token(
            OAuth2TokenUtil.get_token_with_pkcs7_attested_document,
            self._client_id,
            name,
            document,
            self._token_endpoint,
            self._scope,
        )

    def _token_with_oidc(self, settings: _AuthenticationSettings) -> IDaaSTokenResponse:
        name = settings.federated_credential_name
        if not name or not name.strip():
            raise _refresh_configuration_error("applicationFederatedCredentialName is blank")
        provider = settings.oidc_provider
        if provider is None:
            raise _refresh_configuration_error("oidcTokenProvider is null")
        human = isinstance(provider, HumanFederatedOidcTokenProvider)
        if human:
            HttpClientFactory._require_verified_tls(self._http_context.transport)

        def read_assertion() -> str:
            assertion = provider.get_oidc_token()
            if not isinstance(assertion, str) or not assertion.strip():
                raise CredentialException("EmptyOidcToken", "OIDC credential source returned an empty token")
            return assertion

        assertion = read_credential_source(read_assertion)
        marker = (
            provider._target_revocation(self._client_id, self._scope)
            if isinstance(provider, HumanFederatedOidcTokenProvider)
            else None
        )
        try:
            response = self._request_token(
                OAuth2TokenUtil.get_token_with_oidc_federated_credential,
                self._client_id,
                name,
                assertion,
                self._token_endpoint,
                self._scope,
            )
        except ClientException as error:
            if marker is not None and isinstance(provider, HumanFederatedOidcTokenProvider):
                provider._deny_target(self._client_id, self._scope, marker, error)
            raise
        if marker is not None:
            response = copy(response)
            vars(response)["_target_revocation"] = marker
        return response

    def _token_with_pca(self, settings: _AuthenticationSettings) -> IDaaSTokenResponse:
        name = settings.federated_credential_name
        if not name or not name.strip():
            raise _refresh_configuration_error("applicationFederatedCredentialName is blank")
        if not settings.certificate or not settings.certificate.strip():
            raise _refresh_configuration_error("clientX509Certificate is blank")
        if not settings.certificate_chain or not settings.certificate_chain.strip():
            raise _refresh_configuration_error("x509CertChains is blank")
        if settings.assertion_provider is None:
            raise _refresh_configuration_error("clientAssertionProvider is null")
        return self._request_token(
            OAuth2TokenUtil.get_token_with_pca,
            self._client_id,
            name,
            settings.certificate,
            settings.certificate_chain,
            read_credential_source(settings.assertion_provider.get_client_assertion),
            self._token_endpoint,
            self._scope,
        )

    def _token_with_plugin(self, settings: _AuthenticationSettings) -> IDaaSTokenResponse:
        if not settings.plugin_name or not settings.plugin_name.strip():
            raise _refresh_configuration_error("plugin_name is blank")
        with self._plugin_context():
            return self._request_token(OAuth2TokenUtil.get_token_with_plugin, settings.plugin_name, self._scope)

    def _refresh_credential(self) -> RefreshResult[IDaaSCredential]:
        """
        Refresh the credential.

        Returns:
            RefreshResult containing the new credential and timing information.
        """
        request_started_at = self._clock().timestamp() if self._clock is not None else time.time()
        with HttpClientFactory._use_context(self._http_context):
            token_response = self._get_token_from_idaas()
        if not isinstance(token_response, IDaaSTokenResponse):
            raise CredentialException("InvalidTokenResponse", "Expected IDaaSTokenResponse")
        # Credential sources can retain their response; the cache owns its own snapshot.
        token_response = copy(token_response)
        token_response.validate_at_delivery(request_started_at)
        deadline = token_response.expires_at
        if deadline is None:
            raise CredentialException("InvalidTokenResponse", "Missing token expiration")
        try:
            expires_at = datetime.fromtimestamp(deadline, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            raise CredentialException("InvalidTokenResponse", "Token expiration is out of range") from None
        # Thresholds already due when the request finishes stay due.
        ttl = min(token_response.expires_in, deadline - request_started_at)
        stale_time = datetime.fromtimestamp(max(0.0, deadline - ttl / 5), tz=timezone.utc)
        prefetch_time = datetime.fromtimestamp(max(0.0, deadline - ttl / 3), tz=timezone.utc)

        result: RefreshResult[IDaaSCredential] = RefreshResult(token_response, stale_time, prefetch_time, expires_at)
        result._revocation = vars(token_response).pop("_target_revocation", None)
        return result

    @staticmethod
    def builder() -> "IDaaSMachineCredentialProviderBuilder":
        """Create a new builder instance."""
        return IDaaSMachineCredentialProviderBuilder()


class IDaaSMachineCredentialProviderBuilder:
    """Builder class for IDaaSMachineCredentialProvider."""

    def __init__(self):
        """Initialize the builder."""
        self._client_id = ""
        self._scope = ""
        self._token_endpoint = ""
        self._authn_method = TokenAuthnMethod.CLIENT_SECRET_POST
        self._client_secret_supplier: Optional[Callable[[], str]] = None
        self._client_assertion_provider: Optional[JwtClientAssertionProvider] = None
        self._application_federated_credential_name: Optional[str] = None
        self._attested_document_provider: Optional[Pkcs7AttestedDocumentProvider] = None
        self._oidc_token_provider: Optional[OidcTokenProvider] = None
        self._client_x509_certificate: Optional[str] = None
        self._x509_cert_chains: Optional[str] = None
        self._async_credential_update_enabled = True
        self._stale_value_behavior = StaleValueBehavior.LENIENT
        self._plugin_name: Optional[str] = None

    def client_id(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the client ID."""
        self._client_id = value
        return self

    def scope(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the OAuth scope."""
        self._scope = value
        return self

    def token_endpoint(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the token endpoint."""
        self._token_endpoint = value
        return self

    def authn_method(self, value: TokenAuthnMethod) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the authentication method."""
        self._authn_method = value
        return self

    def client_secret_supplier(self, value: Callable[[], str]) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the client secret supplier."""
        self._client_secret_supplier = value
        return self

    def client_assertion_provider(self, value: JwtClientAssertionProvider) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the client assertion provider."""
        self._client_assertion_provider = value
        return self

    def application_federated_credential_name(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the application federated credential name."""
        self._application_federated_credential_name = value
        return self

    def attested_document_provider(
        self, value: Pkcs7AttestedDocumentProvider
    ) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the attested document provider."""
        self._attested_document_provider = value
        return self

    def oidc_token_provider(self, value: OidcTokenProvider) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the OIDC token provider."""
        self._oidc_token_provider = value
        return self

    def client_x509_certificate(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the client X509 certificate."""
        self._client_x509_certificate = value
        return self

    def x509_cert_chains(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the X509 certificate chains."""
        self._x509_cert_chains = value
        return self

    def async_credential_update_enabled(self, value: bool) -> "IDaaSMachineCredentialProviderBuilder":
        """Set whether async credential update is enabled."""
        self._async_credential_update_enabled = value
        return self

    def stale_value_behavior(self, value: StaleValueBehavior) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the stale value behavior."""
        self._stale_value_behavior = value
        return self

    def plugin_name(self, value: str) -> "IDaaSMachineCredentialProviderBuilder":
        """Set the plugin name."""
        self._plugin_name = value
        return self

    def build(self, *, http_client: Optional[HttpClient] = None) -> IDaaSMachineCredentialProvider:
        """
        Build the IDaaS machine credential provider.

        Returns:
            The configured IDaaSMachineCredentialProvider instance.
        """
        return IDaaSMachineCredentialProvider(
            client_id=self._client_id,
            scope=self._scope,
            token_endpoint=self._token_endpoint,
            authn_method=self._authn_method,
            client_secret_supplier=self._client_secret_supplier,
            client_assertion_provider=self._client_assertion_provider,
            application_federated_credential_name=self._application_federated_credential_name,
            attested_document_provider=self._attested_document_provider,
            oidc_token_provider=self._oidc_token_provider,
            client_x509_certificate=self._client_x509_certificate,
            x509_cert_chains=self._x509_cert_chains,
            async_credential_update_enabled=self._async_credential_update_enabled,
            stale_value_behavior=self._stale_value_behavior,
            plugin_name=self._plugin_name,
            http_client=http_client,
        )
