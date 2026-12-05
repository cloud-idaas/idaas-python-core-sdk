from unittest.mock import Mock, patch

import pytest

from cloud_idaas.core import AlibabaCloudEcsAttestedDocumentProvider
from cloud_idaas.core.exceptions import CacheException, CredentialException


@pytest.mark.parametrize("token", ["", "   ", "\r\n\t"])
def test_empty_metadata_token_never_requests_document(token):
    provider = AlibabaCloudEcsAttestedDocumentProvider.builder().idaas_instance_id("test-instance").build()
    with patch(
        "cloud_idaas.core.implementation.authentication.pkcs7.alibaba_cloud_ecs_attested_document_provider._HTTP_CLIENT"
    ) as client:
        client.send.return_value = Mock(body=token)
        with pytest.raises(CacheException) as failure:
            provider.get_attested_document()
        assert isinstance(failure.value.cause, CredentialException)
        assert client.send.call_count == 1
    provider.close()


@pytest.mark.parametrize("document", ["", " \r\n"])
def test_empty_metadata_document_is_rejected(document):
    provider = AlibabaCloudEcsAttestedDocumentProvider.builder().idaas_instance_id("test-instance").build()
    with patch(
        "cloud_idaas.core.implementation.authentication.pkcs7.alibaba_cloud_ecs_attested_document_provider._HTTP_CLIENT"
    ) as client:
        client.send.side_effect = [Mock(body="metadata-token"), Mock(body=document)]
        with pytest.raises(CacheException) as failure:
            provider.get_attested_document()
        assert isinstance(failure.value.cause, CredentialException)
        assert client.send.call_count == 2
    provider.close()
