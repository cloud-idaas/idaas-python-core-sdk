"""Refresh, snapshot ownership and lifecycle contracts for machine credentials."""

import json
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from ssl import SSLCertVerificationError
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from urllib3.exceptions import ReadTimeoutError

from cloud_idaas.core import (
    CacheException,
    ClientException,
    HttpResponse,
    IDaaSMachineCredentialProvider,
    IDaaSTokenResponse,
    OAuth2TokenUtil,
    ServerException,
    StaleValueBehavior,
)
from cloud_idaas.core.cache import _refresh_coordinator, cached_result_supplier
from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.constants import TokenAuthnMethod


def provider(policy=StaleValueBehavior.STRICT, http_client=None):
    return IDaaSMachineCredentialProvider(
        "test-client",
        "api|read",
        "https://unused.invalid/token",
        authn_method=TokenAuthnMethod.CLIENT_SECRET_POST,
        client_secret_supplier=lambda: "fixture",
        async_credential_update_enabled=False,
        stale_value_behavior=policy,
        http_client=http_client,
    )


def token():
    return IDaaSTokenResponse.from_dict(
        {
            "access_token": "test-token",
            "token_type": "Bearer",
            "scope": "api|read",
            "expires_in": 600,
        }
    )


def test_machine_credential_reads_are_independent():
    original = token()
    with provider() as p, patch.object(p, "_get_token_from_idaas", return_value=original) as upstream:
        first = p.get_credential()
        first.scope = "caller-note"
        original.access_token = "source-updated"
        second = p.get_credential()
        assert upstream.call_count == 1
        assert second.scope == "api|read"
        assert second.access_token == "test-token"


def test_correcting_missing_environment_secret_allows_immediate_refresh(monkeypatch):
    setting = "ALIBABA_CLOUD_EIAM_APP_CLIENT_SECRET"
    monkeypatch.delenv(setting, raising=False)
    with (
        IDaaSMachineCredentialProvider(
            "test-client", "api|read", "https://unused.invalid/token", authn_method=TokenAuthnMethod.CLIENT_SECRET_POST
        ) as machine,
        patch.object(OAuth2TokenUtil, "get_token_with_client_secret_post", return_value=token()) as issue,
    ):
        with pytest.raises(CacheException):
            machine.get_credential()
        issue.assert_not_called()
        monkeypatch.setenv(setting, "offline-fixture")
        assert machine.get_credential().access_token == "test-token"
        issue.assert_called_once()


def test_correcting_unsupported_authentication_method_allows_immediate_refresh():
    issue = Mock(return_value=token())
    with provider() as machine, patch.object(OAuth2TokenUtil, "get_token_with_client_secret_post", issue):
        machine.authn_method = TokenAuthnMethod.NONE
        with pytest.raises(CacheException) as caught:
            machine.get_credential()
        assert caught.value.error_code == "UnsupportedAuthenticationMethod"
        issue.assert_not_called()
        machine.authn_method = TokenAuthnMethod.CLIENT_SECRET_POST
        assert machine.get_bearer_token() == "test-token"
        issue.assert_called_once()


def test_correcting_private_key_assertion_allows_immediate_refresh():
    bad = SimpleNamespace(rsa_pss_key=True, get_client_assertion=lambda: "fixture")
    replacement = SimpleNamespace(rsa_pss_key=False, get_client_assertion=lambda: "eyJhbGciOiJSUzI1NiJ9.e30.c2ln")
    issue = Mock(return_value=token())
    with (
        provider() as machine,
        patch.object(OAuth2TokenUtil, "get_token_with_client_assertion", issue),
    ):
        machine.authn_method = TokenAuthnMethod.PRIVATE_KEY_JWT
        machine.client_assertion_provider = bad
        with pytest.raises(CacheException) as caught:
            machine.get_credential()
        assert caught.value.error_code == "UnsupportedPrivateKeyJwtAlgorithm"
        issue.assert_not_called()
        machine.client_assertion_provider = replacement
        assert machine.get_bearer_token() == "test-token"
        issue.assert_called_once()


@pytest.mark.parametrize("status", [200, 503])
def test_cancelled_custom_body_read_does_not_start_cooldown(status):
    class CancelledResponse(HttpResponse):
        @property
        def body(self):
            raise CancelledError("private fixture detail")

    transport = Mock()
    transport.send.side_effect = [
        CancelledResponse(status, ""),
        HttpResponse(200, '{"access_token":"new","token_type":"Bearer","scope":"api|read","expires_in":600}'),
    ]
    with provider(http_client=transport) as machine:
        with pytest.raises(CacheException) as caught:
            machine.get_credential()
        assert isinstance(caught.value.cause, CancelledError)
        assert not caught.value.cause.args
        assert caught.value.status_code is None
        assert getattr(caught.value, "_cooling_down", None) is None
        assert machine.get_bearer_token() == "new"
        assert transport.send.call_count == 2


@pytest.mark.parametrize(
    "body_error,code,has_backoff",
    [
        (ReadTimeoutError(None, "https://fixture.invalid", "private transport detail"), "ReadTimeOut", False),
        (SSLCertVerificationError(1, "private transport detail"), "TlsError", False),
    ],
)
def test_successful_token_response_body_failure_keeps_transport_diagnostics(body_error, code, has_backoff):
    class LazyResponse(HttpResponse):
        @property
        def body(self):
            raise body_error

    response = LazyResponse(200)
    response.headers = {"X-Request-Id": "test-request-id", "Retry-After": "120"}
    transport = Mock()
    transport.send.return_value = response
    with provider(http_client=transport) as machine:
        with pytest.raises(CacheException) as caught:
            machine.get_credential()
    error = caught.value
    assert (error.error_code, error.status_code, error.request_id) == (code, 200, "test-request-id")
    assert hasattr(error, "_cooling_down") is has_backoff
    assert not hasattr(error, "_retry_hint")
    assert error.cause.__context__ is None
    assert "private transport detail" not in str(error.cause)
    transport.send.assert_called_once()


@pytest.mark.parametrize(
    "method,source_field,source_getter,exchange_method",
    [
        (TokenAuthnMethod.OIDC, "oidc_token_provider", "get_oidc_token", "get_token_with_oidc_federated_credential"),
        (
            TokenAuthnMethod.PKCS7,
            "attested_document_provider",
            "get_attested_document",
            "get_token_with_pkcs7_attested_document",
        ),
        (TokenAuthnMethod.CLIENT_SECRET_POST, "client_secret_supplier", None, "get_token_with_client_secret_post"),
    ],
)
def test_replacing_authentication_source_ends_previous_cooldown(method, source_field, source_getter, exchange_method):
    original = Mock()
    replacement = Mock()
    original_read = getattr(original, source_getter) if source_getter else original
    replacement_read = getattr(replacement, source_getter) if source_getter else replacement
    original_read.side_effect = ServerException(
        "SourceUnavailable", "Source unavailable", status_code=503, retry_after=3
    )
    replacement_read.return_value = "new-assertion"
    with (
        provider() as machine,
        patch.object(OAuth2TokenUtil, exchange_method, return_value=token()) as exchange,
    ):
        machine.authn_method = method
        machine.application_federated_credential_name = "fixture"
        setattr(machine, source_field, original)
        with pytest.raises(CacheException) as error:
            machine.get_credential()
        assert error.value.status_code == 503
        setattr(machine, source_field, original)
        with pytest.raises(CacheException):
            machine.get_credential()
        original_read.assert_called_once()
        setattr(machine, source_field, replacement)
        assert machine.get_bearer_token() == "test-token"
        replacement_read.assert_called_once()
        exchange.assert_called_once()


def test_changing_authentication_method_leaves_old_cooldown_behind():
    source = Mock()
    source.get_oidc_token.return_value = "fixture-assertion"
    reply = HttpResponse(503, '{"error":"server_error"}')
    reply.headers = {"Retry-After": "120"}
    transport = Mock()
    transport.send.return_value = reply
    with (
        provider(http_client=transport) as machine,
        patch.object(OAuth2TokenUtil, "get_token_with_oidc_federated_credential", return_value=token()) as exchange,
    ):
        with pytest.raises(CacheException) as failure:
            machine.get_credential()
        assert failure.value.status_code == 503
        machine.application_federated_credential_name = "fixture"
        machine.oidc_token_provider = source
        machine.authn_method = TokenAuthnMethod.OIDC
        assert machine.get_bearer_token() == "test-token"
        source.get_oidc_token.assert_called_once()
        exchange.assert_called_once()


@pytest.mark.parametrize("old_fails", [False, True])
def test_replacing_oidc_source_retires_inflight_exchange(old_fails):
    entered = threading.Event()
    release = threading.Event()
    original = Mock()
    original.get_oidc_token.return_value = "old-assertion"
    replacement = Mock()
    replacement.get_oidc_token.return_value = "new-assertion"

    def exchange(client_id, name, assertion, endpoint, scope):
        result = token()
        if assertion == "old-assertion":
            entered.set()
            assert release.wait(5)
            if old_fails:
                raise ServerException("SourceUnavailable", "Source unavailable", status_code=503)
            result.access_token = "old-token"
        return result

    with provider() as machine, patch.object(OAuth2TokenUtil, "get_token_with_oidc_federated_credential", exchange):
        machine.authn_method = TokenAuthnMethod.OIDC
        machine.application_federated_credential_name = "fixture"
        machine.oidc_token_provider = original
        with ThreadPoolExecutor(max_workers=1) as executor:
            previous = executor.submit(machine.get_bearer_token)
            try:
                assert entered.wait(5)
                machine.oidc_token_provider = replacement
                assert machine.get_bearer_token() == "test-token"
            finally:
                release.set()
            assert previous.result(5) == "test-token"
        assert machine.get_bearer_token() == "test-token"
        replacement.get_oidc_token.assert_called_once()


@pytest.mark.parametrize("change_method", [False, True], ids=["replace-oidc-source", "secret-to-oidc"])
def test_retired_refresh_cannot_read_the_replacement_oidc_source(monkeypatch, change_method):
    entered = threading.Event()
    release = threading.Event()
    original = Mock()
    original.get_oidc_token.return_value = "old-assertion"
    replacement = Mock()
    replacement.get_oidc_token.return_value = "new-assertion"
    with (
        provider() as machine,
        patch.object(OAuth2TokenUtil, "get_token_with_oidc_federated_credential", return_value=token()) as exchange,
    ):
        machine.application_federated_credential_name = "fixture"
        if change_method:
            machine.client_secret_supplier = original
            original_read = original
        else:
            machine.authn_method = TokenAuthnMethod.OIDC
            machine.oidc_token_provider = original
            original_read = original.get_oidc_token
        coordinator = machine.get_cached_result_supplier()._refresh_coordinator
        run = coordinator._run_refresh

        def pause_first_refresh(flight):
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            return run(flight)

        monkeypatch.setattr(coordinator, "_run_refresh", pause_first_refresh)
        with ThreadPoolExecutor(max_workers=1) as executor:
            previous = executor.submit(machine.get_bearer_token)
            try:
                assert entered.wait(5)
                machine.oidc_token_provider = replacement
                machine.authn_method = TokenAuthnMethod.OIDC
                assert machine.get_bearer_token() == "test-token"
            finally:
                release.set()
            assert previous.result(5) == "test-token"
        original_read.assert_not_called()
        replacement.get_oidc_token.assert_called_once()
        exchange.assert_called_once()


def test_empty_oidc_source_after_denial_preserves_unexpired_lenient_token_and_recovers(monkeypatch):
    source = Mock()
    denial = ClientException("invalid_client", "Denied", status_code=400)
    source.get_oidc_token.side_effect = ["assertion", denial, "", "recovered"]
    monotonic = [100.0]
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: monotonic[0])
    recovered = token()
    recovered.access_token = "recovered-token"
    with (
        provider(StaleValueBehavior.LENIENT) as machine,
        patch.object(
            OAuth2TokenUtil, "get_token_with_oidc_federated_credential", side_effect=[token(), recovered]
        ) as exchange,
    ):
        machine.authn_method = TokenAuthnMethod.OIDC
        machine.application_federated_credential_name = "fixture"
        machine.oidc_token_provider = source
        assert machine.get_bearer_token() == "test-token"
        cache = machine.get_cached_result_supplier()
        stale = cache._cached_value.stale_time
        cache._clock = lambda: stale
        assert machine.get_bearer_token() == "test-token"
        monotonic[0] += 2.0
        assert machine.get_bearer_token() == "test-token"
        assert exchange.call_count == 1
        monotonic[0] += 3.0
        assert machine.get_bearer_token() == "recovered-token"
        assert exchange.call_count == 2


@pytest.mark.parametrize(
    "status,code", [(400, "invalid_client"), (400, "unauthorized_client"), (404, "scope_not_found")]
)
def test_machine_oauth_denial_preserves_unexpired_value_and_cools_down(monkeypatch, status, code):
    monotonic = [100.0]
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: monotonic[0])
    valid = HttpResponse(200, '{"access_token":"old","token_type":"Bearer","scope":"api|read","expires_in":600}')
    rejected = HttpResponse(status, json.dumps({"error": code}))
    recovered = HttpResponse(200, '{"access_token":"new","token_type":"Bearer","scope":"api|read","expires_in":1200}')
    transport = Mock()
    transport.send.side_effect = [valid, rejected, recovered]

    with provider(StaleValueBehavior.LENIENT, http_client=transport) as machine:
        assert machine.get_bearer_token() == "old"
        cache = machine.get_cached_result_supplier()
        now = cache._cached_value.stale_time
        cache._clock = lambda: now
        assert machine.get_bearer_token() == "old"
        assert machine.get_bearer_token() == "old"
        assert transport.send.call_count == 2
        monotonic[0] += 2.0
        assert machine.get_bearer_token() == "new"
        assert transport.send.call_count == 3


def test_strict_keeps_valid_token_before_wait_boundary():
    with provider() as p, patch.object(p, "_get_token_from_idaas", return_value=token()) as upstream:
        first = p.get_credential()
        cache = p.get_cached_result_supplier()
        state = cache._cached_value
        cache._clock = lambda: state.prefetch_time + (state.stale_time - state.prefetch_time) / 2
        assert state.prefetch_time < cache._clock() < state.stale_time < state.expires_at
        upstream.side_effect = ConnectionError("temporary test outage")
        assert p.get_credential().get_access_token() == first.get_access_token()


def test_concurrent_failed_refresh_is_shared(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: clock[0])
    entered = threading.Event()
    release = threading.Event()
    waiters = threading.Barrier(4)

    def join_refresh(futures, timeout):
        waiters.wait(timeout=4)
        return wait(futures, timeout=timeout)

    monkeypatch.setattr(_refresh_coordinator, "wait", join_refresh)

    def fail():
        entered.set()
        assert release.wait(4)
        raise ConnectionError("temporary test outage")

    with provider() as p, patch.object(p, "_get_token_from_idaas", side_effect=fail) as upstream:

        def read():
            with pytest.raises(CacheException):
                p.get_credential()

        with ThreadPoolExecutor(max_workers=4) as executor:
            tasks = [executor.submit(read)]
            assert entered.wait(4)
            tasks.extend(executor.submit(read) for _ in range(3))
            try:
                waiters.wait(timeout=4)
            finally:
                release.set()
            for task in tasks:
                task.result(timeout=4)
        assert upstream.call_count == 1
        upstream.side_effect = None
        upstream.return_value = token()
        clock[0] += 0.1
        assert p.get_credential().get_access_token() == "test-token"
        assert upstream.call_count == 2


@pytest.mark.parametrize(
    "policy,expired",
    [
        (StaleValueBehavior.STRICT, False),
        (StaleValueBehavior.LENIENT, False),
        (StaleValueBehavior.LENIENT, True),
    ],
)
def test_machine_shared_wait_respects_budget_and_hard_expiration(monkeypatch, policy, expired):
    monkeypatch.setattr(cached_result_supplier, "BLOCKING_REFRESH_MAX_WAIT", timedelta(milliseconds=10))
    entered, release = threading.Event(), threading.Event()

    def refresh():
        entered.set()
        assert release.wait(4)
        replacement = token()
        replacement.access_token = "new-token"
        replacement.expires_in = 1200
        return replacement

    with provider(policy) as p, patch.object(p, "_get_token_from_idaas", return_value=token()) as upstream:
        p.get_credential()
        cache = p.get_cached_result_supplier()
        state = cache._cached_value
        cache._clock = lambda: state.expires_at if expired else state.stale_time
        upstream.side_effect = refresh
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(p.get_credential)
            assert entered.wait(4)
            try:
                if expired or policy == StaleValueBehavior.STRICT:
                    with pytest.raises(CacheException) as error:
                        p.get_credential()
                    assert error.value.cause.error_code == "RefreshTimeout"
                else:
                    assert p.get_credential().get_access_token() == "test-token"
                assert upstream.call_count == 2
            finally:
                release.set()
            assert first.result(timeout=4).get_access_token() == "new-token"
            assert p.get_bearer_token() == "new-token"
            assert upstream.call_count == 2


def test_close_and_refresh_publication_are_atomic():
    entered, release = threading.Event(), threading.Event()
    now = datetime.now(timezone.utc)

    def clock():
        entered.set()
        assert release.wait(4)
        return now

    def refresh():
        return RefreshResult("placeholder", expires_at=now + timedelta(minutes=5))

    cache = CachedResultSupplier(refresh, clock=clock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(cache.get)
        assert entered.wait(4)
        try:
            cache.close()
            assert cache._cached_value is None
        finally:
            release.set()
        with pytest.raises(CacheException):
            task.result(timeout=4)
        assert cache._cached_value is None, "closed cache repopulated by an in-flight refresh"
