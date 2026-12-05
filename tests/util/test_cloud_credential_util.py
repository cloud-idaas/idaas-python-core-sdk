"""Validate untrusted cloud material while preserving optional raw fields."""

from datetime import datetime, timezone

import pytest

from cloud_idaas.core import CloudCredentialUtil, CredentialException

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
FUTURE = int(NOW.timestamp()) + 3600
FIELDS = [
    ("aws", "awsStsToken", ("accessKeyId", "secretAccessKey", "sessionToken")),
    ("alibaba", "alibabaCloudStsToken", ("accessKeyId", "accessKeySecret", "securityToken")),
    ("tencent", "tencentCloudStsToken", ("tmpSecretId", "tmpSecretKey", "token")),
]


@pytest.mark.parametrize(
    "endpoint,expected",
    [
        ("pam.example.com", ("https", "pam.example.com")),
        ("pam.example.com:8443/", ("https", "pam.example.com:8443")),
        ("http://pam.example.com:8080/", ("http", "pam.example.com:8080")),
        ("https://pam.example.com/", ("https", "pam.example.com")),
        ("[::1]:8443", ("https", "[::1]:8443")),
        (" pam.example.com ", ("https", "pam.example.com")),
    ],
)
def test_endpoint_normalization(endpoint, expected):
    assert CloudCredentialUtil.normalize_endpoint(endpoint) == expected


@pytest.mark.parametrize(
    "endpoint",
    [
        None,
        12,
        [],
        "",
        " ",
        "https://pam.\nexample.com",
        "https://pam.example.com\t",
        "https://pam .example.com",
        "ftp://pam.example.com",
        "https://",
        "https://user:secret@pam.example.com",
        "https://pam.example.com/path",
        "https://pam.example.com/?q=token",
        "https://pam.example.com/#token",
        "pam.example.com:65536",
        "pam.example.com:port",
        "https://[invalid",
        "//pam.example.com",
    ],
)
def test_invalid_endpoint_rejected_without_echoing_input(endpoint):
    with pytest.raises(ValueError) as caught:
        CloudCredentialUtil.normalize_endpoint(endpoint)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("cloud,name,fields", FIELDS)
def test_complete_credential_uses_earliest_deadline_in_utc(cloud, name, fields):
    token = dict.fromkeys(fields, "synthetic")
    token.update(expiredTime=FUTURE + 60, expiration="2030-01-01T03:00:00+02:00")
    role = {name: token, "accessCredentialExpiresAt": FUTURE - 60}
    actual, deadline = CloudCredentialUtil.validate_credential(role, cloud, now=NOW)
    assert actual is token
    assert deadline == datetime.fromtimestamp(FUTURE - 60, timezone.utc)
    assert deadline.tzinfo == timezone.utc


@pytest.mark.parametrize("cloud,name,fields", FIELDS)
def test_optional_raw_fields_remain_optional_and_unmodified(cloud, name, fields):
    token = {"vendorExtension": {"value": "unchanged"}}
    role = {name: token, "extra": []}
    assert CloudCredentialUtil.validate_response(role, now=NOW) is None
    assert role == {name: {"vendorExtension": {"value": "unchanged"}}, "extra": []}
    with pytest.raises(CredentialException, match="incomplete"):
        CloudCredentialUtil.validate_credential(role, cloud, now=NOW)


@pytest.mark.parametrize("cloud,name,fields", FIELDS)
@pytest.mark.parametrize("invalid", [None, "", " \t", 123, False, [], {}])
def test_supplied_sts_fields_require_nonblank_strings(cloud, name, fields, invalid):
    token = dict.fromkeys(fields, "synthetic")
    token[fields[-1]] = invalid
    with pytest.raises(CredentialException):
        CloudCredentialUtil.validate_credential({name: token}, cloud, now=NOW)


@pytest.mark.parametrize("invalid", [None, [], 42, "synthetic", {}, {"unknownToken": {}}, {"awsStsToken": []}])
def test_invalid_role_or_token_shapes_are_safe_credential_failures(invalid):
    with pytest.raises(CredentialException):
        CloudCredentialUtil.validate_response(invalid, now=NOW)


@pytest.mark.parametrize(
    "field,value",
    [
        ("accessCredentialExpiresAt", None),
        ("accessCredentialExpiresAt", False),
        ("accessCredentialExpiresAt", 0),
        ("accessCredentialExpiresAt", int(NOW.timestamp())),
        ("accessCredentialExpiresAt", "2099"),
        ("accessCredentialExpiresAt", 10**100),
        ("expiredTime", -1),
        ("expiredTime", 1.5),
        ("expiredTime", {}),
        ("expiration", None),
        ("expiration", ""),
        ("expiration", 123),
        ("expiration", "2030-01-01T01:00:00"),
        ("expiration", "2030-01-01T00:00:00Z"),
        ("expiration", "2030-99-01T01:00:00Z"),
    ],
)
def test_every_supplied_deadline_must_be_legal_and_future(field, value):
    role = {"awsStsToken": {"expiredTime": FUTURE}}
    target = role if field == "accessCredentialExpiresAt" else role["awsStsToken"]
    target[field] = value
    with pytest.raises(CredentialException) as caught:
        CloudCredentialUtil.validate_response(role, now=NOW)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "epoch, iso, code",
    [
        (int(NOW.timestamp()), "2030-01-01T01:00:00Z", "ExpiredCredential"),
        (FUTURE, "2030-01-01T00:00:00Z", "ExpiredCredential"),
        (int(NOW.timestamp()), "malformed", None),
    ],
)
def test_deadline_error_code_distinguishes_expired_and_malformed_values(epoch, iso, code):
    token = dict.fromkeys(FIELDS[0][2], "synthetic")
    token["expiration"] = iso
    with pytest.raises(CredentialException) as caught:
        CloudCredentialUtil.validate_credential({"awsStsToken": token, "accessCredentialExpiresAt": epoch}, "aws", NOW)
    assert caught.value.error_code == code


def test_complete_credentials_need_a_deadline_but_accept_epoch_or_iso_sources():
    token = dict.fromkeys(FIELDS[0][2], "synthetic")
    with pytest.raises(CredentialException, match="no deadline"):
        CloudCredentialUtil.validate_credential({"awsStsToken": token}, "aws", now=NOW)
    token["expiration"] = "2030-01-01T01:00:00Z"
    assert CloudCredentialUtil.validate_credential({"awsStsToken": token}, "aws", now=NOW)[1].timestamp() == FUTURE
    with pytest.raises(CredentialException, match="incomplete"):
        CloudCredentialUtil.validate_credential({"awsStsToken": token}, "tencent", now=NOW)


def test_default_clock_validates_future_material():
    role = {"awsStsToken": dict.fromkeys(FIELDS[0][2], "synthetic"), "accessCredentialExpiresAt": 4102444800}
    assert CloudCredentialUtil.validate_credential(role, "aws")[1].year == 2100
