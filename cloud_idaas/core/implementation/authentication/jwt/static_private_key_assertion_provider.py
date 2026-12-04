"""
IDaaS Python SDK - Static Private Key Assertion Provider

This module provides a JWT client assertion provider that uses
private key for signing.
"""

import hashlib
import threading
import uuid
from typing import Callable, Optional, Union

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import CredentialException
from cloud_idaas.core.http._diagnostics import read_credential_source
from cloud_idaas.core.provider.jwt_client_assertion_provider import JwtClientAssertionProvider
from cloud_idaas.core.util._authentication_validation import validate_pca_key
from cloud_idaas.core.util.pki_util import PkiUtil


class StaticPrivateKeyAssertionProvider(JwtClientAssertionProvider):
    """
    JWT client assertion provider that uses private key for signing.

    This provider creates JWT assertions signed with RSA or ECDSA
    using a private key.
    """

    def __init__(self, private_key_string: Union[str, Callable[[], str]], *, certificate: Optional[str] = None):
        """
        Initialize the static private key assertion provider.

        Args:
            private_key_string: A PEM key or a callable returning the current PEM key.
            certificate: Optional PCA leaf certificate to match against the signing key.
        """
        self._certificate = certificate
        self._key_supplier = private_key_string if callable(private_key_string) else None
        pem = read_credential_source(private_key_string) if callable(private_key_string) else private_key_string
        self._private_key = self._parse_key(pem)
        self._fingerprint = hashlib.sha256(pem.encode()).digest() if self._key_supplier else b""
        self._key_lock = threading.Lock()

        self._client_id: Optional[str] = None
        self._token_endpoint: Optional[str] = None
        self._scope: Optional[str] = None

    def _parse_key(self, pem: str):
        try:
            key = PkiUtil.parse_private_key_from_pem(pem)
        except (ValueError, TypeError):
            raise CredentialException(error_message="Failed to parse private key") from None
        if self._certificate is not None:
            validate_pca_key(self._certificate, key)
        return key

    def _signing_key(self):
        if self._key_supplier is None:
            return self._private_key
        with self._key_lock:
            pem = read_credential_source(self._key_supplier)
            fingerprint = hashlib.sha256(pem.encode()).digest()
            if fingerprint != self._fingerprint:
                self._private_key = self._parse_key(pem)
                self._fingerprint = fingerprint
            return self._private_key

    @property
    def client_id(self) -> Optional[str]:
        """Get the client ID."""
        return self._client_id

    @client_id.setter
    def client_id(self, value: str) -> None:
        """Set the client ID."""
        self._client_id = value

    @property
    def token_endpoint(self) -> Optional[str]:
        """Get the token endpoint."""
        return self._token_endpoint

    @token_endpoint.setter
    def token_endpoint(self, value: str) -> None:
        """Set the token endpoint."""
        self._token_endpoint = value

    @property
    def scope(self) -> Optional[str]:
        """Get the OAuth scope."""
        return self._scope

    @scope.setter
    def scope(self, value: str) -> None:
        """Set the OAuth scope."""
        self._scope = value

    def get_client_assertion(self) -> str:
        """
        Generate a JWT client assertion signed with the private key.

        Returns:
            The JWT assertion string.

        Raises:
            CredentialException: If assertion generation fails.
        """
        key = self._signing_key()
        try:
            from datetime import datetime, timedelta, timezone

            import jwt  # PyJWT library
            from cryptography.hazmat.primitives.asymmetric import ec, rsa

            # Build JWT claims - use empty string for None values to allow JWT generation
            client_id = self._client_id or ""
            token_endpoint = self._token_endpoint or ""

            now = datetime.now(timezone.utc)
            claims = {
                "aud": token_endpoint,
                "sub": client_id,
                "iss": client_id,
                "jti": str(uuid.uuid4()),
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=10)).timestamp()),
            }

            # Determine algorithm based on key type and size/curve
            algorithm = None
            if isinstance(key, rsa.RSAPrivateKey):
                key_size = key.key_size
                if self._certificate is None or key_size <= 2048:
                    algorithm = "RS256"
                elif key_size <= 3072:
                    algorithm = "RS384"
                else:
                    algorithm = "RS512"
            elif isinstance(key, ec.EllipticCurvePrivateKey):
                curve = key.curve
                if isinstance(curve, ec.SECP256R1):
                    algorithm = "ES256"
                elif isinstance(curve, ec.SECP384R1):
                    algorithm = "ES384"
                elif isinstance(curve, ec.SECP521R1):
                    algorithm = "ES512"
                else:
                    raise CredentialException(
                        ErrorCode.NOT_SUPPORTED_WEB_KEY.value, f"Unsupported EC curve: {curve.name}"
                    )
            else:
                raise CredentialException(
                    ErrorCode.NOT_SUPPORTED_WEB_KEY.value, f"Not supported web key: {type(key)}"
                )

            # Sign with private key
            return jwt.encode(claims, key, algorithm=algorithm)

        except ImportError as e:
            raise CredentialException(
                error_message="PyJWT library is required. Install it with: pip install pyjwt", cause=e
            ) from e
        except Exception as e:
            raise CredentialException(error_message=f"Failed to generate client assertion: {e}", cause=e) from e
