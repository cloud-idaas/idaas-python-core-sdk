from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Optional

from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.exceptions import CredentialException


class IDaaSTokenExchangeCredentialProvider(ABC):
    @abstractmethod
    def get_credential(
        self,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str] = None,
        *,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
        scope: Optional[str] = None,
        audience: Optional[str] = None,
        extra_parameters: Optional[dict] = None,
        authentication: Optional[Mapping[str, str]] = None,
    ) -> IDaaSTokenResponse:
        """Return the issued token, granted scope, token type and lifetime.

        Implementations may accept keyword options for actor tokens, audience,
        scope, explicit authentication and extension form fields.
        """
        raise NotImplementedError

    def get_issued_token(
        self,
        subject_token: str,
        subject_token_type: str,
        requested_token_type: Optional[str] = None,
        **options,
    ) -> str:
        """Return only the issued token value from the exchange response."""
        credential = self.get_credential(
            subject_token=subject_token,
            subject_token_type=subject_token_type,
            requested_token_type=requested_token_type,
            **options,
        )
        value = credential.get_access_token()
        if value is None:
            raise CredentialException("InvalidTokenResponse", "Missing issued token")
        return value
