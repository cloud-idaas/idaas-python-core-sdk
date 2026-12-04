"""
IDaaS Python SDK - AWS EC2 PKCS7 Attested Document Provider

This module provides a PKCS7 attested document provider for AWS EC2.
"""

from cloud_idaas.core.exceptions import CredentialException
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_method import HttpMethod
from cloud_idaas.core.http.http_request import Builder
from cloud_idaas.core.provider.pkcs7_attested_document_provider import Pkcs7AttestedDocumentProvider


class AwsEc2Pkcs7AttestedDocumentProvider(Pkcs7AttestedDocumentProvider):
    """
    PKCS7 attested document provider for AWS EC2.

    IMDSv2 only; retrieves the RSA-2048 signed identity assertion accepted by EIAM.
    """

    def __init__(self, http_client=None, token_ttl_seconds=21600):
        if type(token_ttl_seconds) is not int or not 1 <= token_ttl_seconds <= 21600:
            raise ValueError("IMDSv2 TTL must be between 1 and 21600 seconds")
        self._http_client = http_client
        self._token_ttl_seconds = token_ttl_seconds

    def get_attested_document(self) -> str:
        """Fetch the RSA-2048 identity document using an IMDSv2 session token."""
        # Fixed metadata host; no caller-controlled URL and no IMDSv1 fallback.
        token_request = (
            Builder()
            .url("http://169.254.169.254/latest/api/token")
            .http_method(HttpMethod.PUT)
            .headers({"X-aws-ec2-metadata-token-ttl-seconds": [str(self._token_ttl_seconds)]})
            .build()
        )
        token = HttpClientFactory.send(token_request, self._http_client).body
        if not isinstance(token, str) or not token.strip() or any(ord(char) < 32 for char in token.strip()):
            raise CredentialException("EmptyEc2MetadataToken", "Invalid IMDSv2 session token")
        request = (
            Builder()
            .url("http://169.254.169.254/latest/dynamic/instance-identity/rsa2048")
            .http_method(HttpMethod.GET)
            .headers({"X-aws-ec2-metadata-token": [token.strip()]})
            .build()
        )
        document = HttpClientFactory.send(request, self._http_client).body
        if not isinstance(document, str) or not document.strip():
            raise CredentialException("EmptyEc2IdentityDocument", "Empty RSA-2048 identity document")
        return "".join(document.split())
