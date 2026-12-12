import shutil
import subprocess
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from cloud_idaas.core import CacheException, CredentialException, IDaaSTokenResponse, TokenAuthnMethod
from cloud_idaas.core.implementation.authentication.jwt.static_private_key_assertion_provider import (
    StaticPrivateKeyAssertionProvider,
)
from cloud_idaas.core.implementation.idaas_machine_credential_provider import IDaaSMachineCredentialProvider


def test_rsa_pss_key_with_outer_whitespace_is_rejected_before_transport():
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL is required to generate an RSA-PSS fixture")
    generated = subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA-PSS", "-pkeyopt", "rsa_keygen_bits:2048"],
        capture_output=True,
        check=True,
        timeout=30,
    )
    assertion = StaticPrivateKeyAssertionProvider("  \n" + generated.stdout.decode() + "\n  ")
    provider = IDaaSMachineCredentialProvider(
        client_id="client",
        scope="aud|read",
        token_endpoint="https://example.invalid/token",
        authn_method=TokenAuthnMethod.PRIVATE_KEY_JWT,
        client_assertion_provider=assertion,
    )
    with patch("cloud_idaas.core.http.oauth2_token_util.OAuth2TokenUtil.get_token_with_client_assertion") as transport:
        with pytest.raises(CacheException) as failure:
            provider.get_credential()
        assert isinstance(failure.value.cause, CredentialException)
        transport.assert_not_called()
    provider.close()


@pytest.mark.parametrize(
    "bad_key,expected", [("malformed", "Failed to parse private key"), ("ed25519", "Not supported web key")]
)
def test_repaired_rotating_pem_immediately_restores_token_refresh(bad_key, expected):
    key = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        .decode()
    )
    current = [key]
    assertion = StaticPrivateKeyAssertionProvider(lambda: current[0])
    provider = IDaaSMachineCredentialProvider(
        client_id="client",
        scope="aud|read",
        token_endpoint="https://example.invalid/token",
        authn_method=TokenAuthnMethod.PRIVATE_KEY_JWT,
        client_assertion_provider=assertion,
    )
    token = IDaaSTokenResponse.from_dict({"access_token": "fixture", "token_type": "Bearer", "expires_in": 600})
    with (
        provider,
        patch(
            "cloud_idaas.core.http.oauth2_token_util.OAuth2TokenUtil.get_token_with_client_assertion",
            return_value=token,
        ) as issue,
    ):
        if bad_key == "ed25519":
            current[0] = (
                ed25519.Ed25519PrivateKey.generate()
                .private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
                )
                .decode()
            )
        else:
            current[0] = "invalid PEM fixture"
        with pytest.raises(CacheException) as failure:
            provider.get_credential()
        assert expected in str(failure.value.cause)
        issue.assert_not_called()
        current[0] = key
        assert provider.get_bearer_token() == "fixture"
        issue.assert_called_once()
