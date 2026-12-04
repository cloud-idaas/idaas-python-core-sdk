"""Token exchange form construction shared by the public OAuth utility."""

import base64
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Optional

from cloud_idaas.core.constants import ClientAssertionType, ErrorCode, HttpConstants, OAuth2Constants
from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.exceptions import ConfigException
from cloud_idaas.core.http.content_type import ContentType
from cloud_idaas.core.http.http_method import HttpMethod
from cloud_idaas.core.http.http_request import Builder, HttpRequest
from cloud_idaas.core.util.scope_util import ScopeUtil

_AUTHENTICATION_FIELDS = {
    "client_secret": OAuth2Constants.CLIENT_SECRET,
    "client_assertion": OAuth2Constants.CLIENT_ASSERTION,
    "client_assertion_type": OAuth2Constants.CLIENT_ASSERTION_TYPE,
    "application_federated_credential_name": OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME,
    "client_x509_certificate": OAuth2Constants.CLIENT_X509_CERTIFICATE,
    "x509_cert_chains": OAuth2Constants.X509_CERT_CHAINS,
}


def _add_exchange_extensions(form_body: dict, extra_parameters: Optional[dict]) -> None:
    if extra_parameters is not None:
        if not isinstance(extra_parameters, dict):
            raise ValueError("extra_parameters must be a mapping of form fields to strings")
        reserved = (
            set(form_body)
            | set(_AUTHENTICATION_FIELDS)
            | set(_AUTHENTICATION_FIELDS.values())
            | {
                "grant_type",
                "client_id",
                "subject_token",
                "subject_token_type",
                "requested_token_type",
                "scope",
                "audience",
                "actor_token",
                "actor_token_type",
            }
        )
        for key, value in extra_parameters.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(value, str):
                raise ValueError("Extension form names and values must be strings")
            if key in reserved:
                raise ValueError("Extension fields cannot override explicit exchange or authentication parameters")
            form_body[key] = [value]


class _TokenExchangeMethods(ABC):
    @classmethod
    @abstractmethod
    def _post_token_endpoint(cls, form_body: dict, token_endpoint: str) -> IDaaSTokenResponse:
        """Send a token request with form authentication."""

    @classmethod
    @abstractmethod
    def _send_token_request(cls, request: HttpRequest) -> IDaaSTokenResponse:
        """Send a prepared token request."""

    @staticmethod
    def _base64_encode(s: str) -> str:
        return base64.b64encode(s.encode("utf-8")).decode("ascii")

    @staticmethod
    def _authentication_form(authentication: Mapping[str, str]) -> dict:
        if not isinstance(authentication, Mapping) or not authentication:
            raise ValueError("authentication must be a nonempty mapping")
        form = {}
        for key, value in authentication.items():
            if key not in _AUTHENTICATION_FIELDS or not isinstance(value, str) or not value.strip():
                raise ValueError("Invalid explicit authentication field")
            form[_AUTHENTICATION_FIELDS[key]] = [value]
        if "client_secret" in form:
            if len(form) != 1:
                raise ValueError("Client secret and assertion authentication cannot be combined")
        elif not {"client_assertion", "client_assertion_type"}.issubset(form):
            raise ValueError("Assertion authentication requires both assertion and type")
        return form

    @classmethod
    def token_exchange_with_authentication(
        cls,
        client_id: str,
        token_endpoint: str,
        scope: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str] = None,
        *,
        authentication: Mapping[str, str],
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Exchange with explicit secret or assertion fields, including custom assertion types.

        Authentication replaces provider sources for this request. Extension fields
        cannot override authentication, identity, or the explicit exchange arguments.
        """
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValueError("client_id must be a nonempty string")
        form = cls._authentication_form(authentication)
        form[OAuth2Constants.CLIENT_ID] = [client_id]
        cls._add_token_exchange_form_body(
            form,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )
        return cls._post_token_endpoint(form, token_endpoint)

    @classmethod
    def token_exchange_with_client_secret_basic(
        cls,
        client_id: str,
        client_secret: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        token_endpoint: str,
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Perform token exchange with client_secret_basic authentication."""
        headers = {
            HttpConstants.CONTENT_TYPE_HEADER: [str(ContentType.FORM)],
            HttpConstants.AUTHORIZATION_HEADER: [
                f"{HttpConstants.BASIC} {cls._base64_encode(f'{client_id}:{client_secret}')}"
            ],
        }

        form_body: dict = {}
        cls._add_token_exchange_form_body(
            form_body,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )

        request = (
            Builder()
            .url(token_endpoint)
            .http_method(HttpMethod.POST)
            .headers(headers)
            .form_body(form_body)
            .content_type(ContentType.FORM)
            .build()
        )

        return cls._send_token_request(request)

    @classmethod
    def token_exchange_with_client_secret_post(
        cls,
        client_id: str,
        client_secret: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        token_endpoint: str,
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Perform token exchange with client_secret_post authentication."""
        form_body: dict = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.CLIENT_SECRET: [client_secret],
        }
        cls._add_token_exchange_form_body(
            form_body,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )
        return cls._post_token_endpoint(form_body, token_endpoint)

    @classmethod
    def token_exchange_with_client_assertion(
        cls,
        client_id: str,
        client_assertion: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        token_endpoint: str,
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Perform token exchange with client assertion (JWT) authentication."""
        form_body: dict = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.OAUTH_JWT_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [client_assertion],
        }
        cls._add_token_exchange_form_body(
            form_body,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )
        return cls._post_token_endpoint(form_body, token_endpoint)

    @classmethod
    def token_exchange_with_pkcs7(
        cls,
        client_id: str,
        application_federated_credential_name: str,
        pkcs7_attested_document: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        token_endpoint: str,
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Perform token exchange with PKCS7 attested document authentication."""
        form_body: dict = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME: [application_federated_credential_name],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.PKCS7_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [pkcs7_attested_document],
        }
        cls._add_token_exchange_form_body(
            form_body,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )
        return cls._post_token_endpoint(form_body, token_endpoint)

    @classmethod
    def token_exchange_with_oidc(
        cls,
        client_id: str,
        application_federated_credential_name: str,
        oidc_token: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        token_endpoint: str,
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Perform token exchange with OIDC federated credential authentication."""
        form_body: dict = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME: [application_federated_credential_name],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.OIDC_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [oidc_token],
        }
        cls._add_token_exchange_form_body(
            form_body,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )
        return cls._post_token_endpoint(form_body, token_endpoint)

    @classmethod
    def token_exchange_with_pca(
        cls,
        client_id: str,
        application_federated_credential_name: str,
        client_x509_certificate: str,
        x509_cert_chains: str,
        client_assertion: str,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        token_endpoint: str,
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> IDaaSTokenResponse:
        """Perform token exchange with PCA (Private Certificate Authority) authentication."""
        form_body: dict = {
            OAuth2Constants.CLIENT_ID: [client_id],
            OAuth2Constants.APPLICATION_FEDERATED_CREDENTIAL_NAME: [application_federated_credential_name],
            OAuth2Constants.CLIENT_ASSERTION_TYPE: [ClientAssertionType.PRIVATE_CA_JWT_BEARER],
            OAuth2Constants.CLIENT_ASSERTION: [client_assertion],
            OAuth2Constants.CLIENT_X509_CERTIFICATE: [client_x509_certificate],
            OAuth2Constants.X509_CERT_CHAINS: [x509_cert_chains],
        }
        cls._add_token_exchange_form_body(
            form_body,
            subject_token,
            subject_token_type,
            requested_token_type,
            scope,
            actor_token,
            actor_token_type,
            audience,
            extra_parameters,
        )
        return cls._post_token_endpoint(form_body, token_endpoint)

    @staticmethod
    def _add_token_exchange_form_body(
        form_body: dict,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str],
        scope: str,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
    ) -> None:
        """Add token exchange form body parameters."""
        for name, value in (
            ("subject_token", subject_token),
            ("subject_token_type", subject_token_type),
            ("scope", scope),
            ("requested_token_type", requested_token_type),
            ("audience", audience),
            ("actor_token", actor_token),
            ("actor_token_type", actor_token_type),
        ):
            if value is None and name not in ("subject_token", "subject_token_type", "scope"):
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonempty string")
        if (actor_token is None) != (actor_token_type is None):
            raise ValueError("actor_token and actor_token_type must be supplied together")
        ScopeUtil.validate_scope(scope)
        if audience is not None and audience != scope.split()[0].partition("|")[0]:
            raise ConfigException(ErrorCode.INVALID_SCOPE, "Audience must match the target scope")
        _add_exchange_extensions(form_body, extra_parameters)
        if audience is not None:
            form_body["audience"] = [audience]
        form_body[OAuth2Constants.GRANT_TYPE] = [OAuth2Constants.TOKEN_EXCHANGE_GRANT_TYPE_VALUE]
        form_body[OAuth2Constants.SUBJECT_TOKEN] = [subject_token]
        form_body[OAuth2Constants.SUBJECT_TOKEN_TYPE] = [subject_token_type]
        if requested_token_type is not None:
            form_body[OAuth2Constants.REQUESTED_TOKEN_TYPE] = [requested_token_type]
        form_body[OAuth2Constants.SCOPE] = [scope]
        if actor_token is not None:
            form_body[OAuth2Constants.ACTOR_TOKEN] = [actor_token]
            form_body[OAuth2Constants.ACTOR_TOKEN_TYPE] = [actor_token_type]
