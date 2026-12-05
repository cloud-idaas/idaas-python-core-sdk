"""Pure validation shared by PAM and cloud credential adapters."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from urllib.parse import urlsplit

from cloud_idaas.core.exceptions import CredentialException


class CloudCredentialUtil:
    """Validate endpoint syntax and untrusted STS fields without coercion."""

    _FIELDS = {
        "alibaba": ("alibabaCloudStsToken", ("accessKeyId", "accessKeySecret", "securityToken")),
        "aws": ("awsStsToken", ("accessKeyId", "secretAccessKey", "sessionToken")),
        "tencent": ("tencentCloudStsToken", ("tmpSecretId", "tmpSecretKey", "token")),
    }

    @staticmethod
    def normalize_endpoint(endpoint: str):
        """Return HTTP scheme and host, preserving an explicit caller scheme."""
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ValueError("developer_api_endpoint cannot be empty.")
        if any(char in endpoint for char in "\r\n\t"):
            raise ValueError("developer_api_endpoint contains invalid whitespace.")
        endpoint = endpoint.strip()
        try:
            parsed = urlsplit(endpoint if "://" in endpoint else "https://" + endpoint)
            valid = (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and not any(char.isspace() for char in parsed.netloc)
                and parsed.path in ("", "/")
                and not parsed.query
                and not parsed.fragment
                and parsed.username is None
                and parsed.password is None
            )
            _ = parsed.port  # Validate numeric port syntax/range before any request.
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("developer_api_endpoint must be an HTTP(S) host.") from None
        return parsed.scheme, parsed.netloc

    @staticmethod
    def _expiry(value, iso: bool) -> datetime:
        result = None
        try:
            if iso:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError()
                result = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
                if result.tzinfo is None or result.utcoffset() is None:
                    raise ValueError()
                result = result.astimezone(timezone.utc)
            else:
                if isinstance(value, Decimal) and value.is_finite() and value == int(value):
                    value = int(value)
                if type(value) is not int or value <= 0:
                    raise ValueError()
                result = datetime.fromtimestamp(value, timezone.utc)
        except (ValueError, TypeError, OverflowError, OSError):
            result = None
        if result is None:
            raise CredentialException(error_message="Cloud credential has an invalid or expired deadline") from None
        return result

    @classmethod
    def _deadlines(cls, value: dict, token: dict, now: datetime):
        deadlines = []
        if "accessCredentialExpiresAt" in value:
            deadlines.append(cls._expiry(value["accessCredentialExpiresAt"], False))
        if "expiredTime" in token:
            deadlines.append(cls._expiry(token["expiredTime"], False))
        if "expiration" in token:
            deadlines.append(cls._expiry(token["expiration"], True))
        if deadlines and min(deadlines) <= now:
            raise CredentialException("ExpiredCredential", "Cloud credential has an invalid or expired deadline")
        return deadlines

    @classmethod
    def validate_response(cls, value: dict, now: Optional[datetime] = None) -> None:
        """Validate provided fields while preserving optional field omission."""
        now = now if now is not None else datetime.now(timezone.utc)
        if not isinstance(value, dict):
            raise CredentialException(error_message="Missing cloud account role credential")
        present = False
        for name, fields in cls._FIELDS.values():
            if name not in value:
                continue
            present = True
            token = value[name]
            if not isinstance(token, dict):
                raise CredentialException(error_message="Invalid cloud STS credential")
            for field in fields:
                if field in token and (not isinstance(token[field], str) or not token[field].strip()):
                    raise CredentialException(error_message="Invalid cloud STS field")
            cls._deadlines(value, token, now)
        if not present:
            raise CredentialException(error_message="Missing cloud STS credential")

    @classmethod
    def validate_credential(cls, value: dict, cloud: str, now: Optional[datetime] = None):
        """Return complete STS fields and their earliest trusted hard deadline.

        Raise CredentialException with code ExpiredCredential for a valid deadline at or before now.
        """
        now = now if now is not None else datetime.now(timezone.utc)
        cls.validate_response(value, now)
        name, fields = cls._FIELDS[cloud]
        token = value.get(name)
        if not isinstance(token, dict) or any(field not in token for field in fields):
            raise CredentialException(error_message="Cloud STS credential is incomplete")
        deadlines = cls._deadlines(value, token, now)
        if not deadlines:
            raise CredentialException(error_message="Cloud STS credential has no deadline")
        return token, min(deadlines)
