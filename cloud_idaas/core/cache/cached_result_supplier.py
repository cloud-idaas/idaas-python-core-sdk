"""
IDaaS Python SDK - Cached Result Supplier

This module provides a time-based caching mechanism, including expiration checking,
prefetching strategy and other features.
"""

import logging
import random
import threading
import time
from concurrent.futures import Future, wait
from datetime import datetime, timedelta, timezone
from typing import Callable, Generic, Optional, TypeVar

from cloud_idaas.core.cache._refresh_coordinator import RefreshCoordinator, _notify_refresh
from cloud_idaas.core.cache._refresh_failure import CacheDeadlineError, RefreshFailure
from cloud_idaas.core.cache.prefetch_strategy import PrefetchStrategy
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.cache.stale_value_behavior import StaleValueBehavior
from cloud_idaas.core.cache.strategy.one_caller_blocks_prefetch_strategy import OneCallerBlocksPrefetchStrategy
from cloud_idaas.core.exceptions import (
    CacheException,
    ConcurrentOperationException,
    HttpException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http._retry_hint import copy_retry_metadata

T = TypeVar("T")
_Source = TypeVar("_Source")

# Default maximum blocking refresh wait time
BLOCKING_REFRESH_MAX_WAIT = timedelta(seconds=5)

# Jitter range
JITTER_RANGE = timedelta(minutes=5)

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
        self._flight: Optional[Future[None]] = None
        self._flight_owner: Optional[int] = None
        self._prefetch_handled_value: Optional[RefreshResult[T]] = None
        self._closed = threading.Event()
        self._refresh_coordinator: Optional[RefreshCoordinator[T]] = None

    def _enable_failure_backoff(self) -> None:
        """Enable cooldown during SDK provider construction, before the first read."""
        self._refresh_coordinator = RefreshCoordinator(self, lambda: _monotonic(), logger)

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
        if refresh_result is None:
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
        if self._refresh_coordinator is not None and self._refresh_coordinator.is_cooling():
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
                refreshed_value = self._value_supplier()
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
        return RefreshResult(refreshed_value.value, stale_time, prefetch_time, expires_at)

    def _publish(self, result: RefreshResult[T]) -> None:
        with self._state_lock:
            self._ensure_open()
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

        jitter_amount = abs(random.random() * jitter_seconds)
        return time - timedelta(seconds=jitter_amount)
