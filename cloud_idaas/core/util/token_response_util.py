"""Validation of token responses before credentials are exposed or cached."""

from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.exceptions import CredentialException


def validate_token_response(response, started: float, now: float, requested_token_type=None) -> int:
    """Normalize a valid token and return its conservative Unix-second deadline."""
    if not isinstance(response, IDaaSTokenResponse):
        raise CredentialException(error_message="Invalid token response")
    if not isinstance(response.access_token, str) or not response.access_token.strip():
        raise CredentialException(error_message="Token response is missing access_token")
    allowed_types = ["bearer"]
    if requested_token_type in ("urn:ietf:params:oauth:token-type:jwt", "urn:ietf:params:oauth:token-type:id_token"):
        allowed_types.append("n_a")
    if not isinstance(response.token_type, str) or response.token_type.lower() not in allowed_types:
        raise CredentialException(error_message="Token response has invalid token_type")
    if type(response.expires_in) is not int or response.expires_in <= 0:
        raise CredentialException(error_message="Token response has invalid expires_in")
    deadline = int(started) + response.expires_in
    if response.expires_at is not None:
        if type(response.expires_at) is not int:
            raise CredentialException(error_message="Token response has invalid expires_at")
        deadline = min(deadline, response.expires_at)
    if deadline <= now:
        raise CredentialException(error_message="Token response is expired")
    response.expires_at = deadline
    response.token_type = "Bearer" if response.token_type.lower() == "bearer" else "N_A"
    return deadline
