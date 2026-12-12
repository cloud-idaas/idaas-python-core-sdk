"""Regression checks through public SDK entrypoints, with fake credentials and no network."""

import json
import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from cloud_idaas.core import (
    CacheException,
    ClientException,
    HttpClientFactory,
    IDaaSClientConfig,
    IDaaSMachineCredentialProvider,
    IDaaSTokenResponse,
    OAuth2Constants,
    OAuth2TokenUtil,
    ServerException,
    StaleValueBehavior,
    TokenAuthnMethod,
)
from cloud_idaas.core import (
    IDaaSCredentialProviderFactory as Factory,
)
from cloud_idaas.core.cache import cached_result_supplier as cache_module
from cloud_idaas.core.cache.strategy.non_blocking_prefetch_strategy import NonBlockingPrefetchStrategy
from cloud_idaas.core.http.default_http_client import DefaultHttpClient
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.implementation.authentication.pkcs7.alibaba_cloud_ecs_attested_document_provider import (
    AlibabaCloudEcsAttestedDocumentProvider,
)
from cloud_idaas.core.implementation.authentication.pkcs7.aws_ec2_pkcs7_attested_document_provider import (
    AwsEc2Pkcs7AttestedDocumentProvider,
)

ACCESS_TYPE = OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE
EDS_TYPE = "urn:cloud:idaas:params:oauth:client-assertion-type:eds:session-token-bearer"


def token_response(token="DUMMY_ACCESS", scope="api|ready", expires=120):
    return HttpResponse(
        200,
        json.dumps(
            {
                "access_token": token,
                "token_type": "Bearer",
                "expires_in": expires,
                "scope": scope,
                "issued_token_type": ACCESS_TYPE,
            }
        ),
    )


class RecordingExecutor(ThreadPoolExecutor):
    def __init__(self):
        super().__init__(max_workers=1)
        self.submitted = []

    def submit(self, function, *args, **kwargs):
        future = super().submit(function, *args, **kwargs)
        self.submitted.append(future)
        return future


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    monkeypatch.setenv("REVIEW_FAKE_SECRET", "DUMMY_SECRET")
    monkeypatch.setattr(socket, "gethostname", lambda: "review-worker")

    def deny_network(*args, **kwargs):
        pytest.fail("Unexpected network connection in offline review test")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    executor = RecordingExecutor()
    monkeypatch.setattr(NonBlockingPrefetchStrategy, "_executor", executor)
    yield executor
    Factory.reset()
    HttpClientFactory.reset()
    executor.shutdown(wait=True)


@pytest.fixture
def virtual_time(monkeypatch):
    class Clock:
        seconds = 0

        def epoch(self):
            return 1893456000 + self.seconds

        def now(self):
            return datetime.fromtimestamp(self.epoch(), timezone.utc)

    clock = Clock()
    monkeypatch.setattr(time, "time", clock.epoch)
    monkeypatch.setattr(cache_module, "_get_current_time", clock.now)
    monkeypatch.setattr(cache_module, "_monotonic", lambda: float(clock.seconds))
    monkeypatch.setattr(cache_module.random, "random", lambda: 0)
    return clock


def prepare_failed_prefetch(policy, executor, clock):
    class Transport:
        calls = 0
        unavailable = False

        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()

        def send(self, request):
            self.calls += 1
            if self.unavailable:
                self.entered.set()
                assert self.release.wait(3), "Test did not release background refresh"
                raise ServerException("upstream_down", "Simulated unavailability", status_code=503)
            return token_response()

    transport = Transport()
    HttpClientFactory.set_http_client(transport)
    provider = IDaaSMachineCredentialProvider(
        client_id="review-client",
        scope="api|ready",
        token_endpoint="https://example.invalid/token",
        authn_method=TokenAuthnMethod.CLIENT_SECRET_POST,
        client_secret_supplier=lambda: "DUMMY_SECRET",
        stale_value_behavior=policy,
    )
    original = provider.get_credential()
    assert transport.calls == 1
    clock.seconds = 82  # prefetch=80, stale=96, real expiry=120.
    transport.unavailable = True
    try:
        assert provider.get_credential() == original
        assert transport.entered.wait(1)
    finally:
        transport.release.set()
    if policy == StaleValueBehavior.STRICT:
        with pytest.raises(CacheException):
            executor.submitted[-1].result(timeout=1)
    else:
        assert executor.submitted[-1].result(timeout=1) is None
    return provider, transport, original


@pytest.mark.parametrize("policy", [StaleValueBehavior.STRICT, StaleValueBehavior.LENIENT])
def test_r1_prefetch_failure_keeps_valid_token_until_wait_boundary(policy, isolated_state, virtual_time, caplog):
    cache_logger = "cloud_idaas.core.cache.cached_result_supplier"
    with caplog.at_level("INFO", logger=cache_logger):
        provider, transport, original = prepare_failed_prefetch(policy, isolated_state, virtual_time)
    try:
        failure_event = (
            "credential_refresh_fallback" if policy == StaleValueBehavior.LENIENT else "credential_refresh_failed"
        )
        events = [record.event for record in caplog.records if record.name == cache_logger]
        assert events[0] == "credential_refresh_succeeded"
        assert "credential_refresh_failed" in events
        assert failure_event in events
        assert provider.get_credential() == original
        assert transport.calls == 2, "Prefetch failure must not force a synchronous retry before stale"
    finally:
        provider.close()


@pytest.mark.parametrize("policy", [StaleValueBehavior.STRICT, StaleValueBehavior.LENIENT])
@pytest.mark.parametrize("seconds_past_expiry", [0, 1], ids=["at-expiry", "after-expiry"])
def test_r1_control_real_expiry_never_returns_old_token(policy, seconds_past_expiry, isolated_state, virtual_time):
    provider, transport, original = prepare_failed_prefetch(policy, isolated_state, virtual_time)
    try:
        tested_time = original.expires_at + seconds_past_expiry
        virtual_time.seconds += tested_time - virtual_time.epoch()
        assert virtual_time.epoch() == tested_time

        requests_before = transport.calls
        with pytest.raises(CacheException):
            provider.get_credential()
        assert transport.calls == requests_before + 1
    finally:
        provider.close()


def test_r1_control_strict_reports_waited_refresh_failure(isolated_state, virtual_time):
    provider, _, _ = prepare_failed_prefetch(StaleValueBehavior.STRICT, isolated_state, virtual_time)
    virtual_time.seconds = 97
    try:
        with pytest.raises(CacheException):
            provider.get_credential()
    finally:
        provider.close()


@pytest.mark.parametrize("field", ["device_code", "user_code", "verification_uri_complete"])
@pytest.mark.parametrize("render", ["repr", "str", "logging"])
def test_r2_public_device_response_does_not_render_authentication_material(field, render, caplog):
    values = {
        "device_code": "DUMMY_DEVICE_CREDENTIAL",
        "user_code": "DUMMY_USER_CODE",
        "verification_uri_complete": "https://example.invalid/verify?user_code=DUMMY_USER_CODE",
    }

    class Transport:
        def send(self, request):
            return HttpResponse(200, json.dumps(values))

    HttpClientFactory.set_http_client(Transport())
    response = OAuth2TokenUtil.get_device_code("review-client", "api|ready", "https://example.invalid/device")
    if render == "logging":
        with caplog.at_level(logging.WARNING, logger="review.device"):
            logging.getLogger("review.device").warning("response=%r", response)
        output = caplog.text
    else:
        output = repr(response) if render == "repr" else str(response)
    assert values[field] not in output


def test_r2_control_token_result_redacts_all_token_values():
    response = IDaaSTokenResponse.from_dict(
        {"access_token": "DUMMY_ACCESS", "refresh_token": "DUMMY_REFRESH", "id_token": "DUMMY_ID"}
    )
    assert all(value not in repr(response) for value in ("DUMMY_ACCESS", "DUMMY_REFRESH", "DUMMY_ID"))


@pytest.mark.parametrize("access_path", ["factory", "held_provider"])
def test_r3_ready_scope_is_not_blocked_by_another_scope_authentication(access_path):
    entered, release, ready_started = threading.Event(), threading.Event(), threading.Event()

    class Transport:
        def send(self, request):
            scope = request.form_body["scope"][0]
            if scope == "api|slow":
                entered.set()
                assert release.wait(3), "Test did not release slow authentication"
            return token_response(scope=scope, expires=3600)

    HttpClientFactory.set_http_client(Transport())
    config = IDaaSClientConfig.from_dict(
        {
            "idaasInstanceId": "review-instance",
            "clientId": "review-client",
            "scope": "api|ready",
            "issuer": "https://example.invalid",
            "tokenEndpoint": "https://example.invalid/token",
            "authnConfiguration": {"authnMethod": "CLIENT_SECRET_POST", "clientSecretEnvVarName": "REVIEW_FAKE_SECRET"},
        }
    )
    Factory.init_with_config(config)
    held = Factory.get_idaas_credential_provider()

    def ready_call():
        ready_started.set()
        provider = Factory.get_idaas_credential_provider() if access_path == "factory" else held
        return provider.get_credential().get_access_token()

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(Factory.get_idaas_credential_provider_by_scope, "api|slow")
        try:
            assert entered.wait(1)
            ready = pool.submit(ready_call)
            assert ready_started.wait(1)
            completed_before_release = threading.Event()
            ready.add_done_callback(lambda future: completed_before_release.set())
            was_independent = completed_before_release.wait(0.25)
        finally:
            release.set()
        assert slow.result(timeout=1) is not None
        assert ready.result(timeout=1) == "DUMMY_ACCESS"
    assert was_independent, "Cached scope getter waited for unrelated scope's network operation"


@pytest.mark.parametrize("extension", [{}, {"review_extension": "value"}])
def test_r4_public_exchange_can_express_unlisted_authentication_type(extension):
    requests = []

    class Transport:
        def send(self, request):
            requests.append(request)
            return token_response()

    HttpClientFactory.set_http_client(Transport())
    result = OAuth2TokenUtil.token_exchange_with_authentication(
        client_id="review-client",
        authentication={"client_assertion_type": EDS_TYPE, "client_assertion": "DUMMY_ASSERTION"},
        subject_token="DUMMY_SUBJECT",
        subject_token_type=ACCESS_TYPE,
        requested_token_type=ACCESS_TYPE,
        token_endpoint="https://example.invalid/token",
        scope="api|ready",
        extra_parameters=extension,
    )
    assert result.get_access_token() == "DUMMY_ACCESS"
    assert requests[0].form_body["client_assertion_type"] == [EDS_TYPE]
    for name, value in extension.items():
        assert requests[0].form_body[name] == [value]


def source_provider(vendor):
    if vendor == "aws":
        return AwsEc2Pkcs7AttestedDocumentProvider()
    return AlibabaCloudEcsAttestedDocumentProvider.builder().idaas_instance_id("review-instance").build()


@pytest.mark.parametrize("vendor", ["aws", "ecs"])
@pytest.mark.parametrize("failure_stage", ["PUT", "GET"])
@pytest.mark.parametrize("status", [401, 500])
def test_r5_metadata_rejects_error_status_before_using_body(vendor, failure_stage, status):
    calls = []

    class Transport:
        def send(self, request):
            method = request.method.value
            calls.append(method)
            if method == failure_stage:
                return HttpResponse(status, "DUMMY_UPSTREAM_ERROR")
            return HttpResponse(200, "DUMMY_SESSION" if method == "PUT" else "DUMMY_PROOF")

    HttpClientFactory.set_http_client(Transport())
    provider = source_provider(vendor)
    try:
        with pytest.raises((ClientException, ServerException, CacheException)) as caught:
            provider.get_attested_document()
        error = caught.value
        while isinstance(error, CacheException) and error.cause is not None:
            error = error.cause
        assert isinstance(error, ClientException if status < 500 else ServerException)
        assert error.status_code == status
        assert len(calls) == (1 if failure_stage == "PUT" else 2)
    finally:
        if hasattr(provider, "close"):
            provider.close()


@pytest.mark.parametrize("vendor", ["aws", "ecs"])
def test_metadata_uses_public_transport_diagnostics(vendor):
    class Unavailable:
        def send(self, request):
            raise ServerException("server_error", "temporarily unavailable", status_code=503)

    HttpClientFactory.set_http_client(Unavailable())
    provider = source_provider(vendor)
    try:
        with pytest.raises((ServerException, CacheException)) as caught:
            provider.get_attested_document()
        error = caught.value.cause if isinstance(caught.value, CacheException) else caught.value
        assert isinstance(error, ServerException)
        assert (error.status_code, error.error_code) == (503, "server_error")
        assert error.error_message == "temporarily unavailable"
        assert error.cause is None and error.__context__ is None
    finally:
        if hasattr(provider, "close"):
            provider.close()


@pytest.mark.parametrize("vendor", ["aws", "ecs"])
def test_r5_control_successful_metadata_is_returned(vendor):
    class Transport:
        def send(self, request):
            return HttpResponse(200, "DUMMY_SESSION" if request.method.value == "PUT" else "DUMMY_PROOF")

    HttpClientFactory.set_http_client(Transport())
    provider = source_provider(vendor)
    try:
        assert provider.get_attested_document() == "DUMMY_PROOF"
    finally:
        if hasattr(provider, "close"):
            provider.close()


@pytest.mark.parametrize("status", [401, 500])
def test_r5_control_token_endpoint_classifies_replacement_transport_status(status):
    class Transport:
        def send(self, request):
            return HttpResponse(status, '{"error":"simulated_error"}')

    HttpClientFactory.set_http_client(Transport())
    category = ClientException if status < 500 else ServerException
    with pytest.raises(category) as caught:
        OAuth2TokenUtil.get_token_with_client_secret_post(
            "review-client", "DUMMY_SECRET", "https://example.invalid/token", "api|ready"
        )
    assert caught.value.status_code == status


@pytest.mark.parametrize("status", [401, 500])
def test_r5_control_default_http_classifies_status(status, monkeypatch):
    client = DefaultHttpClient()
    monkeypatch.setattr(
        client._http,
        "request",
        lambda **kwargs: SimpleNamespace(status=status, data=b'{"error":"simulated_error"}', headers={}),
    )
    from cloud_idaas.core.http.http_request import Builder

    category = ClientException if status < 500 else ServerException
    with pytest.raises(category) as caught:
        client.send(Builder().url("https://example.invalid").build())
    assert caught.value.status_code == status
