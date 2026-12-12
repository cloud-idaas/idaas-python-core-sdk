"""Coordinate a refresh and its cooldown for one credential cache."""

import logging
import random
import threading
from asyncio import CancelledError as AsyncCancelledError
from concurrent.futures import CancelledError, Future, InvalidStateError, wait
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Generic, Optional, TypeVar

from cloud_idaas.core.cache._refresh_failure import CacheDeadlineError, RefreshFailure, _FallbackRefreshResult
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.exceptions import (
    CacheException,
    ConcurrentOperationException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http._retry_hint import CoolingDown

if TYPE_CHECKING:
    from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier

T = TypeVar("T")


def _notify_refresh(flight: Future, failure: Optional[RefreshFailure]) -> None:
    try:
        flight.set_result(failure)
    except InvalidStateError:
        # Close and the refresh owner can both notify this private flight.
        pass


class RefreshCoordinator(Generic[T]):
    def __init__(
        self, cache: "CachedResultSupplier[T]", monotonic: Callable[[], float], logger: logging.Logger
    ) -> None:
        self._cache = cache
        self._monotonic = monotonic
        self._logger = logger
        self._flight: Optional[Future[Optional[RefreshFailure]]] = None
        self._owner: Optional[int] = None
        self._failure: Optional[RefreshFailure] = None
        self._delivery_failure: Optional[RefreshFailure] = None
        self._invalidated_value_deadline: Optional[datetime] = None
        self._retry_at = 0.0
        self._failure_count = 0
        self._success_sequence = 0
        self._generation = 0
        self._running_flight: ContextVar[Optional[Future[Optional[RefreshFailure]]]] = ContextVar(
            "credential_refresh_flight", default=None
        )

    def is_cooling(self) -> bool:
        return self._monotonic() < self._retry_at

    def ensure_current_source(self) -> None:
        """Reject retired refreshes while the cache holds its state lock."""
        running = self._running_flight.get()
        if running is not None and running is not self._flight:
            raise ConcurrentOperationException("CredentialSourceChanged", "Credential source changed during refresh")

    @property
    def delivery_failure(self) -> Optional[RefreshFailure]:
        """Read the failure together with the cached value under the cache state lock."""
        return self._delivery_failure

    def detach(self) -> Optional[Future[Optional[RefreshFailure]]]:
        """Retire the active flight while the cache holds its state lock."""
        flight = self._flight
        self._flight = None
        self._owner = None
        self._failure = None
        self._delivery_failure = None
        self._invalidated_value_deadline = None
        self._retry_at = 0.0
        self._failure_count = 0
        self._generation += 1
        return flight

    def refresh(self, prefetched: Optional[RefreshResult[T]]) -> None:
        while not self._refresh_current_generation(prefetched):
            # A caller waiting on a replaced source joins the current generation.
            pass

    def _refresh_current_generation(self, prefetched: Optional[RefreshResult[T]]) -> bool:
        observed = self._success_sequence
        now = self._cache._clock()
        with self._cache._state_lock:
            self._cache._ensure_open()
            generation = self._generation
            current = self._cache._cached_value
            if prefetched is not None and current is not prefetched:
                return True
            if (
                self._delivery_failure is None
                and not self._cache._cache_is_stale(current, now)
                and (prefetched is None or self._success_sequence != observed)
            ):
                return True
            flight = self._flight
            if flight is not None and self._owner == threading.get_ident():
                raise ConcurrentOperationException(
                    "RecursiveRefresh", "Credential refresh re-entered the same provider"
                )
            if prefetched is not None and flight is not None:
                return True
            cooling = flight is None and self._monotonic() < self._retry_at
            failure = self._failure if cooling else None
            leader = flight is None and not cooling
            if leader:
                flight = self._flight = Future()
                self._owner = threading.get_ident()
        if cooling:
            self._logger.debug("Credential refresh is cooling down", extra={"event": "credential_refresh_cooldown"})
            if failure is not None:
                self._cache._deliver_failure(failure, prefetched)
            return True
        assert flight is not None
        failure, log_failure = self._run_refresh(flight) if leader else (self._wait_for_refresh(flight), False)
        with self._cache._state_lock:
            self._cache._ensure_open()
            if generation != self._generation:
                return False
        if failure is not None:
            self._deliver_refresh_failure(failure, prefetched, log_failure)
        return True

    def _deliver_refresh_failure(
        self, failure: RefreshFailure, prefetched: Optional[RefreshResult[T]], log_failure: bool
    ) -> None:
        level = logging.INFO
        try:
            self._cache._deliver_failure(failure, prefetched)
        except CacheDeadlineError:
            raise
        except (CacheException, _DeviceAuthorizationInteractionRequired):
            level = logging.WARNING
            raise
        finally:
            if log_failure:
                self._logger.log(level, "Credential refresh failed", extra={"event": "credential_refresh_failed"})

    def _wait_for_refresh(self, flight: Future[Optional[RefreshFailure]]) -> Optional[RefreshFailure]:
        timeout = (
            self._cache._shared_refresh_wait.total_seconds() if self._cache._shared_refresh_wait is not None else None
        )
        if wait([flight], timeout=timeout).done:
            return flight.result()
        self._cache._ensure_open()
        self._cache._handle_fetch_failure(
            ConcurrentOperationException("RefreshTimeout", "Credential refresh timed out"), log_refresh_failure=False
        )
        return None

    def _run_refresh(self, flight: Future[Optional[RefreshFailure]]) -> tuple[Optional[RefreshFailure], bool]:
        result = None
        failure = None
        interrupted = False
        running = self._running_flight.set(flight)
        try:
            self._cache._ensure_open()
            value = self._cache._value_supplier()
            if isinstance(value, _FallbackRefreshResult):
                failure = value.failure
            result = self._cache._prepare_fetched(value)
        except (AsyncCancelledError, CacheDeadlineError):
            # These conditions belong to this execution, not to the upstream retry budget.
            interrupted = True
            failure = RefreshFailure.from_error(
                ConcurrentOperationException("RefreshInterrupted", "Refresh interrupted")
            )
            raise
        except Exception as error:
            if failure is not None and isinstance(error, CacheException) and error.error_code == "ExpiredCredential":
                # The persisted credential expired before publication. Keep the upstream retry deadline.
                failure = replace(failure, expired_fallback=True)
            else:
                failure = RefreshFailure.from_error(error)
        except BaseException:
            interrupted = True
            failure = RefreshFailure.from_error(
                ConcurrentOperationException("RefreshInterrupted", "Refresh interrupted")
            )
            raise
        finally:
            self._running_flight.reset(running)
            failure, log_failure = self._finish_refresh(flight, result, failure, interrupted)
        return failure, log_failure

    def _finish_refresh(
        self,
        flight: Future[Optional[RefreshFailure]],
        result: Optional[RefreshResult[T]],
        failure: Optional[RefreshFailure],
        interrupted: bool,
    ) -> tuple[Optional[RefreshFailure], bool]:
        inherited = failure is not None and failure.cooling is not None
        with self._cache._state_lock:
            if self._flight is not flight or self._cache._closed.is_set():
                return failure, False
            if result is not None:
                self._cache._cached_value = result
                self._cache._prefetch_handled_value = None
                self._invalidated_value_deadline = None
            if failure is None and result is not None:
                self._success_sequence += 1
                self._failure_count = 0
                self._retry_at = 0
                self._failure = None
                self._delivery_failure = None
            elif failure is not None:
                failure = self._update_cache_after_failure(failure)
                failure = self._record_refresh_failure(failure)
                self._delivery_failure = failure if failure.blocks_delivery else None
        _notify_refresh(flight, failure)
        with self._cache._state_lock:
            if self._flight is flight:
                self._flight = None
                self._owner = None
        if inherited:
            self._logger.debug("Credential source is cooling down", extra={"event": "credential_refresh_cooldown"})
        elif failure is not None:
            if not interrupted:
                # Use the owner's delivery outcome to classify the event without reading the clock again.
                return failure, True
            self._logger.info("Credential refresh failed", extra={"event": "credential_refresh_failed"})
        elif result is not None:
            self._logger.info("Credential cache refreshed", extra={"event": "credential_refresh_succeeded"})
        return failure, False

    def _update_cache_after_failure(self, failure: RefreshFailure) -> RefreshFailure:
        previous = self._delivery_failure
        if (
            previous is not None
            and (previous.from_credential_source or previous.source_delivery_blocked)
            and not failure.blocks_delivery
            and (failure.from_credential_source or not failure.use_backoff)
        ):
            # A subsequent source failure or interruption does not restore delivery.
            failure = replace(failure, source_delivery_blocked=True)
        if failure.blocks_delivery:
            current = self._cache._cached_value
            if current is not None:
                failure = replace(failure, cached_value_deadline=current.expires_at)
            if failure.invalidates_cached_value:
                if current is not None:
                    self._invalidated_value_deadline = current.expires_at
                self._cache._cached_value = None
                self._cache._prefetch_handled_value = None
        elif not failure.use_backoff and failure.cooling is None and failure.kind is not CancelledError:
            self._cache._prefetch_handled_value = self._cache._cached_value
        if self._cache._cached_value is None and self._invalidated_value_deadline is not None:
            failure = replace(failure, cached_value_deadline=self._invalidated_value_deadline)
        return failure

    def _record_refresh_failure(self, failure: RefreshFailure) -> RefreshFailure:
        now = self._monotonic()
        if failure.cooling is not None:
            self._retry_at = max(self._retry_at, failure.cooling.until)
        elif failure.use_backoff:
            self._failure_count = min(self._failure_count + 1, 4)
            base = (5, 10, 20, 25)[self._failure_count - 1]
            self._retry_at = now + base * (1 + 0.2 * random.random())
            hint = failure.retry_hint
            if hint is not None and hint.not_before > self._retry_at:
                self._retry_at = hint.not_before + base * 0.2 * random.random()
        if self._retry_at > now:
            failure = replace(failure, cooling=CoolingDown(self._retry_at))
            self._failure = failure
        return failure
