"""
IDaaS Python SDK - Exceptions

This module contains all exception classes used in the SDK.
"""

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
    ):
        # Handle single string argument case (treated as error_message)
        if error_code is not None and error_message is None and cause is None:
            error_message = str(error_code)
            error_code = None

        self._error_code = error_code
        self._error_message = error_message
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
    ):
        super().__init__(error_code, error_message)
        self._request_id = request_id
        self.status_code = status_code

    @property
    def request_id(self) -> Optional[str]:
        return self._request_id

    @request_id.setter
    def request_id(self, value: str):
        self._request_id = value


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
    ):
        super().__init__(error_code, error_message)
        self._request_id = request_id
        self.status_code = status_code

    @property
    def request_id(self) -> Optional[str]:
        return self._request_id

    @request_id.setter
    def request_id(self, value: str):
        self._request_id = value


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
