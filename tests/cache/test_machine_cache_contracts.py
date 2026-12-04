"""Refresh, snapshot ownership and lifecycle contracts for machine credentials."""

import threading
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from cloud_idaas.core import CacheException, IDaaSMachineCredentialProvider, IDaaSTokenResponse, StaleValueBehavior
from cloud_idaas.core.cache import cached_result_supplier
from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.constants import TokenAuthnMethod


def provider(policy=StaleValueBehavior.STRICT):
    return IDaaSMachineCredentialProvider(
        "test-client",
        "api|read",
        "https://unused.invalid/token",
        authn_method=TokenAuthnMethod.CLIENT_SECRET_POST,
        client_secret_supplier=lambda: "fixture",
        async_credential_update_enabled=False,
        stale_value_behavior=policy,
    )


def token():
    return IDaaSTokenResponse.from_dict({
        "access_token": "test-token", "token_type": "Bearer", "scope": "api|read", "expires_in": 600,
    })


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
    entered = threading.Event()
    release = threading.Event()
    waiters = threading.Barrier(4)

    def join_refresh(futures, timeout):
        waiters.wait(timeout=4)
        return wait(futures, timeout=timeout)

    monkeypatch.setattr(cached_result_supplier, "wait", join_refresh)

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
        assert p.get_credential().get_access_token() == "test-token"
        assert upstream.call_count == 2


@pytest.mark.parametrize("policy,expired", [
    (StaleValueBehavior.STRICT, False),
    (StaleValueBehavior.LENIENT, False),
    (StaleValueBehavior.LENIENT, True),
])
def test_machine_shared_wait_respects_budget_and_hard_expiration(monkeypatch, policy, expired):
    monkeypatch.setattr(cached_result_supplier, "BLOCKING_REFRESH_MAX_WAIT", timedelta(milliseconds=10))
    entered, release = threading.Event(), threading.Event()

    def refresh():
        entered.set()
        assert release.wait(4)
        replacement = token()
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
            assert first.result(timeout=4).get_access_token() == "test-token"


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
