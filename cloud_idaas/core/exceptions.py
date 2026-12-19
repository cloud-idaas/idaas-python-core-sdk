"""
IDaaS Python SDK - Exceptions

This module contains all exception classes used in the SDK.
"""

import math
from typing import Optional, Union

from cloud_idaas.core.constants import ErrorCode

_ExceptionCode = Union[str, ErrorCode]


class IDaaSException(Exception):
    """
    Base exception class for all IDaaS SDK exceptions.
    """

    def __init__(self, message: Optional[str] = None, cause: Optional[Exception] = None):
        self._message = message
        self._cause = cause
        super().__init__(message)

    @property
    def message(self) -> Optional[str]:
        return self._message

    @property
    def cause(self) -> Optional[Exception]:
        return self._cause


class _CodeMessageException(IDaaSException):
    """
    Base class for exceptions with error_code and error_message attributes.
    """

    def __init__(
        self,
        error_code: Optional[_ExceptionCode] = None,
        error_message: Optional[str] = None,
        cause: Optional[Exception] = None,
        *,
        http_status: Optional[int] = None,
    ):
        # Handle single string argument case (treated as error_message)
        if error_code is not None and error_message is None and cause is None:
            error_message = str(error_code)
            error_code = None

        self._error_code = error_code
        self._error_message = error_message
        if isinstance(http_status, int) and 300 <= http_status <= 599:
            # Keep sanitized wire prose accessible only via the explicit error_message field.
            from cloud_idaas.core._safe_exception import _normalize_bounded_code

            message: Optional[str] = f"{_normalize_bounded_code(error_code) or int(http_status)}: HTTP request failed"
        else:
            message = f"{error_code}: {error_message}" if error_code and error_message else error_message
        super().__init__(message, cause)

    @property
    def error_code(self) -> Optional[_ExceptionCode]:
        return self._error_code

    @error_code.setter
    def error_code(self, value: str):
        self._error_code = value

    @property
    def error_message(self) -> Optional[str]:
        return self._error_message

    @error_message.setter
    def error_message(self, value: str):
        self._error_message = value


def _normalize_retry_after(value: object) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def _hint_retry_after(hint: object) -> Optional[float]:
    if hint is None:
        return None
    delay = getattr(hint, "delay_seconds", None)
    if isinstance(delay, (int, float)) and not isinstance(delay, bool) and math.isfinite(delay):
        return max(0.0, float(delay))
    not_before = getattr(hint, "not_before", None)
    received_at = getattr(hint, "received_at", None)
    if (
        isinstance(not_before, (int, float))
        and not isinstance(not_before, bool)
        and isinstance(received_at, (int, float))
        and not isinstance(received_at, bool)
        and math.isfinite(not_before)
        and math.isfinite(received_at)
    ):
        return max(0.0, float(not_before - received_at))
    return None


class ClientException(_CodeMessageException):
    """
    Exception thrown when a client-side error occurs.
    """

    def __init__(
        self,
        error_code: Optional[_ExceptionCode] = None,
        error_message: Optional[str] = None,
        request_id: Optional[str] = None,
        status_code: Optional[int] = None,
        *,
        retry_after: Optional[float] = None,
    ):
        super().__init__(error_code, error_message, http_status=status_code)
        self._request_id = request_id
        self.status_code = status_code
        self._retry_after = _normalize_retry_after(retry_after)

    @property
    def request_id(self) -> Optional[str]:
        return self._request_id

    @request_id.setter
    def request_id(self, value: str):
        self._request_id = value

    @property
    def retry_after(self) -> Optional[float]:
        from_hint = _hint_retry_after(getattr(self, "_retry_hint", None))
        return from_hint if from_hint is not None else self._retry_after

    @retry_after.setter
    def retry_after(self, value: Optional[float]) -> None:
        self._retry_after = _normalize_retry_after(value)


class ServerException(_CodeMessageException):
    """
    Exception thrown when a server-side error occurs.
    """

    def __init__(
        self,
        error_code: Optional[_ExceptionCode] = None,
        error_message: Optional[str] = None,
        request_id: Optional[str] = None,
        status_code: Optional[int] = None,
        *,
        retry_after: Optional[float] = None,
    ):
        super().__init__(error_code, error_message, http_status=status_code)
        self._request_id = request_id
        self.status_code = status_code
        self._retry_after = _normalize_retry_after(retry_after)

    @property
    def request_id(self) -> Optional[str]:
        return self._request_id

    @request_id.setter
    def request_id(self, value: str):
        self._request_id = value

    @property
    def retry_after(self) -> Optional[float]:
        from_hint = _hint_retry_after(getattr(self, "_retry_hint", None))
        return from_hint if from_hint is not None else self._retry_after

    @retry_after.setter
    def retry_after(self, value: Optional[float]) -> None:
        self._retry_after = _normalize_retry_after(value)


class ConfigException(ClientException):
    """
    Exception thrown when a configuration error occurs.
    """

    def __init__(self, error_code: Optional[_ExceptionCode] = None, error_message: Optional[str] = None):
        # Handle single string argument case (treated as error_message)
        if error_code is not None and error_message is None:
            error_message = str(error_code)
            error_code = None
        super().__init__(error_code, error_message)


class CacheException(_CodeMessageException):
    """
    Exception thrown when a cache operation fails.

    ``cached_credential_expired`` marks a refresh failure after the locally
    cached credential reached its hard deadline.
    """

    request_id: Optional[str] = None
    status_code: Optional[int] = None
    cached_credential_expired: bool = False


class ConcurrentOperationException(ClientException):
    """
    Exception thrown when a concurrent operation fails.
    """

    def __init__(
        self,
        error_code: str = "ConcurrentOperationFailed",
        error_message: str = "A concurrent operation is in progress, causing the current operation to fail.",
    ):
        super().__init__(error_code, error_message)


class CredentialException(_CodeMessageException):
    """
    Exception thrown when a credential operation fails.
    """

    status_code: Optional[int] = None

    def __init__(
        self,
        error_code: Optional[_ExceptionCode] = None,
        error_message: Optional[str] = None,
        cause: Optional[Exception] = None,
        *,
        request_id: Optional[str] = None,
    ):
        super().__init__(error_code, error_message, cause)
        self.request_id = request_id


class _DeviceAuthorizationInteractionRequired(CredentialException):
    def __init__(self):
        super().__init__("DeviceAuthorizationInteractionRequired", "Configure a device authorization prompt")


class EncodingException(_CodeMessageException):
    """
    Exception thrown when an encoding operation fails.
    """


class HttpException(IDaaSException):
    """
    Exception thrown when an HTTP operation fails.
    """

    def __init__(self, error_message: Optional[str] = None, cause: Optional[Exception] = None):
        super().__init__(error_message, cause)


class IDaaSUnexpectedException(Exception):
    """
    Exception thrown when an unexpected error occurs.

    This is a runtime exception for unexpected situations that are not
    covered by other exception types.
    """

    request_id: Optional[str] = None
    status_code: Optional[int] = None

    def __init__(
        self,
        message: Optional[str] = None,
        error_code: Optional[_ExceptionCode] = None,
        cause: Optional[Exception] = None,
    ):
        """
        Initialize the exception.

        Args:
            message: The error message.
            error_code: Optional error code.
            cause: Optional cause of the exception.
        """
        super().__init__(message)
        self.error_code = error_code
        self.error_message = message
        self.cause = cause


from cloud_idaas.core.error_classifier import (  # noqa: E402
    ErrorClassification,
    ErrorKind,
    classify_error,
    is_retryable_error,
    is_throttling_error,
)

__all__ = [
    "CacheException",
    "ClientException",
    "ConcurrentOperationException",
    "ConfigException",
    "CredentialException",
    "EncodingException",
    "ErrorClassification",
    "ErrorKind",
    "HttpException",
    "IDaaSException",
    "IDaaSUnexpectedException",
    "ServerException",
    "_DeviceAuthorizationInteractionRequired",
    "classify_error",
    "is_retryable_error",
    "is_throttling_error",
]
