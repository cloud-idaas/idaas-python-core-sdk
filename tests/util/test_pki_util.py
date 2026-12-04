"""PEM formats accepted by the public key loader."""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from cloud_idaas.core import PkiUtil


@pytest.mark.parametrize("key_format",
                         [serialization.PrivateFormat.PKCS8, serialization.PrivateFormat.TraditionalOpenSSL])
def test_load_rsa_private_key(key_format):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, key_format, serialization.NoEncryption())
    assert PkiUtil.parse_private_key_from_pem(pem.decode()).public_key() == key.public_key()


def test_load_traditional_ec_private_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    )
    assert PkiUtil.parse_private_key_from_pem(pem.decode()).public_key() == key.public_key()


@pytest.mark.parametrize("label", ["PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY"])
def test_reject_invalid_der(label):
    pem = f"-----BEGIN {label}-----\nAA==\n-----END {label}-----"
    with pytest.raises(ValueError):
        PkiUtil.parse_private_key_from_pem(pem)


def test_reject_unsupported_format():
    with pytest.raises(ValueError, match="Unsupported"):
        PkiUtil.parse_private_key_from_pem("INVALID KEY CONTENT")
