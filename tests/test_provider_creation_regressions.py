"""Factory concurrency checks with controlled transports and no network."""

import json
import socket
import threading
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from cloud_idaas.core import CacheException, ConfigException, HttpClientFactory, IDaaSClientConfig
from cloud_idaas.core.factory import idaas_credential_provider_factory as factory_module
from cloud_idaas.core.factory.idaas_credential_provider_factory import IDaaSCredentialProviderFactory as Factory
from cloud_idaas.core.http.http_response import HttpResponse


def response(scope):
    return HttpResponse(
        200,
        json.dumps(
            {
                "access_token": "DUMMY_ACCESS",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": scope,
            }
        ),
    )


def config():
    return IDaaSClientConfig.from_dict(
        {
            "idaasInstanceId": "review-instance",
            "clientId": "review-client",
            "scope": "api|ready",
            "issuer": "https://example.invalid",
            "tokenEndpoint": "https://example.invalid/token",
            "authnConfiguration": {"authnMethod": "CLIENT_SECRET_POST", "clientSecretEnvVarName": "REVIEW_SECRET"},
        }
    )


@pytest.fixture(autouse=True)
def isolated_factory(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    monkeypatch.setenv("REVIEW_SECRET", "DUMMY_SECRET")

    def deny_network(*args, **kwargs):
        pytest.fail("Unexpected network connection")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    yield
    Factory.reset()
    HttpClientFactory.reset()


def observe_waiters(monkeypatch, expected):
    ready = threading.Event()
    lock = threading.Lock()

    class ObservedFuture(Future):
        waiters = 0

        def result(self, timeout=None):
            with lock:
                type(self).waiters += 1
                if self.waiters >= expected:
                    ready.set()
            return super().result(timeout)

    monkeypatch.setattr(factory_module, "Future", ObservedFuture)
    return ready


@pytest.mark.parametrize("fails", [False, True])
def test_same_scope_creation_is_shared_and_failed_creation_can_retry(monkeypatch, fails):
    entered, release = threading.Event(), threading.Event()
    waiters_ready = observe_waiters(monkeypatch, 7)

    class Transport:
        slow_calls = 0
        unavailable = fails

        def send(self, request):
            scope = request.form_body["scope"][0]
            if scope == "api|slow":
                self.slow_calls += 1
                entered.set()
                assert release.wait(3)
                if self.unavailable:
                    return HttpResponse(503, '{"error":"unavailable"}')
            return response(scope)

    transport = Transport()
    HttpClientFactory.set_http_client(transport)
    Factory.init_with_config(config())
    with ThreadPoolExecutor(max_workers=8) as pool:
        calls = [pool.submit(Factory.get_idaas_credential_provider_by_scope, "api|slow") for _ in range(8)]
        try:
            assert entered.wait(1) and waiters_ready.wait(2)
            assert transport.slow_calls == 1
            assert Factory.get_idaas_credential_provider().get_credential().get_access_token() == "DUMMY_ACCESS"
        finally:
            release.set()
        if fails:
            for call in calls:
                with pytest.raises(CacheException):
                    call.result(1)
        else:
            assert len({id(call.result(1)) for call in calls}) == 1
    transport.unavailable = False
    provider = Factory.get_idaas_credential_provider_by_scope("api|slow")
    assert provider.get_credential().get_access_token() == "DUMMY_ACCESS"
    assert transport.slow_calls == (2 if fails else 1)


def test_reset_wakes_waiters_and_discards_old_creation_after_reinitialization(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    waiters_ready = observe_waiters(monkeypatch, 1)

    class OldTransport:
        def send(self, request):
            scope = request.form_body["scope"][0]
            if scope == "api|slow":
                entered.set()
                assert release.wait(3)
            return response(scope)

    class NewTransport:
        calls = 0

        def send(self, request):
            self.calls += 1
            return response(request.form_body["scope"][0])

    HttpClientFactory.set_http_client(OldTransport())
    Factory.init_with_config(config())
    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(Factory.get_idaas_credential_provider_by_scope, "api|slow")
        assert entered.wait(1)
        waiter = pool.submit(Factory.get_idaas_credential_provider_by_scope, "api|slow")
        try:
            assert waiters_ready.wait(1)
            Factory.reset()
            with pytest.raises(ConfigException, match="CredentialProviderClosed"):
                waiter.result(1)
            transport = NewTransport()
            HttpClientFactory.set_http_client(transport)
            Factory.init_with_config(config())
            new_provider = Factory.get_idaas_credential_provider_by_scope("api|slow")
        finally:
            release.set()
        with pytest.raises(ConfigException, match="CredentialProviderClosed"):
            leader.result(1)
    assert Factory.get_idaas_credential_provider_by_scope("api|slow") is new_provider
    assert transport.calls == 2


def test_recursive_source_creation_fails_without_deadlocking_and_can_retry():
    class Transport:
        recursive = True

        def send(self, request):
            scope = request.form_body["scope"][0]
            if scope == "api|recursive" and self.recursive:
                Factory.get_idaas_credential_provider_by_scope(scope)
            return response(scope)

    transport = Transport()
    HttpClientFactory.set_http_client(transport)
    Factory.init_with_config(config())
    with pytest.raises(CacheException) as caught:
        Factory.get_idaas_credential_provider_by_scope("api|recursive")
    assert isinstance(caught.value.cause, ConfigException)
    assert caught.value.cause.error_code == "RecursiveCredentialCreation"
    transport.recursive = False
    assert Factory.get_idaas_credential_provider_by_scope("api|recursive").get_credential().get_access_token()


def test_plugin_worker_reads_candidate_identity_without_publishing_http_defaults(monkeypatch):
    from cloud_idaas.core import IDaaSTokenResponse
    from cloud_idaas.core.config import HttpConfiguration
    from cloud_idaas.core.util.plugin_credential_provider_util import PluginCredentialProviderUtil

    HttpClientFactory.configure(HttpConfiguration.from_dict({"userAgent": "published-config"}))

    class Plugin:
        def get_idaas_credential(self, scope):
            assert HttpClientFactory.get_user_agent() == "warming-config"
            worker = ThreadPoolExecutor(1)
            try:
                config = worker.submit(Factory.get_client_config).result(1)
                assert config.client_id == "plugin-client"
                assert worker.submit(HttpClientFactory.get_user_agent).result(1) == "published-config"
            finally:
                worker.shutdown(wait=False)
            return IDaaSTokenResponse.from_dict({"access_token": "unit", "token_type": "Bearer", "expires_in": 300})

    monkeypatch.setattr(PluginCredentialProviderUtil, "get_plugin_credential_provider", lambda name: Plugin())
    Factory.init_with_config(
        IDaaSClientConfig.from_dict(
            {
                "idaasInstanceId": "unit",
                "clientId": "plugin-client",
                "scope": "api|read",
                "authnConfiguration": {"authnMethod": "PLUGIN", "pluginName": "unit-plugin"},
                "httpConfiguration": {"userAgent": "warming-config"},
            }
        )
    )
    assert HttpClientFactory.get_user_agent() == "warming-config"


@pytest.mark.parametrize("phase", ["initialization", "refresh", "scope"])
def test_retired_plugin_cannot_read_the_next_identity_during_inflight_call(monkeypatch, phase):
    from contextvars import copy_context
    from datetime import datetime, timedelta, timezone

    from cloud_idaas.core import CacheException, IDaaSTokenResponse
    from cloud_idaas.core.util.plugin_credential_provider_util import PluginCredentialProviderUtil

    entered, resume = threading.Event(), threading.Event()
    pause = threading.Event()
    observed = []

    def read_code():
        try:
            return Factory.get_client_id()
        except ConfigException as error:
            return error.error_code

    class Plugin:
        def get_idaas_credential(self, scope):
            if pause.is_set():
                entered.set()
                assert resume.wait(3)
                with ThreadPoolExecutor(1) as workers:
                    observed.append(workers.submit(copy_context().run, read_code).result(1))
                    observed.append(workers.submit(read_code).result(1))
            return IDaaSTokenResponse.from_dict({"access_token": "unit", "token_type": "Bearer", "expires_in": 300})

    class Transport:
        def send(self, request):
            return response("api|ready")

    old = IDaaSClientConfig.from_dict(
        {
            "idaasInstanceId": "unit",
            "clientId": "plugin-client",
            "scope": "api|read",
            "authnConfiguration": {"authnMethod": "PLUGIN", "pluginName": "unit-plugin"},
        }
    )
    monkeypatch.setattr(PluginCredentialProviderUtil, "get_plugin_credential_provider", lambda name: Plugin())
    HttpClientFactory.set_http_client(Transport())
    if phase != "initialization":
        Factory.init_with_config(old)
    if phase == "refresh":
        source = Factory.get_idaas_credential_provider()
        source.get_cached_result_supplier()._clock = lambda: datetime.now(timezone.utc) + timedelta(seconds=260)
    pause.set()
    with ThreadPoolExecutor(1) as worker:
        if phase == "refresh":
            previous = worker.submit(source.get_credential)
        elif phase == "scope":
            previous = worker.submit(Factory.get_idaas_credential_provider_by_scope, "api|other")
        else:
            previous = worker.submit(Factory.init_with_config, old)
        try:
            assert entered.wait(1)
            Factory.reset()
            with pytest.raises(ConfigException) as busy:
                Factory.init_with_config(config())
            assert busy.value.error_code == "PreviousPluginCallActive"
            assert not Factory._initialized
        finally:
            resume.set()
        with pytest.raises((ConfigException, CacheException)):
            previous.result(2)
    assert observed == ["CredentialProviderClosed", "AmbiguousPluginContext"]
    Factory.init_with_config(config())
    assert Factory.get_client_id() == "review-client"
    assert Factory.get_idaas_credential_provider().get_credential().get_access_token()


def test_concurrent_initialization_shares_the_warmed_generation(monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    waiting = observe_waiters(monkeypatch, 1)
    calls = []

    class Transport:
        def send(self, request):
            calls.append(request.form_body["client_id"])
            entered.set()
            assert resume.wait(2)
            return response("api|ready")

    HttpClientFactory.set_http_client(Transport())
    with ThreadPoolExecutor(2) as workers:
        leader = workers.submit(Factory.init_with_config, config())
        try:
            assert entered.wait(1)
            alternative = config()
            alternative.client_id = "second-client"
            follower = workers.submit(Factory.init_with_config, alternative)
            assert waiting.wait(1)
        finally:
            resume.set()
        leader.result(1)
        follower.result(1)
    assert Factory.get_client_id() == "review-client"
    assert calls == [["review-client"]]
