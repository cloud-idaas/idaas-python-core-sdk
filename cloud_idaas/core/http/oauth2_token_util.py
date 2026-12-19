"""
IDaaS Python SDK - OAuth2 Token Utility
"""

import time
from typing import Optional
from urllib.parse import urlsplit

from cloud_idaas.core.constants import ClientAssertionType, HttpConstants, OAuth2Constants
from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.domain import DeviceCodeResponse
from cloud_idaas.core.exceptions import (
    ClientException,
    ConfigException,
    CredentialException,
)
from cloud_idaas.core.http._diagnostics import call_external, request_secrets
from cloud_idaas.core.http._response import (
    check_pop_embedded_auth_error,
    extract_wire_request_id,
    read_success_response_body,
)
from cloud_idaas.core.http._token_exchange_methods import _TokenExchangeMethods
from cloud_idaas.core.http.content_type import ContentType
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_client import HttpClient
from cloud_idaas.core.http.http_method import HttpMethod
from cloud_idaas.core.http.http_request import Builder, HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.util._authentication_validation import validate_pca_certificates
from cloud_idaas.core.util.json_util import JSONUtil
from cloud_idaas.core.util.plugin_credential_provider_util import PluginCredentialProviderUtil


def _invalid_response(code: str, message: str, response: HttpResponse, secrets: tuple[str, ...]) -> CredentialException:
    request_id = extract_wire_request_id(None, response.headers, secrets)
    return CredentialException(code, message, request_id=request_id)


class OAuth2TokenUtil(_TokenExchangeMethods):
    """
    Utility class for OAuth2 token operations.
    """

    DEFAULT_GRANT_TYPE = OAuth2Constants.CLIENT_CREDENTIALS_GRANT_TYPE_VALUE
    AUTHORIZATION_PENDING = "authorization_pending"
    SLOW_DOWN = "slow_down"

    @staticmethod
    def validate_token_endpoint(endpoint: Optional[str]) -> None:
        """Require an HTTPS authentication endpoint without userinfo or a fragment."""
        try:
            if not isinstance(endpoint, str) or any(char.isspace() or ord(char) < 32 for char in endpoint):
                raise ValueError()
            parsed = urlsplit(endpoint)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
                raise ValueError()
            if parsed.port is not None and parsed.port <= 0:
                raise ValueError()
        except ValueError:
            raise ConfigException("InvalidTokenEndpoint", "Authentication endpoint must be an HTTPS URL") from None

    @classmethod
    def get_token_with_client_secret_basic(
        cls,
        client_id: str,
        client_secret: str,
        token_endpoint: str,
        scope: str,
        http_client: Optional[HttpClient] = None,
    ) -> IDaaSTokenResponse:
        """
        Get token using client_secret_basic authentication.

        Args:
            client_id: Client ID.
            client_secret: Client secret.
            token_endpoint: Token endpoint URL.
            scope: OAuth scope.

        Returns:
            IDaaSTokenResponse.
        """
        headers = {
            HttpConstants.CONTENT_TYPE_HEADER: [str(ContentType.FORM)],
            HttpConstants.AUTHORIZATION_HEADER: [
                f"{HttpConstants.BASIC} {cls._base64_encode(f'{client_id}:{client_secret}')}"
            ],
        }

        form_body = {
            OAuth2Constants.GRANT_TYPE: [cls.DEFAULT_GRANT_TYPE],
            OAuth2Constants.SCOPE: [scope],
        }

        request = (
            Builder()
            .url(token_endpoint)
            .http_method(HttpMethod.POST)
            .headers(headers)
            .form_body(form_body)
            .content_type(ContentType.FORM)
            .build()
        )

        return cls._send_token_request(request, http_client)

    @classmethod
    def get_token_with_client_secret_post(
        cls,
        client_id: str,
        client_secret: str,
        token_endpoint: str,
        scope: str,
        http_client: Optional[HttpClient] = None,
    ) -> IDaaSTokenResponse:
        """
        Get token using client_secret_post authentication.

        Args:
            client_id: Client ID.
            client_secret: Client secret.
            token_endpoint: Token endpoint URL.
            scope: OAuth scope.

        Returns:
            IDaaSTokenResponse.
        """
        form_body = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.CLIENT_SECRET: [client_secret],
            OAuth2Constants.GRANT_TYPE: [cls.DEFAULT_GRANT_TYPE],
            OAuth2Constants.SCOPE: [scope],
        }
        return (
            cls._post_token_endpoint(form_body, token_endpoint)
            if http_client is None
            else cls._post_token_endpoint(form_body, token_endpoint, http_client=http_client)
        )

    @classmethod
    def _post_token_endpoint(
        cls,
        form_body: dict,
        token_endpoint: str,
        http_client: Optional[HttpClient] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> IDaaSTokenResponse:
        """
        Post request to token endpoint.

        Args:
            form_body: Form body parameters.
            token_endpoint: Token endpoint URL.

        Returns:
            A validated token response.
        """
        headers = {HttpConstants.CONTENT_TYPE_HEADER: [str(ContentType.FORM)]}

        request = (
            Builder()
            .url(token_endpoint)
            .http_method(HttpMethod.POST)
            .headers(headers)
            .form_body(form_body)
            .content_type(ContentType.FORM)
            .build()
        )
        request.timeout_seconds = timeout_seconds

        return cls._send_token_request(request, http_client)

    @classmethod
    def _send_token_request(cls, request: HttpRequest, http_client: Optional[HttpClient] = None) -> IDaaSTokenResponse:
        cls.validate_token_endpoint(request.url)
        form = request.form_body or {}
        if form.get(OAuth2Constants.CLIENT_ASSERTION_TYPE) == [ClientAssertionType.PRIVATE_CA_JWT_BEARER]:
            validate_pca_certificates(
                (form.get(OAuth2Constants.CLIENT_X509_CERTIFICATE) or [""])[0],
                (form.get(OAuth2Constants.X509_CERT_CHAINS) or [""])[0],
            )
        secrets = request_secrets(request)
        started = time.time()
        response = HttpClientFactory.send(request, http_client)
        raw_body = read_success_response_body(response, secrets) or ""
        pop_failure = check_pop_embedded_auth_error(response.status_code, raw_body, response.headers, secrets)
        if pop_failure is not None:
            raise pop_failure
        try:
            data = JSONUtil.parse_object(raw_body, dict)
            if not isinstance(data, dict):
                raise ValueError()
            token = IDaaSTokenResponse.from_dict(data)
        except (ValueError, TypeError, AttributeError):
            token = None
        if token is None:
            raise _invalid_response(
                "InvalidTokenResponse", "Token endpoint returned an invalid response", response, secrets
            ) from None
        exchange = (request.form_body or {}).get(OAuth2Constants.GRANT_TYPE) == [
            OAuth2Constants.TOKEN_EXCHANGE_GRANT_TYPE_VALUE
        ]
        return token.validate(started, exchange=exchange)

    @classmethod
    def get_token_with_client_assertion(
        cls,
        client_id: str,
        client_assertion: str,
        token_endpoint: str,
        scope: str,
        http_client: Optional[HttpClient] = None,
    ) -> IDaaSTokenResponse:
        """
        Get token using client assertion (JWT).

        Args:
            client_id: Client ID.
            client_assertion: Client assertion (JWT).
            token_endpoint: Token endpoint URL.
            scope: OAuth scope.

        Returns:
            IDaaSTokenResponse.
        """
        form_body = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.OAUTH_JWT_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [client_assertion],
            OAuth2Constants.GRANT_TYPE: [cls.DEFAULT_GRANT_TYPE],
            OAuth2Constants.SCOPE: [scope],
        }
        return (
            cls._post_token_endpoint(form_body, token_endpoint)
            if http_client is None
            else cls._post_token_endpoint(form_body, token_endpoint, http_client=http_client)
        )

    @classmethod
    def get_token_with_pca(
        cls,
        client_id: str,
        application_federated_credential_name: str,
        client_x509_certificate: str,
        x509_cert_chains: str,
        client_assertion: str,
        token_endpoint: str,
        scope: str,
        http_client: Optional[HttpClient] = None,
    ) -> IDaaSTokenResponse:
        """
        Get token using PCA (Private Certificate Authority) authentication.

        Args:
            client_id: Client ID.
            application_federated_credential_name: Application federated credential name.
            client_x509_certificate: Client X509 certificate.
            x509_cert_chains: X509 certificate chains.
            client_assertion: Client assertion.
            token_endpoint: Token endpoint URL.
            scope: OAuth scope.

        Returns:
            IDaaSTokenResponse.
        """
        form_body = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME: [application_federated_credential_name],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.PRIVATE_CA_JWT_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [client_assertion],
            OAuth2Constants.CLIENT_X509_CERTIFICATE: [client_x509_certificate],
            OAuth2Constants.X509_CERT_CHAINS: [x509_cert_chains],
            OAuth2Constants.GRANT_TYPE: [cls.DEFAULT_GRANT_TYPE],
            OAuth2Constants.SCOPE: [scope],
        }
        return (
            cls._post_token_endpoint(form_body, token_endpoint)
            if http_client is None
            else cls._post_token_endpoint(form_body, token_endpoint, http_client=http_client)
        )

    @classmethod
    def get_token_with_pkcs7_attested_document(
        cls,
        client_id: str,
        application_federated_credential_name: str,
        pkcs7_attested_document: str,
        token_endpoint: str,
        scope: str,
        http_client: Optional[HttpClient] = None,
    ) -> IDaaSTokenResponse:
        """
        Get token using PKCS7 attested document.

        Args:
            client_id: Client ID.
            application_federated_credential_name: Application federated credential name.
            pkcs7_attested_document: PKCS7 attested document.
            token_endpoint: Token endpoint URL.
            scope: OAuth scope.

        Returns:
            IDaaSTokenResponse.
        """
        form_body = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME: [application_federated_credential_name],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.PKCS7_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [pkcs7_attested_document],
            OAuth2Constants.GRANT_TYPE: [cls.DEFAULT_GRANT_TYPE],
            OAuth2Constants.SCOPE: [scope],
        }
        return (
            cls._post_token_endpoint(form_body, token_endpoint)
            if http_client is None
            else cls._post_token_endpoint(form_body, token_endpoint, http_client=http_client)
        )

    @classmethod
    def get_token_with_plugin(cls, plugin_name: str, scope: str) -> IDaaSTokenResponse:
        """Obtain and validate a token from the named plugin for the requested scope."""
        plugin_credential_provider = PluginCredentialProviderUtil.get_plugin_credential_provider(plugin_name)
        started = time.time()
        result = call_external(lambda: plugin_credential_provider.get_idaas_credential(scope), origin="plugin")
        if not isinstance(result, IDaaSTokenResponse):
            raise CredentialException("InvalidTokenResponse", "Plugin must return IDaaSTokenResponse")
        return result.validate_at_delivery(started)

    @classmethod
    def get_token_with_oidc_federated_credential(
        cls,
        client_id: str,
        application_federated_credential_name: str,
        oidc_token: str,
        token_endpoint: str,
        scope: str,
        http_client: Optional[HttpClient] = None,
    ) -> IDaaSTokenResponse:
        """
        Get token using OIDC federated credential.

        Args:
            client_id: Client ID.
            application_federated_credential_name: Application federated credential name.
            oidc_token: OIDC token.
            token_endpoint: Token endpoint URL.
            scope: OAuth scope.

        Returns:
            IDaaSTokenResponse.
        """
        form_body = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME: [application_federated_credential_name],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.OIDC_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [oidc_token],
            OAuth2Constants.GRANT_TYPE: [cls.DEFAULT_GRANT_TYPE],
            OAuth2Constants.SCOPE: [scope],
        }
        return (
            cls._post_token_endpoint(form_body, token_endpoint)
            if http_client is None
            else cls._post_token_endpoint(form_body, token_endpoint, http_client=http_client)
        )

    @classmethod
    def get_device_code(
        cls, client_id: str, scope: str, device_authorization: str, *, timeout_seconds: Optional[float] = None
    ) -> DeviceCodeResponse:
        """
        Get device code for device flow.

        Args:
            client_id: Client ID.
            scope: OAuth scope.
            device_authorization: Device authorization endpoint URL.
            timeout_seconds: Optional total transport budget, in seconds.

        Returns:
            DeviceCodeResponse.
        """
        cls.validate_token_endpoint(device_authorization)
        headers = {HttpConstants.CONTENT_TYPE_HEADER: [str(ContentType.FORM)]}

        form_body = {OAuth2Constants.CLIENT_ID: [client_id], OAuth2Constants.SCOPE: [scope]}

        request = (
            Builder()
            .url(device_authorization)
            .http_method(HttpMethod.POST)
            .headers(headers)
            .form_body(form_body)
            .content_type(ContentType.FORM)
            .build()
        )
        request.timeout_seconds = timeout_seconds

        secrets = request_secrets(request)
        response = HttpClientFactory.send(request)
        raw_body = read_success_response_body(response, secrets) or ""
        pop_failure = check_pop_embedded_auth_error(response.status_code, raw_body, response.headers, secrets)
        if pop_failure is not None:
            raise pop_failure
        try:
            fields = JSONUtil.parse_object(raw_body, dict)
            if any(key in fields and fields[key] is None for key in ("expires_in", "expires_at", "interval")):
                raise ValueError()
            device = DeviceCodeResponse.from_dict(fields)
            if not isinstance(device, DeviceCodeResponse):
                raise ValueError()
            return device
        except (ValueError, TypeError, AttributeError):
            pass
        raise _invalid_response(
            "InvalidDeviceCodeResponse", "Invalid device authorization response", response, secrets
        ) from None

    @classmethod
    def get_token_by_device_code(
        cls,
        client_id: str,
        device_code: str,
        token_endpoint: str,
        *,
        raise_polling_errors: bool = False,
        timeout_seconds: Optional[float] = None,
    ) -> Optional[IDaaSTokenResponse]:
        """
        Get token using device code.

        Args:
            client_id: Client ID.
            device_code: Device code.
            token_endpoint: Token endpoint URL.
            raise_polling_errors: Preserve pending/slow_down errors for an RFC 8628 polling loop.
            timeout_seconds: Optional total transport budget, in seconds.

        Returns:
            IDaaSTokenResponse or None if authorization pending.
        """
        form_body = {
            OAuth2Constants.GRANT_TYPE: [OAuth2Constants.DEVICE_CODE_GRANT_TYPE_VALUE],
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.DEVICE_CODE: [device_code],
        }
        try:
            if timeout_seconds is not None:
                return cls._post_token_endpoint(form_body, token_endpoint, timeout_seconds=timeout_seconds)
            return cls._post_token_endpoint(form_body, token_endpoint)
        except ClientException as error:
            if (
                not raise_polling_errors
                and (error.status_code is None or error.status_code == 400)
                and error.error_code in (cls.AUTHORIZATION_PENDING, cls.SLOW_DOWN)
            ):
                return None
            raise

    @classmethod
    def refresh_token(cls, client_id: str, refresh_token: str, token_endpoint: str) -> IDaaSTokenResponse:
        """
        Refresh access token using refresh token.

        Args:
            client_id: Client ID.
            refresh_token: Refresh token.
            token_endpoint: Token endpoint URL.

        Returns:
            IDaaSTokenResponse.
        """
        form_body = {
            OAuth2Constants.GRANT_TYPE: [OAuth2Constants.REFRESH_TOKEN_GRANT_TYPE_VALUE],
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.REFRESH_TOKEN_PARAMETER: [refresh_token],
        }
        return cls._post_token_endpoint(form_body, token_endpoint)
