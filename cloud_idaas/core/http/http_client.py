"""
IDaaS Python SDK - HTTP Client Interface
"""

from abc import ABC, abstractmethod
from typing import Protocol

from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse


class _HttpTransport(Protocol):
    """Structural contract for caller-supplied HTTP transports."""

    def send(self, request: HttpRequest, /) -> HttpResponse:
        """Send a request and return its response."""
        ...


class HttpClient(ABC):
    """
    Interface for HTTP client.
    """

    @abstractmethod
    def send(self, request: HttpRequest) -> HttpResponse:
        """
        Send HTTP request.

        Args:
            request: HTTP request.

        Returns:
            HTTP response.
        """
        pass
