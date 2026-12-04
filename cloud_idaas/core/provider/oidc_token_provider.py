"""
IDaaS Python SDK - OIDC Token Provider
"""

from abc import ABC, abstractmethod
from typing import Optional


class OidcTokenProvider(ABC):
    """
    Interface for OIDC token provider.
    """

    @abstractmethod
    def get_oidc_token(self) -> Optional[str]:
        """
        Get the OIDC token.

        Returns:
            The OIDC token string, or None if unavailable.
        """
        pass
