"""
IDaaS Python SDK - File OIDC Token Provider
"""

from cloud_idaas.core.exceptions import CredentialException
from cloud_idaas.core.provider.oidc_token_provider import OidcTokenProvider


class FileOidcTokenProvider(OidcTokenProvider):
    """Read the selected file on every authentication, allowing ServiceAccount rotation."""

    def __init__(self, oidc_token_file_path: str):
        if not isinstance(oidc_token_file_path, str) or not oidc_token_file_path.strip():
            raise CredentialException("InvalidOidcTokenPath", "OIDC token path must be nonempty")
        self._oidc_token_file_path = oidc_token_file_path

    def get_oidc_token_file_path(self) -> str:
        """Return the selected token file path."""
        return self._oidc_token_file_path

    def get_oidc_token(self) -> str:
        """Read the current nonempty token from the selected file."""
        try:
            # @sec-exempt: path-traversal - trusted application configuration selects the credential file.
            with open(self._oidc_token_file_path, encoding="utf-8") as token_file:
                token = token_file.read().strip()
        except (OSError, ValueError) as error:
            failure_reason = type(error).__name__
        else:
            if token:
                return token
            raise CredentialException("EmptyOidcToken", "Selected OIDC token file is empty")

        # The original exception can contain the configured credential path or token bytes.
        raise CredentialException(
            "OidcTokenReadError", f"Failed to read the selected OIDC token file ({failure_reason})"
        )
