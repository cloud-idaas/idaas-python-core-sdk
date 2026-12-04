"""The selected credential file is reread on every authentication."""

import pytest

from cloud_idaas.core import CredentialException
from cloud_idaas.core.implementation.authentication.oidc.file_oidc_token_provider import FileOidcTokenProvider


def test_reads_rotated_content_without_waiting_for_old_claims(tmp_path):
    path = tmp_path / "token"
    path.write_text("first-token\n")
    provider = FileOidcTokenProvider(str(path))
    assert provider.get_oidc_token_file_path() == str(path)
    assert provider.get_oidc_token() == "first-token"
    path.write_text("second-token\n")
    assert provider.get_oidc_token() == "second-token"


@pytest.mark.parametrize("path", [None, "", " ", 123])
def test_rejects_invalid_selected_path(path):
    with pytest.raises(CredentialException, match="OIDC token path must be nonempty"):
        FileOidcTokenProvider(path)


def test_missing_selected_file_fails_without_using_old_content(tmp_path):
    path = tmp_path / "token"
    path.write_text("old-token")
    provider = FileOidcTokenProvider(str(path))
    assert provider.get_oidc_token() == "old-token"
    path.unlink()
    with pytest.raises(CredentialException, match="Failed to read the selected OIDC token file"):
        provider.get_oidc_token()


def test_empty_selected_file_is_rejected(tmp_path):
    path = tmp_path / "token"
    path.write_text(" \n")
    with pytest.raises(CredentialException, match="Selected OIDC token file is empty"):
        FileOidcTokenProvider(str(path)).get_oidc_token()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [("directory", "IsADirectoryError"), ("permission", "PermissionError"), ("encoding", "UnicodeDecodeError")],
)
def test_read_failure_reports_only_the_safe_category(tmp_path, monkeypatch, caplog, failure, reason):
    path = tmp_path / "private-credential-path"
    if failure == "directory":
        path.mkdir()
    elif failure == "permission":

        def deny_read(*args, **kwargs):
            raise PermissionError(f"Unable to read {path}")

        monkeypatch.setattr("builtins.open", deny_read)
    else:
        path.write_bytes(b"invalid token bytes\xff")

    with pytest.raises(CredentialException) as caught:
        FileOidcTokenProvider(str(path)).get_oidc_token()

    assert caught.value.error_code == "OidcTokenReadError"
    assert reason in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert str(path) not in str(caught.value)
    assert str(path) not in caplog.text
