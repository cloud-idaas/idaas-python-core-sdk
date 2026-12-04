"""
Unit tests for AwsEc2Pkcs7AttestedDocumentProvider
"""

from unittest.mock import Mock

import pytest

from cloud_idaas.core import (
    AwsEc2Pkcs7AttestedDocumentProvider,
    CredentialException,
)
from cloud_idaas.core.http.http_response import HttpResponse


class TestAwsEc2Pkcs7AttestedDocumentProvider:
    """Test cases for AwsEc2Pkcs7AttestedDocumentProvider."""

    def test_get_attested_document_rejects_empty_metadata_token(self):
        """Test that get_attested_document raises CredentialException."""
        client = Mock()
        client.send.return_value = HttpResponse(200, "")
        provider = AwsEc2Pkcs7AttestedDocumentProvider(client)

        with pytest.raises(CredentialException, match="Invalid IMDSv2 session token"):
            provider.get_attested_document()
