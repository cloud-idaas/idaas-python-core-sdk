"""Caller transports keep their structural contract after type annotation changes."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from urllib3.exceptions import ConnectTimeoutError

from cloud_idaas.core import ClientException, HttpClientFactory, HttpRequest, HttpResponse
from cloud_idaas.core.config import HttpConfiguration
from cloud_idaas.core.http.content_type import ContentType
from cloud_idaas.core.http.default_http_client import DefaultHttpClient
from cloud_idaas.core.util._safe_text import safe_text


def test_positional_transport_works_without_inheriting_http_client():
    requests = []
    response = HttpResponse(200, "OK")

    class Transport:
        def send(self, message: HttpRequest, /) -> HttpResponse:
            requests.append(message)
            return response

    HttpClientFactory.reset()
    try:
        configuration = HttpConfiguration()
        configuration.user_agent = "consumer/1.0"
        HttpClientFactory.configure(configuration)
        transport = Transport()
        HttpClientFactory.set_http_client(transport)
        request = HttpRequest()

        assert HttpClientFactory.get_default_http_client() is transport
        assert HttpClientFactory.get_user_agent() == "consumer/1.0"
        assert HttpClientFactory.prepare_request(request) is request
        assert HttpClientFactory.send(request) is response
        assert request.headers == {"User-Agent": ["consumer/1.0"]}
        assert requests == [request]
    finally:
        HttpClientFactory.reset()


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Basic authentication failed; Bearer token expired", "Basic authentication failed; Bearer token expired"),
        ("rejected Bearer opaquevalue", "rejected Bearer <redacted>"),
        ("rejected Bearer example-token-01", "rejected Bearer <redacted>"),
        ("rejected Basic Y2xpZW50OnRlc3Q=", "rejected Basic <redacted>"),
        ("Cookie: first=one; second=two, retry later", "Cookie: <redacted>, retry later"),
        ('invalid {"clientSecret":"test value"} for account', 'invalid {"clientSecret":"<redacted>"} for account'),
        ("凭据无效，access_token=test-value，稍后重试。", "凭据无效，access_token=<redacted>，稍后重试。"),
    ],
)
def test_diagnostic_redaction_preserves_surrounding_text(description, expected):
    assert safe_text(description) == expected
    assert safe_text(expected) == expected


def test_default_transport_returns_safe_plain_text_and_header_request_id(monkeypatch):
    client = DefaultHttpClient()
    response = SimpleNamespace(
        status=400,
        data=b"account suspended; refresh_token=test-value, contact support",
        headers={"Content-Type": "text/plain; charset=utf-8", "X-Request-Id": "trace-west-12"},
    )
    monkeypatch.setattr(client._http, "request", Mock(return_value=response))
    with pytest.raises(ClientException) as caught:
        client.send(HttpRequest.builder().url("https://example.test/token").build())
    assert caught.value.error_message == "account suspended; refresh_token=<redacted>, contact support"
    assert caught.value.request_id == "trace-west-12"


@pytest.mark.parametrize(
    ("encoding", "body"),
    [
        (ContentType.JSON, '{"authentication":{"client_secret":"fixture-value"}}'),
        (ContentType.FORM, "client_secret=fixture-value"),
    ],
)
def test_raw_request_body_credentials_are_redacted_from_transport_errors(encoding, body):
    request = HttpRequest.builder().url("https://example.test/token").content_type(encoding).body(body).build()
    transport = Mock()
    transport.send.side_effect = ClientException("Rejected", "fixture-value rejected for this application", "r-1")
    with pytest.raises(ClientException) as caught:
        HttpClientFactory.send(request, transport)
    assert caught.value.error_message == "<redacted> rejected for this application"
    assert (caught.value.error_code, caught.value.request_id) == ("Rejected", "r-1")


def test_default_transport_retains_sanitized_network_reason(monkeypatch):
    client = DefaultHttpClient()
    monkeypatch.setattr(client._http, "request", Mock(side_effect=ConnectTimeoutError("proxy waiting; api_key=test")))
    with pytest.raises(ClientException) as caught:
        client.send(HttpRequest.builder().url("https://example.test/token").build())
    assert caught.value.error_code == "ConnectTimeOut"
    assert caught.value.error_message == "Connect Timeout"
    assert caught.value.__context__ is None and caught.value.cause is None
