import logging
import os
import threading
import time
from collections.abc import Mapping
from typing import Callable, Optional, TypedDict

from cloud_idaas.core.constants import ErrorCode, OAuth2Constants, TokenAuthnMethod
from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.exceptions import CredentialException
from cloud_idaas.core.http._diagnostics import read_credential_source
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.oauth2_token_util import OAuth2TokenUtil
from cloud_idaas.core.implementation.authentication.oidc.human_federated_oidc_token_provider import (
    HumanFederatedOidcTokenProvider,
)
from cloud_idaas.core.provider import IDaaSTokenExchangeCredentialProvider
from cloud_idaas.core.provider.jwt_client_assertion_provider import JwtClientAssertionProvider
from cloud_idaas.core.provider.oidc_token_provider import OidcTokenProvider
from cloud_idaas.core.provider.pkcs7_attested_document_provider import Pkcs7AttestedDocumentProvider
from cloud_idaas.core.util._authentication_validation import validate_private_key_assertion
from cloud_idaas.core.util.string_util import StringUtil

logger = logging.getLogger(__name__)


class _ExchangeRequest(TypedDict):
    subject_token: str
    subject_token_type: str
    requested_token_type: str
    scope: str
    actor_token: Optional[str]
    actor_token_type: Optional[str]
    audience: Optional[str]
    extra_parameters: Optional[dict]


class IDaaSMachineTokenExchangeCredentialProvider(IDaaSTokenExchangeCredentialProvider):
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
    ):
        if StringUtil.is_blank(client_id):
            raise ValueError("clientId is blank")
        if StringUtil.is_blank(scope):
            raise ValueError("scope is blank")
        if StringUtil.is_blank(token_endpoint):
            raise ValueError("tokenEndpoint is blank")
        OAuth2TokenUtil.validate_token_endpoint(token_endpoint)

        self.client_id = client_id
        self.scope = scope
        self.token_endpoint = token_endpoint
        self.authn_method = authn_method
        self.client_secret_supplier = client_secret_supplier
        self.client_assertion_provider = client_assertion_provider
        self.application_federated_credential_name = application_federated_credential_name
        self.attested_document_provider = attested_document_provider
        self.oidc_token_provider = oidc_token_provider
        self.client_x509_certificate = client_x509_certificate
        self.x509_cert_chains = x509_cert_chains
        self._closed = threading.Event()
        self._http_context = HttpClientFactory._capture_context()

    def close(self) -> None:
        """Close the provider and reject pending or subsequent credential delivery."""
        self._closed.set()

    def _ensure_open(self) -> None:
        if self._closed.is_set():
            raise CredentialException("CredentialProviderClosed", "Credential provider is closed")

    def get_credential(
        self,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str] = None,
        *,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        scope: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
        authentication: Optional[Mapping[str, str]] = None,
    ) -> IDaaSTokenResponse:
        """Exchange a token; explicit authentication bypasses the configured credential sources."""
        self._ensure_open()
        if isinstance(self.oidc_token_provider, HumanFederatedOidcTokenProvider):
            HttpClientFactory._require_verified_tls(self._http_context.transport)
        if StringUtil.is_blank(subject_token):
            raise ValueError("subject_token is blank")
        if StringUtil.is_blank(subject_token_type):
            raise ValueError("subject_token_type is blank")

        # Preserve AccessToken as the provider's default requested type.
        if requested_token_type is None:
            requested_token_type = OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE

        started = time.time()
        request: _ExchangeRequest = {
            "subject_token": subject_token,
            "subject_token_type": subject_token_type,
            "requested_token_type": requested_token_type,
            "scope": self.scope if scope is None else scope,
            "actor_token": actor_token,
            "actor_token_type": actor_token_type,
            "audience": audience,
            "extra_parameters": extra_parameters,
        }
        # Validate before invoking a credential source or making a request.
        OAuth2TokenUtil._add_token_exchange_form_body({}, **request)
        with HttpClientFactory._use_context(self._http_context):
            if authentication is None:
                result = self._get_token_by_token_exchange(**request)
            else:
                result = OAuth2TokenUtil.token_exchange_with_authentication(
                    self.client_id, self.token_endpoint, authentication=authentication, **request
                )
        self._ensure_open()
        if not isinstance(result, IDaaSTokenResponse):
            raise CredentialException("InvalidTokenResponse", "Expected IDaaSTokenResponse")
        return result.validate_at_delivery(started, exchange=True)

    def _get_token_by_token_exchange(
        self,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: str,
        scope: Optional[str] = None,
        **options,
    ) -> IDaaSTokenResponse:
        handlers = (
            (
                TokenAuthnMethod.CLIENT_SECRET_BASIC,
                OAuth2TokenUtil.token_exchange_with_client_secret_basic,
                self._secret_authentication,
            ),
            (
                TokenAuthnMethod.CLIENT_SECRET_POST,
                OAuth2TokenUtil.token_exchange_with_client_secret_post,
                self._secret_authentication,
            ),
            (
                TokenAuthnMethod.CLIENT_SECRET_JWT,
                OAuth2TokenUtil.token_exchange_with_client_assertion,
                self._assertion_authentication,
            ),
            (
                TokenAuthnMethod.PRIVATE_KEY_JWT,
                OAuth2TokenUtil.token_exchange_with_client_assertion,
                self._assertion_authentication,
            ),
            (TokenAuthnMethod.PKCS7, OAuth2TokenUtil.token_exchange_with_pkcs7, self._pkcs7_authentication),
            (TokenAuthnMethod.OIDC, OAuth2TokenUtil.token_exchange_with_oidc, self._oidc_authentication),
            (TokenAuthnMethod.PCA, OAuth2TokenUtil.token_exchange_with_pca, self._pca_authentication),
        )
        for method, request, authentication in handlers:
            if self.authn_method == method:
                return request(
                    client_id=self.client_id,
                    token_endpoint=self.token_endpoint,
                    subject_token=subject_token,
                    subject_token_type=subject_token_type,
                    requested_token_type=requested_token_type,
                    scope=self.scope if scope is None else scope,
                    **authentication(),
                    **options,
                )
        raise CredentialException(
            ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD,
            f"Unsupported authentication method: {self.authn_method}",
        )

    def _secret_authentication(self) -> dict:
        return {"client_secret": self._get_client_secret()}

    def _assertion_authentication(self) -> dict:
        if self.client_assertion_provider is None:
            raise ValueError("clientAssertionProvider is null")
        assertion = read_credential_source(self.client_assertion_provider.get_client_assertion)
        if self.authn_method == TokenAuthnMethod.PRIVATE_KEY_JWT:
            assertion = validate_private_key_assertion(assertion)
        return {"client_assertion": assertion}

    def _pkcs7_authentication(self) -> dict:
        if StringUtil.is_blank(self.application_federated_credential_name):
            raise ValueError("applicationFederatedCredentialName is blank")
        if self.attested_document_provider is None:
            raise ValueError("attestedDocumentProvider is null")
        return {
            "application_federated_credential_name": self.application_federated_credential_name,
            "pkcs7_attested_document": read_credential_source(self.attested_document_provider.get_attested_document),
        }

    def _oidc_authentication(self) -> dict:
        if StringUtil.is_blank(self.application_federated_credential_name):
            raise ValueError("applicationFederatedCredentialName is blank")
        if self.oidc_token_provider is None:
            raise ValueError("oidcTokenProvider is null")
        return {
            "application_federated_credential_name": self.application_federated_credential_name,
            "oidc_token": read_credential_source(self.oidc_token_provider.get_oidc_token),
        }

    def _pca_authentication(self) -> dict:
        if StringUtil.is_blank(self.application_federated_credential_name):
            raise ValueError("applicationFederatedCredentialName is blank")
        if StringUtil.is_blank(self.client_x509_certificate):
            raise ValueError("clientX509Certificate is blank")
        if StringUtil.is_blank(self.x509_cert_chains):
            raise ValueError("x509CertChains is blank")
        authentication = {
            "application_federated_credential_name": self.application_federated_credential_name,
            "client_x509_certificate": self.client_x509_certificate,
            "x509_cert_chains": self.x509_cert_chains,
        }
        authentication.update(self._assertion_authentication())
        return authentication

    def _get_client_secret(self) -> str:
        if self.client_secret_supplier is not None:
            return read_credential_source(self.client_secret_supplier)

        client_secret = os.getenv("ALIBABA_CLOUD_EIAM_APP_CLIENT_SECRET")
        if not client_secret or not client_secret.strip():
            raise ValueError("clientSecret is blank")
        return client_secret


class IDaaSMachineTokenExchangeCredentialProviderBuilder:
    def __init__(self):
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

    def client_id(self, value: str) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._client_id = value
        return self

    def scope(self, value: str) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._scope = value
        return self

    def token_endpoint(self, value: str) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._token_endpoint = value
        return self

    def authn_method(self, value: TokenAuthnMethod) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._authn_method = value
        return self

    def client_secret_supplier(self, value: Callable[[], str]) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._client_secret_supplier = value
        return self

    def client_assertion_provider(
        self, value: JwtClientAssertionProvider
    ) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._client_assertion_provider = value
        return self

    def application_federated_credential_name(self, value: str) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._application_federated_credential_name = value
        return self

    def attested_document_provider(
        self, value: Pkcs7AttestedDocumentProvider
    ) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._attested_document_provider = value
        return self

    def oidc_token_provider(self, value: OidcTokenProvider) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._oidc_token_provider = value
        return self

    def client_x509_certificate(self, value: str) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._client_x509_certificate = value
        return self

    def x509_cert_chains(self, value: str) -> "IDaaSMachineTokenExchangeCredentialProviderBuilder":
        self._x509_cert_chains = value
        return self

    def build(self) -> IDaaSMachineTokenExchangeCredentialProvider:
        return IDaaSMachineTokenExchangeCredentialProvider(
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
        )
