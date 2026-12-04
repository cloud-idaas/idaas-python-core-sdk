"""Contract regressions for the two reviewed Python SDK findings.

All identity material is generated in memory. Only public certificates enter
temporary configuration files, outside the repository. HTTP is captured through
the SDK's public injection API and real socket connections are forbidden.
"""

import copy
import json
import socket
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID

from cloud_idaas.core import (
    CacheException,
    ClientAssertionType,
    ConfigException,
    CredentialException,
    IDaaSClientConfig,
    IDaaSMachineCredentialProvider,
    IDaaSMachineTokenExchangeCredentialProvider,
    OAuth2TokenUtil,
    TokenAuthnMethod,
)
from cloud_idaas.core.factory import IDaaSCredentialProviderFactory as Factory
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_response import HttpResponse

ENDPOINT = "https://reverify.invalid/oauth2/token"
KEY_ENV = "SDK_REVERIFY_PRIVATE_KEY"


class Transport:
    def __init__(self):
        self.public_key = None
        self.calls = 0
        self.algorithms = []
        self.signature_valid = False
        self.expected_chain = None
        self.chain_forwarded = False

    def send(self, request):
        self.calls += 1
        assert request.url == ENDPOINT
        assertion = request.form_body["client_assertion"][0]
        algorithm = jwt.get_unverified_header(assertion)["alg"]
        self.algorithms.append(algorithm)
        jwt.decode(assertion, self.public_key, algorithms=[algorithm], audience=ENDPOINT, issuer="reverify-client")
        self.signature_valid = True
        if self.expected_chain is not None:
            self.chain_forwarded = request.form_body.get("client_x509_chain") == [self.expected_chain]
        return HttpResponse(
            200,
            json.dumps(
                {
                    "access_token": "DUMMY_REVERIFY_ACCESS",
                    "token_type": "Bearer",
                    "expires_in": 120,
                    "scope": "api|read",
                    "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                }
            ),
        )


@pytest.fixture(scope="session")
def keys():
    return {
        **{str(size): rsa.generate_private_key(public_exponent=65537, key_size=size) for size in (2048, 3072, 4096)},
        "p256": ec.generate_private_key(ec.SECP256R1()),
        "p384": ec.generate_private_key(ec.SECP384R1()),
        "p521": ec.generate_private_key(ec.SECP521R1()),
    }


@pytest.fixture(scope="session")
def pca_material():
    cache = {}

    def generate(leaf_key, count):
        key = (id(leaf_key), count)
        if key in cache:
            return copy.deepcopy(cache[key])
        now = datetime.now(timezone.utc)
        issuer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "reverify-root")])
        certificates = []
        for index in range(count):
            ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "reverify-ca-" + str(index))])
            certificate = (
                x509.CertificateBuilder()
                .subject_name(name)
                .issuer_name(issuer)
                .public_key(ca_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(issuer_key, hashes.SHA256())
            )
            issuer_key.public_key().verify(
                certificate.signature,
                certificate.tbs_certificate_bytes,
                padding.PKCS1v15(),
                certificate.signature_hash_algorithm,
            )
            certificates.append(certificate)
            issuer, issuer_key = name, ca_key
        leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "reverify-leaf")]))
            .issuer_name(issuer)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(issuer_key, hashes.SHA256())
        )
        issuer_key.public_key().verify(
            leaf.signature, leaf.tbs_certificate_bytes, padding.PKCS1v15(), leaf.signature_hash_algorithm
        )
        assert leaf.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ) == leaf_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        chain = "\n".join(c.public_bytes(serialization.Encoding.PEM).decode() for c in reversed(certificates))
        parsed = x509.load_pem_x509_certificates(chain.encode())
        assert len(parsed) == count and all(
            c.extensions.get_extension_for_class(x509.BasicConstraints).value.ca for c in parsed
        )
        result = {
            "clientX509Certificate": leaf.public_bytes(serialization.Encoding.PEM).decode(),
            "x509CertChains": chain,
        }
        cache[key] = result
        return copy.deepcopy(result)

    return generate


@pytest.fixture(params=["object", "file"])
def entry(request):
    return request.param


@pytest.fixture
def transport(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    capture = Transport()
    HttpClientFactory.set_http_client(capture)

    def deny(*args, **kwargs):
        raise AssertionError("UnexpectedNetworkAttempt")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    yield capture
    Factory.reset()
    HttpClientFactory.reset()


def initialize(entry, key, transport, monkeypatch, tmp_path, method="PRIVATE_KEY_JWT", material=None):
    transport.public_key = key.public_key()
    monkeypatch.setenv(
        KEY_ENV,
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
    )
    auth = {
        "authnMethod": method,
        "privateKeyEnvVarName": KEY_ENV,
        "applicationFederatedCredentialName": "reverify-afc",
    }
    if material:
        auth.update(material)
        transport.expected_chain = material.get("x509CertChains")
    config = {
        "idaasInstanceId": "reverify-instance",
        "clientId": "reverify-client",
        "scope": "api|read",
        "issuer": ENDPOINT.rsplit("/token", 1)[0],
        "tokenEndpoint": ENDPOINT,
        "authnConfiguration": auth,
    }
    if entry == "file":
        path = tmp_path / "client.json"
        path.write_text(json.dumps(config))
        Factory.init(str(path))
    else:
        Factory.init_with_config(IDaaSClientConfig.from_dict(config))


@pytest.mark.parametrize("size", ["2048", "3072", "4096"])
def test_valid_private_jwt_rsa(entry, keys, size, transport, monkeypatch, tmp_path):
    initialize(entry, keys[size], transport, monkeypatch, tmp_path)
    assert transport.calls == 1 and transport.algorithms == ["RS256"] and transport.signature_valid
    assert Factory.get_idaas_credential_provider().get_bearer_token() == "DUMMY_REVERIFY_ACCESS"


def test_factory_private_jwt_uses_rotated_key_for_refresh_and_exchange(keys, transport, monkeypatch, tmp_path):
    initialize("object", keys["2048"], transport, monkeypatch, tmp_path)
    normal = Factory.get_idaas_credential_provider()
    exchange = Factory.get_idaas_token_exchange_credential_provider()
    replacement = keys["3072"]
    monkeypatch.setenv(
        KEY_ENV,
        replacement.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
    )
    transport.public_key = replacement.public_key()
    # Force a refresh on the already constructed provider.
    normal.get_cached_result_supplier()._cached_value = None
    assert normal.get_bearer_token() == "DUMMY_REVERIFY_ACCESS"
    exchange.get_credential("DUMMY_SUBJECT", "urn:ietf:params:oauth:token-type:access_token")
    assert transport.algorithms == ["RS256"] * 3
    monkeypatch.delenv(KEY_ENV)
    with pytest.raises(ConfigException, match="CredentialSourceNotFound"):
        exchange.get_credential("DUMMY_SUBJECT", "urn:ietf:params:oauth:token-type:access_token")
    assert transport.calls == 3


def test_pca_rechecks_rotated_key_against_configured_leaf(keys, transport, monkeypatch, tmp_path, pca_material):
    initialize("object", keys["2048"], transport, monkeypatch, tmp_path, "PCA", pca_material(keys["2048"], 1))
    exchange = Factory.get_idaas_token_exchange_credential_provider()
    monkeypatch.setenv(
        KEY_ENV,
        keys["3072"].private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
    )
    with pytest.raises(ConfigException, match="InvalidPcaCertificateKey"):
        exchange.get_credential("DUMMY_SUBJECT", "urn:ietf:params:oauth:token-type:access_token")
    assert transport.calls == 1


@pytest.mark.parametrize("curve", ["p256", "p384", "p521"])
def test_private_jwt_rejects_ec_before_http(entry, keys, curve, transport, monkeypatch, tmp_path):
    with pytest.raises((ConfigException, CredentialException, CacheException)):
        initialize(entry, keys[curve], transport, monkeypatch, tmp_path)
    assert transport.calls == 0


@pytest.mark.parametrize("count", [1, 5])
def test_valid_pca_chain_boundaries(entry, keys, count, pca_material, transport, monkeypatch, tmp_path):
    initialize(entry, keys["2048"], transport, monkeypatch, tmp_path, "PCA", pca_material(keys["2048"], count))
    assert transport.calls == 1 and transport.signature_valid and transport.chain_forwarded


def test_valid_pca_ec_is_preserved(entry, keys, pca_material, transport, monkeypatch, tmp_path):
    initialize(entry, keys["p256"], transport, monkeypatch, tmp_path, "PCA", pca_material(keys["p256"], 1))
    assert transport.calls == 1 and transport.algorithms == ["ES256"] and transport.signature_valid


def test_local_pca_key_must_match_leaf_before_sending(entry, keys, pca_material, transport, monkeypatch, tmp_path):
    with pytest.raises(ConfigException, match="InvalidPcaCertificateKey"):
        initialize(entry, keys["3072"], transport, monkeypatch, tmp_path, "PCA", pca_material(keys["2048"], 1))
    assert transport.calls == 0


@pytest.mark.parametrize("bad_chain", ["six", "damaged"])
def test_pca_rejects_invalid_chain_before_http(entry, keys, bad_chain, pca_material, transport, monkeypatch, tmp_path):
    material = pca_material(keys["2048"], 6 if bad_chain == "six" else 1)
    if bad_chain == "damaged":
        material["x509CertChains"] = "invalid-pem"
    with pytest.raises((ConfigException, CredentialException, CacheException)):
        initialize(entry, keys["2048"], transport, monkeypatch, tmp_path, "PCA", material)
    assert transport.calls == 0


@pytest.mark.parametrize("empty", [None, ""])
def test_pca_rejects_missing_chain_control(entry, keys, empty, pca_material, transport, monkeypatch, tmp_path):
    material = pca_material(keys["2048"], 1)
    material["x509CertChains"] = empty
    with pytest.raises((ConfigException, CredentialException, CacheException)):
        initialize(entry, keys["2048"], transport, monkeypatch, tmp_path, "PCA", material)
    assert transport.calls == 0


@pytest.mark.parametrize("entrypoint", ["normal", "exchange"])
@pytest.mark.parametrize("algorithm", ["ES256", "PS256", "HS256", "none"])
def test_custom_private_jwt_provider_rejects_non_rsa_algorithms(entrypoint, algorithm, keys, transport):
    key = keys["p256"] if algorithm == "ES256" else keys["2048"] if algorithm == "PS256" else "x" * 32
    assertion = jwt.encode(
        {"iss": "reverify-client", "aud": ENDPOINT, "exp": int(time.time()) + 120},
        None if algorithm == "none" else key,
        algorithm=algorithm,
    )
    provider_type = (
        IDaaSMachineCredentialProvider if entrypoint == "normal" else IDaaSMachineTokenExchangeCredentialProvider
    )
    provider = provider_type(
        "reverify-client",
        "api|read",
        ENDPOINT,
        authn_method=TokenAuthnMethod.PRIVATE_KEY_JWT,
        client_assertion_provider=SimpleNamespace(get_client_assertion=lambda: assertion),
    )
    try:
        with pytest.raises((CredentialException, CacheException)):
            if entrypoint == "normal":
                provider.get_credential()
            else:
                provider.get_credential("DUMMY_SUBJECT", "urn:ietf:params:oauth:token-type:access_token")
        assert transport.calls == 0
    finally:
        provider.close()


@pytest.mark.parametrize("assertion", [None, 123, "INVALID_FAKE_SECRET"])
def test_invalid_assertion_error_does_not_echo_material(assertion):
    from cloud_idaas.core.util._authentication_validation import validate_private_key_assertion

    with pytest.raises(CredentialException) as error:
        validate_private_key_assertion(assertion)
    assert error.value.error_code == "InvalidClientAssertion"
    assert "INVALID_FAKE_SECRET" not in str(error.value)
    assert error.value.__cause__ is None


@pytest.mark.parametrize("entrypoint", ["normal", "exchange", "explicit-exchange"])
@pytest.mark.parametrize("variant", ["six", "damaged", "leaf", "junk", "non-ascii"])
def test_pca_utilities_reject_invalid_pem_before_http(entrypoint, variant, keys, pca_material, transport):
    material = pca_material(keys["2048"], 6 if variant == "six" else 1)
    if variant == "damaged":
        material["x509CertChains"] = "-----BEGIN CERTIFICATE-----\nINVALID_FAKE_SECRET\n-----END CERTIFICATE-----"
    elif variant == "leaf":
        material["clientX509Certificate"] = "INVALID_FAKE_SECRET"
    elif variant == "junk":
        material["x509CertChains"] += "INVALID_FAKE_SECRET"
    elif variant == "non-ascii":
        material["x509CertChains"] = "-----BEGIN CERTIFICATE-----\n证书\n-----END CERTIFICATE-----"
    params = {
        "client_id": "reverify-client",
        "application_federated_credential_name": "reverify-afc",
        "client_x509_certificate": material["clientX509Certificate"],
        "x509_cert_chains": material["x509CertChains"],
        "client_assertion": "DUMMY_ASSERTION",
        "token_endpoint": ENDPOINT,
        "scope": "api|read",
    }
    with pytest.raises(ConfigException) as error:
        if entrypoint == "normal":
            OAuth2TokenUtil.get_token_with_pca(**params)
        else:
            params.update(
                subject_token="DUMMY_SUBJECT",
                subject_token_type="urn:ietf:params:oauth:token-type:access_token",
                requested_token_type=None,
            )
            if entrypoint == "exchange":
                OAuth2TokenUtil.token_exchange_with_pca(**params)
            else:
                auth_names = (
                    "application_federated_credential_name",
                    "client_x509_certificate",
                    "x509_cert_chains",
                    "client_assertion",
                )
                authentication = {k: params.pop(k) for k in auth_names}
                authentication["client_assertion_type"] = ClientAssertionType.PRIVATE_CA_JWT_BEARER
                OAuth2TokenUtil.token_exchange_with_authentication(**params, authentication=authentication)
    assert transport.calls == 0
    assert "INVALID_FAKE_SECRET" not in str(error.value)
    assert error.value.__cause__ is None


@pytest.mark.parametrize("leaf,chain", [(None, ""), ("", ""), (1, ""), ("invalid", "")])
def test_pca_material_type_and_format_validation(leaf, chain):
    from cloud_idaas.core.util._authentication_validation import validate_pca_certificates

    with pytest.raises(ConfigException):
        validate_pca_certificates(leaf, chain)
