"""
IDaaS Python SDK - PKI Utility

This module provides utilities for handling PEM format keys and PKI operations.
"""

import base64

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization


class PkiUtil:
    """
    Utility class for PKI operations.
    """

    @staticmethod
    def parse_private_key_from_pem(pem_content: str):
        """Load an unencrypted private key according to its PEM label."""
        pem_content = pem_content.strip()

        if pem_content.startswith("-----BEGIN RSA PRIVATE KEY-----"):
            return serialization.load_pem_private_key(pem_content.encode(), password=None)
        elif pem_content.startswith("-----BEGIN EC PRIVATE KEY-----"):
            return PkiUtil._parse_ec_private_key(pem_content)
        elif pem_content.startswith("-----BEGIN DSA PRIVATE KEY-----"):
            return PkiUtil._parse_dsa_private_key(pem_content)
        elif pem_content.startswith("-----BEGIN PRIVATE KEY-----"):
            return PkiUtil._parse_pkcs8_private_key(pem_content)
        else:
            raise ValueError("Unsupported private key PEM content.")

    @staticmethod
    def _parse_pkcs8_private_key(pem_content: str):
        """
        Parse standard PKCS#8 format private key.
        """
        private_key_pem = (
            pem_content.replace("-----BEGIN PRIVATE KEY-----", "")
            .replace("-----END PRIVATE KEY-----", "")
            .replace(" ", "")
            .replace("\n", "")
            .replace("\r", "")
        )

        encoded = base64.b64decode(private_key_pem)

        try:
            return serialization.load_der_private_key(encoded, password=None, backend=default_backend())
        except ValueError as error:
            raise ValueError("Failed to parse PKCS#8 private key") from error

    @staticmethod
    def _parse_ec_private_key(pem_content: str):
        """
        Decode the DER payload of a traditional EC private key.
        """
        private_key_pem = (
            pem_content.replace("-----BEGIN EC PRIVATE KEY-----", "")
            .replace("-----END EC PRIVATE KEY-----", "")
            .replace(" ", "")
            .replace("\n", "")
            .replace("\r", "")
        )

        encoded = base64.b64decode(private_key_pem)
        return serialization.load_der_private_key(encoded, password=None, backend=default_backend())

    @staticmethod
    def _parse_dsa_private_key(pem_content: str):
        """
        Decode the DER payload of a traditional DSA private key.
        """
        private_key_pem = (
            pem_content.replace("-----BEGIN DSA PRIVATE KEY-----", "")
            .replace("-----END DSA PRIVATE KEY-----", "")
            .replace(" ", "")
            .replace("\n", "")
            .replace("\r", "")
        )

        encoded = base64.b64decode(private_key_pem)
        return serialization.load_der_private_key(encoded, password=None, backend=default_backend())
