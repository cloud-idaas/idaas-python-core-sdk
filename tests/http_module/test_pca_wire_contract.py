"""Recheck PCA at the encoded HTTP boundary, with local ephemeral materials."""

import json
import socket
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from cloud_idaas.core import (
    ClientAssertionType,
    HttpClientFactory,
    IDaaSMachineTokenExchangeCredentialProvider,
    OAuth2Constants,
    OAuth2TokenUtil,
    TokenAuthnMethod,
)
from cloud_idaas.core.http.default_http_client import DefaultHttpClient

ENDPOINT = "https://example.invalid/token"
ACCESS_TYPE = OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE
# These names are the backend request contract, deliberately independent of SDK aliases.
CERTIFICATE_FIELDS = {"client_x509", "client_x509_chain"}


@pytest.fixture(scope="module")
def materials():
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "offline-review-ca")])
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "offline-review-client")])

    def certificate(name, issuer_name, public_key, signing_key, is_ca):
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
            .sign(signing_key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
            .decode("ascii")
        )

    assertion = jwt.encode(
        {
            "iss": "client",
            "sub": "client",
            "aud": ENDPOINT,
            "iat": int(time.time()),
            "exp": int(time.time()) + 120,
            "jti": "offline-review",
        },
        leaf_key,
        algorithm="RS256",
    )
    return {
        "client_assertion": assertion,
        "client_assertion_type": ClientAssertionType.PRIVATE_CA_JWT_BEARER,
        "application_federated_credential_name": "offline-pca",
        "client_x509_certificate": certificate(subject, issuer, leaf_key.public_key(), ca_key, False),
        "x509_cert_chains": certificate(issuer, issuer, ca_key.public_key(), ca_key, True),
    }


@pytest.fixture
def wire_fields(monkeypatch):
    seen = []
    client = DefaultHttpClient()

    def receive(**kwargs):
        # Exercise the SDK's real form serializer; retain only field names for diagnostics.
        fields = set(parse_qs(kwargs["body"], keep_blank_values=True))
        seen.append(fields)
        if not CERTIFICATE_FIELDS.issubset(fields):
            return SimpleNamespace(
                status=400,
                data=b'{"error":"invalid_request","error_description":"Missing PCA certificate wire fields"}',
            )
        return SimpleNamespace(
            status=200,
            data=json.dumps(
                {
                    "access_token": "DUMMY_ACCESS",
                    "token_type": "Bearer",
                    "expires_in": 120,
                    "scope": "api|read",
                    "issued_token_type": ACCESS_TYPE,
                }
            ).encode(),
        )

    def no_network(*args, **kwargs):
        pytest.fail("Unexpected external network connection")

    monkeypatch.setattr(client._http, "request", receive)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    HttpClientFactory.reset()
    HttpClientFactory.set_http_client(client)
    yield seen
    HttpClientFactory.reset()


@pytest.mark.parametrize("entrypoint", ["utility", "provider"])
@pytest.mark.parametrize("explicit", [False, True])
def test_pca_certificate_fields_reach_encoded_http_body(entrypoint, explicit, materials, wire_fields):
    if entrypoint == "utility":
        common = {
            "client_id": "client",
            "token_endpoint": ENDPOINT,
            "scope": "api|read",
            "subject_token": "DUMMY_SUBJECT",
            "subject_token_type": ACCESS_TYPE,
            "requested_token_type": ACCESS_TYPE,
        }
        if explicit:
            result = OAuth2TokenUtil.token_exchange_with_authentication(**common, authentication=materials)
        else:
            result = OAuth2TokenUtil.token_exchange_with_pca(
                **common,
                **{k: v for k, v in materials.items() if k != "client_assertion_type"},
            )
    else:

        class Assertion:
            def get_client_assertion(self):
                return materials["client_assertion"]

        def forbidden_source():
            pytest.fail("Explicit authentication consulted the default source")

        provider = IDaaSMachineTokenExchangeCredentialProvider(
            "client",
            "api|read",
            ENDPOINT,
            authn_method=TokenAuthnMethod.CLIENT_SECRET_POST if explicit else TokenAuthnMethod.PCA,
            client_secret_supplier=forbidden_source,
            client_assertion_provider=Assertion(),
            application_federated_credential_name="offline-pca",
            client_x509_certificate=materials["client_x509_certificate"],
            x509_cert_chains=materials["x509_cert_chains"],
        )
        try:
            options = {"authentication": materials} if explicit else {}
            result = provider.get_credential("DUMMY_SUBJECT", ACCESS_TYPE, **options)
        finally:
            provider.close()
    assert result.get_access_token() == "DUMMY_ACCESS"
    assert CERTIFICATE_FIELDS.issubset(wire_fields[0])
