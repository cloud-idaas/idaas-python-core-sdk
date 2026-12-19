"""Unit tests for precise error recognition, multi-cloud classification, warmup retry, and cache resilience."""

import json
import os
import socket
import ssl
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import urllib3
from urllib3._collections import HTTPHeaderDict

import cloud_idaas.core as core_pkg
import cloud_idaas.core.exceptions as exc_pkg
from cloud_idaas.core import (
    CachedResultSupplier,
    CacheException,
    ClientException,
    ConfigException,
    CredentialException,
    DefaultHttpClient,
    ErrorClassification,
    ErrorCode,
    ErrorKind,
    HttpClientFactory,
    HttpException,
    HttpResponse,
    IDaaSClientConfig,
    IDaaSTokenResponse,
    OAuth2Constants,
    OAuth2TokenUtil,
    RefreshResult,
    ServerException,
    StaleValueBehavior,
    classify_error,
    is_retryable_error,
    is_throttling_error,
)
from cloud_idaas.core import IDaaSCredentialProviderFactory as Factory
from cloud_idaas.core._safe_exception import wrap_safe_exception
from cloud_idaas.core.cache import cached_result_supplier as cache_module
from cloud_idaas.core.cache._refresh_failure import RefreshFailure
from cloud_idaas.core.cache.strategy.one_caller_blocks_prefetch_strategy import OneCallerBlocksPrefetchStrategy
from cloud_idaas.core.http import _retry_hint as hint_module
from cloud_idaas.core.http._response import response_error
from cloud_idaas.core.util.plugin_credential_provider_util import PluginCredentialProviderUtil


@pytest.fixture
def fake_clock(monkeypatch):
    state = SimpleNamespace(mono=1000.0, wall=datetime(2030, 6, 1, 12, 0, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(cache_module, "_monotonic", lambda: state.mono)
    monkeypatch.setattr(hint_module.time, "monotonic", lambda: state.mono)
    monkeypatch.setattr(hint_module.time, "time", lambda: state.wall.timestamp())
    return state


def _token_json(access_token: str = "tok_valid", expires_in: int = 300) -> str:
    return json.dumps(
        {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": expires_in,
            "scope": "api|read",
            "issued_token_type": OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
        }
    )


def _client_config(**overrides) -> IDaaSClientConfig:
    payload = {
        "idaasInstanceId": "idaas_test_01",
        "clientId": "cli_test_01",
        "issuer": "https://idaas.example.test/oauth2",
        "tokenEndpoint": "https://idaas.example.test/oauth2/token",
        "scope": "api|read",
        "authnConfiguration": {
            "authnMethod": "CLIENT_SECRET_POST",
            "clientSecretEnvVarName": "PRECISE_ERR_TEST_SECRET",
        },
    }
    payload.update(overrides)
    return IDaaSClientConfig.from_dict(payload)


# ---------------------------------------------------------------------------
# 1. Public Exports & Bounded Wire Error Code / RequestId / Retry-After / POP 200
# ---------------------------------------------------------------------------


def test_classifier_symbols_reexported_from_core_and_exceptions():
    for symbol in (
        "ErrorKind",
        "ErrorClassification",
        "classify_error",
        "is_throttling_error",
        "is_retryable_error",
    ):
        assert getattr(core_pkg, symbol) is getattr(exc_pkg, symbol)


@pytest.mark.parametrize(
    ("body_dict", "status", "expected_code"),
    [
        ({"error": "service_unavailable", "Code": "Ignored"}, 503, "service_unavailable"),
        (
            {"error_code": "InvalidParameter.OIDCToken.Expired", "Code": "Ignored"},
            400,
            "InvalidParameter.OIDCToken.Expired",
        ),
        ({"Code": "Throttling.User", "code": "Ignored"}, 400, "Throttling.User"),
        ({"code": "APIGW.0308"}, 429, "APIGW.0308"),
        ({"code": 401}, 401, "401"),
        ({"code": 503}, 503, "503"),
        ({"error": "gcp_oauth_Error"}, 500, "gcp_oauth_Error"),
        ({"error": "urn:idaas:err:sub_code-1.2"}, 400, "urn:idaas:err:sub_code-1.2"),
        # Invalid / free-text / oversized / empty error codes fall back to "<status>"
        ({"error": "Free text error message with spaces!"}, 400, "400"),
        ({"error": "<html>Bad Gateway</html>"}, 502, "502"),
        ({"error": "A" * 129}, 500, "500"),
        ({"code": 200}, 400, "400"),
        ({"code": True}, 400, "400"),
        ({}, 503, "503"),
    ],
)
def test_wire_error_code_priority_and_bounded_validation(body_dict, status, expected_code):
    client = DefaultHttpClient()
    try:
        raw_response = SimpleNamespace(status=status, headers={}, data=json.dumps(body_dict).encode("utf-8"))
        expected_exc = ClientException if status < 500 else ServerException
        with pytest.raises(expected_exc) as caught:
            client._handle_response(raw_response)
        assert caught.value.status_code == status
        assert caught.value.error_code == expected_code
    finally:
        client.close()


@pytest.mark.parametrize(
    ("body", "headers", "expected_request_id"),
    [
        (
            '{"error":"Throttling","request_id":"req_body_1","RequestId":"req_body_2"}',
            {"X-IDaaS-Request-Id": "reqpre_hdr_1"},
            "req_body_1",
        ),
        (
            '{"error":"Throttling","RequestId":"reqdaily_body_2","requestId":"req_body_3"}',
            {"X-IDaaS-Request-Id": "reqpre_hdr_1"},
            "reqdaily_body_2",
        ),
        (
            '{"error":"Throttling","requestId":"reqzdaily_body_3"}',
            {"X-IDaaS-Request-Id": "reqpre_hdr_1"},
            "reqzdaily_body_3",
        ),
        (
            '{"error":"invalid_request"}',
            {
                "x-ca-request-id": "ca_04",
                "x-request-id": "req_03",
                "x-acs-request-id": "acs_02",
                "x-idaas-request-id": "reqpre_20261217_01",
            },
            "reqpre_20261217_01",
        ),
        (
            "",
            {"X-IDaaS-Request-Id": "reqpre_empty_body_99"},
            "reqpre_empty_body_99",
        ),
        (
            "<html>502 Bad Gateway</html>",
            {"X-Acs-Request-Id": "550e8400-e29b-41d4-a716-446655440000", "X-Request-Id": "fallback_id"},
            "550e8400-e29b-41d4-a716-446655440000",
        ),
        (
            "not-json",
            {"X-Ca-Request-Id": "0123456789abcdef0123456789abcdef"},
            "0123456789abcdef0123456789abcdef",
        ),
        # Invalid body request_id falls through to valid header; all invalid becomes None
        (
            '{"error":"Throttling","request_id":"invalid request id with spaces"}',
            {"X-IDaaS-Request-Id": "reqpre_valid_fallback"},
            "reqpre_valid_fallback",
        ),
        (
            '{"error":"Throttling","request_id":"bad id!"}',
            {"X-IDaaS-Request-Id": "-starts-with-dash"},
            None,
        ),
    ],
)
def test_wire_request_id_priority_across_body_and_headers(body, headers, expected_request_id):
    client = DefaultHttpClient()
    try:
        raw_response = SimpleNamespace(status=502, headers=headers, data=body.encode("utf-8"))
        with pytest.raises(ServerException) as caught:
            client._handle_response(raw_response)
        assert caught.value.request_id == expected_request_id
    finally:
        client.close()


def test_safe_exception_and_cache_wrappers_preserve_bounded_codes_and_redact_free_text():
    raw_secret_prose = "Raw upstream gcp stacktrace: Peroidic token secret_value_xyz failed validation"
    inner = ServerException("gcp_oauth_Error", raw_secret_prose, "reqpre_gcp_2026_01", 500, retry_after=4.0)

    wrapped_cred = wrap_safe_exception(inner, CredentialException, "Credential acquisition failed")
    assert wrapped_cred.error_code == "gcp_oauth_Error"
    assert wrapped_cred.request_id == "reqpre_gcp_2026_01"
    assert wrapped_cred.status_code == 500
    assert isinstance(wrapped_cred.cause, ServerException)
    assert wrapped_cred.cause.error_code == "gcp_oauth_Error"
    assert wrapped_cred.cause.error_message == "HTTP request failed"
    assert "secret_value_xyz" not in str(wrapped_cred)
    assert "secret_value_xyz" not in str(wrapped_cred.cause)

    # Non-bounded error_code falls back to status code in safe wrapper
    unbounded = ClientException("Not an identifier!", raw_secret_prose, "bad id!", 400)
    wrapped_fallback = wrap_safe_exception(unbounded, CacheException, "Credential cache refresh failed")
    assert wrapped_fallback.error_code == "400"
    assert wrapped_fallback.request_id is None
    assert "secret_value_xyz" not in str(wrapped_fallback.cause)


@pytest.mark.parametrize(
    ("status", "headers", "expected_retry_after"),
    [
        (400, {"Retry-After": "3"}, 3.0),
        (429, {"Retry-After": "15"}, 15.0),
        (500, {"Retry-After": "7"}, 7.0),
        (503, {"Retry-After": "45"}, 45.0),
        (429, {"Retry-After": "5, 10"}, None),
        (429, {"Retry-After": "invalid"}, None),
        (429, {"Retry-After": "-3"}, None),
        (429, HTTPHeaderDict([("Retry-After", "3"), ("retry-after", "5")]), None),
    ],
)
def test_retry_after_attached_on_400_429_500_503_and_multi_valued_rejected(
    fake_clock, status, headers, expected_retry_after
):
    client = DefaultHttpClient()
    try:
        body = b'{"Code":"Throttling.User"}' if status == 400 else b'{"error":"service_unavailable"}'
        raw_response = SimpleNamespace(status=status, headers=headers, data=body)
        exc_type = ClientException if status < 500 else ServerException
        with pytest.raises(exc_type) as caught:
            client._handle_response(raw_response)
        assert caught.value.retry_after == expected_retry_after
    finally:
        client.close()


@pytest.mark.parametrize("code_val", ["401", 401])
@pytest.mark.parametrize("via_oauth_util", [False, True])
def test_pop_http_200_embedded_401_rejected_as_client_exception(code_val, via_oauth_util):
    body = json.dumps({"code": code_val, "message": "Http request signature verify failed!"})
    headers = {"X-IDaaS-Request-Id": "reqpre_pop_sig_401"}

    if via_oauth_util:
        transport = Mock()
        resp = HttpResponse(200, body)
        resp.headers = headers
        transport.send.return_value = resp
        with pytest.raises(ClientException) as caught:
            OAuth2TokenUtil.get_token_with_client_secret_post(
                "client", "secret", "https://idaas.example.test/token", "api|read", http_client=transport
            )
    else:
        client = DefaultHttpClient()
        try:
            with pytest.raises(ClientException) as caught:
                client._handle_response(SimpleNamespace(status=200, headers=headers, data=body.encode("utf-8")))
        finally:
            client.close()

    err = caught.value
    assert err.status_code == 401
    assert err.error_code == "401"
    assert err.request_id == "reqpre_pop_sig_401"
    assert classify_error(err).kind == ErrorKind.AUTH_DENIED


def test_http_200_with_valid_business_payload_is_not_rejected():
    body = json.dumps({"access_token": "valid_401_substring", "token_type": "Bearer", "expires_in": 300, "code": "401"})
    client = DefaultHttpClient()
    try:
        resp = client._handle_response(SimpleNamespace(status=200, headers={}, data=body.encode("utf-8")))
        assert resp.status_code == 200
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 2. 8-Level Multi-Cloud Semantic Classifier Matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "expected_kind", "expected_throttling", "expected_retryable"),
    [
        # POP Gateway & Alibaba Cloud STS
        (400, "Throttling", ErrorKind.THROTTLING, True, True),
        (400, "Throttling.User", ErrorKind.THROTTLING, True, True),
        (400, "Throttling.Api", ErrorKind.THROTTLING, True, True),
        (429, "Throttling.Sub", ErrorKind.THROTTLING, True, True),
        (400, "InvalidParameter.OIDCToken", ErrorKind.TOKEN_REJECTED, False, False),
        (400, "InvalidParameter.OIDCToken.Expired", ErrorKind.TOKEN_REJECTED, False, False),
        (403, "NoPermission.OIDCToken", ErrorKind.TOKEN_REJECTED, False, False),
        (403, "NoPermission", ErrorKind.AUTH_DENIED, False, False),
        (403, "AuthenticationFail.NoPermission", ErrorKind.AUTH_DENIED, False, False),
        (400, "InvalidApiSign", ErrorKind.AUTH_DENIED, False, False),
        (400, "InvalidApiSign.NotExistSignSecret", ErrorKind.AUTH_DENIED, False, False),
        (400, "InvalidParameter.OIDCProviderArn", ErrorKind.INVALID_REQUEST, False, False),
        (400, "InvalidParameter.RoleArn", ErrorKind.INVALID_REQUEST, False, False),
        (400, "InvalidParameter.DurationSeconds", ErrorKind.INVALID_REQUEST, False, False),
        (400, "InvalidParameter.RoleSessionName", ErrorKind.INVALID_REQUEST, False, False),
        (400, "InvalidParameter.PolicyGrammar", ErrorKind.INVALID_REQUEST, False, False),
        (400, "InvalidParameter.PolicySize", ErrorKind.INVALID_REQUEST, False, False),
        (404, "EntityNotExist", ErrorKind.INVALID_REQUEST, False, False),
        (404, "EntityNotExist.Role", ErrorKind.INVALID_REQUEST, False, False),
        (500, "InternalError", ErrorKind.TRANSIENT, False, True),
        (503, "ServiceUnavailable", ErrorKind.TRANSIENT, False, True),
        # AWS STS
        (400, "ThrottlingException", ErrorKind.THROTTLING, True, True),
        (400, "RequestLimitExceeded", ErrorKind.THROTTLING, True, True),
        (400, "IDPCommunicationError", ErrorKind.TRANSIENT, False, True),
        (400, "ExpiredTokenException", ErrorKind.TOKEN_REJECTED, False, False),
        (400, "InvalidIdentityToken", ErrorKind.TOKEN_REJECTED, False, False),
        (400, "IDPRejectedClaim", ErrorKind.AUTH_DENIED, False, False),
        (403, "AccessDenied", ErrorKind.AUTH_DENIED, False, False),
        (403, "AccessDeniedException", ErrorKind.AUTH_DENIED, False, False),
        (403, "RegionDisabled", ErrorKind.AUTH_DENIED, False, False),
        (403, "RegionDisabledException", ErrorKind.AUTH_DENIED, False, False),
        (400, "ValidationError", ErrorKind.INVALID_REQUEST, False, False),
        (400, "MalformedPolicyDocument", ErrorKind.INVALID_REQUEST, False, False),
        (400, "PackedPolicyTooLarge", ErrorKind.INVALID_REQUEST, False, False),
        (500, "InternalFailure", ErrorKind.TRANSIENT, False, True),
        (500, "aws_sts_error", ErrorKind.TRANSIENT, False, True),
        # Tencent Cloud STS (all HTTP 500)
        (500, "InvalidParameter.OverLimit", ErrorKind.THROTTLING, True, True),
        (500, "RequestLimitExceeded", ErrorKind.THROTTLING, True, True),
        (500, "RequestLimitExceeded.UinLimitExceeded", ErrorKind.THROTTLING, True, True),
        (500, "InvalidParameter.WebIdentityTokenError", ErrorKind.TOKEN_REJECTED, False, False),
        (500, "UnauthorizedOperation", ErrorKind.AUTH_DENIED, False, False),
        (500, "AuthFailure.SecretIdNotFound", ErrorKind.AUTH_DENIED, False, False),
        (500, "OperationDenied.NoPermission", ErrorKind.AUTH_DENIED, False, False),
        (500, "InvalidParameter.ParamError", ErrorKind.INVALID_REQUEST, False, False),
        (500, "InvalidParameterValue", ErrorKind.INVALID_REQUEST, False, False),
        (500, "InternalError.GetRoleError", ErrorKind.INVALID_REQUEST, False, False),
        (500, "ResourceNotFound.Instance", ErrorKind.INVALID_REQUEST, False, False),
        (500, "MissingParameter", ErrorKind.INVALID_REQUEST, False, False),
        (500, "UnknownParameter", ErrorKind.INVALID_REQUEST, False, False),
        (500, "UnsupportedOperation", ErrorKind.INVALID_REQUEST, False, False),
        (500, "InternalError.SystemError", ErrorKind.TRANSIENT, False, True),
        (500, "InternalError.UnknownError", ErrorKind.TRANSIENT, False, True),
        # Huawei Cloud IAM
        (429, "IAM.9999", ErrorKind.THROTTLING, True, True),
        (400, "APIGW.0308", ErrorKind.THROTTLING, True, True),
        (401, "IAM.0001", ErrorKind.TOKEN_REJECTED, False, False),
        (400, "IAM.1108", ErrorKind.TOKEN_REJECTED, False, False),
        (403, "IAM.0003", ErrorKind.AUTH_DENIED, False, False),
        (404, "IAM.0004", ErrorKind.INVALID_REQUEST, False, False),
        (400, "IAM.0007", ErrorKind.INVALID_REQUEST, False, False),
        (400, "IAM.0011", ErrorKind.INVALID_REQUEST, False, False),
        (400, "IAM.0072", ErrorKind.INVALID_REQUEST, False, False),
        (500, "IAM.0006", ErrorKind.TRANSIENT, False, True),
        # GCP & Microsoft Entra ID
        (500, "gcp_oauth_Error", ErrorKind.AUTH_DENIED, False, False),
        (504, "timeout_error", ErrorKind.TRANSIENT, False, True),
        (500, "internal_error", ErrorKind.TRANSIENT, False, True),
        # IDaaS OAuth2, PAM & DR Transition / Daily HTTP 400 Translation
        (429, "too_many_requests", ErrorKind.THROTTLING, True, True),
        (400, "slow_down", ErrorKind.THROTTLING, True, True),
        (401, "invalid_access_token", ErrorKind.TOKEN_REJECTED, False, False),
        (401, "missing_access_token", ErrorKind.TOKEN_REJECTED, False, False),
        (400, "invalid_client_credential", ErrorKind.AUTH_DENIED, False, False),
        (403, "cloud_account_role_unauthorized", ErrorKind.AUTH_DENIED, False, False),
        (403, "primary_instance_in_transition", ErrorKind.TRANSIENT, False, True),
        (403, "backup_instance_not_accessible", ErrorKind.TRANSIENT, False, True),
        (400, "service_unavailable", ErrorKind.TRANSIENT, False, True),
        (400, "internal_error", ErrorKind.TRANSIENT, False, True),
        (400, "cloud_vendor_access_credential_fetch_failed", ErrorKind.TRANSIENT, False, True),
        (400, "cached_access_credential_error", ErrorKind.TRANSIENT, False, True),
        (400, "cached_internal_app_access_token_error", ErrorKind.TRANSIENT, False, True),
        (400, "idaas_internal_app_access_token_error", ErrorKind.TRANSIENT, False, True),
        # Level 7 Status Fallbacks
        (401, "401", ErrorKind.AUTH_DENIED, False, False),
        (403, "403", ErrorKind.AUTH_DENIED, False, False),
        (400, "invalid_request", ErrorKind.INVALID_REQUEST, False, False),
        (404, "scope_not_found", ErrorKind.INVALID_REQUEST, False, False),
        (408, "408", ErrorKind.TRANSIENT, False, True),
        (502, "502", ErrorKind.TRANSIENT, False, True),
    ],
)
def test_multi_cloud_8_level_classifier_preserves_4xx_5xx_types(
    status, code, expected_kind, expected_throttling, expected_retryable
):
    exc_cls = ClientException if status < 500 else ServerException
    exc = exc_cls(code, "simulated failure", "reqpre_matrix_01", status)
    assert isinstance(exc, ClientException if status < 500 else ServerException)

    result = classify_error(exc)
    assert result == ErrorClassification(
        kind=expected_kind,
        status_code=status,
        error_code=code,
        request_id="reqpre_matrix_01",
        is_throttling=expected_throttling,
        is_retryable=expected_retryable,
    )
    assert is_throttling_error(exc) is expected_throttling
    assert is_retryable_error(exc) is expected_retryable


@pytest.mark.parametrize(
    ("exc", "expected_kind", "expected_retryable"),
    [
        (ConfigException("InvalidConfiguration", "bad config"), ErrorKind.CONFIGURATION, False),
        (ssl.SSLError("certificate verify failed"), ErrorKind.CONFIGURATION, False),
        (urllib3.exceptions.SSLError("ssl handshake failed"), ErrorKind.CONFIGURATION, False),
        (ClientException(ErrorCode.TLS_ERROR.value, "TLS error"), ErrorKind.CONFIGURATION, False),
        (ClientException(ErrorCode.PROXY_ERROR.value, "Proxy tunnel failed"), ErrorKind.CONFIGURATION, False),
        (CredentialException("ClientSecretNotFound", "missing secret"), ErrorKind.CONFIGURATION, False),
        (ValueError("RoleArn cannot be empty"), ErrorKind.CONFIGURATION, False),
        (socket.timeout("timed out"), ErrorKind.TRANSIENT, True),
        (ConnectionRefusedError("connection refused"), ErrorKind.TRANSIENT, True),
        (urllib3.exceptions.ReadTimeoutError(None, "/", "read timed out"), ErrorKind.TRANSIENT, True),
        (ClientException(ErrorCode.CONNECT_TIME_OUT.value, "Connect Timeout"), ErrorKind.TRANSIENT, True),
        (ServerException(ErrorCode.READ_TIME_OUT.value, "Read Timeout"), ErrorKind.TRANSIENT, True),
        (HttpException("HTTP request failed"), ErrorKind.TRANSIENT, True),
        (RuntimeError("unexpected runtime bug"), ErrorKind.UNKNOWN, False),
        (None, ErrorKind.UNKNOWN, False),
    ],
)
def test_classifier_transport_configuration_and_unknown_cases(exc, expected_kind, expected_retryable):
    result = classify_error(exc)
    assert result.kind == expected_kind
    assert result.is_retryable is expected_retryable


def test_classifier_unwraps_nested_wrappers_and_handles_cycles():
    inner = ServerException("InvalidParameter.OverLimit", "throttled", "reqpre_unwrap_1", 500)
    wrapped = CacheException(
        "InvalidParameter.OverLimit",
        "cache failed",
        cause=CredentialException("PamFailed", "cred failed", cause=inner),
    )
    res = classify_error(wrapped)
    assert res.kind == ErrorKind.THROTTLING
    assert res.is_throttling is True
    assert res.is_retryable is True
    assert res.status_code == 500
    assert res.request_id == "reqpre_unwrap_1"

    # Cycle-safe unwrap
    e1 = CredentialException("Outer", "outer")
    e2 = CacheException("Inner", "inner")
    e1._cause = e2
    e2._cause = e1
    cycle_res = classify_error(e1)
    assert cycle_res.kind == ErrorKind.UNKNOWN
    assert cycle_res.is_retryable is False


# ---------------------------------------------------------------------------
# 3. IDaaSCredentialProviderFactory Warmup Bounded Retry & Rollback (F-ERR-04)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fail_status", "fail_code"),
    [(400, "Throttling.User"), (503, "service_unavailable")],
)
def test_factory_init_retries_retryable_errors_up_to_3_times_and_succeeds(monkeypatch, fail_status, fail_code, caplog):
    Factory.reset()
    HttpClientFactory.reset()
    monkeypatch.setenv("PRECISE_ERR_TEST_SECRET", "test-secret-val")

    slept: list[float] = []
    calls = 0

    class RecoveringTransport:
        def send(self, request):
            nonlocal calls
            calls += 1
            if calls <= 3:
                return HttpResponse(fail_status, json.dumps({"Code": fail_code, "RequestId": f"reqpre_{calls}"}))
            return HttpResponse(200, _token_json("warmed_after_retry"))

    HttpClientFactory.set_http_client(RecoveringTransport())
    try:
        Factory.init_with_config(
            _client_config(),
            sleeper=slept.append,
            random_source=lambda: 0.5,
        )
        assert Factory.is_initialized() is True
        assert calls == 4
        # Equal Jitter with rand=0.5: 0.5*base + 0.5*base*0.5 = 0.75 * base for (0.5, 1.0, 2.0)
        assert slept == pytest.approx([0.375, 0.75, 1.5])
        warnings = [r.message for r in caplog.records if r.levelname == "WARNING" and "nextBackoffMs" in r.message]
        assert len(warnings) == 3
        for i, delay in enumerate((375, 750, 1500), start=1):
            assert f"attempt={i} maxAttempts=4 errorCode={fail_code} requestId=reqpre_{i} nextBackoffMs={delay}" in (
                warnings[i - 1]
            )
        assert Factory.get_idaas_credential_provider().get_bearer_token() == "warmed_after_retry"
        assert calls == 4
    finally:
        Factory.reset()
        HttpClientFactory.reset()


def test_non_utf8_transient_response_keeps_retry_hint():
    response = SimpleNamespace(status=501, headers={"Retry-After": "6"}, data=b"\xff")
    with closing(DefaultHttpClient()) as client, pytest.raises(ServerException) as error:
        client._handle_response(response)
    assert error.value.retry_after == 6
    assert is_retryable_error(error.value)


def test_factory_init_plugin_mode_retries_throttling_and_succeeds():
    Factory.reset()
    HttpClientFactory.reset()
    slept: list[float] = []
    plugin = Mock()
    plugin.get_idaas_credential.side_effect = [
        ClientException("Throttling.Api", "throttled", "reqpre_plug_1", 400),
        ClientException("Throttling.Api", "throttled", "reqpre_plug_2", 400),
        IDaaSTokenResponse.from_dict(json.loads(_token_json("plugin_warmed"))),
    ]

    try:
        with patch.object(PluginCredentialProviderUtil, "get_plugin_credential_provider", return_value=plugin):
            Factory.init_with_config(
                _client_config(
                    issuer=None,
                    tokenEndpoint=None,
                    authnConfiguration={"authnMethod": "PLUGIN", "pluginName": "test-plugin"},
                ),
                sleeper=slept.append,
                random_source=lambda: 0.0,
            )
            assert Factory.is_initialized() is True
            assert plugin.get_idaas_credential.call_count == 3
            assert slept == pytest.approx([0.25, 0.5])
            assert Factory.get_idaas_credential_provider().get_bearer_token() == "plugin_warmed"
    finally:
        Factory.reset()
        HttpClientFactory.reset()


def test_factory_init_exhaustion_and_non_retryable_rollback_without_process_exit(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    monkeypatch.setenv("PRECISE_ERR_TEST_SECRET", "test-secret-val")

    exit_spy = MagicMock(side_effect=AssertionError("sys.exit / os._exit must never be called"))
    monkeypatch.setattr(sys, "exit", exit_spy)
    monkeypatch.setattr(os, "_exit", exit_spy)

    # Case A: Exhaust 3 retries (4 attempts total) on 503 service_unavailable
    slept_exhaust: list[float] = []
    transport = Mock()
    transport.send.return_value = HttpResponse(
        503, json.dumps({"error": "service_unavailable", "request_id": "reqpre_503"})
    )
    HttpClientFactory.set_http_client(transport)
    try:
        with pytest.raises(CacheException) as caught:
            Factory.init_with_config(_client_config(), sleeper=slept_exhaust.append, random_source=lambda: 1.0)
        assert caught.value.error_code == "service_unavailable"
        assert caught.value.request_id == "reqpre_503"
        assert transport.send.call_count == 4
        assert slept_exhaust == pytest.approx([0.5, 1.0, 2.0])
        assert Factory.is_initialized() is False

        # Case B: Non-retryable 400 invalid_client_credential performs 0 retries (1 attempt)
        transport.reset_mock()
        slept_non_retry: list[float] = []
        transport.send.return_value = HttpResponse(400, json.dumps({"error": "invalid_client_credential"}))
        with pytest.raises(CacheException):
            Factory.init_with_config(_client_config(), sleeper=slept_non_retry.append)
        assert transport.send.call_count == 1
        assert slept_non_retry == []
        assert Factory.is_initialized() is False

        # Case C: Retry-After <= 5s honored; Retry-After > 5s aborts immediately
        transport.reset_mock()
        slept_ra: list[float] = []
        resp_short_ra = HttpResponse(429, json.dumps({"error": "too_many_requests"}))
        resp_short_ra.headers = {"Retry-After": "3"}
        resp_long_ra = HttpResponse(429, json.dumps({"error": "too_many_requests"}))
        resp_long_ra.headers = {"Retry-After": "6"}
        transport.send.side_effect = [resp_short_ra, resp_long_ra]
        with pytest.raises(CacheException):
            Factory.init_with_config(_client_config(), sleeper=slept_ra.append, random_source=lambda: 0.0)
        assert transport.send.call_count == 2
        assert slept_ra == [3.0]
        assert Factory.is_initialized() is False

        # Case D: Subsequent init succeeds cleanly after rollback
        transport.reset_mock()
        transport.send.side_effect = None
        transport.send.return_value = HttpResponse(200, _token_json("recovered_after_rollback"))
        Factory.init_with_config(_client_config(), sleeper=lambda _: None)
        assert Factory.is_initialized() is True
        assert Factory.get_idaas_credential_provider().get_bearer_token() == "recovered_after_rollback"
        exit_spy.assert_not_called()
    finally:
        Factory.reset()
        HttpClientFactory.reset()


# ---------------------------------------------------------------------------
# 4. Cold-Start STS Throttling Singleflight Retry & High-Concurrency Renewal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc_factory"),
    [
        lambda: ClientException("Throttling.Api", "throttled", "reqpre_sts_1", 400),
        lambda: ServerException("InvalidParameter.OverLimit", "tencent throttled", "reqpre_tc_1", 500),
    ],
)
def test_cold_start_concurrent_sts_throttling_singleflight_retries_within_2s(fake_clock, exc_factory):
    slept: list[float] = []
    calls = 0
    barrier = Barrier(50)

    def fetch_sts():
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise exc_factory()
        return RefreshResult.from_expiration("sts_cred_v1", fake_clock.wall, fake_clock.wall + timedelta(seconds=900))

    cache = CachedResultSupplier(
        fetch_sts,
        clock=lambda: fake_clock.wall,
        stale_value_behavior=StaleValueBehavior.LENIENT,
        share_refresh=True,
        cold_start_throttling_retry=True,
        sleeper=slept.append,
        random_source=lambda: 1.0,
    )
    cache._enable_failure_backoff()

    def worker():
        barrier.wait(5)
        return cache.get()

    with closing(cache), ThreadPoolExecutor(max_workers=50) as pool:
        futures = [pool.submit(worker) for _ in range(50)]
        results = [f.result(5) for f in futures]

    assert results == ["sts_cred_v1"] * 50
    assert calls == 3
    assert slept == pytest.approx([0.3, 0.6])
    assert sum(slept) <= 2.0


def test_cold_start_throttling_retry_budget_cap_and_non_throttling_no_retry(fake_clock):
    # 1) Exhausting all 3 retries has cumulative sleep strictly <= 2.0s and allows the next external request
    slept: list[float] = []
    calls = 0

    def always_throttled():
        nonlocal calls
        calls += 1
        raise ClientException("Throttling.User", "throttled", "reqpre_throt", 400)

    with closing(
        CachedResultSupplier(
            always_throttled,
            clock=lambda: fake_clock.wall,
            cold_start_throttling_retry=True,
            sleeper=slept.append,
            random_source=lambda: 1.0,
        )
    ) as cache:
        cache._enable_failure_backoff()
        with pytest.raises(CacheException) as caught:
            cache.get()
        assert caught.value.error_code == "Throttling.User"
        assert calls == 4
        assert slept == pytest.approx([0.3, 0.6, 1.1])
        assert sum(slept) <= 2.0

    # 2) Retry-After > 2.0s aborts sleep immediately into cooldown (capped at 60s)
    slept_ra: list[float] = []
    calls_ra = 0

    def throttled_long_ra():
        nonlocal calls_ra
        calls_ra += 1
        raise ClientException("Throttling.User", "throttled", "reqpre_ra", 400, retry_after=90.0)

    with closing(
        CachedResultSupplier(
            throttled_long_ra,
            clock=lambda: fake_clock.wall,
            cold_start_throttling_retry=True,
            sleeper=slept_ra.append,
            random_source=lambda: 0.0,
        )
    ) as cache:
        cache._enable_failure_backoff()
        with pytest.raises(CacheException) as caught:
            cache.get()
        assert calls_ra == 1
        assert slept_ra == []
        # Retry-After=90s is capped at 60s in cooldown
        assert caught.value._cooling_down.until == pytest.approx(fake_clock.mono + 60.0)

    # 3) Non-throttling 503 TRANSIENT or 500 AUTH_DENIED does 0 retries even with cold_start_throttling_retry=True
    for non_throttling in (
        ServerException("service_unavailable", "down", status_code=503),
        ServerException("UnauthorizedOperation", "denied", status_code=500),
    ):
        non_throt_calls = 0
        non_throt_slept: list[float] = []

        def fail_once(err=non_throttling):
            nonlocal non_throt_calls
            non_throt_calls += 1
            raise err

        with closing(
            CachedResultSupplier(
                fail_once,
                clock=lambda: fake_clock.wall,
                cold_start_throttling_retry=True,
                sleeper=non_throt_slept.append,
            )
        ) as cache:
            with pytest.raises(CacheException):
                cache.get()
            assert non_throt_calls == 1
            assert non_throt_slept == []


@pytest.mark.parametrize(
    ("failure_exc"),
    [
        ClientException("Throttling.User", "throttled", "reqpre_ren_1", 400),
        ClientException("primary_instance_in_transition", "dr switch", "reqpre_ren_2", 403),
        ClientException("invalid_access_token", "rejected", "reqpre_ren_3", 401),
        ServerException("UnauthorizedOperation", "denied", "reqpre_ren_4", 500),
    ],
)
def test_high_concurrency_renewal_preserves_valid_token_and_resets_at_hard_expiry(fake_clock, failure_exc):
    slept: list[float] = []
    calls = 0
    should_fail = False
    recover_on_rescue = False

    def supply_sts():
        nonlocal calls
        calls += 1
        if calls == 1:
            return RefreshResult.from_expiration(
                "sts_valid_token", fake_clock.wall, fake_clock.wall + timedelta(seconds=300)
            )
        if should_fail and not recover_on_rescue:
            raise failure_exc
        return RefreshResult.from_expiration(
            "sts_rescued_token", fake_clock.wall, fake_clock.wall + timedelta(seconds=300)
        )

    cache = CachedResultSupplier(
        supply_sts,
        prefetch_strategy=OneCallerBlocksPrefetchStrategy(),
        clock=lambda: fake_clock.wall,
        stale_value_behavior=StaleValueBehavior.LENIENT,
        share_refresh=True,
        cold_start_throttling_retry=True,
        sleeper=slept.append,
        random_source=lambda: 0.0,
    )
    cache._enable_failure_backoff()

    with closing(cache):
        assert cache.get() == "sts_valid_token"
        assert calls == 1

        # Advance into stale renewal window (250s < 300s expires_at)
        fake_clock.wall += timedelta(seconds=250)
        should_fail = True

        barrier = Barrier(100)

        def concurrent_read():
            barrier.wait(5)
            return cache.get()

        with ThreadPoolExecutor(max_workers=100) as pool:
            futures = [pool.submit(concurrent_read) for _ in range(100)]
            values = [f.result(5) for f in futures]

        # 0 sleep retries during renewal, valid token preserved across all 100 callers, 1s cooldown active
        assert values == ["sts_valid_token"] * 100
        assert slept == []
        assert calls == 2
        assert cache._cached_value is not None

        # Additional reads during the 1s cooldown window fast-return with 0 extra upstream requests
        for _ in range(20):
            assert cache.get() == "sts_valid_token"
        assert calls == 2

        # Cross hard expires_at (300s) while monotonic clock is still inside pre-expiry local cooldown (+0.2s < 1.0s)!
        fake_clock.wall += timedelta(seconds=50)
        fake_clock.mono += 0.2
        recover_on_rescue = True

        # Pre-expiry local cooldown is cleared at hard-expiry boundary for 1 immediate singleflight rescue refresh!
        assert cache.get() == "sts_rescued_token"
        assert calls == 3


def test_monotonic_commit_never_regresses_expires_at(fake_clock):
    t0 = fake_clock.wall
    longer = RefreshResult(
        "longer_lived", stale_time=t0 + timedelta(seconds=10), expires_at=t0 + timedelta(seconds=600)
    )
    shorter = RefreshResult(
        "shorter_lived", stale_time=t0 + timedelta(seconds=50), expires_at=t0 + timedelta(seconds=120)
    )
    later = RefreshResult(
        "newest_lived", stale_time=t0 + timedelta(seconds=500), expires_at=t0 + timedelta(seconds=900)
    )

    supplier = Mock(side_effect=[longer, shorter, later])
    cache = CachedResultSupplier(
        supplier,
        clock=lambda: fake_clock.wall,
        stale_value_behavior=StaleValueBehavior.LENIENT,
    )
    cache._enable_failure_backoff()

    with closing(cache):
        assert cache.get() == "longer_lived"
        assert cache._cached_value.expires_at == t0 + timedelta(seconds=600)

        # Trigger refresh when stale_time (10s) passes; shorter (120s < 600s) must NOT overwrite longer_lived!
        fake_clock.wall = t0 + timedelta(seconds=15)
        assert cache.get() == "longer_lived"
        assert cache._cached_value.expires_at == t0 + timedelta(seconds=600)

        assert cache.get() == "longer_lived"
        assert supplier.call_count == 2
        fake_clock.mono += 1.2
        # Next refresh returning a longer deadline (900s > 600s) commits normally
        assert cache.get() == "newest_lived"
        assert cache._cached_value.expires_at == t0 + timedelta(seconds=900)


@pytest.mark.parametrize(
    "status,code,kind,throttled,retryable",
    [
        (503, "IAM.0003", ErrorKind.AUTH_DENIED, False, False),
        (503, "APIGW.0308", ErrorKind.THROTTLING, True, True),
        (503, "IAM.0001", ErrorKind.TOKEN_REJECTED, False, False),
        (503, "IAM.Unknown", ErrorKind.TRANSIENT, False, True),
        (429, "access_denied", ErrorKind.THROTTLING, True, True),
        (500, "UnauthorizedOperation", ErrorKind.AUTH_DENIED, False, False),
    ],
)
def test_synthetic_priority_conflicts(status, code, kind, throttled, retryable):
    client = DefaultHttpClient()
    try:
        failure = client._response_error(status, json.dumps({"Code": code}), {"X-IDaaS-Request-Id": "reqpre_1"}, ())
        assert isinstance(failure, ClientException if status < 500 else ServerException)
        wrapped = wrap_safe_exception(failure, CacheException, "Refresh failed")
        assert classify_error(wrapped) == ErrorClassification(kind, status, code, "reqpre_1", throttled, retryable)
    finally:
        client.close()


@pytest.mark.parametrize(
    "code",
    [
        "EmptyEc2MetadataToken",
        "EmptyEc2IdentityDocument",
        "EmptyEcsMetadataToken",
        "EmptyEcsIdentityDocument",
        "ExpiredOidcToken",
        "InvalidOidcToken",
        "MissingOidcTokenExpiration",
        "OidcTokenReadError",
    ],
)
def test_first_hop_metadata(code):
    kind = ErrorKind.TRANSIENT if code.startswith(("Empty", "Expired")) else ErrorKind.CONFIGURATION
    error = CacheException("RefreshFailed", "Refresh failed", cause=CredentialException(code, "Source failed"))
    assert classify_error(error).kind is kind
    assert is_retryable_error(error) is (kind is ErrorKind.TRANSIENT)


@pytest.mark.parametrize("elapsed,wake,expected", [(3.3, None, 1), (3.2, 3.5, 1), (3.2, 3.4, 2)])
def test_sts_rescue_start_budget(fake_clock, elapsed, wake, expected):
    fake_clock.mono = 0
    starts = []
    sleeps = []

    def fetch():
        starts.append(fake_clock.mono)
        if len(starts) == 2:
            fake_clock.mono = elapsed
            raise ClientException("Throttling.User", "fixture", status_code=400)
        fake_clock.mono = 0 if len(starts) == 1 else 3.7
        return RefreshResult.from_expiration(len(starts), fake_clock.wall, fake_clock.wall + timedelta(seconds=60))

    def sleep(delay):
        sleeps.append(delay)
        fake_clock.mono = wake

    with closing(
        CachedResultSupplier(
            fetch,
            clock=lambda: fake_clock.wall,
            cold_start_throttling_retry=True,
            sleeper=sleep,
            random_source=lambda: 1 / 3,
        )
    ) as cache:
        cache._enable_failure_backoff()
        assert cache.get() == 1
        fake_clock.wall += timedelta(seconds=60)
        if expected == 2:
            assert cache.get() == cache.get() == 3
            assert fake_clock.mono == 3.7
        else:
            with pytest.raises(CacheException) as exc:
                cache.get()
            assert is_throttling_error(exc.value)
        assert starts[1:] == [0, 3.4][:expected]
        assert sleeps == pytest.approx([] if wake is None else [0.2])


@pytest.mark.parametrize("mode", [StaleValueBehavior.LENIENT, StaleValueBehavior.STRICT])
def test_cold_retry_vs_expired_cooldown_and_independent_server_deadline(fake_clock, mode):
    def fetch():
        if supplier.call_count == 3:
            return RefreshResult.from_expiration("ok", fake_clock.wall, fake_clock.wall + timedelta(seconds=100))
        hint = 3 if supplier.call_count == 7 else None
        raise ServerException("service_unavailable", "unavailable", status_code=503, retry_after=hint)

    supplier = Mock(side_effect=fetch)
    with closing(
        CachedResultSupplier(
            supplier, clock=lambda: fake_clock.wall, stale_value_behavior=mode, random_source=lambda: 0.0
        )
    ) as cache:
        cache._enable_failure_backoff()
        for _ in range(2):
            with pytest.raises(CacheException):
                cache.get()
            fake_clock.mono += 0.1
        assert cache.get() == "ok"
        assert supplier.call_count == 3
        for delay in (1, 2, 4, 1):
            fake_clock.wall = cache._cached_value.expires_at - timedelta(seconds=9 - (supplier.call_count - 3))
            if mode is StaleValueBehavior.STRICT:
                with pytest.raises(CacheException):
                    cache.get()
            else:
                assert cache.get() == "ok"
            fake_clock.mono += delay
        assert supplier.call_count == 7
        fake_clock.wall = cache._cached_value.expires_at
        with pytest.raises(CacheException):
            cache.get()
        assert supplier.call_count == 7
        fake_clock.mono += 2
        with pytest.raises(CacheException):
            cache.get()
        fake_clock.mono += 0.1
        with pytest.raises(CacheException):
            cache.get()
        assert supplier.call_count == 8
        assert cache._refresh_coordinator._failure_count == 1


@pytest.mark.parametrize("mode", [StaleValueBehavior.LENIENT, StaleValueBehavior.STRICT])
def test_prefetch_cooldown_crosses_stale(fake_clock, mode):
    fetch = Mock(
        side_effect=[
            RefreshResult.from_expiration("ok", fake_clock.wall, fake_clock.wall + timedelta(seconds=100)),
            ClientException("Throttling", "fixture", status_code=400),
        ]
    )
    with closing(CachedResultSupplier(fetch, clock=lambda: fake_clock.wall, stale_value_behavior=mode)) as cache:
        cache._enable_failure_backoff()
        assert cache.get() == "ok"
        fake_clock.wall += timedelta(seconds=79.5)
        assert cache.get() == cache.get() == "ok"
        fake_clock.wall += timedelta(seconds=0.5)
        fake_clock.mono += 0.5
        if mode is StaleValueBehavior.STRICT:
            with pytest.raises(CacheException):
                cache.get()
        else:
            assert cache.get() == "ok"
        assert fetch.call_count == 2


def test_success_after_three_renewal_throttles(fake_clock):
    def fetch():
        if 2 <= supplier.call_count <= 4:
            raise ClientException("Throttling", "fixture", status_code=400)
        return RefreshResult.from_expiration(
            supplier.call_count, fake_clock.wall, fake_clock.wall + timedelta(seconds=300)
        )

    supplier = Mock(side_effect=fetch)
    with closing(
        CachedResultSupplier(
            supplier,
            clock=lambda: fake_clock.wall,
            stale_value_behavior=StaleValueBehavior.LENIENT,
            random_source=lambda: 0,
            cold_start_throttling_retry=True,
            sleeper=lambda _: pytest.fail("no renewal retry"),
        )
    ) as cache:
        cache._enable_failure_backoff()
        assert cache.get() == 1
        fake_clock.wall = cache._cached_value.stale_time
        for count, delay in enumerate((1, 2, 4), start=2):
            assert cache.get() == cache.get() == 1
            assert supplier.call_count == count
            fake_clock.mono += delay
            fake_clock.wall += timedelta(seconds=delay)
        assert cache.get() == cache.get() == 5
        assert cache._refresh_coordinator._failure_count == 0


@pytest.mark.parametrize("plain", [True, False])
def test_wire_prose_stays_in_explicit_field(plain):
    detail = "INTERNAL_SENTINEL upstream text"
    body = detail if plain else json.dumps({"error": "gcp_oauth_Error", "error_description": detail})
    error = response_error(500, body, {"Content-Type": "text/plain" if plain else "application/json"}, ())
    snapshot = RefreshFailure.from_error(error)
    assert detail not in repr(snapshot)
    for exc in (error, snapshot.to_error()):
        assert exc.error_message == detail
        assert exc.error_code == ("500" if plain else "gcp_oauth_Error")
        assert "INTERNAL_SENTINEL" not in f"{exc} {exc!r} {exc.message} {exc.args}"


@pytest.mark.parametrize(
    "hint,wake,expected",
    [(2, 2.11, "success"), (2, 2.11, "throttled"), (2, 3.5, "deadline"), (3, None, "cooldown")],
    ids=["success", "throttled", "deadline", "cooldown"],
)
def test_sts_scheduled_retry_after_late_wakeup(fake_clock, hint, wake, expected):
    fake_clock.mono = 0.0
    starts, sleeps = [], []

    def fetch():
        starts.append(fake_clock.mono)
        if len(starts) == 1:
            fake_clock.mono = 0.1
            raise ClientException("Throttling.User", "first", status_code=429, retry_after=hint)
        if expected in ("success", "cooldown"):
            return RefreshResult.from_expiration("fresh", fake_clock.wall, fake_clock.wall + timedelta(seconds=60))
        raise ClientException("Throttling.Api", "second", status_code=429)

    def sleep(delay):
        sleeps.append(delay)
        fake_clock.mono = wake

    with closing(
        CachedResultSupplier(
            fetch,
            clock=lambda: fake_clock.wall,
            cold_start_throttling_retry=True,
            sleeper=sleep,
            random_source=lambda: 0.0,
        )
    ) as cache:
        cache._enable_failure_backoff()
        if expected == "success":
            assert cache.get() == cache.get() == "fresh"
        else:
            with pytest.raises(CacheException) as error:
                cache.get()
            assert classify_error(error.value).error_code == (
                "Throttling.Api" if expected == "throttled" else "Throttling.User"
            )
            if expected == "cooldown":
                fake_clock.mono = 3.099
                with pytest.raises(CacheException):
                    cache.get()
                assert starts == [0.0]
                fake_clock.mono = 3.1
                assert cache.get() == "fresh"
        expected_starts = {"success": [0.0, 2.11], "throttled": [0.0, 2.11], "deadline": [0.0], "cooldown": [0.0, 3.1]}
        assert starts == expected_starts[expected]
        assert sleeps == pytest.approx([] if hint == 3 else [2.0])


def test_sts_sleep_overrun_does_not_shorten_final_backoff(fake_clock):
    sleeps = []
    fetch = Mock(side_effect=ClientException("Throttling.Api", "fixture", status_code=400))

    def sleep(delay):
        sleeps.append(delay)
        fake_clock.mono += 1.0 if len(sleeps) == 1 else delay

    with closing(
        CachedResultSupplier(fetch, sleeper=sleep, random_source=lambda: 1.0, cold_start_throttling_retry=True)
    ) as cache:
        cache._enable_failure_backoff()
        with pytest.raises(CacheException):
            cache.get()
    assert sleeps == pytest.approx([0.3, 0.6])
    assert fetch.call_count == 3


@pytest.mark.parametrize("status, code", [(403, "primary_instance_in_transition"), (509, "Vendor.Unknown")])
def test_warmup_transient_hint_does_not_enable_runtime_cold_cooldown(monkeypatch, status, code):
    Factory.reset()
    HttpClientFactory.reset()
    monkeypatch.setenv("PRECISE_ERR_TEST_SECRET", "test-secret-val")
    response = HttpResponse(status, json.dumps({"error": code}))
    response.headers = {"Retry-After": "6"}
    transport = Mock()
    transport.send.return_value = response
    HttpClientFactory.set_http_client(transport)
    sleep = Mock()
    try:
        with pytest.raises(CacheException) as caught:
            Factory.init_with_config(_client_config(), sleeper=sleep)
        transport.send.assert_called_once()
        sleep.assert_not_called()
        assert caught.value.cause.retry_after == 6
        fetch = Mock(side_effect=caught.value.cause)
        with closing(CachedResultSupplier(fetch)) as cache:
            cache._enable_failure_backoff()
            for _ in range(2):
                with pytest.raises(CacheException):
                    cache.get()
            assert fetch.call_count == 2
    finally:
        Factory.reset()
        HttpClientFactory.reset()


@pytest.mark.parametrize(
    "hint,elapsed,expected",
    [
        (None, 0.0, 1.2),
        (1.0, 0.0, 1.2),
        (2.0, 0.0, 2.0),
        (2.0, 0.75, 1.25),
        ("2", 0.0, 2.0),
        (120.0, 59.0, 1.0),
        (3.0, 0.0, None),
    ],
)
def test_sts_respects_nested_token_cooldown(fake_clock, hint, elapsed, expected):
    from cloud_idaas.core.http._diagnostics import read_credential_source

    fake_clock.mono = 0.0001  # Receive the HTTP hint between millisecond ticks.
    requests = []
    waits = []
    attempts = []

    def advance(seconds):
        fake_clock.wall += timedelta(seconds=seconds)
        fake_clock.mono += seconds

    def sleep(seconds):
        waits.append(seconds)
        advance(seconds)

    def issue_token():
        requests.append(fake_clock.mono)
        if len(requests) == 2:
            if isinstance(hint, str):
                raise hint_module.attach_retry_hint(
                    ClientException("Throttling", "fixture", "req_token", 429),
                    hint_module.retry_hint(429, {"Retry-After": hint}),
                )
            raise ClientException("Throttling", "fixture", "req_token", 429, retry_after=hint)
        token = "old" if len(requests) == 1 else "new"
        return RefreshResult.from_expiration(token, fake_clock.wall, fake_clock.wall + timedelta(seconds=60))

    def issue_sts():
        attempts.append(fake_clock.mono)
        assert read_credential_source(inner.get) == "new"
        return RefreshResult.from_expiration("sts", fake_clock.wall, fake_clock.wall + timedelta(seconds=900))

    with closing(CachedResultSupplier(issue_token, clock=lambda: fake_clock.wall, random_source=lambda: 1.0)) as inner:
        inner._enable_failure_backoff()
        assert inner.get() == "old"
        advance(60.0)
        if elapsed:
            with pytest.raises(CacheException):
                inner.get()
            advance(elapsed)
        with closing(CachedResultSupplier(issue_sts, clock=lambda: fake_clock.wall)) as outer:
            outer._enable_failure_backoff(cold_start_throttling_retry=True, sleeper=sleep, random_source=lambda: 0.0)
            if expected is None:
                with pytest.raises(CacheException) as failure:
                    outer.get()
                assert is_throttling_error(failure.value)
                assert not waits and len(attempts) == 1 and len(requests) == 2
            else:
                assert outer.get() == "sts"
                assert waits == pytest.approx([expected])
                assert len(attempts) == 2 and len(requests) == 3
                assert requests[-1] - requests[1] == pytest.approx(expected + elapsed)


@pytest.fixture
def scope_factory(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    monkeypatch.setenv("PRECISE_ERR_TEST_SECRET", "test-secret-val")
    transport = Mock()
    transport.send.return_value = HttpResponse(200, _token_json())
    HttpClientFactory.set_http_client(transport)
    try:
        Factory.init_with_config(_client_config())
        transport.reset_mock()
        yield transport
    finally:
        Factory.reset()
        HttpClientFactory.reset()


@pytest.mark.parametrize("status,code", [(429, "VendorLimit"), (503, "service_unavailable"), (400, "Throttling")])
def test_scope_limit_survives_provider_retirement(fake_clock, scope_factory, status, code):
    scope = "urn:cloud:idaas:pam|.all"
    failed = HttpResponse(status, json.dumps({"Code": code, "request_id": "req_123", "message": "private fixture"}))
    failed.headers = {"Retry-After": "2"}
    scope_factory.send.side_effect = [failed, HttpResponse(200, _token_json()), HttpResponse(200, _token_json())]
    get = Factory.get_idaas_credential_provider_by_scope
    with pytest.raises(CacheException):
        get(scope)
    fake_clock.mono += 0.1
    for _ in range(2):
        with pytest.raises(CacheException) as cached:
            get(f" {scope} {scope} ")
        info = classify_error(cached.value)
        assert (info.status_code, info.error_code, info.request_id) == (status, code, "req_123")
        assert "private fixture" not in str(cached.value.cause)
        cached.value.cause.error_code = "mutated"
    assert scope_factory.send.call_count == 1
    assert get("another|read").get_bearer_token() == "tok_valid"
    fake_clock.mono += 1.9
    with ThreadPoolExecutor(max_workers=8) as pool:
        providers = list(pool.map(get, [scope] * 8))
    assert all(provider is providers[0] for provider in providers)
    assert scope_factory.send.call_count == 3


@pytest.mark.parametrize("status,hint", [(503, None), (503, "invalid"), (500, "2"), (403, "2"), (429, "0")])
def test_scope_retry_without_eligible_limit(fake_clock, scope_factory, status, hint):
    failed = HttpResponse(status, "{}")
    failed.headers = {"Retry-After": hint} if hint else {}
    scope_factory.send.side_effect = [failed, HttpResponse(200, _token_json())]
    with pytest.raises(CacheException):
        Factory.get_idaas_credential_provider_by_scope("other|read")
    assert Factory.get_idaas_credential_provider_by_scope("other|read").get_bearer_token() == "tok_valid"
    assert scope_factory.send.call_count == 2


def test_scope_limit_reset(fake_clock, scope_factory):
    failed = HttpResponse(429, "{}")
    failed.headers = {"Retry-After": "20"}
    scope_factory.send.side_effect = [failed, HttpResponse(200, _token_json()), HttpResponse(200, _token_json())]
    with pytest.raises(CacheException):
        Factory.get_idaas_credential_provider_by_scope("other|read")
    Factory.reset()
    Factory.init_with_config(_client_config())
    assert Factory.get_idaas_credential_provider_by_scope("other|read").get_bearer_token() == "tok_valid"


def test_sts_early_wakeup_does_not_consume_retries_in_local_cooldown(fake_clock):
    from cloud_idaas.core.http._retry_hint import CoolingDown, attach_cooldown

    failure = ClientException("Throttling", "fixture", status_code=429)
    attach_cooldown(failure, CoolingDown(fake_clock.mono + 1))
    fetch = Mock(side_effect=failure)
    sleep = Mock()  # Return before the monotonic clock has reached the inner deadline.
    with closing(CachedResultSupplier(fetch, sleeper=sleep, cold_start_throttling_retry=True)) as outer:
        with pytest.raises(CacheException):
            outer.get()
    sleep.assert_called_once_with(1.0)
    fetch.assert_called_once()


@pytest.mark.parametrize("hint", [None, 1.0])
def test_new_sts_flight_can_use_remaining_token_cooldown(fake_clock, hint):
    from cloud_idaas.core.http._diagnostics import read_credential_source

    waits = []
    issues = []
    queries = []

    def advance(seconds):
        fake_clock.mono += seconds
        fake_clock.wall += timedelta(seconds=seconds)

    def sleep(seconds):
        waits.append(seconds)
        advance(seconds)

    def issue_token():
        issues.append(fake_clock.mono)
        if len(issues) in (2, 3):
            raise ClientException("Throttling", "fixture", status_code=429, retry_after=hint)
        value = "old" if len(issues) == 1 else "new"
        return RefreshResult.from_expiration(value, fake_clock.wall, fake_clock.wall + timedelta(seconds=60))

    def issue_sts():
        queries.append(fake_clock.mono)
        assert read_credential_source(inner.get) == "new"
        return RefreshResult.from_expiration("sts", fake_clock.wall, fake_clock.wall + timedelta(seconds=60))

    with closing(CachedResultSupplier(issue_token, clock=lambda: fake_clock.wall, random_source=lambda: 1.0)) as inner:
        inner._enable_failure_backoff()
        assert inner.get() == "old"
        advance(60)
        with closing(CachedResultSupplier(issue_sts, clock=lambda: fake_clock.wall)) as outer:
            outer._enable_failure_backoff(cold_start_throttling_retry=True, sleeper=sleep, random_source=lambda: 0)
            with pytest.raises(CacheException):
                outer.get()
            assert waits == pytest.approx([1.2])
            advance(0.5)
            if hint:
                with pytest.raises(CacheException):
                    outer.get()
                assert len(queries) == 2
                advance(0.5)
            assert outer.get() == "sts"
            assert waits == pytest.approx([1.2, 1.4 if hint else 1.9])
            assert len(issues) == 4 and len(queries) == 4
