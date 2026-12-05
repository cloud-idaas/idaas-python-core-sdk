import pytest

from cloud_idaas.core.exceptions import CredentialException
from cloud_idaas.core.implementation.authentication.oidc.file_oidc_token_provider import (
    FileOidcTokenProvider,
)


def test_directory_is_rejected_as_a_credential_source(tmp_path):
    with pytest.raises(CredentialException):
        FileOidcTokenProvider(str(tmp_path)).get_oidc_token()
