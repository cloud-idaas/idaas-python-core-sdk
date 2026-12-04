"""Local authentication constraints; server-side trust validation remains authoritative."""

import re

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from cloud_idaas.core.exceptions import ConfigException, CredentialException

_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----[\s\S]*?-----END CERTIFICATE-----")


def validate_private_key_assertion(assertion: str) -> str:
    """Restrict PRIVATE_KEY_JWT without restricting PCA's signing algorithms."""
    try:
        algorithm = jwt.get_unverified_header(assertion).get("alg")
    except (jwt.PyJWTError, TypeError, ValueError):
        raise CredentialException("InvalidClientAssertion", "Expected a JWT client assertion") from None
    if algorithm not in ("RS256", "RS384", "RS512"):
        raise CredentialException("UnsupportedPrivateKeyJwtAlgorithm", "PRIVATE_KEY_JWT requires RS256, RS384 or RS512")
    return assertion


def _validate_certificates(value: str, minimum: int, maximum: int, code: str, message: str) -> None:
    if not isinstance(value, str):
        raise ConfigException(code, message)
    blocks = _CERTIFICATE.findall(value)
    if not minimum <= len(blocks) <= maximum or _CERTIFICATE.sub("", value).strip():
        raise ConfigException(code, message)
    try:
        for block in blocks:
            x509.load_pem_x509_certificate(block.encode("ascii"))
    except (ValueError, UnicodeError):
        raise ConfigException(code, message) from None


def validate_pca_certificates(certificate: str, chain: str) -> None:
    """Require one PEM leaf and one to five PEM intermediates before transmission."""
    _validate_certificates(certificate, 1, 1, "InvalidPcaCertificate", "PCA requires one complete PEM leaf certificate")
    _validate_certificates(
        chain, 1, 5, "InvalidPcaCertificateChain", "PCA requires one to five complete PEM intermediate certificates"
    )


def validate_pca_key(certificate: str, private_key) -> None:
    """Check the configured signing key against the leaf certificate before any request."""
    encoding = serialization.Encoding.DER
    form = serialization.PublicFormat.SubjectPublicKeyInfo
    try:
        leaf = x509.load_pem_x509_certificate(certificate.encode("ascii"))
    except (ValueError, UnicodeError):
        raise ConfigException("InvalidPcaCertificate", "PCA requires one complete PEM leaf certificate") from None
    if leaf.public_key().public_bytes(encoding, form) != private_key.public_key().public_bytes(encoding, form):
        raise ConfigException("InvalidPcaCertificateKey", "PCA certificate and signing key do not match")
