"""TLS and proxy failures have fixed diagnostics without raw transport details."""

import logging
import ssl
import traceback
from unittest.mock import Mock

import pytest
import urllib3

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import ClientException, HttpException
from cloud_idaas.core.http.default_http_client import DefaultHttpClient
from cloud_idaas.core.http.http_request import HttpRequest

SECRET = "synthetic-tls-proxy-secret-never-expose"


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("kind", ["tls", "certificate", "proxy_tls", "proxy_certificate", "proxy_tunnel"])
def test_transport_diagnostics_are_sanitized_and_not_retried(kind, wrapped, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    original = ssl.SSLCertVerificationError(SECRET) if "certificate" in kind else urllib3.exceptions.SSLError(SECRET)
    if kind == "proxy_tunnel":
        original = OSError("Tunnel connection failed: 407 " + SECRET)
    if kind.startswith("proxy_"):
        original = urllib3.exceptions.ProxyError(SECRET, original)
    if wrapped:
        original = urllib3.exceptions.MaxRetryError(None, "https://" + SECRET, original)
    client = DefaultHttpClient()
    transport = Mock(side_effect=original)
    monkeypatch.setattr(client._http, "request", transport)
    with pytest.raises(ClientException) as caught:
        client.send(HttpRequest.builder().url("https://target.example.invalid").build())
    error = caught.value
    assert isinstance(error, HttpException)
    proxy = kind == "proxy_tunnel"
    assert error.error_code == (ErrorCode.PROXY_ERROR.value if proxy else ErrorCode.TLS_ERROR.value)
    assert error.error_message == (
        "Proxy connection or tunnel negotiation failed" if proxy else "TLS connection or certificate validation failed"
    )
    assert transport.call_count == 1
    assert error.cause is None and error.__cause__ is None and error.__context__ is None
    assert SECRET not in repr(vars(error))
    assert SECRET not in "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert SECRET not in caplog.text
