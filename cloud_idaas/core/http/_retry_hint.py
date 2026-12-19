"""Process-local retry metadata. Never retain the response or its headers."""

import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional, TypeVar

_RETRY_STATUSES = frozenset((400, 408, 429, *range(500, 600)))
_DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_LONG_DAY = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_HTTP_DATE = re.compile(
    rf"(?:{_DAY}, [0-9]{{2}} {_MONTH} [0-9]{{4}} [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}} GMT"
    rf"|{_LONG_DAY}, [0-9]{{2}}-{_MONTH}-[0-9]{{2}} [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}} GMT"
    rf"|{_DAY} {_MONTH} (?: [0-9]|[0-9]{{2}}) [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}} [0-9]{{4}})"
)
# Retain millisecond precision and leave space for positive jitter.
_MAX_DEADLINE = 2**42
_T = TypeVar("_T", bound=BaseException)
_RFC850_YEAR = re.compile(r"(?<=-)[0-9]{2}(?= )")


@dataclass(frozen=True)
class RetryHint:
    status: int
    origin: str
    received_at: float
    not_before: float
    delay_seconds: Optional[float] = None


@dataclass(frozen=True)
class CoolingDown:
    until: float
    # Only the server deadline can outlive the originating provider.
    server_until: float = 0.0


def retry_hint(status, headers, origin: str = "http", *, allow_any_status: bool = False) -> Optional[RetryHint]:
    if (
        not isinstance(status, int)
        or (not allow_any_status and status not in _RETRY_STATUSES)
        or not isinstance(headers, Mapping)
    ):
        return None
    wall, received = time.time(), time.monotonic()
    names = [key for key in headers if isinstance(key, str) and key.lower() == "retry-after"]
    if len(names) != 1:
        return None
    getlist = getattr(headers, "getlist", None)
    values = getlist(names[0]) if callable(getlist) else headers[names[0]]
    if isinstance(values, (tuple, list)):
        values = values[0] if len(values) == 1 else None
    if not isinstance(values, str) or len(values) > 128 or not values.isascii():
        return None
    value = values.strip(" \t")
    delay: float
    try:
        if value.isdecimal():
            delay = int(value)
        elif _HTTP_DATE.fullmatch(value):
            date = _parse_http_date(value, wall)
            delay = max(0.0, date.timestamp() - wall)
        else:
            return None
        deadline = received + delay
        if not 0 <= deadline <= _MAX_DEADLINE - 5:
            return None
        return RetryHint(status, origin, received, math.ceil(deadline * 1000) / 1000, float(delay))
    except (ValueError, OverflowError, OSError):
        return None


def _parse_http_date(value: str, wall: float) -> datetime:
    year_match = _RFC850_YEAR.search(value)
    if year_match is None:
        parsed = parsedate_to_datetime(value)
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    now = datetime.fromtimestamp(wall, timezone.utc)
    upper_year = now.year + 50
    suffix = int(year_match.group())
    year = upper_year - (upper_year - suffix) % 100
    start, end = year_match.span()
    parsed = parsedate_to_datetime(f"{value[:start]}{year:04d}{value[end:]}")
    if (parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second) > (
        upper_year,
        now.month,
        now.day,
        now.hour,
        now.minute,
        now.second,
    ):
        parsed = parsed.replace(year=year - 100)
    return parsed


def attach_retry_hint(error: _T, hint: Optional[RetryHint]) -> _T:
    if type(hint) is RetryHint and type(getattr(error, "_retry_hint", None)) is not RetryHint:
        vars(error)["_retry_hint"] = hint
    return error


def copy_retry_metadata(source: object, target: _T) -> _T:
    attach_retry_hint(target, getattr(source, "_retry_hint", None))
    raw_retry_after = getattr(source, "_retry_after", None)
    if (
        isinstance(raw_retry_after, (int, float))
        and not isinstance(raw_retry_after, bool)
        and math.isfinite(raw_retry_after)
        and raw_retry_after >= 0
    ):
        vars(target)["_retry_after"] = float(raw_retry_after)
    cooling = getattr(source, "_cooling_down", None)
    if type(cooling) is CoolingDown:
        attach_cooldown(target, cooling)
    if getattr(source, "_skip_credential_backoff", False) is True:
        vars(target)["_skip_credential_backoff"] = True
    if getattr(source, "_response_body_read_failed", False) is True:
        vars(target)["_response_body_read_failed"] = True
    if getattr(source, "_credential_source_delivery_blocked", False) is True:
        vars(target)["_credential_source_delivery_blocked"] = True
    return target


def skip_credential_backoff(error: _T) -> _T:
    vars(error)["_skip_credential_backoff"] = True
    return error


def attach_cooldown(error: BaseException, cooling: CoolingDown) -> None:
    vars(error)["_cooling_down"] = cooling
