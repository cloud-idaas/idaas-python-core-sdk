from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Event
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from cloud_idaas.core.cache import CachedResultSupplier, RefreshResult, StaleValueBehavior
from cloud_idaas.core.cache.strategy.non_blocking_prefetch_strategy import NonBlockingPrefetchStrategy
from cloud_idaas.core.cache.strategy.one_caller_blocks_prefetch_strategy import OneCallerBlocksPrefetchStrategy
from cloud_idaas.core.exceptions import CacheException, CredentialException
from cloud_idaas.core.util.request_util import RequestUtil


@pytest.mark.parametrize(
    "envelope", [{}, {"accessCredentialExpiresAt": None}, {"accessCredentialExpiresAt": 2000000000}]
)
def test_vendor_expiration_can_be_the_limiting_timestamp(envelope):
    vendor = "2030-01-01T00:00:00Z"
    assert RequestUtil.get_pam_sts_expiration(vendor, envelope) == RequestUtil.get_utc_date(vendor)


@pytest.mark.parametrize("invalid", [True, "", "1700000000", [], {}, Decimal("1700000000.0000000001"), 0, -1, 10**30])
def test_invalid_envelope_expiration_rejected(invalid):
    with pytest.raises(CredentialException, match="Invalid PAM credential expiration"):
        RequestUtil.get_pam_sts_expiration("2030-01-01T00:00:00Z", {"accessCredentialExpiresAt": invalid})


@pytest.mark.parametrize("invalid", [None, "", 1700000000])
def test_vendor_expiration_is_required_even_with_a_pam_deadline(invalid):
    with pytest.raises(CredentialException, match="vendor STS expiration"):
        RequestUtil.get_pam_sts_expiration(invalid, {"accessCredentialExpiresAt": 1700000000})


def test_remaining_lifetime_drives_background_and_blocking_refresh():
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    now = start
    expiration = start + timedelta(seconds=150)
    first = RefreshResult.from_expiration("first", start, expiration)
    assert first.prefetch_time == start + timedelta(seconds=100)
    assert first.stale_time == start + timedelta(seconds=120)
    started, release = Event(), Event()

    def refresh():
        if fetch.call_count > 1:
            started.set()
            assert release.wait(5)
            return RefreshResult.from_expiration("second", now, expiration)
        return first

    fetch = Mock(side_effect=refresh)
    strategy = NonBlockingPrefetchStrategy()
    cache = CachedResultSupplier(fetch, strategy, clock=lambda: now)
    assert cache.get() == "first"
    now = first.prefetch_time
    with ThreadPoolExecutor(max_workers=1) as caller:
        try:
            assert caller.submit(cache.get).result(2) == "first"
            assert started.wait(2)
            now = first.stale_time
            waiting = caller.submit(cache.get)
            assert not waiting.done()
        finally:
            release.set()
        assert waiting.result(2) == "second"
    assert fetch.call_count == 2


def test_independent_providers_can_prefetch_while_another_is_blocked():
    first, second = NonBlockingPrefetchStrategy(), NonBlockingPrefetchStrategy()
    started, second_started, release, finished = Event(), Event(), Event(), Event()

    def wait_for_release():
        started.set()
        release.wait(5)
        finished.set()

    updater = Mock(side_effect=wait_for_release)
    first.prefetch(updater)
    try:
        assert started.wait(2)
        with ThreadPoolExecutor(max_workers=8) as callers:
            list(callers.map(lambda _: first.prefetch(updater), range(32)))
        second.prefetch(second_started.set)
        assert second_started.wait(2)
        assert updater.call_count == 1
    finally:
        release.set()
        assert finished.wait(2)
        first.close()
        second.close()


def test_default_strategy_prefetches_at_two_thirds():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    first = RefreshResult.from_expiration("first", now, now + timedelta(seconds=150))
    second = RefreshResult.from_expiration("second", first.prefetch_time, now + timedelta(seconds=300))
    fetch = Mock(side_effect=[first, second])
    cache = CachedResultSupplier(fetch, clock=lambda: now)
    assert cache.get() == "first"
    now = first.prefetch_time - timedelta(microseconds=1)
    assert cache.get() == "first"
    assert fetch.call_count == 1
    now = first.prefetch_time
    assert cache.get() == "second"
    assert fetch.call_count == 2


def test_proportional_refresh_rejects_naive_timestamps():
    now = datetime(2030, 1, 1)
    with pytest.raises(ValueError, match="timezone-aware"):
        RefreshResult.from_expiration("credential", now, now + timedelta(seconds=150))


def test_refresh_deadlines_follow_elapsed_time_across_dst_fallback():
    zone = ZoneInfo("America/New_York")
    start = datetime(2030, 11, 3, 1, 0, tzinfo=zone, fold=0)
    now = start
    expires_at = datetime(2030, 11, 3, 1, 50, tzinfo=zone, fold=0)
    result = RefreshResult.from_expiration("credential", start, expires_at)
    assert result.prefetch_time == start.astimezone(timezone.utc) + timedelta(minutes=33, seconds=20)
    fetch = Mock(side_effect=[RefreshResult("credential", expires_at=expires_at), RuntimeError("refresh failed")])
    cache = CachedResultSupplier(fetch, clock=lambda: now)
    assert cache.get() == "credential"
    now = datetime(2030, 11, 3, 1, 15, tzinfo=zone, fold=1)
    with pytest.raises(CacheException, match="expired"):
        cache.get()


@pytest.mark.parametrize("aware_clock", [True, False])
def test_hard_deadline_rejects_a_mismatched_clock_timezone(aware_clock):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc if aware_clock else None)
    expiry = datetime(2030, 1, 2, tzinfo=None if aware_clock else timezone.utc)
    result = RefreshResult("credential", expires_at=expiry)
    cache = CachedResultSupplier(lambda: result, clock=lambda: now, stale_value_behavior=StaleValueBehavior.STRICT)
    with pytest.raises(CacheException, match="deadline and cache clock"):
        cache.get()


def test_strict_cache_reuses_fresh_credential_on_opportunistic_prefetch_failure():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    first = RefreshResult.from_expiration("first", now, now + timedelta(seconds=150))
    fetch = Mock(side_effect=[first, RuntimeError("prefetch failed"), RuntimeError("refresh failed")])
    cache = CachedResultSupplier(fetch, clock=lambda: now, stale_value_behavior=StaleValueBehavior.STRICT)
    assert cache.get() == "first"
    now = first.prefetch_time
    assert cache.get() == "first"
    assert fetch.call_count == 2
    now = first.stale_time
    with pytest.raises(CacheException):
        cache.get()
    assert fetch.call_count == 3


def test_queued_refresh_does_not_run_after_strategy_closes():
    strategy = NonBlockingPrefetchStrategy()
    refresh = Mock()
    with patch.object(strategy._executor, "submit") as submit:
        strategy.prefetch(refresh)
        strategy.close()
        worker, updater = submit.call_args.args
        worker(updater)
        strategy.prefetch(refresh)
    submit.assert_called_once()
    refresh.assert_not_called()


def test_foreground_prefetch_publishes_new_generation_after_previous_expiry():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    first = RefreshResult.from_expiration("first", now, now + timedelta(seconds=150))

    def refresh():
        nonlocal now
        if fetch.call_count == 1:
            return first
        now = first.expires_at
        return RefreshResult.from_expiration("second", now, now + timedelta(seconds=150))

    fetch = Mock(side_effect=refresh)
    cache = CachedResultSupplier(fetch, OneCallerBlocksPrefetchStrategy(), clock=lambda: now)
    assert cache.get() == "first"
    now = first.prefetch_time
    assert cache.get() == "second"
    assert fetch.call_count == 2


def test_expired_result_is_never_returned_even_if_refresh_fails():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    expires = now + timedelta(seconds=150)
    first = RefreshResult.from_expiration("old", now, expires)
    fetch = Mock(side_effect=[first, RuntimeError("unavailable"), RuntimeError("unavailable")])
    cache = CachedResultSupplier(fetch, Mock(), clock=lambda: now, stale_value_behavior=StaleValueBehavior.ALLOW)
    assert cache.get() == "old"
    now = first.stale_time
    assert cache.get() == "old"
    now = expires
    with pytest.raises(CacheException):
        cache.get()
    with pytest.raises(ValueError):
        RefreshResult.from_expiration("expired", now, expires)
