"""
IDaaS Python SDK - Stale Value Behavior

This module provides an enum for stale value behavior strategy.
"""

from enum import Enum


class _StrEnum(Enum):
    """
    Base enum class that returns the value when converted to string.
    """

    def __str__(self) -> str:
        return str(self.value)


class StaleValueBehavior(_StrEnum):
    """Policy for a failed refresh once the cached value reaches its stale threshold."""

    STRICT = "STRICT"
    # Legacy generic caches can fall back to a value without an explicit expiry.
    ALLOW = "ALLOW"
    LENIENT = "LENIENT"
