"""
IDaaS Python SDK - Credential

This module contains credential-related classes and interfaces.
"""

import math
import time
from abc import ABC, abstractmethod
from numbers import Real
from typing import Optional

from cloud_idaas.core.constants import OAuth2Constants
from cloud_idaas.core.exceptions import CredentialException


class IDaaSCredential(ABC):
    """
    Interface for IDaaS credentials.
    """

    @abstractmethod
    def get_access_token(self) -> Optional[str]:
        """
        Get the access token.

        Returns:
            The access token string.
        """
        pass

    @abstractmethod
    def get_id_token(self) -> Optional[str]:
        """
        Get the ID token.
        When identity type is client, id token is empty.

        Returns:
            The ID token string.
        """
        pass

    @abstractmethod
    def get_refresh_token(self) -> Optional[str]:
        """
        Get the refresh token.
        When identity type is client, refresh token is empty.

        Returns:
            The refresh token string.
        """
        pass

    @abstractmethod
    def get_token_type(self) -> Optional[str]:
        """
        Get the token type.

        Returns:
            The token type string (e.g., "Bearer").
        """
        pass


class IDaaSTokenResponse(IDaaSCredential):
    """
    Token response from IDaaS authentication.
    """

    def __init__(self):
        self.access_token: Optional[str] = None
        self.id_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.token_type: Optional[str] = None
        self.issued_token_type: Optional[str] = None
        self.scope: Optional[str] = None
        self.expires_in: int = 0
        self.expires_at: Optional[float] = None
        self._validated_deadline: Optional[float] = None

    def __getattr__(self, name: str):
        """
        Support backward compatibility with private attribute access.
        Maps _access_token -> access_token, etc.
        """
        public_name = name.lstrip("_")
        if public_name in (
            "access_token",
            "id_token",
            "refresh_token",
            "token_type",
            "issued_token_type",
            "scope",
            "expires_in",
            "expires_at",
        ):
            return object.__getattribute__(self, public_name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __setattr__(self, name: str, value):
        """
        Support backward compatibility with private attribute access.
        Maps _access_token -> access_token, etc.
        """
        public_name = name.lstrip("_")
        if public_name in (
            "access_token",
            "id_token",
            "refresh_token",
            "token_type",
            "issued_token_type",
            "scope",
            "expires_in",
            "expires_at",
        ):
            object.__setattr__(self, public_name, value)
        else:
            object.__setattr__(self, name, value)

    def get_access_token(self) -> Optional[str]:
        """Get the access token."""
        return self.access_token

    def get_id_token(self) -> Optional[str]:
        """Get the ID token."""
        return self.id_token

    def get_refresh_token(self) -> Optional[str]:
        """Get the refresh token."""
        return self.refresh_token

    def get_token_type(self) -> Optional[str]:
        """Get the token type."""
        return self.token_type

    def get_scope(self) -> Optional[str]:
        """Return the scope granted by the token endpoint, if supplied."""
        return self.scope

    def _validate_fields(self, exchange: bool) -> None:
        if not isinstance(self.access_token, str) or not self.access_token.strip():
            raise CredentialException("InvalidTokenResponse", "Invalid or missing access_token")
        if not isinstance(self.token_type, str) or self.token_type.lower() != "bearer":
            raise CredentialException("InvalidTokenResponse", "Invalid or missing token_type")
        if exchange:
            if self.issued_token_type != OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE:
                raise CredentialException("InvalidTokenResponse", "Invalid or missing issued_token_type")
            if not isinstance(self.scope, str) or not self.scope.strip():
                raise CredentialException("InvalidTokenResponse", "Invalid or missing scope")

    def validate(self, request_started_at: float, *, exchange: bool = False) -> "IDaaSTokenResponse":
        """Validate a fresh response and freeze its conservative Unix-second deadline."""
        self._validate_fields(exchange)
        deadline = request_started_at + self._positive_seconds(self.expires_in, "expires_in")
        if self.expires_at is not None:
            deadline = min(deadline, self._positive_seconds(self.expires_at, "expires_at"))
        if self._validated_deadline is not None:
            deadline = min(deadline, self._validated_deadline)
        if not math.isfinite(deadline) or deadline <= time.time():
            raise CredentialException("InvalidTokenResponse", "Invalid expires_at (expired at delivery)")
        self.token_type = "Bearer"
        self.expires_at = deadline
        self._validated_deadline = deadline
        return self

    def validate_at_delivery(self, request_started_at: float, *, exchange: bool = False) -> "IDaaSTokenResponse":
        """Recheck the frozen deadline, using the caller's start only for an unvalidated result."""
        if self._validated_deadline is None:
            return self.validate(request_started_at, exchange=exchange)
        self._validate_fields(exchange)
        self._positive_seconds(self.expires_in, "expires_in")
        deadline = min(self._validated_deadline, self._positive_seconds(self.expires_at, "expires_at"))
        if deadline <= time.time():
            raise CredentialException("InvalidTokenResponse", "Invalid expires_at (expired at delivery)")
        self.expires_at = self._validated_deadline = deadline
        self.token_type = "Bearer"
        return self

    @staticmethod
    def _positive_seconds(value, field: str):
        if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value) or value <= 0:
            raise CredentialException("InvalidTokenResponse", f"Invalid or missing {field}")
        return value

    def will_soon_expire(self) -> bool:
        """
        Check if the token will soon expire.

        Returns:
            True if the token will soon expire, False otherwise.
        """
        if self.expires_at is None:
            return True
        now = time.time()
        expire_fact = 0.15
        return self.expires_in * expire_fact > (self.expires_at - now)

    def to_dict(self) -> dict:
        """
        Convert the token response to a dictionary.

        Returns:
            A dictionary representation of the token response.
        """
        fields: dict[str, object] = {
            "access_token": self.access_token,
            "id_token": self.id_token,
            "refresh_token": self.refresh_token,
            "token_type": self.token_type,
            "issued_token_type": self.issued_token_type,
            "scope": self.scope,
            "expires_in": self.expires_in,
        }
        if self.expires_at is not None:
            # The wire model uses integer Unix seconds and must never extend the lifetime.
            fields["expires_at"] = math.floor(self.expires_at)
        return fields

    @classmethod
    def from_dict(cls, data: dict) -> "IDaaSTokenResponse":
        """
        Create a token response from a dictionary.

        Args:
            data: The dictionary containing token data.

        Returns:
            A new IDaaSTokenResponse instance.
        """
        if "expires_at" in data and data["expires_at"] is None:
            raise CredentialException("InvalidTokenResponse", "Invalid expires_at")
        token = cls()
        token.access_token = data.get("access_token")
        token.id_token = data.get("id_token")
        token.refresh_token = data.get("refresh_token")
        token.token_type = data.get("token_type")
        token.issued_token_type = data.get("issued_token_type")
        token.scope = data.get("scope")
        token.expires_in = data.get("expires_in", 0)
        token.expires_at = data.get("expires_at")
        return token

    def __repr__(self) -> str:
        """
        Return a string representation of the token response.

        Returns:
            String representation of the token response.
        """
        return "IDaaSTokenResponse(<redacted>)"

    def __eq__(self, other) -> bool:
        """
        Check if two IDaaSTokenResponse objects are equal.

        Args:
            other: Another object to compare with.

        Returns:
            True if equal, False otherwise.
        """
        if not isinstance(other, IDaaSTokenResponse):
            return NotImplemented
        return (
            self.access_token == other.access_token
            and self.id_token == other.id_token
            and self.refresh_token == other.refresh_token
            and self.token_type == other.token_type
            and self.issued_token_type == other.issued_token_type
            and self.scope == other.scope
            and self.expires_in == other.expires_in
            and self.expires_at == other.expires_at
        )

    def __hash__(self) -> int:
        """
        Return a hash value for the IDaaSTokenResponse object.

        Returns:
            Hash value.
        """
        return hash(
            (
                self.access_token,
                self.id_token,
                self.refresh_token,
                self.token_type,
                self.issued_token_type,
                self.scope,
                self.expires_in,
                self.expires_at,
            )
        )
