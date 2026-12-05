"""Build detached exception chains containing only bounded diagnostic fields."""

import re

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import CacheException, ClientException, CredentialException, ServerException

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
_REQUEST_ID = re.compile(
    r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|req[_-][A-Za-z0-9_-]{1,124})"
)


def wrap_safe_exception(exception, wrapper_type, message):
    """Retain a classified SDK failure without copying raw messages, contexts, or tracebacks."""
    source = exception
    if isinstance(source, (CacheException, CredentialException)):
        source = source.cause
    if not isinstance(source, (ClientException, ServerException)):
        if wrapper_type is CacheException and isinstance(exception, CredentialException):
            cause = CredentialException(error_message="Credential acquisition failed")
            return wrapper_type(error_message=message, cause=cause)
        return wrapper_type(error_message=message)
    code = source.error_code
    status = getattr(source, "status_code", None)
    if type(status) is not int or not 300 <= status <= 599:
        status = None
    detail = _MESSAGES.get(code) if isinstance(code, str) else None
    if detail is None:
        if isinstance(code, str) and re.fullmatch(r"[3-5][0-9]{2}", code):
            status = int(code)
        if status is None:
            return wrapper_type(error_message=message)
        code = str(status)
        detail = "HTTP request failed"
    request_id = source.request_id
    if not isinstance(request_id, str) or _REQUEST_ID.fullmatch(request_id) is None:
        request_id = None
    error_type = (
        ServerException
        if code == ErrorCode.READ_TIME_OUT.value or (status is not None and status >= 500)
        else ClientException
    )
    cause = error_type(code, detail, request_id)
    cause.status_code = status
    failure = wrapper_type(error_code=code, error_message=message, cause=cause)
    failure.request_id = request_id
    failure.status_code = status
    return failure
