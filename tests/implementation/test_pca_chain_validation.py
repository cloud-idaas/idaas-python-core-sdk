from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from cloud_idaas.core.exceptions import CredentialException
from cloud_idaas.core.util.pca_chain import validate_pca_chain


def test_pca_chain_boundaries_and_self_issued_intermediate():
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    child_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])

    def certificate(subject_key, signing_key, serial):
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(subject_key.public_key())
            .serial_number(serial)
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(signing_key, hashes.SHA256())
        )
        return cert.public_bytes(serialization.Encoding.PEM).decode()

    root = certificate(root_key, root_key, 1)
    intermediate = certificate(child_key, root_key, 2)
    validate_pca_chain(intermediate)
    for invalid in ("", "damaged", intermediate * 6, intermediate + "trailing", root):
        with pytest.raises(CredentialException):
            validate_pca_chain(invalid)
