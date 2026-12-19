"""Coordinate a refresh and its cooldown for one credential cache."""

import logging
import threading
from asyncio import CancelledError as AsyncCancelledError
from concurrent.futures import CancelledError, Future, InvalidStateError, wait
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Generic, Optional, TypeVar

from cloud_idaas.core.cache._refresh_failure import CacheDeadlineError, RefreshFailure, _FallbackRefreshResult
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.error_classifier import is_throttling_error
from cloud_idaas.core.exceptions import (
    CacheException,
    ConcurrentOperationException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http._retry_hint import CoolingDown

if TYPE_CHECKING:
    from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier

T = TypeVar("T")
_COOLDOWN_STEPS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 10.0)
_MAX_RETRY_AFTER_COOLDOWN = 60.0
_RETRY_HINT_STATUSES = frozenset((429, 503))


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
        self._server_retry_at = 0.0
        self._expiry_observed = False
        self._started_in_prefetch = False
        self._reset_retention()
        self._success_sequence = 0
        self._generation = 0
        self._running_flight: ContextVar[Optional[Future[Optional[RefreshFailure]]]] = ContextVar(
            "credential_refresh_flight", default=None
        )

    def is_cooling(self) -> bool:
        return self._monotonic() < self._retry_at

    def prefetch_deferred(self) -> bool:
        """Avoid scheduling unnecessary prefetch workers during a retention interval."""
        return self._retained_count > 0 and self._monotonic() < self._retained_until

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
        self._server_retry_at = 0.0
        self._expiry_observed = False
        self._reset_retention()
        self._generation += 1
        return flight

    def refresh(self, prefetched: Optional[RefreshResult[T]]) -> None:
        while not self._refresh_current_generation(prefetched):
            # A caller waiting on a replaced source joins the current generation.
            pass

    def _clear_pre_expiry_cooldown_if_expired(self, current: Optional[RefreshResult[T]], now: datetime) -> None:
        if self._flight is None and not self._expiry_observed and self._cache._is_expired(current, now):
            self._expiry_observed = True
            self._reset_retention()
            self._failure_count = 0
            self._retry_at = self._server_retry_at
            if self._failure is not None:
                self._failure = replace(self._failure, cooling=CoolingDown(self._retry_at, self._server_retry_at))

    def _reset_retention(self) -> None:
        self._retained_count = 0
        self._retained_until = 0.0
        self._retained_in_prefetch = False

    def _next_interval(self, count: int) -> float:
        base = _COOLDOWN_STEPS[count - 1]
        return base * (1.0 + 0.2 * self._cache._sample_random())

    def _retain_longer_value(self) -> None:
        count = min(self._retained_count + 1, len(_COOLDOWN_STEPS))
        until = self._monotonic() + self._next_interval(count)
        self._retained_count = count
        self._retained_until = until
        self._retained_in_prefetch = self._started_in_prefetch
        self._cache._prefetch_handled_value = None

    def _is_refresh_skipped(
        self,
        prefetched: Optional[RefreshResult[T]],
        current: Optional[RefreshResult[T]],
        now: datetime,
        observed: int,
    ) -> bool:
        if prefetched is not None and current is not prefetched:
            return True
        if self._delivery_failure is not None or current is None or current._revoked():
            return False
        stale = self._cache._cache_is_stale(current, now)
        if not stale and (prefetched is None or self._success_sequence != observed):
            return True
        # A prefetch interval cannot delay the first stale attempt. A subsequent
        # retained success starts a stale interval, with the same streak.
        return (
            self._retained_count > 0
            and not (stale and self._retained_in_prefetch)
            and not self._cache._is_expired(current, now)
            and self._monotonic() < self._retained_until
        )

    def _refresh_current_generation(self, prefetched: Optional[RefreshResult[T]]) -> bool:
        observed = self._success_sequence
        now = self._cache._clock()
        with self._cache._state_lock:
            self._cache._ensure_open()
            generation = self._generation
            current = self._cache._cached_value
            if self._is_refresh_skipped(prefetched, current, now, observed):
                return True
            flight = self._flight
            if flight is not None and self._owner == threading.get_ident():
                raise ConcurrentOperationException(
                    "RecursiveRefresh", "Credential refresh re-entered the same provider"
                )
            if prefetched is not None and flight is not None:
                return True
            self._clear_pre_expiry_cooldown_if_expired(current, now)
            cooling = flight is None and self._monotonic() < self._retry_at
            failure = self._failure if cooling else None
            leader = flight is None and not cooling
            if leader:
                self._started_in_prefetch = prefetched is not None and not self._cache._cache_is_stale(current, now)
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
            value = self._cache._fetch_value()
            if isinstance(value, _FallbackRefreshResult):
                failure = replace(value.failure, cached_value_deadline=value.expires_at)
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

    def _commit_result(self, result: RefreshResult[T], now_wall: datetime) -> None:
        existing = self._cache._cached_value
        if (
            existing is not None
            and self._delivery_failure is None
            and not existing._revoked()
            and not self._cache._is_expired(existing, now_wall)
            and existing.expires_at is not None
            and result.expires_at is not None
            and self._cache._is_earlier_deadline(result.expires_at, existing.expires_at)
        ):
            self._retain_longer_value()
            return
        # Do not expose the candidate if its provider cannot commit.
        if result._on_commit is not None:
            result._on_commit()
            result._on_commit = None
        if result._retained_rotation:
            # A HUMAN session must publish the rotated refresh token alongside
            # its retained assertion, without rescheduling the assertion.
            if existing is not None and existing.expires_at == result.expires_at:
                result._stale_time = existing.stale_time
                result._prefetch_time = existing.prefetch_time
            self._retain_longer_value()
        else:
            self._reset_retention()
        self._cache._cached_value = result
        self._cache._prefetch_handled_value = None
        self._invalidated_value_deadline = None

    def _validate_fetched_deadline(
        self,
        result: Optional[RefreshResult[T]],
        failure: Optional[RefreshFailure],
        now_wall: datetime,
    ) -> tuple[Optional[RefreshResult[T]], Optional[RefreshFailure]]:
        if result is not None and result._revoked():
            return None, RefreshFailure.from_error(CacheException("AuthorizationChanged", "Authorization changed"))
        if result is None or not self._cache._is_expired(result, now_wall):
            return result, failure
        if failure is not None:
            return None, replace(failure, expired_fallback=True)
        expired_error = CacheException("ExpiredCredential", "Supplier returned an expired credential")
        return None, RefreshFailure.from_error(expired_error)

    def _reset_failure_state(self) -> None:
        self._success_sequence += 1
        self._failure_count = 0
        self._retry_at = 0.0
        self._server_retry_at = 0.0
        self._expiry_observed = False
        self._failure = None
        self._delivery_failure = None

    def _finish_refresh(
        self,
        flight: Future[Optional[RefreshFailure]],
        result: Optional[RefreshResult[T]],
        failure: Optional[RefreshFailure],
        interrupted: bool,
    ) -> tuple[Optional[RefreshFailure], bool]:
        inherited = failure is not None and failure.cooling is not None
        try:
            failure = self._apply_refresh(flight, result, failure)
        except BaseException:
            # Preserve cancellation, deadline errors and unexpected exceptions for
            # the owner, but always release waiters with a detached failure.
            failure = RefreshFailure.from_error(
                ConcurrentOperationException("RefreshInterrupted", "Refresh interrupted")
            )
            raise
        finally:
            with self._cache._state_lock:
                if self._flight is flight:
                    self._flight = None
                    self._owner = None
            _notify_refresh(flight, failure)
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

    def _apply_refresh(
        self,
        flight: Future[Optional[RefreshFailure]],
        result: Optional[RefreshResult[T]],
        failure: Optional[RefreshFailure],
    ) -> Optional[RefreshFailure]:
        try:
            now_wall = self._cache._clock()
            result, failure = self._validate_fetched_deadline(result, failure, now_wall)
        except CacheDeadlineError:
            raise
        except Exception as error:
            result = None
            failure = RefreshFailure.from_error(error)

        with self._cache._state_lock:
            if self._flight is not flight or self._cache._closed.is_set():
                return failure
            if result is not None:
                try:
                    self._commit_result(result, now_wall)
                except CacheDeadlineError:
                    raise
                except Exception:
                    # Do not inspect a provider exception while holding the state lock.
                    failure = RefreshFailure.from_error(CacheException("CredentialCommitFailed", "Commit failed"))
            if failure is not None:
                return self._apply_failure(failure)
            self._reset_failure_state()
            return None

    def _apply_failure(self, failure: RefreshFailure) -> RefreshFailure:
        self._reset_retention()
        failure = self._update_cache_after_failure(failure)
        failure = self._record_refresh_failure(failure)
        self._delivery_failure = failure if failure.blocks_delivery else None
        return failure

    def _update_cache_after_failure(self, failure: RefreshFailure) -> RefreshFailure:
        if failure.expired_fallback and self._cache._cached_value is None:
            self._invalidated_value_deadline = failure.cached_value_deadline
        previous = self._delivery_failure
        if (
            previous is not None
            and previous.blocks_delivery
            and not failure.blocks_delivery
            and (
                previous.rejected_cached_value
                or previous.requires_interaction
                or failure.from_credential_source
                or not failure.use_backoff
            )
        ):
            # A subsequent failure while an interactive session is rejected does not restore delivery.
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

    @staticmethod
    def _eligible_retry_after(failure: RefreshFailure, now_mono: float) -> Optional[float]:
        hint = failure.retry_hint
        raw_delay: Optional[float]
        hint_status: Optional[int]
        if hint is not None:
            # not_before rounds up to milliseconds. Use the precise source delay
            # when available so a 2s header still fits the 2s STS sleep budget.
            deadline = hint.not_before if hint.delay_seconds is None else hint.received_at + hint.delay_seconds
            raw_delay = max(0.0, min(deadline, hint.received_at + _MAX_RETRY_AFTER_COOLDOWN) - now_mono)
            hint_status = hint.status
        else:
            raw_delay = failure.raw_retry_after
            hint_status = failure.status
        if raw_delay is None:
            return None
        if hint_status in _RETRY_HINT_STATUSES or failure.status in _RETRY_HINT_STATUSES:
            return raw_delay
        return raw_delay if is_throttling_error(failure.to_error()) else None

    def _record_refresh_failure(self, failure: RefreshFailure) -> RefreshFailure:
        now = self._monotonic()
        inherited = failure.cooling
        if inherited is not None:
            self._server_retry_at = inherited.server_until
            self._retry_at = inherited.until
        elif failure.use_backoff:
            hint = self._eligible_retry_after(failure, now)
            self._server_retry_at = now + min(hint or 0.0, _MAX_RETRY_AFTER_COOLDOWN)
        # STS consults the token's local deadline *inside* the retry loop. After the
        # flight, only the server limit is shared; each cache owns its local backoff.
        if failure.use_backoff and (
            inherited is None or (self._cache._cold_start_throttling_retry and is_throttling_error(failure.to_error()))
        ):
            self._retry_at = self._server_retry_at
            if self._cache._cached_value is not None or self._invalidated_value_deadline is not None:
                self._failure_count = min(self._failure_count + 1, len(_COOLDOWN_STEPS))
                local_wait = self._next_interval(self._failure_count)
                self._retry_at = max(now + local_wait, self._server_retry_at)
        if self._retry_at > now:
            failure = replace(failure, cooling=CoolingDown(self._retry_at, self._server_retry_at))
            self._failure = failure
        return failure
