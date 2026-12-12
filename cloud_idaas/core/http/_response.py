"""Project HTTP responses without retaining raw transport diagnostics."""

from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from typing import Optional

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.domain import ErrResponse
from cloud_idaas.core.exceptions import (
    ClientException,
    CredentialException,
    HttpException,
    IDaaSException,
    ServerException,
)
from cloud_idaas.core.http._diagnostics import _public_http_error, request_secrets
from cloud_idaas.core.http._retry_hint import attach_retry_hint, retry_hint
from cloud_idaas.core.http._transport_errors import transport_failure
from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.util.json_util import JSONUtil


def _with_response_diagnostics(failure: IDaaSException, status: int, response_error: IDaaSException) -> IDaaSException:
    if not isinstance(failure, (ClientException, ServerException)):
        return HttpException("HTTP response body unavailable", response_error)
    failure.status_code = status
    vars(failure)["_response_body_read_failed"] = True
    request_id = getattr(response_error, "request_id", None)
    if isinstance(request_id, str):
        failure.request_id = request_id
    return failure


def _response_body_transport_failure(
    error: Exception, status: int, response_error: IDaaSException
) -> Optional[IDaaSException]:
    # A known authorization status remains authoritative even without a body.
    if not (200 <= status < 300 or 400 <= status < 600) or status in (401, 403):
        return None
    failure = transport_failure(error)
    if not isinstance(failure, (ClientException, ServerException)) or failure.error_code not in (
        ErrorCode.READ_TIME_OUT.value,
        ErrorCode.TLS_ERROR.value,
    ):
        return None
    return _with_response_diagnostics(failure, status, response_error)


def handle_response(
    response,
    request: Optional[HttpRequest],
    classify_error: Callable[[int, str, object, tuple[str, ...]], IDaaSException],
) -> HttpResponse:
    """
    Handle HTTP response.

    Args:
        response: urllib3 response.

    Returns:
        HttpResponse.

    Raises:
        CredentialException: For successful responses with an invalid encoding.
        ClientException: For 4xx errors.
        ServerException: For 5xx errors.
    """
    status_code = response.status
    headers = getattr(response, "headers", None)
    hint = retry_hint(status_code, headers)
    read_failure = None
    try:
        data = response.data
    except CancelledError:
        raise
    except Exception as error:
        read_failure = transport_failure(error)
        data = None
    if read_failure is not None:
        if 400 <= status_code < 600:
            secrets = request_secrets(request) if request else ()
            cause = classify_error(status_code, "", headers, secrets)
            read_failure = attach_retry_hint(_with_response_diagnostics(read_failure, status_code, cause), hint)
        raise read_failure from None
    try:
        body = data.decode("utf-8") if data else ""
    except UnicodeDecodeError:
        body = None
    if body is None:
        if 200 <= status_code < 300:
            encoding_error = CredentialException("InvalidResponseEncoding", "Invalid HTTP response encoding")
            encoding_error.status_code = status_code
            raise encoding_error
        category = ServerException if status_code >= 500 else ClientException
        failure = classify_error(status_code, "", headers, request_secrets(request) if request else ())
        request_id = getattr(failure, "request_id", None)
        failure = category(str(status_code), "Invalid HTTP response encoding", request_id, status_code)
        raise attach_retry_hint(failure, hint)

    if 200 <= status_code < 300:
        result = HttpResponse(status_code, body)
        result.headers = dict(headers or {})
        return result
    failure = classify_error(status_code, body, headers, request_secrets(request) if request else ())
    raise attach_retry_hint(failure, hint)


def response_error(status: int, body: str, headers, secrets: tuple[str, ...]) -> IDaaSException:
    fields = {k.lower(): v for k, v in headers.items()} if isinstance(headers, Mapping) else {}
    try:
        data = JSONUtil.parse_object(body, dict)
    except (ValueError, KeyError, TypeError, RecursionError):
        data = {}
        content_type = fields.get("content-type")
        plain = isinstance(content_type, str) and content_type.partition(";")[0].strip().lower() == "text/plain"
        if plain and len(body) <= 1024 and not body.lstrip().startswith(("<", "{", "[")):
            data["error_description"] = body.strip()
    error = ErrResponse.from_dict(data if isinstance(data, dict) else {})
    request_id = (
        error.request_id or fields.get("x-acs-request-id") or fields.get("x-request-id") or fields.get("request-id")
    )
    return _public_http_error(
        ClientException if status < 500 else ServerException,
        error.error,
        request_id,
        status,
        error.error_description,
        secrets,
    )


def read_success_response_body(response: HttpResponse, secrets: tuple[str, ...]) -> Optional[str]:
    """Read an authentication response body while preserving safe transport diagnostics."""
    try:
        return response.body
    except CancelledError:
        raise
    except Exception as error:
        status = response.status_code
        if status is None or not 200 <= status < 300:
            raise
        diagnostic = response_error(status, "", response.headers, secrets)
        failure = _response_body_transport_failure(error, status, diagnostic)
        if failure is None:
            raise
    raise failure


def custom_response_error(response: HttpResponse, status: int, secrets: tuple[str, ...]) -> IDaaSException:
    """Project a custom transport error after its status and headers are available."""
    headers = response.headers
    hint = retry_hint(status, headers)
    try:
        body = response.body or ""
    except CancelledError:
        raise
    except Exception as error:
        failure = response_error(status, "", headers, secrets)
        failure = _response_body_transport_failure(error, status, failure) or failure
    else:
        failure = response_error(status, body, headers, secrets)
    return attach_retry_hint(failure, hint)
