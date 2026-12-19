"""
IDaaS Python SDK - Cached Result Supplier

This module provides a time-based caching mechanism, including expiration checking,
prefetching strategy and other features.
"""

import logging
import math
import random
import threading
import time
from asyncio import CancelledError as AsyncCancelledError
from concurrent.futures import CancelledError, Future, wait
from datetime import datetime, timedelta, timezone
from typing import Callable, Generic, Optional, TypeVar

from cloud_idaas.core.cache._refresh_coordinator import RefreshCoordinator, _notify_refresh
from cloud_idaas.core.cache._refresh_failure import CacheDeadlineError, RefreshFailure
from cloud_idaas.core.cache.prefetch_strategy import PrefetchStrategy
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.cache.stale_value_behavior import StaleValueBehavior
from cloud_idaas.core.cache.strategy.one_caller_blocks_prefetch_strategy import OneCallerBlocksPrefetchStrategy
from cloud_idaas.core.error_classifier import extract_retry_after_seconds, is_throttling_error
from cloud_idaas.core.exceptions import (
    CacheException,
    ConcurrentOperationException,
    HttpException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http._retry_hint import CoolingDown, copy_retry_metadata

T = TypeVar("T")
_Source = TypeVar("_Source")

# Default maximum blocking refresh wait time
BLOCKING_REFRESH_MAX_WAIT = timedelta(seconds=5)

# Jitter range
JITTER_RANGE = timedelta(minutes=5)

_COLD_START_THROTTLE_BASES: tuple[float, ...] = (0.3, 0.6, 1.1)
_COLD_START_MAX_WAIT_SECONDS = 2.0
_STS_RETRY_WINDOW_SECONDS = 3.5
_BUILTIN_SLEEP = time.sleep

logger = logging.getLogger(__name__)


def _get_current_time() -> datetime:
    """Get current UTC time."""
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


class CachedResultSupplier(Generic[T]):
    """
    CachedResultSupplier is the core class of the caching mechanism.
    It provides a time-based caching mechanism, including expiration checking,
    prefetching strategy and other features.

    Type Parameters:
        T: The type of the cached value
    """

    def __init__(
        self,
        value_supplier: Callable[[], RefreshResult[T]],
        prefetch_strategy: Optional[PrefetchStrategy] = None,
        clock: Optional[Callable[[], datetime]] = None,
        stale_value_behavior: StaleValueBehavior = StaleValueBehavior.ALLOW,
        *,
        share_refresh: bool = False,
        shared_refresh_wait: Optional[timedelta] = None,
        cold_start_throttling_retry: bool = False,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ):
        """
        Initialize the CachedResultSupplier.

        Args:
            value_supplier: Value supplier, used to retrieve new values.
            prefetch_strategy: Defaults to single-caller prefetch for results with a hard deadline.
            clock: Clock source, pluggable for easier testing (defaults to UTC time).
            stale_value_behavior: Stale value behavior strategy.
            share_refresh: Join an in-flight refresh, including its failure.
            shared_refresh_wait: Enable sharing and limit how long a caller waits for another refresh.
            cold_start_throttling_retry: Enable bounded singleflight retry when cold/expired and throttled.
            sleeper: Optional sleep callback (in seconds) for deterministic retry testing.
            random_source: Optional unit random generator in [0.0, 1.0) for deterministic jitter testing.
        """
        self._value_supplier = value_supplier
        self._prefetch_strategy = prefetch_strategy
        self._expiration_prefetch_strategy = (
            prefetch_strategy if prefetch_strategy is not None else OneCallerBlocksPrefetchStrategy()
        )
        self._clock = clock or _get_current_time
        self._stale_value_behavior = stale_value_behavior
        self._cached_value: Optional[RefreshResult[T]] = None
        self._refresh_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._share_refresh = share_refresh or shared_refresh_wait is not None
        self._shared_refresh_wait = shared_refresh_wait
        self._cold_start_throttling_retry = bool(cold_start_throttling_retry)
        self._sleeper = sleeper
        self._random_source = random_source
        self._flight: Optional[Future[None]] = None
        self._flight_owner: Optional[int] = None
        self._prefetch_handled_value: Optional[RefreshResult[T]] = None
        self._closed = threading.Event()
        self._refresh_coordinator: Optional[RefreshCoordinator[T]] = None

    def _enable_failure_backoff(
        self,
        *,
        cold_start_throttling_retry: Optional[bool] = None,
        sleeper: Optional[Callable[[float], None]] = None,
        random_source: Optional[Callable[[], float]] = None,
    ) -> None:
        """Enable cooldown during SDK provider construction, before the first read."""
        if cold_start_throttling_retry is not None:
            self._cold_start_throttling_retry = bool(cold_start_throttling_retry)
        if sleeper is not None:
            self._sleeper = sleeper
        if random_source is not None:
            self._random_source = random_source
        if self._refresh_coordinator is None:
            self._refresh_coordinator = RefreshCoordinator(self, lambda: _monotonic(), logger)

    def _sample_random(self) -> float:
        raw = self._random_source() if self._random_source is not None else random.random()
        if type(raw) not in (int, float) or not math.isfinite(raw) or raw < 0.0:
            return 0.0
        return 1.0 if raw > 1.0 else float(raw)

    def _sleep_for_retry(self, delay: float) -> None:
        self._ensure_open()
        if self._sleeper is not None:
            self._sleeper(delay)
        elif time.sleep is not _BUILTIN_SLEEP:
            time.sleep(delay)
        else:
            self._closed.wait(delay)
        self._ensure_open()

    def _may_reuse_after_failure(self, current: Optional[RefreshResult[T]], now: Optional[datetime] = None) -> bool:
        if current is None or self._stale_value_behavior == StaleValueBehavior.STRICT:
            return False
        if self._stale_value_behavior == StaleValueBehavior.LENIENT and current.expires_at is None:
            return False
        return not self._is_expired(current, now)

    def _fetch_value(self) -> RefreshResult[T]:
        current = self._cached_value
        has_unexpired_cache = current is not None and not self._is_expired(current)
        if not self._cold_start_throttling_retry or has_unexpired_cache:
            return self._value_supplier()
        retry_deadline = _monotonic() + _STS_RETRY_WINDOW_SECONDS
        total_slept = 0.0
        for attempt in range(len(_COLD_START_THROTTLE_BASES) + 1):
            self._ensure_open()
            try:
                return self._value_supplier()
            except (AsyncCancelledError, CancelledError, CacheDeadlineError):
                raise
            except Exception as exc:
                if attempt >= len(_COLD_START_THROTTLE_BASES) or not is_throttling_error(exc):
                    raise
                base = _COLD_START_THROTTLE_BASES[attempt]
                local_delay = 0.5 * base + 0.5 * base * self._sample_random()
                started = _monotonic()
                cooling = getattr(exc, "_cooling_down", None)
                # The source already combined its local and server deadlines. Never
                # restart the original Retry-After when replaying a cached failure.
                minimum = (
                    cooling.until - started if type(cooling) is CoolingDown else extract_retry_after_seconds(exc) or 0.0
                )
                delay = max(local_delay, minimum)
                if total_slept + delay > _COLD_START_MAX_WAIT_SECONDS or started + delay >= retry_deadline:
                    raise
                self._sleep_for_retry(delay)
                woke = _monotonic()
                total_slept += max(delay, woke - started)
                # Oversleep consumes future backoffs, but only the deadline can veto this scheduled retry here.
                if woke >= retry_deadline or (type(cooling) is CoolingDown and woke < cooling.until):
                    raise
        raise AssertionError("Unreachable cold-start throttling retry loop exit")

    def _replace_refresh_source(self, update: Callable[[], bool], *, discard_value: bool = False) -> None:
        """Atomically update the provider's source reference and retire its previous refresh."""
        with self._state_lock:
            changed = update()
            coordinator = self._refresh_coordinator
            if not changed or coordinator is None:
                return
            retired_values = (self._cached_value, self._prefetch_handled_value)
            if discard_value or coordinator.delivery_failure is not None:
                self._cached_value = None
            self._prefetch_handled_value = None
            pending = coordinator.detach()
        if pending is not None:
            _notify_refresh(pending, None)
        # A legacy refresh hook may supply a value with its own finalizer.
        del retired_values

    def _replace_refresh_identity(self, update: Callable[[], bool]) -> None:
        """Retire a changed identity, including credentials issued to the old identity."""
        self._replace_refresh_source(update, discard_value=True)

    def _snapshot_refresh_source(self, read: Callable[[], _Source]) -> _Source:
        """Capture the source reference for the active generation without calling it under lock."""
        with self._state_lock:
            self._ensure_open()
            if self._refresh_coordinator is not None:
                self._refresh_coordinator.ensure_current_source()
            return read()

    def close(self) -> None:
        """Close this cache, discard its value, and stop its prefetch strategy."""
        with self._state_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            self._cached_value = None
            self._prefetch_handled_value = None
            pending = self._refresh_coordinator.detach() if self._refresh_coordinator is not None else None
            if self._flight is not None and not self._flight.done():
                self._flight.set_exception(CacheException("CredentialProviderClosed", "Credential provider is closed"))
        if pending is not None:
            _notify_refresh(pending, None)
        if self._prefetch_strategy is not None:
            self._prefetch_strategy.close()
        else:
            self._expiration_prefetch_strategy.close()

    def _ensure_open(self) -> None:
        if self._closed.is_set():
            raise CacheException("CredentialProviderClosed", "Credential provider is closed")

    def _try_fast_return_during_cooldown(self) -> Optional[RefreshResult[T]]:
        coordinator = self._refresh_coordinator
        if coordinator is None or coordinator._flight is not None or not coordinator.is_cooling():
            return None
        candidate = self._cached_value
        if candidate is None or candidate._revoked() or coordinator.delivery_failure is not None:
            return None
        if not self._cache_is_stale(candidate) or self._may_reuse_after_failure(candidate):
            if not self._is_expired(candidate) and not self._closed.is_set() and self._cached_value is candidate:
                return candidate
        return None

    def get(self) -> T:
        """
        Get cached value.

        Returns:
            The cached value.

        Raises:
            ConcurrentOperationException: If concurrent operation fails.
            CacheException: If cache refresh fails in strict mode.
        """
        self._ensure_open()
        fast_cached = self._try_fast_return_during_cooldown()
        if fast_cached is not None:
            self._ensure_open()
            if not self._is_expired(fast_cached) and not fast_cached._revoked():
                return fast_cached.value

        local_cached_value, failure = self._delivery_state()

        # Check if cache has expired
        if failure is not None or self._cache_is_stale(local_cached_value):
            self._refresh_cache()
            local_cached_value = self._read_deliverable_value()

        # Confirm
        if local_cached_value is None:
            raise ConcurrentOperationException()

        # Prefetch never moves the waiting/expiration boundary.
        if self._should_initiate_cache_prefetch(local_cached_value) and not self._cache_is_stale(local_cached_value):
            strategy = (
                self._expiration_prefetch_strategy
                if local_cached_value.expires_at is not None
                else self._prefetch_strategy
            )
            if strategy is not None:
                prefetched = local_cached_value
                strategy.prefetch(lambda: self._refresh_cache(prefetched))

        local_cached_value = self._read_deliverable_value()
        if self._is_expired(local_cached_value):
            self._refresh_cache()
            local_cached_value = self._read_deliverable_value()
        if local_cached_value is None or self._is_expired(local_cached_value):
            raise CacheException("ExpiredCredential", "No valid credential available at delivery")
        self._ensure_open()
        if local_cached_value._revoked():
            raise CacheException("AuthorizationChanged", "Credential authorization has changed")
        return local_cached_value.value

    def _delivery_state(self) -> tuple[Optional[RefreshResult[T]], Optional[RefreshFailure]]:
        coordinator = self._refresh_coordinator
        if coordinator is None:
            return self._cached_value, None
        with self._state_lock:
            self._ensure_open()
            return self._cached_value, coordinator.delivery_failure

    def _read_deliverable_value(self) -> Optional[RefreshResult[T]]:
        value, failure = self._delivery_state()
        if failure is not None:
            self._deliver_failure(failure, None)
        return value

    def _is_expired(self, result: Optional[RefreshResult[T]], now: Optional[datetime] = None) -> bool:
        return result is not None and result.expires_at is not None and self._reached_deadline(result.expires_at, now)

    def _is_earlier_deadline(self, candidate: datetime, reference: datetime) -> bool:
        candidate_naive = candidate.utcoffset() is None
        if candidate_naive != (reference.utcoffset() is None):
            raise CacheDeadlineError(error_message="Credential deadline and cache clock must use compatible timezones")
        if candidate_naive:
            return candidate < reference
        return candidate.astimezone(timezone.utc) < reference.astimezone(timezone.utc)

    def _reached_deadline(self, deadline: datetime, now: Optional[datetime] = None) -> bool:
        now = self._clock() if now is None else now
        clock_is_naive = now.utcoffset() is None
        if clock_is_naive != (deadline.utcoffset() is None):
            raise CacheDeadlineError(error_message="Credential deadline and cache clock must use compatible timezones")
        if clock_is_naive:
            return now >= deadline
        return now.astimezone(timezone.utc) >= deadline.astimezone(timezone.utc)

    def _cache_is_stale(self, refresh_result: Optional[RefreshResult[T]], now: Optional[datetime] = None) -> bool:
        """
        Check if cache has expired.

        Args:
            refresh_result: The cache result.

        Returns:
            True if expired, otherwise False.
        """
        if refresh_result is None or refresh_result._revoked():
            return True
        stale_time = refresh_result.stale_time
        return self._is_expired(refresh_result, now) or (
            stale_time is not None and self._reached_deadline(stale_time, now)
        )

    def _should_initiate_cache_prefetch(self, refresh_result: Optional[RefreshResult[T]]) -> bool:
        """
        Check if cache prefetching should be initiated.

        Args:
            refresh_result: The cache result.

        Returns:
            True if prefetching should be initiated, otherwise False.
        """
        if refresh_result is None or refresh_result is self._prefetch_handled_value:
            return False
        coordinator = self._refresh_coordinator
        if coordinator is not None and (coordinator.is_cooling() or coordinator.prefetch_deferred()):
            return False
        prefetch_time = refresh_result.prefetch_time
        return prefetch_time is not None and self._reached_deadline(prefetch_time)

    def _refresh_cache(self, prefetched: Optional[RefreshResult[T]] = None) -> None:
        """Refresh cache."""
        if self._refresh_coordinator is not None:
            return self._refresh_coordinator.refresh(prefetched)
        if not self._share_refresh:
            return self._refresh_locked(prefetched)
        return self._refresh_shared(prefetched)

    def _refresh_shared(self, prefetched: Optional[RefreshResult[T]]) -> None:
        with self._state_lock:
            self._ensure_open()
            flight = self._flight
            leader = flight is None
            if flight is None:
                flight = self._flight = Future()
                self._flight_owner = threading.get_ident()
            elif self._flight_owner == threading.get_ident():
                raise ConcurrentOperationException(
                    "RecursiveRefresh", "Credential refresh re-entered the same provider"
                )
        if not leader:
            timeout = self._shared_refresh_wait.total_seconds() if self._shared_refresh_wait is not None else None
            if wait([flight], timeout=timeout).done:
                flight.result()
            else:
                self._ensure_open()
                self._handle_fetch_failure(
                    ConcurrentOperationException("RefreshTimeout", "Credential refresh timed out")
                )
            return
        try:
            self._refresh_locked(prefetched)
        except BaseException as exc:
            with self._state_lock:
                if not flight.done():
                    flight.set_exception(exc)
                self._flight = None
                self._flight_owner = None
            raise
        else:
            with self._state_lock:
                if not flight.done():
                    flight.set_result(None)
                self._flight = None
                self._flight_owner = None

    def _deliver_failure(self, failure: RefreshFailure, prefetched: Optional[RefreshResult[T]]) -> None:
        cause = failure.to_error()
        current = self._cached_value
        if failure.requires_interaction:
            raise cause
        deadline = failure.cached_value_deadline
        if failure.blocks_delivery or (current is None and deadline is not None):
            expired = deadline is not None and self._reached_deadline(deadline)
            self._raise_refresh_failure(cause, expired)
        if failure.expired_fallback and (current is None or self._is_expired(current)):
            self._raise_refresh_failure(cause, expired=True)
        synchronous = isinstance(self._expiration_prefetch_strategy, OneCallerBlocksPrefetchStrategy)
        if (
            prefetched is not None
            and prefetched.expires_at is not None
            and (prefetched._proportional_refresh or synchronous)
            and not self._cache_is_stale(current)
        ):
            logger.info("Credential prefetch used cached value", extra={"event": "credential_refresh_fallback"})
            return
        self._handle_fetch_failure(cause, log_refresh_failure=False)

    def _refresh_locked(self, prefetched: Optional[RefreshResult[T]]) -> None:
        self._ensure_open()
        lock_acquired = False
        observed = self._cached_value
        try:
            # Try to acquire the lock, waiting up to specified time
            lock_acquired = self._refresh_lock.acquire(timeout=BLOCKING_REFRESH_MAX_WAIT.total_seconds())
            if not lock_acquired:
                self._handle_fetch_failure(
                    ConcurrentOperationException("RefreshTimeout", "Credential refresh timed out")
                )
                return

            # Double-check if refresh is still needed
            if prefetched is not None and self._cached_value is not prefetched:
                return
            if (
                self._cached_value is not None
                and self._cached_value is not observed
                and not self._is_expired(self._cached_value)
            ):
                return
            if not self._cache_is_stale(self._cached_value) and not (
                prefetched is not None and self._should_initiate_cache_prefetch(self._cached_value)
            ):
                return

            # Execute the actual refresh logic
            fetch_failure = None
            try:
                self._ensure_open()
                refreshed_value = self._fetch_value()
                self._ensure_open()
                # Apply jitter
                self._handle_fetched_success(refreshed_value)
            except CacheDeadlineError:
                raise
            except Exception as e:
                self._ensure_open()
                if self._retain_prefetched_value(prefetched):
                    return
                # Handle refresh failure
                fetch_failure = e
            if fetch_failure is not None:
                self._handle_fetch_failure(fetch_failure)
        finally:
            if lock_acquired:
                self._refresh_lock.release()

    def _retain_prefetched_value(self, prefetched: Optional[RefreshResult[T]]) -> bool:
        if prefetched is None:
            return False
        with self._state_lock:
            self._ensure_open()
            self._prefetch_handled_value = self._cached_value
        synchronous = isinstance(self._expiration_prefetch_strategy, OneCallerBlocksPrefetchStrategy)
        if (
            prefetched.expires_at is not None
            and (prefetched._proportional_refresh or synchronous)
            and not self._cache_is_stale(self._cached_value)
        ):
            logger.info(
                "Credential prefetch failed, using the current value", extra={"event": "credential_refresh_fallback"}
            )
            return True
        return False

    def _handle_fetched_success(self, refreshed_value: RefreshResult[T]) -> None:
        """
        Handle the newly fetched value.

        Args:
            refreshed_value: The newly fetched value.
        """
        self._publish(self._prepare_fetched(refreshed_value))

    def _prepare_fetched(self, refreshed_value: RefreshResult[T]) -> RefreshResult[T]:
        if refreshed_value is None or self._is_expired(refreshed_value):
            raise CacheException("ExpiredCredential", "Supplier returned an expired credential")
        if refreshed_value._proportional_refresh:
            return refreshed_value
        stale_time = refreshed_value.stale_time
        prefetch_time = refreshed_value.prefetch_time

        expires_at = refreshed_value.expires_at
        if stale_time is not None:
            if expires_at is not None:
                stale_time = min(stale_time, expires_at)
            stale_time = self._jitter_time(stale_time, lower_bound=prefetch_time)
        else:
            stale_time = expires_at
        if prefetch_time is not None:
            prefetch_time = self._jitter_time(prefetch_time)
        if prefetch_time is not None and stale_time is not None:
            prefetch_time = min(prefetch_time, stale_time)

        # Update cached value
        prepared = RefreshResult(refreshed_value.value, stale_time, prefetch_time, expires_at)
        prepared._retained_rotation = refreshed_value._retained_rotation
        prepared._revocation = refreshed_value._revocation
        prepared._on_commit = refreshed_value._on_commit
        return prepared

    def _publish(self, result: RefreshResult[T]) -> None:
        now = self._clock()
        if self._is_expired(result, now):
            raise CacheException("ExpiredCredential", "Supplier returned an expired credential")
        with self._state_lock:
            self._ensure_open()
            existing = self._cached_value
            if (
                existing is not None
                and not self._is_expired(existing, now)
                and existing.expires_at is not None
                and result.expires_at is not None
                and self._is_earlier_deadline(result.expires_at, existing.expires_at)
            ):
                if existing.prefetch_time is not None and self._reached_deadline(existing.prefetch_time, now):
                    self._prefetch_handled_value = existing
                return
            self._cached_value = result
            self._prefetch_handled_value = None
        logger.info("Credential cache refreshed", extra={"event": "credential_refresh_succeeded"})

    def _handle_fetch_failure(self, exception: Exception, *, log_refresh_failure: bool = True) -> None:
        """
        Handle failure when fetching value.

        Args:
            exception: The exception that occurred.

        Raises:
            CacheException: If a required refresh fails and no fallback is allowed.
        """
        current = self._cached_value
        expired = self._is_expired(current)
        if (
            self._stale_value_behavior == StaleValueBehavior.STRICT
            or current is None
            or current._revoked()
            or expired
            or (self._stale_value_behavior == StaleValueBehavior.LENIENT and current.expires_at is None)
        ):
            if log_refresh_failure:
                logger.warning("Failed to refresh cache", extra={"event": "credential_refresh_failed"})
            if isinstance(exception, _DeviceAuthorizationInteractionRequired):
                raise exception
            from cloud_idaas.core.http._diagnostics import call_external

            def failed():
                raise exception

            try:
                call_external(failed, origin="refresh")
            except Exception as safe:
                cause = safe
            self._raise_refresh_failure(cause, expired)

        logger.info("Failed to refresh cache, using the old value", extra={"event": "credential_refresh_fallback"})

    @staticmethod
    def _raise_refresh_failure(cause: Exception, expired: bool) -> None:
        cause.__traceback__ = None
        failure = CacheException(
            "ExpiredCredential" if expired else getattr(cause, "error_code", None),
            "Cached credential has expired" if expired else "Credential cache refresh failed",
            cause=cause,
        )
        diagnostic = cause.cause if isinstance(cause, HttpException) and cause.cause is not None else cause
        failure.request_id = getattr(diagnostic, "request_id", None)
        failure.status_code = getattr(diagnostic, "status_code", None)
        failure.cached_credential_expired = expired
        raise copy_retry_metadata(cause, failure) from cause

    def _jitter_time(self, time: datetime, *, lower_bound: Optional[datetime] = None) -> datetime:
        """
        Apply jitter to specified time.

        Args:
            time: Original time.

        Returns:
            Time advanced by jitter.
        """
        jitter_seconds = min(JITTER_RANGE.total_seconds(), max(0, (time - self._clock()).total_seconds()) / 10)
        if lower_bound is not None:
            # Leave a prefetch window even when the two requested thresholds are close.
            jitter_seconds = min(jitter_seconds, (time - lower_bound).total_seconds() / 2)
        if jitter_seconds <= 0:
            return time

        jitter_amount = abs(self._sample_random() * jitter_seconds)
        return time - timedelta(seconds=jitter_amount)
