"""Token validation keeps omissions compatible and supplied errors explicit."""

import pytest

from cloud_idaas.core import CredentialException, IDaaSTokenResponse
from cloud_idaas.core.util.token_response_util import validate_token_response


def _token(**overrides):
    return IDaaSTokenResponse.from_dict(
        dict(access_token="synthetic-token", token_type="Bearer", expires_in=60, **overrides)
    )


@pytest.mark.parametrize("response", [None, {}, [], "synthetic-token"])
def test_non_model_token_is_rejected(response):
    with pytest.raises(CredentialException):
        validate_token_response(response, 100, 101)


@pytest.mark.parametrize(
    "field,value",
    [
        ("access_token", None),
        ("access_token", " "),
        ("access_token", 12),
        ("token_type", None),
        ("token_type", "Basic"),
        ("token_type", "N_A"),
        ("token_type", []),
        ("expires_in", True),
        ("expires_in", 0),
        ("expires_in", -1),
        ("expires_in", "60"),
        ("expires_in", 1.5),
        ("expires_at", None),
        ("expires_at", False),
        ("expires_at", "160"),
        ("expires_at", []),
        ("expires_at", 0),
        ("expires_at", 101),
    ],
)
def test_invalid_required_or_explicit_token_fields_fail(field, value):
    data = {"access_token": "synthetic-token", "token_type": "Bearer", "expires_in": 60}
    data[field] = value
    with pytest.raises(CredentialException):
        validate_token_response(IDaaSTokenResponse.from_dict(data), 100, 101)


@pytest.mark.parametrize("absolute,expected", [(130, 130), (200, 160)])
def test_earliest_relative_and_absolute_deadline_wins(absolute, expected):
    token = _token(expires_at=absolute)
    assert validate_token_response(token, 100.8, 102.4) == expected
    assert token.expires_at == expected


def test_omitted_absolute_deadline_preserves_direct_model_none():
    token = IDaaSTokenResponse()
    assert token.expires_at is None
    token.access_token, token.token_type, token.expires_in = "synthetic", "bEaReR", 60
    assert validate_token_response(token, 100, 101) == 160
    assert token.token_type == "Bearer"
    wire_token = _token()
    assert "expires_at" not in wire_token.to_dict()
    assert validate_token_response(wire_token, 100, 101) == 160


@pytest.mark.parametrize(
    "requested", ["urn:ietf:params:oauth:token-type:jwt", "urn:ietf:params:oauth:token-type:id_token"]
)
def test_non_access_exchange_token_type_accepts_na(requested):
    token = IDaaSTokenResponse.from_dict({"access_token": "synthetic", "token_type": "n_a", "expires_in": 60})
    assert validate_token_response(token, 100, 101, requested) == 160
    assert token.token_type == "N_A"


def test_response_that_arrives_at_relative_deadline_is_expired():
    with pytest.raises(CredentialException, match="expired"):
        validate_token_response(_token(), 100, 160)
