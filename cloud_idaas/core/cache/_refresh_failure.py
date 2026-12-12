"""Immutable diagnostics for refresh results shared by several callers."""

from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, TypeVar

from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import (
    CacheException,
    ClientException,
    ConcurrentOperationException,
    ConfigException,
    CredentialException,
    HttpException,
    ServerException,
    _DeviceAuthorizationInteractionRequired,
)
from cloud_idaas.core.http._diagnostics import call_external
from cloud_idaas.core.http._retry_hint import CoolingDown, RetryHint, attach_cooldown, skip_credential_backoff
from cloud_idaas.core.http._transport_errors import _TransportException

_FAILURE_TYPES = (
    CancelledError,
    _DeviceAuthorizationInteractionRequired,
    ConfigException,
    ConcurrentOperationException,
    _TransportException,
    ClientException,
    ServerException,
    CredentialException,
    CacheException,
    HttpException,
)
_OAUTH_DENIAL_CODES = frozenset(
    {
        "access_denied",
        "insufficient_scope",
        "invalid_client",
        "invalid_application_federated_credential_name",
        "invalid_client_assertion",
        "invalid_client_assertion_type",
        "invalid_client_credential",
        "invalid_federated_credential_provider",
        "invalid_grant",
        "invalid_scope",
        "invalid_target",
        "invalid_token",
        "operation_denied_by_license",
        "unauthorized_client",
    }
)
_OAUTH_NOT_FOUND_CODES = frozenset({"application_federated_credential_not_found", "scope_not_found"})
_PAM_ROLE_DENIALS = frozenset(
    {
        (400, "cloud_account_role_not_enabled"),
        (404, "cloud_account_role_not_found"),
    }
)
T = TypeVar("T")


class CacheDeadlineError(CacheException):
    """A hard deadline and the cache clock cannot be compared."""


def refresh_configuration_error(message: str) -> ValueError:
    """Preserve existing validation errors while allowing immediate correction."""
    return skip_credential_backoff(ValueError(message))


@dataclass(frozen=True)
class RefreshFailure:
    kind: type
    code: object
    message: Optional[str]
    status: Optional[int]
    request_id: Optional[str]
    hint: Optional[RetryHint]
    cooling: Optional[CoolingDown]
    expired: bool
    skip_backoff: bool
    cause: Optional["RefreshFailure"]
    cached_value_deadline: Optional[datetime] = None
    expired_fallback: bool = False
    rejected_cached_value: bool = False
    from_credential_source: bool = False
    source_delivery_blocked: bool = False
    response_body_read_failed: bool = False

    @classmethod
    def from_error(cls, error: Exception) -> "RefreshFailure":
        def fail():
            raise error

        try:
            call_external(fail, origin="refresh")
        except Exception as safe:
            return cls._capture(safe, rejected_cached_value=getattr(error, "_rejected_cached_value", False) is True)
        raise AssertionError("A failed refresh must have an exception")

    @classmethod
    def _capture(cls, safe: Exception, depth: int = 0, *, rejected_cached_value: bool = False) -> "RefreshFailure":
        cause = getattr(safe, "cause", None)
        kind = next((kind for kind in _FAILURE_TYPES if isinstance(safe, kind)), CredentialException)
        return cls(
            kind,
            getattr(safe, "error_code", None),
            getattr(safe, "error_message", getattr(safe, "message", None)),
            getattr(safe, "status_code", None),
            getattr(safe, "request_id", None),
            getattr(safe, "_retry_hint", None),
            getattr(safe, "_cooling_down", None),
            getattr(safe, "cached_credential_expired", False),
            getattr(safe, "_skip_credential_backoff", False) is True,
            cls._capture(cause, depth + 1) if isinstance(cause, Exception) and depth < 4 else None,
            rejected_cached_value=rejected_cached_value,
            from_credential_source=getattr(safe, "_credential_source_failure", False) is True,
            source_delivery_blocked=getattr(safe, "_credential_source_delivery_blocked", False) is True,
            response_body_read_failed=getattr(safe, "_response_body_read_failed", False) is True,
        )

    @property
    def is_denial(self) -> bool:
        if self.status in (401, 403):
            return True
        if self.kind is ClientException and isinstance(self.code, str):
            if (self.status, self.code) in _PAM_ROLE_DENIALS:
                return True
            if self.status in (None, 400) and self.code in _OAUTH_DENIAL_CODES:
                return True
            if self.status in (None, 404) and self.code in _OAUTH_NOT_FOUND_CODES:
                return True
        return self.cause is not None and self.cause.is_denial

    @property
    def requires_interaction(self) -> bool:
        return self.kind is _DeviceAuthorizationInteractionRequired

    @property
    def invalidates_cached_value(self) -> bool:
        return self.rejected_cached_value or (
            not self.from_credential_source and (self.requires_interaction or self.is_denial)
        )

    @property
    def blocks_delivery(self) -> bool:
        return self.rejected_cached_value or self.requires_interaction or self.is_denial or self.source_delivery_blocked

    @property
    def use_backoff(self) -> bool:
        if self.kind in (
            CancelledError,
            _DeviceAuthorizationInteractionRequired,
            ConfigException,
            ConcurrentOperationException,
        ):
            return False
        if (
            self.skip_backoff
            or self.is_denial
            or self.code
            in (
                "CredentialProviderClosed",
                ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD.value,
                ErrorCode.TLS_ERROR.value,
                ErrorCode.TLS_ERROR,
            )
        ):
            return False
        return self.cause is None or self.cause.use_backoff

    @property
    def retry_hint(self) -> Optional[RetryHint]:
        if self.hint is not None:
            return self.hint
        return self.cause.retry_hint if self.cause is not None else None

    def to_error(self):
        cause = self.cause.to_error() if self.cause else None
        if self.kind in (_TransportException, ClientException, ServerException):
            error = self.kind(self.code, self.message, self.request_id, self.status)
        elif self.kind is HttpException:
            error = HttpException(self.message, cause)
        elif self.kind in (CancelledError, _DeviceAuthorizationInteractionRequired):
            error = self.kind()
        elif self.kind in (ConfigException, ConcurrentOperationException):
            error = self.kind(self.code, self.message)
        else:
            error = self.kind(self.code, self.message, cause)
            error.request_id = self.request_id
            error.status_code = self.status
            if self.kind is CacheException:
                error.cached_credential_expired = self.expired
        self._attach_diagnostics(error)
        error.__cause__ = cause
        return error

    def _attach_diagnostics(self, error: Exception) -> None:
        if self.hint is not None:
            vars(error)["_retry_hint"] = self.hint
        if self.cooling is not None:
            attach_cooldown(error, self.cooling)
        if self.skip_backoff or self.kind is CancelledError:
            skip_credential_backoff(error)
        if self.rejected_cached_value or self.source_delivery_blocked:
            vars(error)["_credential_source_delivery_blocked"] = True
        if self.response_body_read_failed:
            vars(error)["_response_body_read_failed"] = True


class _FallbackRefreshResult(RefreshResult[T]):
    def __init__(self, result: RefreshResult[T], failure: RefreshFailure) -> None:
        super().__init__(result.value, result.stale_time, result.prefetch_time, result.expires_at)
        self.failure = failure
