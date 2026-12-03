"""
IDaaS Python SDK - Request Utility

This module provides utilities for handling HTTP requests.
"""

import hashlib
import random
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from cloud_idaas.core.exceptions import CredentialException, EncodingException


class RequestUtil:
    """
    Utility class for request operations.
    """

    _seq_id = 0
    _seq_lock = threading.Lock()

    @staticmethod
    def get_iso8601_time(date: datetime) -> str:
        """
        Format a datetime as ISO8601 UTC string.

        Args:
            date: The datetime to format.

        Returns:
            ISO8601 formatted string.
        """
        return date.strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def get_utc_date(date_str: str) -> datetime:
        """
        Parse an ISO8601 UTC string to datetime.

        Args:
            date_str: The date string to parse.

        Returns:
            Parsed datetime.

        Raises:
            CredentialException: If parsing fails.
        """
        try:
            return datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError as e:
            raise CredentialException(error_message=f"Failed to parse date: {e}") from e

    @staticmethod
    def get_pam_sts_expiration(vendor_expiration: str, envelope: dict) -> datetime:
        """Resolve the deadline for the Alibaba Cloud, AWS and Tencent Cloud PAM adapters.

        The vendor timestamp is required. The optional PAM expiry may shorten the
        vendor deadline, which remains the bound if the PAM expiry is omitted.
        """
        if not isinstance(vendor_expiration, str) or not vendor_expiration:
            raise CredentialException(error_message="Missing or invalid vendor STS expiration")
        vendor = RequestUtil.get_utc_date(vendor_expiration)
        seconds = envelope.get("accessCredentialExpiresAt")
        if seconds is None:
            return vendor
        if isinstance(seconds, bool) or not isinstance(seconds, (int, Decimal)):
            raise CredentialException(error_message="Invalid PAM credential expiration")
        # Reject malformed or unrepresentable timestamps before converting large decimals.
        if isinstance(seconds, Decimal) and not seconds.is_finite():
            raise CredentialException(error_message="Invalid PAM credential expiration")
        if not 0 < seconds <= 253402300799 or seconds != int(seconds):
            raise CredentialException(error_message="Invalid PAM credential expiration")
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return min(vendor, epoch + timedelta(seconds=int(seconds)))

    @staticmethod
    def get_unique_nonce() -> str:
        """
        Generate a unique nonce string.

        Returns:
            A unique nonce string.
        """
        thread_id = threading.get_ident()
        current_time = int(time.time() * 1000)

        with RequestUtil._seq_lock:
            seq = RequestUtil._seq_id
            RequestUtil._seq_id += 1

        rand_val = random.randint(0, 2**63 - 1)

        sb = f"{current_time}-{thread_id}-{current_time}-{seq}-{rand_val}"

        try:
            digest = hashlib.md5(sb.encode("utf-8")).hexdigest()
            return digest
        except Exception as e:
            raise CredentialException(error_message=f"Failed to generate nonce: {e}") from e

    @staticmethod
    def compose_url(endpoint: str, path: Optional[str], queries: dict[str, str], protocol: str) -> str:
        """
        Compose a URL from components.

        Args:
            endpoint: The endpoint (hostname).
            path: The path (optional).
            queries: Query parameters.
            protocol: The protocol (e.g., "https").

        Returns:
            Composed URL.

        Raises:
            EncodingException: If URL encoding fails.
        """
        url_builder = f"{protocol}://{endpoint}"
        if path is not None:
            url_builder += path
        url_builder += "?"

        builder_parts = []

        try:
            for key, val in queries.items():
                encoded_key = urllib.parse.quote(str(key), safe="")
                encoded_val = urllib.parse.quote(str(val), safe="")
                if val is not None:
                    builder_parts.append(f"{encoded_key}={encoded_val}")
        except Exception as e:
            raise EncodingException(error_message=f"Failed to encode URL: {e}") from e

        query = "&".join(builder_parts)
        return url_builder + query
