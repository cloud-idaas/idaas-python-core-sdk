"""Project transport and plugin diagnostics onto independent public SDK exceptions."""

import base64
import binascii
import json
from asyncio import CancelledError as AsyncCancelledError
from collections import deque
from collections.abc import Callable
from concurrent.futures import CancelledError
from http import HTTPStatus
from typing import Literal, Optional, TypeVar, Union
from urllib.parse import parse_qsl

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import (
    CacheException,
    ClientException,
    ConfigException,
    CredentialException,
    HttpException,
    IDaaSException,
    ServerException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http.content_type import ContentType
from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.util._safe_text import SENSITIVE_FIELD, safe_text

_T = TypeVar("_T")
_CERTIFICATE_ERROR = "TLS certificate verification failed (CERTIFICATE_VERIFY_FAILED)"


def _header_secrets(key: str, value: str) -> list[str]:
    values = [value]
    if key.lower() in {"authorization", "proxy-authorization"}:
        scheme, _, material = value.partition(" ")
        values.append(material)
        if scheme.lower() == "basic":
            try:
                pair = base64.b64decode(material, validate=True).decode("utf-8")
            except (ValueError, binascii.Error):
                return values
            values.extend((pair, pair.partition(":")[2]))
    elif key.lower() in {"cookie", "set-cookie"}:
        values.extend(part.partition("=")[2].strip() for part in value.split(";"))
    return values


def _body_secrets(request: HttpRequest) -> list[str]:
    if not request.body:
        return []
    if request.content_type == ContentType.FORM:
        return [value for key, value in parse_qsl(request.body) if SENSITIVE_FIELD.fullmatch(key)]
    if request.content_type != ContentType.JSON:
        return []
    try:
        pending = [(json.loads(request.body), False)]
    except (ValueError, RecursionError):
        return []
    values = []
    while pending:
        node, sensitive = pending.pop()
        if isinstance(node, dict):
            pending.extend((v, sensitive or bool(SENSITIVE_FIELD.fullmatch(k))) for k, v in node.items())
        elif isinstance(node, list):
            pending.extend((v, sensitive) for v in node)
        elif sensitive and isinstance(node, str):
            values.append(node)
    return values


def request_secrets(request: HttpRequest) -> tuple[str, ...]:
    values = _body_secrets(request)
    for fields in (request.headers or {}, request.form_body or {}):
        for key, entries in fields.items():
            if SENSITIVE_FIELD.fullmatch(key):
                for value in entries if isinstance(entries, list) else [entries]:
                    if isinstance(value, str):
                        values.extend(_header_secrets(key, value))
    if request.url:
        query = request.url.partition("?")[2].partition("#")[0]
        values.extend(value for key, value in parse_qsl(query) if SENSITIVE_FIELD.fullmatch(key))
    return tuple(dict.fromkeys(filter(None, values)))


def _public_http_error(
    category: Union[type[ClientException], type[ServerException]], code, request_id, status,
    description=None, secrets: tuple[str, ...] = (),
) -> IDaaSException:
    if isinstance(status, HTTPStatus):
        status = status.value
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    if isinstance(code, ErrorCode):
        code = code.value
    return category(
        safe_text(code, secrets) or str(status or "OAuthRequestFailed"),
        safe_text(description, secrets) or "HTTP request failed",
        request_id=safe_text(request_id, secrets),
        status_code=status,
    )


def copy_http_error(exc: Union[ClientException, ServerException], secrets: tuple[str, ...]) -> IDaaSException:
    if isinstance(exc, ConfigException):
        code = exc.error_code if isinstance(exc.error_code, ErrorCode) else safe_text(exc.error_code, secrets)
        return ConfigException(code, safe_text(exc.error_message, secrets) or "Invalid configuration")
    category = ServerException if isinstance(exc, ServerException) else ClientException
    return _public_http_error(category, exc.error_code, exc.request_id, exc.status_code, exc.error_message, secrets)


def _classified_cause(exc: BaseException, secrets: tuple[str, ...]) -> Optional[IDaaSException]:
    """Copy the nearest classified cause without retaining third-party exceptions."""
    pending = deque([exc])
    seen: set[int] = set()
    while pending and len(seen) < 32:
        current = pending.popleft()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (ClientException, ServerException)):
            return copy_http_error(current, secrets)
        if isinstance(current, IDaaSException) and current.cause is not None:
            pending.append(current.cause)
        chained = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if chained is not None:
            pending.append(chained)
    return None


def _copy_credential_error(exc: CredentialException, secrets: tuple[str, ...]) -> CredentialException:
    code = exc.error_code.value if isinstance(exc.error_code, ErrorCode) else exc.error_code
    return CredentialException(
        safe_text(code, secrets) or "CredentialRequestFailed",
        safe_text(exc.error_message, secrets) or "Credential request failed",
        cause=_classified_cause(exc, secrets),
        request_id=safe_text(exc.request_id, secrets),
    )


def _copy_cache_error(exc: CacheException, secrets: tuple[str, ...]) -> CacheException:
    cause = _classified_cause(exc, secrets)
    if cause is None and isinstance(exc.cause, CredentialException):
        cause = _copy_credential_error(exc.cause, secrets)
    code = exc.error_code.value if isinstance(exc.error_code, ErrorCode) else exc.error_code
    return CacheException(
        safe_text(code, secrets) or "CacheRefreshFailed",
        safe_text(exc.error_message, secrets) or "Credential cache refresh failed", cause,
    )


def read_credential_source(operation: Callable[[], _T]) -> _T:
    """Keep only safe public diagnostics from caller-supplied credential sources."""
    return call_external(operation, origin="source")


def call_external(
    operation: Callable[[], _T], *, secrets: tuple[str, ...] = (),
    origin: Literal["transport", "plugin", "source"] = "transport",
) -> _T:
    """Copy useful diagnostics while detaching third-party request objects and exception chains."""
    try:
        return operation()
    except (AsyncCancelledError, CancelledError) as cancel:
        failure: BaseException = type(cancel)()
    except (ClientException, ServerException) as exc:
        if isinstance(exc, ConfigException) and exc.error_code == "RecursiveCredentialCreation":
            failure = ConfigException("RecursiveCredentialCreation", "Recursive credential creation")
        else:
            failure = copy_http_error(exc, secrets)
    except HttpException as exc:
        failure = HttpException(
            safe_text(exc.message, secrets) or "HTTP request failed", _classified_cause(exc, secrets)
        )
    except CredentialException as exc:
        if origin == "source" and isinstance(exc, _DeviceAuthorizationInteractionRequired):
            failure = _DeviceAuthorizationInteractionRequired()
        else:
            failure = _copy_credential_error(exc, secrets)
    except Exception as exc:
        if origin == "source":
            failure = _source_failure(exc, secrets)
        else:
            message = safe_text(exc.args[0], secrets) if exc.args else None
            cause = _classified_cause(exc, secrets)
            failure = (
                CredentialException("PluginRequestFailed", message or "Plugin token request failed", cause)
                if origin == "plugin" else HttpException(message or "HTTP request failed", cause)
            )
    raise failure


def _source_failure(exc: Exception, secrets: tuple[str, ...]) -> IDaaSException:
    if isinstance(exc, CacheException):
        return _copy_cache_error(exc, secrets)
    # A source may put a raw credential or request in args. Only copy diagnostic fields.
    fields = vars(exc)
    code = fields.get("error_code") or fields.get("code")
    detail = fields.get("error_message") or fields.get("message")
    request_id = fields.get("request_id")
    status = fields.get("status_code")
    if isinstance(status, int) and 400 <= status < 600:
        category = ClientException if status < 500 else ServerException
        return _public_http_error(category, code, request_id, status, detail, secrets)
    return CredentialException(
        safe_text(code, secrets) or "CredentialSourceFailed", safe_text(detail, secrets) or "Credential source failed",
        cause=_classified_cause(exc, secrets), request_id=safe_text(request_id, secrets),
    )
