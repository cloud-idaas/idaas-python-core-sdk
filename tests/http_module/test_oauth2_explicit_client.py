"""调用方显式 HTTP 客户端应覆盖所有机器认证请求。"""

import json
from unittest.mock import patch

import pytest
import urllib3

from cloud_idaas.core.config import IDaaSClientConfig
from cloud_idaas.core.factory.idaas_credential_provider_factory import IDaaSCredentialProviderFactory
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_client import HttpClient
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.http.oauth2_token_util import OAuth2TokenUtil


class CallerClient(HttpClient):
    def __init__(self):
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        return HttpResponse(
            200,
            json.dumps({"access_token": "offline-token", "token_type": "Bearer", "expires_in": 3600}),
        )


@pytest.mark.parametrize(
    "operation,args",
    [
        (
            "get_token_with_client_secret_basic",
            ("client", "secret", "https://token.invalid", "scope"),
        ),
        (
            "get_token_with_client_secret_post",
            ("client", "secret", "https://token.invalid", "scope"),
        ),
        (
            "get_token_with_client_assertion",
            ("client", "assertion", "https://token.invalid", "scope"),
        ),
        (
            "get_token_with_pca",
            (
                "client",
                "afc",
                "certificate",
                "chain",
                "assertion",
                "https://token.invalid",
                "scope",
            ),
        ),
        (
            "get_token_with_pkcs7_attested_document",
            ("client", "afc", "document", "https://token.invalid", "scope"),
        ),
        (
            "get_token_with_oidc_federated_credential",
            ("client", "afc", "identity", "https://token.invalid", "scope"),
        ),
    ],
)
def test_machine_auth_uses_caller_http_client(operation, args):
    client = CallerClient()
    with patch.object(
        HttpClientFactory,
        "get_default_http_client",
        side_effect=AssertionError("default transport used"),
    ):
        with patch("cloud_idaas.core.http.oauth2_token_util.validate_pca_certificates"):
            token = getattr(OAuth2TokenUtil, operation)(*args, http_client=client)
    assert token.access_token == "offline-token"
    assert len(client.requests) == 1
    assert client.requests[0].url == "https://token.invalid"


@pytest.mark.parametrize(
    ("init_mode", "expected_timeouts"),
    [("file", (2.0, 3.0)), ("object", (2.0, 3.0)), ("object_without_http", (5.0, 10.0))],
)
def test_factory_applies_timeouts_to_token_request(init_mode, expected_timeouts, monkeypatch, tmp_path):
    config = {
        "idaasInstanceId": "test-instance",
        "clientId": "test-client",
        "issuer": "https://token.example.invalid",
        "tokenEndpoint": "https://token.example.invalid/token",
        "scope": "urn:cloud:idaas:pam|.all",
        "authnConfiguration": {
            "authnMethod": "CLIENT_SECRET_BASIC",
            "clientSecretEnvVarName": "TEST_CLIENT_SECRET",
        },
        "httpConfiguration": {"connectTimeout": 2000, "readTimeout": 3000},
    }
    monkeypatch.setenv("TEST_CLIENT_SECRET", "offline-secret")
    monkeypatch.setattr(HttpClientFactory, "_singleton_client", None)
    HttpClientFactory.get_default_http_client()
    observed_timeouts = []

    def send(pool, **kwargs):
        assert kwargs["method"] == "POST"
        timeout = pool.connection_pool_kw["timeout"]
        observed_timeouts.append((timeout.connect_timeout, timeout.read_timeout))
        return urllib3.HTTPResponse(
            status=200, body=b'{"access_token":"offline-token","token_type":"Bearer","expires_in":3600}'
        )

    monkeypatch.setattr(urllib3.PoolManager, "request", send)
    factory = IDaaSCredentialProviderFactory
    factory.reset()
    try:
        if init_mode == "file":
            config_path = tmp_path / "client-config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            factory.init(str(config_path))
        else:
            client_config = IDaaSClientConfig.from_dict(config)
            if init_mode == "object_without_http":
                client_config.http_configuration = type(client_config.http_configuration)()
            factory.init_with_config(client_config)
        assert factory.get_idaas_credential_provider().get_oidc_token() == "offline-token"
        assert observed_timeouts == [expected_timeouts]
    finally:
        factory.reset()
