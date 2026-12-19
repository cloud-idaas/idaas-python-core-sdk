"""Copy transport classifications without retaining third-party exception data."""

import errno
import socket
import ssl

import urllib3

from cloud_idaas.core._safe_exception import TRANSPORT_ERROR_MESSAGES
from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import ClientException, HttpException, ServerException


class _TransportException(ClientException, HttpException):
    """Keep structured transport diagnostics compatible with HttpException handlers."""


def _transport_error(category, code: ErrorCode):
    return category(code.value, TRANSPORT_ERROR_MESSAGES[code.value])


def _connection_failure(reason):
    if isinstance(reason, (urllib3.exceptions.NameResolutionError, socket.gaierror)):
        return _transport_error(ClientException, ErrorCode.DNS_RESOLUTION_ERROR)
    new_connection = isinstance(reason, urllib3.exceptions.NewConnectionError)
    socket_error = reason.__cause__ if new_connection else reason
    if isinstance(socket_error, ConnectionRefusedError) or (
        isinstance(socket_error, OSError) and socket_error.errno == errno.ECONNREFUSED
    ):
        return _transport_error(ClientException, ErrorCode.CONNECTION_REFUSED)
    if new_connection:
        return _transport_error(ClientException, ErrorCode.CONNECT_ERROR)
    if isinstance(reason, urllib3.exceptions.ConnectTimeoutError):
        return _transport_error(ClientException, ErrorCode.CONNECT_TIME_OUT)
    return None


def transport_failure(error):
    if isinstance(error, urllib3.exceptions.MaxRetryError):
        error = error.reason
    proxy_error = isinstance(error, urllib3.exceptions.ProxyError)
    reason = error.original_error if proxy_error else error
    if isinstance(reason, (urllib3.exceptions.SSLError, ssl.SSLError)):
        return _transport_error(_TransportException, ErrorCode.TLS_ERROR)
    if proxy_error and isinstance(reason, urllib3.exceptions.ConnectTimeoutError):
        return _transport_error(_TransportException, ErrorCode.PROXY_CONNECT_ERROR)
    if not proxy_error:
        connection_failure = _connection_failure(reason)
        if connection_failure is not None:
            return connection_failure
    if isinstance(reason, (urllib3.exceptions.TimeoutError, socket.timeout)):
        return _transport_error(ServerException, ErrorCode.READ_TIME_OUT)
    if proxy_error:
        return _transport_error(_TransportException, ErrorCode.PROXY_ERROR)
    if isinstance(error, ValueError):
        return HttpException("Invalid HTTP or proxy configuration")
    return HttpException("HTTP request failed")
