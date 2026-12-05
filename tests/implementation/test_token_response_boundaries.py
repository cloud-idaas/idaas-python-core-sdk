import time
from unittest.mock import patch

import pytest

from cloud_idaas.core import CredentialException, IDaaSTokenResponse, TokenAuthnMethod
from cloud_idaas.core.implementation.idaas_machine_credential_provider import (
    IDaaSMachineCredentialProvider,
)


def provider():
    return IDaaSMachineCredentialProvider(
        client_id="client",
        scope="aud|read",
        token_endpoint="https://example.invalid/token",
        authn_method=TokenAuthnMethod.CLIENT_SECRET_POST,
        client_secret_supplier=lambda: "offline",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("access_token", ""),
        ("token_type", "Basic"),
        ("expires_in", 0),
        ("expires_in", "bad"),
        ("expires_at", 1),
        *[("expires_at", value) for value in (False, 0, "", [], {})],
    ],
)
def test_invalid_token_response_is_rejected(field, value):
    token = IDaaSTokenResponse.from_dict(
        {
            "access_token": "offline",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": int(time.time()) + 3600,
            field: value,
        }
    )
    with patch.object(IDaaSMachineCredentialProvider, "_get_token_from_idaas", return_value=token):
        with pytest.raises(CredentialException):
            provider()._refresh_credential()


def test_relative_expiry_works_without_absolute_expiry_and_normalizes_bearer():
    token = IDaaSTokenResponse.from_dict({"access_token": "offline", "token_type": "bEaReR", "expires_in": 60})
    before = int(time.time())
    with patch.object(IDaaSMachineCredentialProvider, "_get_token_from_idaas", return_value=token):
        result = provider()._refresh_credential()
    token = result.value
    assert before < token.expires_at <= before + 61
    assert token.token_type == "Bearer"


@pytest.mark.parametrize("value", [False, "", [], {}])
def test_direct_model_rejects_invalid_false_absolute_expiry(value):
    token = IDaaSTokenResponse()
    token.access_token = "offline"
    token.token_type = "Bearer"
    token.expires_in = 60
    token.expires_at = value
    with patch.object(IDaaSMachineCredentialProvider, "_get_token_from_idaas", return_value=token):
        with pytest.raises(CredentialException):
            provider()._refresh_credential()


def test_missing_absolute_expiry_survives_model_roundtrip():
    token = IDaaSTokenResponse.from_dict({"access_token": "offline", "token_type": "Bearer", "expires_in": 60})
    assert "expires_at" not in token.to_dict()
    copied = IDaaSTokenResponse.from_dict(token.to_dict())
    with patch.object(IDaaSMachineCredentialProvider, "_get_token_from_idaas", return_value=copied):
        result = provider()._refresh_credential()
    copied = result.value
    assert copied.expires_at > int(time.time())
    token.expires_at = int(time.time()) + 120
    assert token.to_dict()["expires_at"] == token.expires_at
    assert "expires_at" not in IDaaSTokenResponse().to_dict()


def test_explicit_null_absolute_deadline_rejected_at_parsing():
    with pytest.raises(CredentialException):
        IDaaSTokenResponse.from_dict(
            {"access_token": "offline", "token_type": "Bearer", "expires_in": 60, "expires_at": None}
        )
