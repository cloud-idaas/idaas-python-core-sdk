"""Build detached exception chains containing only bounded diagnostic fields."""

import re

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import CacheException, ClientException, CredentialException, ServerException
from cloud_idaas.core.http._retry_hint import copy_retry_metadata

_CONNECT_FAILURE_MESSAGES = {
    ErrorCode.CONNECT_TIME_OUT.value: "Connect Timeout",
    ErrorCode.DNS_RESOLUTION_ERROR.value: "DNS resolution failed",
    ErrorCode.CONNECTION_REFUSED.value: "Connection refused",
    ErrorCode.CONNECT_ERROR.value: "Unable to establish a connection",
    ErrorCode.PROXY_CONNECT_ERROR.value: "Unable to connect to the proxy",
}
CONNECT_FAILURE_CODES = frozenset(_CONNECT_FAILURE_MESSAGES)
TRANSPORT_ERROR_MESSAGES = {
    **_CONNECT_FAILURE_MESSAGES,
    ErrorCode.READ_TIME_OUT.value: "Read Timeout",
    ErrorCode.TLS_ERROR.value: "TLS connection or certificate validation failed",
    ErrorCode.PROXY_ERROR.value: "Proxy connection or tunnel negotiation failed",
}

_MESSAGES = {
    **TRANSPORT_ERROR_MESSAGES,
    "invalid_request": "Invalid request",
    "invalid_client": "Client authentication failed",
    "unauthorized_client": "Client is not authorized",
    "invalid_grant": "Invalid grant",
    "invalid_scope": "Invalid scope",
    "access_denied": "Access denied",
    "unsupported_grant_type": "Unsupported grant type",
}
_BOUNDED_ERROR_CODE = re.compile(r"(?:[A-Za-z][A-Za-z0-9._:-]{0,127}|[3-5][0-9]{2})")
_NUMERIC_STATUS_CODE = re.compile(r"[3-5][0-9]{2}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _unwrap_source(exception):
    source = exception
    visited: set[int] = set()
    for _ in range(8):
        if not isinstance(source, (CacheException, CredentialException)) or id(source) in visited:
            break
        visited.add(id(source))
        if source.cause is None:
            break
        source = source.cause
    return source


def _normalize_bounded_code(raw_code):
    if isinstance(raw_code, ErrorCode):
        raw_code = raw_code.value
    elif type(raw_code) is int and 300 <= raw_code <= 599:
        raw_code = str(raw_code)
    if isinstance(raw_code, str) and _BOUNDED_ERROR_CODE.fullmatch(raw_code) is not None:
        return raw_code
    return None


def wrap_safe_exception(exception, wrapper_type, message):
    """Retain a classified SDK failure without copying raw messages, contexts, or tracebacks."""
    source = _unwrap_source(exception)
    if not isinstance(source, (ClientException, ServerException)):
        if wrapper_type is CacheException and isinstance(exception, CredentialException):
            cause = CredentialException(error_message="Credential acquisition failed")
            return wrapper_type(error_message=message, cause=cause)
        return wrapper_type(error_message=message)
    status = getattr(source, "status_code", None)
    if type(status) is not int or not 300 <= status <= 599:
        status = None
    code = _normalize_bounded_code(source.error_code)
    if code is not None:
        if status is None and _NUMERIC_STATUS_CODE.fullmatch(code) is not None:
            status = int(code)
        detail = _MESSAGES.get(code, "HTTP request failed")
    else:
        if status is None:
            return wrapper_type(error_message=message)
        code = str(status)
        detail = "HTTP request failed"
    request_id = source.request_id
    if not isinstance(request_id, str) or _REQUEST_ID.fullmatch(request_id) is None:
        request_id = None
    error_type = (
        ServerException
        if isinstance(source, ServerException)
        or code == ErrorCode.READ_TIME_OUT.value
        or (status is not None and status >= 500)
        else ClientException
    )
    cause = error_type(code, detail, request_id)
    cause.status_code = status
    copy_retry_metadata(source, cause)
    failure = wrapper_type(error_code=code, error_message=message, cause=cause)
    failure.request_id = request_id
    failure.status_code = status
    return copy_retry_metadata(exception, copy_retry_metadata(source, failure))
