"""
IDaaS Python SDK - PKCS7 Attested Document Provider
"""

from abc import ABC, abstractmethod
from typing import Optional


class Pkcs7AttestedDocumentProvider(ABC):
    """
    Interface for PKCS7 attested document provider.
    """

    @abstractmethod
    def get_attested_document(self) -> Optional[str]:
        """
        Get the attested document.

        Returns:
            The attested document string, or None if unavailable.
        """
        pass
