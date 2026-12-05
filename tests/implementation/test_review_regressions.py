"""Exercise public token paths, actual OAuth wire requests, and safe failures."""

import base64
import json
import socket
import traceback
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import pytest
import urllib3

from cloud_idaas.core import CacheException, ClientException, CredentialException, IDaaSTokenResponse, ServerException
from cloud_idaas.core.http.default_http_client import DefaultHttpClient, HttpClientFactory
from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.http.oauth2_token_util import OAuth2TokenUtil
from cloud_idaas.core.implementation.idaas_machine_credential_provider import IDaaSMachineCredentialProvider
from cloud_idaas.core.implementation.idaas_machine_token_exchange_credential_provider import (
    IDaaSMachineTokenExchangeCredentialProvider,
)

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("field", ["error", "Code", "request_id", "RequestId"])
@pytest.mark.parametrize("value", [{"access_token": "SYNTHETIC_SECRET"}, "Bearer SYNTHETIC_SECRET", "x" * 129])
def test_http_error_metadata_accepts_only_bounded_identifiers(field, value):
    body = json.dumps({field: value})
    with pytest.raises(Exception) as caught:
        DefaultHttpClient()._handle_response(MagicMock(status=401, data=body.encode()))
    assert caught.value.error_code == "401"
    assert caught.value.request_id is None
    assert "SYNTHETIC_SECRET" not in repr(caught.value)


@pytest.mark.parametrize(
    "status, error_type, code",
    [
        (200, CredentialException, "InvalidResponseEncoding"),
        (401, ClientException, "401"),
        (500, ServerException, "500"),
    ],
)
def test_non_utf8_response_does_not_retain_raw_bytes(status, error_type, code):
    client = DefaultHttpClient()
    with pytest.raises(error_type) as caught:
        client._handle_response(MagicMock(status=status, data=b"SYNTHETIC_SECRET\xff"))
    assert (caught.value.error_code, caught.value.status_code) == (code, status)
    assert caught.value.__context__ is None
    assert "SYNTHETIC_SECRET" not in repr(caught.value)


def test_non_utf8_token_response_preserves_decoding_failure_through_the_cache():
    with patch.object(
        urllib3.PoolManager,
        "request",
        return_value=urllib3.HTTPResponse(status=200, body=b"SYNTHETIC_SECRET\xff"),
    ):
        client = DefaultHttpClient(use_env_proxy=False)
        try:
            with _machine([NOW], client) as provider, pytest.raises(CacheException) as caught:
                provider.get_credential()
        finally:
            client.close()
    error = caught.value
    assert (error.error_code, error.status_code) == ("InvalidResponseEncoding", 200)
    assert isinstance(error.cause, CredentialException)
    assert (error.cause.error_code, error.cause.status_code) == ("InvalidResponseEncoding", 200)
    assert "SYNTHETIC_SECRET" not in repr(error.cause)


@pytest.mark.parametrize("status", [401, 500])
@pytest.mark.parametrize("field", ["error_description", "Message"])
def test_structured_http_error_keeps_code_and_request_id_but_hides_description(status, field):
    body = json.dumps({"error": "invalid_request", field: "Bearer SYNTHETIC_SECRET", "request_id": "req-123"})
    with pytest.raises(Exception) as caught:
        DefaultHttpClient()._handle_response(MagicMock(status=status, data=body.encode()))
    assert caught.value.error_code == "invalid_request"
    assert caught.value.request_id == "req-123"
    assert "SYNTHETIC_SECRET" not in repr(caught.value)


@pytest.mark.parametrize("body", ["SYNTHETIC_SECRET", "[]", "null", '"SYNTHETIC_SECRET"'])
def test_invalid_token_json_has_no_raw_response_in_exception_chain(body):
    client = MagicMock()
    client.send.return_value = HttpResponse(200, body)
    with pytest.raises(CacheException) as caught:
        _machine([NOW], client).get_credential()
    failure = caught.value.cause
    assert isinstance(failure, CredentialException)
    assert failure.__cause__ is None
    assert failure.__context__ is None
    assert "SYNTHETIC_SECRET" not in str(failure)


def _machine(clock, client):
    return IDaaSMachineCredentialProvider(
        client_id="client",
        scope="aud|read",
        token_endpoint="https://token.invalid",
        clock=lambda: clock[0],
        http_client=client,
        client_secret_supplier=lambda: "synthetic-secret",
    )


def test_shortened_absolute_token_deadline_does_not_request_on_every_read():
    clock = [NOW]
    client = MagicMock()

    def send(request):
        clock[0] += timedelta(seconds=10)
        return HttpResponse(
            200,
            json.dumps(
                {
                    "access_token": "synthetic",
                    "token_type": "bearer",
                    "expires_in": 3600,
                    "expires_at": int(NOW.timestamp()) + 60,
                }
            ),
        )

    client.send.side_effect = send
    provider = _machine(clock, client)
    with patch("time.time", side_effect=lambda: clock[0].timestamp()):
        token = provider.get_credential()
    assert provider.get_credential().access_token == token.access_token
    assert provider.get_credential().access_token == token.access_token
    assert client.send.call_count == 1
    cached = provider.get_cached_result_supplier()._cached_value
    assert cached.expires_at == NOW + timedelta(seconds=60)
    assert NOW < cached.prefetch_time <= cached.stale_time <= cached.expires_at
    provider.close()
    client.close.assert_not_called()


def test_network_latency_counts_against_relative_token_lifetime():
    clock = [NOW]
    client = MagicMock()

    def send(request):
        clock[0] += timedelta(seconds=60)
        return HttpResponse(
            200,
            json.dumps(
                {
                    "access_token": "synthetic",
                    "token_type": "Bearer",
                    "expires_in": 60,
                    "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                    "scope": "aud|read",
                }
            ),
        )

    client.send.side_effect = send
    with patch("time.time", side_effect=lambda: clock[0].timestamp()):
        with pytest.raises(CacheException):
            _machine(clock, client).get_credential()
    assert client.send.call_count == 1


def test_machine_public_return_rejects_expired_snapshot():
    provider = _machine([NOW], MagicMock())
    provider._cached_result_supplier = MagicMock()
    provider._cached_result_supplier.get.return_value = IDaaSTokenResponse.from_dict(
        {"access_token": "synthetic", "token_type": "Bearer", "expires_in": 60, "expires_at": int(NOW.timestamp())}
    )
    with pytest.raises(CredentialException, match="expired"):
        provider.get_credential()


@pytest.mark.parametrize(
    "token_type,requested,valid",
    [
        ("Bearer", None, True),
        ("N_A", None, False),
        ("N_A", "urn:ietf:params:oauth:token-type:jwt", False),
        ("n_a", "urn:ietf:params:oauth:token-type:id_token", False),
        ("Basic", "urn:ietf:params:oauth:token-type:jwt", False),
    ],
)
def test_exchange_public_path_validates_token_type_and_deadline(token_type, requested, valid):
    client = MagicMock()
    client.send.return_value = HttpResponse(
        200,
        json.dumps(
            {
                "access_token": "synthetic",
                "token_type": token_type,
                "expires_in": 60,
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "scope": "aud|read",
            }
        ),
    )
    provider = IDaaSMachineTokenExchangeCredentialProvider(
        client_id="client",
        scope="aud|read",
        token_endpoint="https://token.invalid",
        client_secret_supplier=lambda: "synthetic-secret",
    )
    with (
        patch.object(HttpClientFactory, "get_default_http_client", return_value=client),
        patch(
            "cloud_idaas.core.implementation.idaas_machine_token_exchange_credential_provider.time.time",
            return_value=1000,
        ),
    ):
        if valid:
            token = provider.get_credential("subject", "urn:ietf:params:oauth:token-type:access_token", requested)
            assert token.expires_at == 1060
        else:
            with pytest.raises(CredentialException):
                provider.get_credential("subject", "urn:ietf:params:oauth:token-type:access_token", requested)
    assert client.send.call_count == 1


def test_exchange_basic_puts_client_credentials_only_in_authorization_header():
    client = MagicMock()
    client.send.return_value = HttpResponse(
        200,
        json.dumps(
            {
                "access_token": "synthetic",
                "token_type": "Bearer",
                "expires_in": 60,
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "scope": "aud|read",
            }
        ),
    )
    with patch.object(HttpClientFactory, "get_default_http_client", return_value=client):
        OAuth2TokenUtil.token_exchange_with_client_secret_basic(
            "client",
            "synthetic-secret",
            "subject",
            "subject-type",
            "requested-type",
            "https://token.invalid",
            "aud|read",
            "actor",
            "actor-type",
        )
    request = client.send.call_args.args[0]
    scheme, encoded = request.headers["Authorization"][0].split(" ")
    assert scheme == "Basic"
    assert base64.b64decode(encoded).decode() == "client:synthetic-secret"
    body = parse_qs(DefaultHttpClient()._build_body(request))
    assert "client_id" not in body
    assert "client_secret" not in body
    assert body["grant_type"] == ["urn:ietf:params:oauth:grant-type:token-exchange"]
    assert body["subject_token"] == ["subject"]
    assert body["requested_token_type"] == ["requested-type"]
    assert body["actor_token"] == ["actor"]
    assert body["actor_token_type"] == ["actor-type"]


@pytest.mark.parametrize(
    "error",
    [
        urllib3.exceptions.ConnectTimeoutError("SYNTHETIC_SECRET"),
        urllib3.exceptions.ReadTimeoutError(None, "https://invalid/SYNTHETIC_SECRET", "SYNTHETIC_SECRET"),
        urllib3.exceptions.MaxRetryError(None, "https://invalid/SYNTHETIC_SECRET", RuntimeError("SYNTHETIC_SECRET")),
        urllib3.exceptions.HTTPError("SYNTHETIC_SECRET"),
        socket.timeout("SYNTHETIC_SECRET"),
    ],
)
def test_transport_errors_do_not_retain_sensitive_cause_or_context(error):
    client = DefaultHttpClient()
    client._http = MagicMock()
    client._http.request.side_effect = error
    request = HttpRequest.builder().url("https://token.invalid").build()
    with pytest.raises(Exception) as caught:
        client.send(request)
    failure = caught.value
    assert "SYNTHETIC_SECRET" not in "".join(traceback.format_exception(type(failure), failure, failure.__traceback__))
    assert failure.cause is None
    assert failure.__cause__ is None
    assert failure.__context__ is None


@pytest.mark.parametrize("status", [302, 403, 500])
def test_unstructured_http_errors_do_not_echo_raw_secret_response(status):
    client = DefaultHttpClient()
    client._http = MagicMock()
    client._http.request.return_value = MagicMock(status=status, data=b"SYNTHETIC_SECRET")
    with pytest.raises(Exception) as caught:
        client.send(HttpRequest.builder().url("https://token.invalid").build())
    assert "SYNTHETIC_SECRET" not in str(caught.value)
    assert caught.value.__context__ is None


def test_token_and_refresh_result_representations_hide_token_material():
    from cloud_idaas.core.cache import RefreshResult

    token = IDaaSTokenResponse.from_dict(
        {
            "access_token": "SYNTHETIC_ACCESS",
            "id_token": "SYNTHETIC_ID",
            "refresh_token": "SYNTHETIC_REFRESH",
            "token_type": "Bearer",
            "expires_in": 60,
        }
    )
    for value in (token, RefreshResult(token)):
        assert "SYNTHETIC_ACCESS" not in repr(value)
        assert "SYNTHETIC_ID" not in repr(value)
        assert "SYNTHETIC_REFRESH" not in repr(value)
