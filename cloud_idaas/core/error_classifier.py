"""
IDaaS Python SDK - Semantic Error Classifier

Pure, side-effect-free multi-cloud semantic error classification for IDaaS,
POP gateway, and downstream cloud vendor pass-through errors.
"""

import json
import math
import socket
import ssl
from dataclasses import dataclass
from enum import Enum
from typing import Optional

import requests
import urllib3

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import (
    CacheException,
    ClientException,
    ConfigException,
    CredentialException,
    HttpException,
    IDaaSException,
    IDaaSUnexpectedException,
    ServerException,
    _DeviceAuthorizationInteractionRequired,
)

MAX_UNWRAP_DEPTH = 8

_THROTTLING_CODES: frozenset[str] = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "InvalidParameter.OverLimit",
        "too_many_requests",
        "slow_down",
        "APIGW.0308",
    }
)

_THROTTLING_PREFIXES: tuple[str, ...] = (
    "Throttling.",
    "RequestLimitExceeded.",
)

_TOKEN_REJECTED_CODES: frozenset[str] = frozenset(
    {
        "invalid_access_token",
        "missing_access_token",
        "invalid_token",
        "expired_token",
        "ExpiredTokenException",
        "InvalidIdentityToken",
        "InvalidParameter.WebIdentityTokenError",
        "IAM.0001",
        "IAM.1108",
    }
)

_TOKEN_REJECTED_PREFIXES: tuple[str, ...] = (
    "InvalidParameter.OIDCToken",
    "NoPermission.OIDCToken",
)

_AUTH_DENIED_CODES: frozenset[str] = frozenset(
    {
        "invalid_client",
        "invalid_client_credential",
        "invalid_client_id",
        "unauthorized_client",
        "authentication_required",
        "unsupported_authorization_server",
        "access_denied",
        "operation_denied_by_license",
        "unauthorized_scope",
        "insufficient_scope",
        "authorization_rule_disallowed",
        "login_required",
        "interaction_required",
        "consent_required",
        "application_disabled",
        "instance_disabled",
        "user_locked",
        "client_network_zone_not_match",
        "backup_instance_write_not_allowed",
        "cloud_account_role_unauthorized",
        "user_exclusive_credential_not_allowed",
        "user_exclusive_credential_unauthorized_access",
        "invalid_application_federated_credential_name",
        "invalid_client_assertion_type",
        "invalid_federated_credential_provider",
        "invalid_client_assertion",
        "invalid_client_x509",
        "invalid_client_x509_chain",
        "NoPermission",
        "UnauthorizedOperation",
        "AuthFailure",
        "OperationDenied",
        "AccessDenied",
        "AccessDeniedException",
        "IDPRejectedClaim",
        "RegionDisabled",
        "RegionDisabledException",
        "IAM.0003",
        "gcp_oauth_Error",
        "InvalidApiSign",
    }
)

_AUTH_DENIED_PREFIXES: tuple[str, ...] = (
    "NoPermission.",
    "AuthenticationFail",
    "UnauthorizedOperation.",
    "AuthFailure.",
    "OperationDenied.",
    "AccessDenied.",
    "InvalidApiSign.",
)

_INVALID_REQUEST_CODES: frozenset[str] = frozenset(
    {
        "InternalError.GetRoleError",
        "EntityNotExist",
        "ResourceNotFound",
        "ValidationError",
        "MalformedPolicyDocument",
        "PackedPolicyTooLarge",
        "IAM.0004",
        "IAM.0007",
        "IAM.0011",
        "IAM.0072",
    }
)

_INVALID_REQUEST_PREFIXES: tuple[str, ...] = (
    "InvalidParameter",
    "MissingParameter",
    "UnknownParameter",
    "UnsupportedOperation",
    "EntityNotExist.",
    "ResourceNotFound.",
)

_TRANSIENT_CODES: frozenset[str] = frozenset(
    {
        "Connect Timeout",
        "Read Timeout",
        "Request Timeout",
        ErrorCode.CONNECT_TIME_OUT.value,
        ErrorCode.READ_TIME_OUT.value,
        ErrorCode.DNS_RESOLUTION_ERROR.value,
        ErrorCode.CONNECTION_REFUSED.value,
        ErrorCode.CONNECT_ERROR.value,
        ErrorCode.PROXY_CONNECT_ERROR.value,
        "EmptyEc2MetadataToken",
        "EmptyEc2IdentityDocument",
        "EmptyEcsMetadataToken",
        "EmptyEcsIdentityDocument",
        "ExpiredOidcToken",
        "primary_instance_in_transition",
        "backup_instance_not_accessible",
        "IDPCommunicationError",
        "service_unavailable",
        "ServiceUnavailable",
        "temporarily_unavailable",
        "timeout_error",
        "internal_error",
        "server_error",
        "InternalError",
        "InternalFailure",
        "InternalError.SystemError",
        "InternalError.UnknownError",
        "IAM.0006",
        "aws_sts_error",
        "unexpected_content_type",
        "federated_access_token_error",
        "cloud_vendor_invoke_error",
        "cloud_vendor_sts_exchange_unexpected_error",
    }
)

_TRANSIENT_PREFIXES: tuple[str, ...] = (
    "cloud_vendor_access_credential_",
    "cached_access_credential_",
    "cached_internal_app_access_token_",
    "idaas_internal_app_access_token_",
)

_CONFIGURATION_CODES: frozenset[str] = frozenset(
    {
        ErrorCode.TLS_ERROR.value,
        ErrorCode.PROXY_ERROR.value,
        ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD.value,
        ErrorCode.UNSUPPORTED_CLIENT_DEPLOY_ENVIRONMENT.value,
        ErrorCode.IDAAS_CREDENTIAL_PROVIDER_FACTORY_NOT_INIT.value,
        "InvalidOidcToken",
        "MissingOidcTokenExpiration",
        "InvalidOidcTokenPath",
        "OidcTokenReadError",
        "EmptyOidcToken",
        "ClientSecretNotFound",
        "ClientIdNotFound",
        "HttpClientClosed",
        "InvalidHttpConfiguration",
        "InvalidProxyConfiguration",
        "InvalidHttpRequest",
        "HumanTlsVerificationRequired",
        "UnsupportedPrivateKeyJwtAlgorithm",
    }
)

_NON_RETRYABLE_HTTP_HINTS: tuple[str, ...] = (
    "(SSLHandshakeException)",
    "(SSLPeerUnverifiedException)",
    "(SSLException)",
    "(NoSuchAlgorithmException)",
    "(KeyStoreException)",
    "(KeyManagementException)",
    "(SecurityException)",
    "(IllegalArgumentException)",
    "(IllegalStateException)",
)

_CONFIG_TRANSPORT_TYPES = (
    ConfigException,
    FileNotFoundError,
    PermissionError,
    ssl.SSLError,
    urllib3.exceptions.SSLError,
    urllib3.exceptions.LocationValueError,
    urllib3.exceptions.ProxySchemeUnknown,
    urllib3.exceptions.URLSchemeUnknown,
    requests.exceptions.SSLError,
    requests.exceptions.InvalidURL,
    requests.exceptions.InvalidSchema,
    requests.exceptions.MissingSchema,
    requests.exceptions.InvalidProxyURL,
)

_TRANSIENT_TRANSPORT_TYPES = (
    EOFError,
    socket.timeout,
    TimeoutError,
    ConnectionError,
    socket.gaierror,
    socket.herror,
    urllib3.exceptions.HTTPError,
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)


class ErrorKind(str, Enum):
    """Standardized cross-language semantic error kinds."""

    THROTTLING = "THROTTLING"
    TRANSIENT = "TRANSIENT"
    TOKEN_REJECTED = "TOKEN_REJECTED"
    AUTH_DENIED = "AUTH_DENIED"
    INVALID_REQUEST = "INVALID_REQUEST"
    CONFIGURATION = "CONFIGURATION"
    UNKNOWN = "UNKNOWN"

    def __str__(self) -> str:
        return str(self.value)


@dataclass(frozen=True)
class ErrorClassification:
    """Immutable semantic classification result produced by ``classify_error``."""

    kind: ErrorKind
    status_code: Optional[int]
    error_code: Optional[str]
    request_id: Optional[str]
    is_throttling: bool
    is_retryable: bool


def _next_cause(current: BaseException) -> Optional[BaseException]:
    if isinstance(current, urllib3.exceptions.MaxRetryError) and isinstance(current.reason, BaseException):
        return current.reason
    if isinstance(current, urllib3.exceptions.ProxyError) and isinstance(current.original_error, BaseException):
        return current.original_error
    if isinstance(current, (IDaaSException, IDaaSUnexpectedException)):
        sdk_cause = getattr(current, "cause", None)
        if isinstance(sdk_cause, BaseException):
            return sdk_cause
    dunder_cause = getattr(current, "__cause__", None)
    if isinstance(dunder_cause, BaseException):
        return dunder_cause
    if not getattr(current, "__suppress_context__", False):
        context = getattr(current, "__context__", None)
        if isinstance(context, BaseException):
            return context
    return None


def _is_unwrappable(current: BaseException) -> bool:
    if isinstance(current, _DeviceAuthorizationInteractionRequired):
        return False
    if isinstance(
        current,
        (
            CacheException,
            CredentialException,
            IDaaSUnexpectedException,
            urllib3.exceptions.MaxRetryError,
            urllib3.exceptions.ProxyError,
        ),
    ):
        return True
    if isinstance(current, HttpException) and not isinstance(current, ClientException):
        return True
    return type(current) in (Exception, RuntimeError)


def _valid_status(raw: object) -> Optional[int]:
    return raw if type(raw) is int and 100 <= raw <= 599 else None


def _extract_code(target: BaseException) -> Optional[str]:
    raw = getattr(target, "error_code", None)
    if isinstance(raw, ErrorCode):
        return str(raw.value)
    return raw if isinstance(raw, str) and raw else None


def _extract_request_id(target: BaseException) -> Optional[str]:
    raw = getattr(target, "request_id", None)
    return raw if isinstance(raw, str) and raw else None


def _unwrap(root: BaseException) -> tuple[BaseException, Optional[int], Optional[str], Optional[str]]:
    visited: set[int] = set()
    current = root
    fallback_status = _valid_status(getattr(root, "status_code", None))
    fallback_request_id = _extract_request_id(root)
    for _ in range(MAX_UNWRAP_DEPTH):
        if id(current) in visited:
            break
        visited.add(id(current))
        status_candidate = _valid_status(getattr(current, "status_code", None))
        if status_candidate is not None:
            fallback_status = status_candidate
        req_candidate = _extract_request_id(current)
        if req_candidate is not None:
            fallback_request_id = req_candidate
        if not _is_unwrappable(current):
            break
        cause = _next_cause(current)
        if cause is None or id(cause) in visited:
            break
        current = cause

    final_status = _valid_status(getattr(current, "status_code", None))
    if final_status is None:
        final_status = fallback_status
    final_code = _extract_code(current)
    final_request_id = _extract_request_id(current) or fallback_request_id
    return current, final_status, final_code, final_request_id


def _is_configuration_failure(target: BaseException, code: Optional[str]) -> bool:
    if isinstance(target, _CONFIG_TRANSPORT_TYPES):
        return True
    if isinstance(target, ValueError) and not isinstance(target, (UnicodeDecodeError, json.JSONDecodeError)):
        return True
    if code is not None and code in _CONFIGURATION_CODES:
        return True
    if isinstance(target, HttpException):
        message = getattr(target, "message", None) or str(target)
        if message.startswith(("Cannot initialize TLS context", "Invalid HTTP or proxy configuration")):
            return True
        if any(hint in message for hint in _NON_RETRYABLE_HTTP_HINTS):
            return True
    return False


def _is_throttling(status: Optional[int], code: Optional[str]) -> bool:
    if status == 429:
        return True
    if code is None:
        return False
    return code in _THROTTLING_CODES or code.startswith(_THROTTLING_PREFIXES)


def _is_token_rejected(code: Optional[str]) -> bool:
    return code is not None and (code in _TOKEN_REJECTED_CODES or code.startswith(_TOKEN_REJECTED_PREFIXES))


def _is_auth_denied(target: BaseException, code: Optional[str]) -> bool:
    if isinstance(target, _DeviceAuthorizationInteractionRequired):
        return True
    return code is not None and (code in _AUTH_DENIED_CODES or code.startswith(_AUTH_DENIED_PREFIXES))


def _is_invalid_request(code: Optional[str]) -> bool:
    return code is not None and (code in _INVALID_REQUEST_CODES or code.startswith(_INVALID_REQUEST_PREFIXES))


def _is_transient(target: BaseException, status: Optional[int], code: Optional[str]) -> bool:
    if isinstance(target, _TRANSIENT_TRANSPORT_TYPES):
        return True
    if isinstance(target, HttpException) and not isinstance(target, ClientException):
        return True
    if code is not None and (code in _TRANSIENT_CODES or code.startswith(_TRANSIENT_PREFIXES)):
        return True
    if status == 408 or (status is not None and 500 <= status <= 599):
        return True
    return isinstance(target, ServerException) and status is None


def classify_error(exc: Optional[BaseException]) -> ErrorClassification:
    """
    Classify an SDK, POP gateway, or multi-cloud pass-through exception without side effects.

    Unwraps ``CacheException``, ``CredentialException``, and standard Python cause chains up
    to depth 8 (cycle-safe) and evaluates the 8-level deterministic priority table.
    """
    if exc is None or not isinstance(exc, BaseException):
        return ErrorClassification(ErrorKind.UNKNOWN, None, None, None, False, False)

    target, status, code, request_id = _unwrap(exc)

    if _is_configuration_failure(target, code):
        return ErrorClassification(ErrorKind.CONFIGURATION, status, code, request_id, False, False)
    if _is_throttling(status, code):
        return ErrorClassification(ErrorKind.THROTTLING, status, code, request_id, True, True)
    if _is_token_rejected(code):
        return ErrorClassification(ErrorKind.TOKEN_REJECTED, status, code, request_id, False, False)
    if _is_auth_denied(target, code):
        return ErrorClassification(ErrorKind.AUTH_DENIED, status, code, request_id, False, False)
    if _is_invalid_request(code):
        return ErrorClassification(ErrorKind.INVALID_REQUEST, status, code, request_id, False, False)
    if _is_transient(target, status, code):
        return ErrorClassification(ErrorKind.TRANSIENT, status, code, request_id, False, True)
    if status in (401, 403):
        return ErrorClassification(ErrorKind.AUTH_DENIED, status, code, request_id, False, False)
    if (status is not None and 400 <= status <= 499) or isinstance(target, ClientException):
        return ErrorClassification(ErrorKind.INVALID_REQUEST, status, code, request_id, False, False)
    return ErrorClassification(ErrorKind.UNKNOWN, status, code, request_id, False, False)


def is_throttling_error(exc: Optional[BaseException]) -> bool:
    """Return True when ``exc`` classifies as ``ErrorKind.THROTTLING``."""
    return classify_error(exc).is_throttling


def is_retryable_error(exc: Optional[BaseException]) -> bool:
    """Return True when ``exc`` is retryable (``THROTTLING`` or ``TRANSIENT``)."""
    return classify_error(exc).is_retryable


def _finite_number(value: object) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _direct_retry_after_seconds(current: BaseException) -> Optional[float]:
    hint = getattr(current, "_retry_hint", None)
    if hint is not None:
        delay = _finite_number(getattr(hint, "delay_seconds", None))
        if delay is not None:
            return max(0.0, delay)
        not_before = _finite_number(getattr(hint, "not_before", None))
        received_at = _finite_number(getattr(hint, "received_at", None))
        if not_before is not None and received_at is not None:
            return max(0.0, not_before - received_at)
    raw = _finite_number(getattr(current, "retry_after", None))
    if raw is not None and raw >= 0.0:
        return raw
    return None


def extract_retry_after_seconds(exc: Optional[BaseException]) -> Optional[float]:
    """Extract a validated ``Retry-After`` delay in seconds from ``exc`` or its cause chain."""
    if exc is None or not isinstance(exc, BaseException):
        return None
    visited: set[int] = set()
    current: Optional[BaseException] = exc
    for _ in range(MAX_UNWRAP_DEPTH + 1):
        if current is None or id(current) in visited:
            break
        visited.add(id(current))
        delay = _direct_retry_after_seconds(current)
        if delay is not None:
            return delay
        current = _next_cause(current)
    return None


__all__ = [
    "ErrorClassification",
    "ErrorKind",
    "classify_error",
    "extract_retry_after_seconds",
    "is_retryable_error",
    "is_throttling_error",
]
