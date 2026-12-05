"""Connection failures and HTTP responses never trigger an automatic retry."""

import errno
import logging
import socket
import traceback
from contextlib import closing
from unittest.mock import Mock

import pytest
import urllib3

from cloud_idaas.core.cache import CachedResultSupplier, RefreshResult
from cloud_idaas.core.config import HttpConfiguration
from cloud_idaas.core.exceptions import CacheException, ClientException, HttpException, ServerException
from cloud_idaas.core.http._diagnostics import read_credential_source
from cloud_idaas.core.http.default_http_client import DefaultHttpClient
from cloud_idaas.core.http.http_request import HttpRequest

SECRET = "synthetic-connection-secret-never-expose"


@pytest.mark.parametrize("through_cache", [False, True], ids=["transport", "cache"])
@pytest.mark.parametrize("via_proxy", [False, True], ids=["direct", "proxy"])
@pytest.mark.parametrize(
    "failure,code,message",
    [
        (socket.gaierror(socket.EAI_NONAME, SECRET), "DnsResolutionError", "DNS resolution failed"),
        (ConnectionRefusedError(errno.ECONNREFUSED, SECRET), "ConnectionRefused", "Connection refused"),
        (OSError(errno.ENETUNREACH, SECRET), "ConnectError", "Unable to establish a connection"),
        (socket.timeout(SECRET), "ConnectTimeOut", "Connect Timeout"),
    ],
    ids=["dns", "refused", "unreachable", "timeout"],
)
def test_connection_failure_is_classified_without_retry(
    failure, code, message, via_proxy, through_cache, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    configuration = None
    if via_proxy:
        code = "ProxyConnectError"
        message = "Unable to connect to the proxy"
        configuration = HttpConfiguration.from_dict(
            {"useHttpsProxy": True, "httpsProxy": f"http://user:{SECRET}@proxy.example.invalid:3128"}
        )
    client = DefaultHttpClient(use_env_proxy=False, proxy_configuration=configuration)
    retries = client._http.connection_pool_kw["retries"]
    assert getattr(retries, "total", retries) is False
    connect = Mock(side_effect=failure)
    monkeypatch.setattr(urllib3.util.connection, "create_connection", connect)
    request = HttpRequest.builder().url("https://token.example.invalid").build()
    if through_cache:
        with closing(CachedResultSupplier(lambda: RefreshResult(client.send(request)))) as cache:
            with pytest.raises(CacheException) as caught:
                read_credential_source(cache.get)
        error = caught.value.cause
        assert isinstance(error, ClientException)
        assert caught.value.error_code == code
        assert error is caught.value.__cause__ and error.__traceback__ is None
    else:
        with pytest.raises(ClientException) as caught:
            client.send(request)
        error = caught.value
    assert error.error_code == code
    assert error.error_message == message
    assert error.cause is None and error.__context__ is None and error.__cause__ is None
    public_error = caught.value
    assert SECRET not in "".join(
        traceback.format_exception(type(public_error), public_error, public_error.__traceback__)
    )
    assert SECRET not in repr(vars(error))
    assert SECRET not in caplog.text
    connect.assert_called_once()


def test_proxy_connection_error_is_kept_inside_retry_wrapper(monkeypatch):
    reason = urllib3.exceptions.ProxyError(SECRET, urllib3.exceptions.ConnectTimeoutError(SECRET))
    failure = urllib3.exceptions.MaxRetryError(None, SECRET, reason)
    client = DefaultHttpClient(use_env_proxy=False)
    request = Mock(side_effect=failure)
    monkeypatch.setattr(client._http, "request", request)
    with pytest.raises(ClientException) as caught:
        client.send(HttpRequest.builder().url("https://token.example.invalid").build())
    assert caught.value.error_code == "ProxyConnectError"
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert SECRET not in str(caught.value)
    request.assert_called_once()


@pytest.mark.parametrize("kind", ["read", "tls", "proxy_tls", "proxy_tunnel", "401", "403", "429", "500", "503"])
def test_post_connect_failures_are_not_retried(kind, monkeypatch):
    client = DefaultHttpClient()
    if kind == "read":
        failure = urllib3.exceptions.ReadTimeoutError(None, "https://token.example.invalid", SECRET)
        exception = ServerException
    elif kind in ("tls", "proxy_tls", "proxy_tunnel"):
        failure = urllib3.exceptions.SSLError(SECRET)
        if kind.startswith("proxy_"):
            failure = urllib3.exceptions.ProxyError(SECRET, failure if kind == "proxy_tls" else OSError(SECRET))
        exception = HttpException
    else:
        failure = urllib3.HTTPResponse(status=int(kind), body=b"{}", headers={"Retry-After": "1"})
        exception = ServerException if int(kind) >= 500 else ClientException
    transport = Mock(side_effect=[failure])
    monkeypatch.setattr(client._http, "request", transport)
    with pytest.raises(exception):
        client.send(HttpRequest.builder().url("https://token.example.invalid").build())
    assert transport.call_count == 1
