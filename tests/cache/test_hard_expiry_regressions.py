"""Hard expiry is independent of stale policy, refresh jitter, and lock waits."""

import traceback
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from cloud_idaas.core import CacheException, CredentialException
from cloud_idaas.core.cache import RefreshResult, StaleValueBehavior
from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier
from cloud_idaas.core.cache.strategy.one_caller_blocks_prefetch_strategy import OneCallerBlocksPrefetchStrategy
from cloud_idaas.core.exceptions import HttpException, ServerException
from cloud_idaas.core.http._diagnostics import read_credential_source

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def test_refresh_result_legacy_and_builder_deadlines_are_compatible():
    deadline = NOW + timedelta(hours=1)
    old = RefreshResult("value", NOW, NOW)
    assert old.expires_at is None
    bounded = RefreshResult("value", NOW, NOW, deadline)
    built = RefreshResult.builder("value").stale_time(NOW).prefetch_time(NOW).expires_at(deadline).build()
    assert built == bounded
    assert hash(built) == hash(bounded)
    assert bounded != old


def test_legacy_cache_without_deadline_remains_available_indefinitely():
    supplier = MagicMock(return_value=RefreshResult("legacy"))
    clock = [NOW]
    cache = CachedResultSupplier(supplier, clock=lambda: clock[0])
    assert cache.get() == "legacy"
    clock[0] += timedelta(days=365)
    assert cache.get() == "legacy"
    assert supplier.call_count == 1


@pytest.mark.parametrize("policy", [StaleValueBehavior.ALLOW, StaleValueBehavior.STRICT])
def test_hard_expiry_rejected_when_real_refresh_lock_is_held(policy, monkeypatch):
    import cloud_idaas.core.cache.cached_result_supplier as cache_module

    monkeypatch.setattr(cache_module, "BLOCKING_REFRESH_MAX_WAIT", timedelta(0))
    supplier = MagicMock()
    cache = CachedResultSupplier(supplier, clock=lambda: NOW, stale_value_behavior=policy)
    cache._cached_value = RefreshResult("expired", stale_time=NOW + timedelta(hours=1), expires_at=NOW)
    cache._refresh_lock.acquire()
    try:
        with pytest.raises((CredentialException, CacheException), match="expired"):
            cache.get()
        supplier.assert_not_called()
    finally:
        cache._refresh_lock.release()


def test_hard_deadline_checked_again_after_clock_crosses_return_boundary():
    from itertools import chain, repeat

    moments = chain([NOW], repeat(NOW + timedelta(seconds=1)))
    cache = CachedResultSupplier(MagicMock(), clock=lambda: next(moments))
    cache._cached_value = RefreshResult("expiring", expires_at=NOW + timedelta(seconds=1))
    with pytest.raises((CredentialException, CacheException), match="expired"):
        cache.get()


@pytest.mark.parametrize("failure_type", [HttpException, ServerException])
def test_source_boundary_keeps_safe_cause_and_metadata_after_hard_expiry(failure_type, caplog):
    secret = "synthetic-source-auth-secret"
    diagnostic = f"upstream unavailable, access_token={secret}"
    request_id = "req-source-unavailable"
    failure = (
        HttpException(diagnostic)
        if failure_type is HttpException
        else ServerException("Unavailable", diagnostic, request_id, 503)
    )
    failure.__cause__ = RuntimeError(secret)
    deadline = NOW + timedelta(minutes=2)
    clock = [NOW]
    refresh = MagicMock(side_effect=[RefreshResult.from_expiration("first", NOW, deadline), failure])
    cache = CachedResultSupplier(refresh, clock=lambda: clock[0])
    try:
        assert read_credential_source(cache.get) == "first"
        clock[0] = deadline
        with pytest.raises(CacheException) as caught:
            read_credential_source(cache.get)
    finally:
        cache.close()

    error = caught.value
    assert error.error_code == "ExpiredCredential"
    assert error.cached_credential_expired
    assert isinstance(error.cause, failure_type)
    assert error.cause is error.__cause__
    assert error.cause.__traceback__ is error.cause.__context__ is error.cause.__cause__ is None
    assert error.__context__ is None
    assert secret not in str(error.cause)
    assert secret not in "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert secret not in caplog.text
    if isinstance(error.cause, ServerException):
        assert error.request_id == error.cause.request_id == request_id
        assert error.status_code == error.cause.status_code == 503
    else:
        assert error.request_id is error.status_code is None


def test_fetch_that_finishes_at_its_deadline_is_not_cached_or_returned():
    cache = CachedResultSupplier(
        lambda: RefreshResult("expired", expires_at=NOW),
        clock=lambda: NOW,
        stale_value_behavior=StaleValueBehavior.STRICT,
    )
    with pytest.raises(CacheException):
        cache.get()
    assert cache._cached_value is None


def test_prefetch_failure_preserves_valid_cache_under_strict_policy():
    supplier = MagicMock(side_effect=RuntimeError("synthetic network failure"))
    cache = CachedResultSupplier(
        supplier,
        prefetch_strategy=OneCallerBlocksPrefetchStrategy(),
        clock=lambda: NOW,
        stale_value_behavior=StaleValueBehavior.STRICT,
    )
    original = RefreshResult(
        "valid",
        stale_time=NOW + timedelta(minutes=1),
        prefetch_time=NOW - timedelta(seconds=1),
        expires_at=NOW + timedelta(minutes=2),
    )
    cache._cached_value = original
    assert cache.get() == "valid"
    assert cache._cached_value is original
    assert supplier.call_count == 1


def test_prefetch_that_outlives_old_snapshot_returns_fresh_snapshot():
    clock = [NOW]

    def refresh():
        clock[0] += timedelta(seconds=2)
        return RefreshResult("fresh", expires_at=NOW + timedelta(minutes=1))

    cache = CachedResultSupplier(refresh, prefetch_strategy=OneCallerBlocksPrefetchStrategy(), clock=lambda: clock[0])
    cache._cached_value = RefreshResult(
        "old", prefetch_time=NOW - timedelta(seconds=1), expires_at=NOW + timedelta(seconds=1)
    )
    assert cache.get() == "fresh"
    assert cache._cached_value.expires_at == NOW + timedelta(minutes=1)
