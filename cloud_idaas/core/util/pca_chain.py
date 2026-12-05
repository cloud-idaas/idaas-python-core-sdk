"""Validate PCA intermediate certificate material before submitting it."""

import re

from cryptography import x509
from cryptography.exceptions import InvalidSignature

from cloud_idaas.core.constants import ErrorCode
from cloud_idaas.core.exceptions import CredentialException


def validate_pca_chain(chain: str) -> None:
    pattern = r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----"
    try:
        parts = re.findall(pattern, chain or "")
        if not 1 <= len(parts) <= 5 or re.sub(pattern, "", chain or "").strip():
            raise ValueError("invalid chain shape")
        for part in parts:
            cert = x509.load_pem_x509_certificate(part.encode("ascii"))
            if not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                raise ValueError("not an intermediate CA")
            if cert.subject == cert.issuer:
                try:
                    cert.verify_directly_issued_by(cert)
                except InvalidSignature:
                    pass  # Self-issued can still be signed by a different CA key.
                else:
                    raise ValueError("root CA is not an intermediate")
    except (ValueError, TypeError, UnicodeError, x509.ExtensionNotFound):
        raise CredentialException(
            ErrorCode.X509_CERT_CHAINS_NOT_FOUND, "PCA intermediate certificate chain is invalid"
        ) from None
