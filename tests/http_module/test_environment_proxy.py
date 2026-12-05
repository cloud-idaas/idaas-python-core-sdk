"""Environment proxy routing is explicitly enabled for HTTPS destinations."""

import json
import os
from unittest.mock import Mock, call

import pytest
import urllib3

from cloud_idaas.core.config.http_configuration import HttpConfiguration
from cloud_idaas.core.exceptions import ConfigException, HttpException
from cloud_idaas.core.factory.idaas_credential_provider_factory import IDaaSCredentialProviderFactory
from cloud_idaas.core.http import default_http_client
from cloud_idaas.core.http.default_http_client import DefaultHttpClient
from cloud_idaas.core.http.http_request import HttpRequest


@pytest.fixture(autouse=True)
def unset_environment_proxy_switch(monkeypatch):
    monkeypatch.delenv("IDAAS_USE_HTTPS_PROXY", raising=False)
    for name in ("idaas_use_https_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_proxy_config_defaults_and_roundtrip():
    assert HttpConfiguration().use_env_proxy is False
    config = HttpConfiguration.from_dict({"useEnvProxy": True})
    assert HttpConfiguration.copy(config) == config
    assert hash(HttpConfiguration.copy(config)) == hash(config)
    assert config.use_env_proxy
    assert HttpConfiguration.from_dict({"use_env_proxy": True}) == config
    assert HttpConfiguration() != config


@pytest.mark.parametrize("value", ["false", 1, None, {}])
def test_proxy_config_rejects_non_boolean(value):
    with pytest.raises(ValueError, match="boolean"):
        HttpConfiguration.from_dict({"useEnvProxy": value})


def test_initialization_reads_only_supported_proxy_variables_when_enabled(monkeypatch):
    values = {
        "IDAAS_USE_HTTPS_PROXY": "true",
        "HTTPS_PROXY": "http://proxy.example.invalid:3129",
        "IDAAS_NO_PROXY": "pam.example.invalid",
        "USE_HTTPS_PROXY": "false",
        "IDAAS_HTTPS_PROXY": "http://ignored.example.invalid:3128",
        "NO_PROXY": "*",
    }
    environ = Mock(spec=dict)
    environ.get.side_effect = values.get

    with monkeypatch.context() as context:
        context.setattr(os, "environ", environ)
        context.setattr(default_http_client, "_get_ca_bundle", lambda: None)
        DefaultHttpClient(use_env_proxy=False)
        environ.get.assert_not_called()
        client = DefaultHttpClient()

    assert environ.mock_calls == [
        call.get("IDAAS_USE_HTTPS_PROXY"),
        call.get("HTTPS_PROXY"),
    ]
    assert client._proxies == {"https": values["HTTPS_PROXY"]}


@pytest.mark.parametrize(
    ("proxy_config", "env_enabled", "proxy_host"),
    [
        (
            {
                "useHttpsProxy": True,
                "httpsProxy": " http://file-proxy.example.invalid:3128 ",
            },
            "false",
            "file-proxy.example.invalid",
        ),
        (
            {
                "useHttpsProxy": False,
                "httpsProxy": "http://ignored-file-proxy.example.invalid:3128",
                "useEnvProxy": False,
            },
            "true",
            "env-proxy.example.invalid",
        ),
        ({"useHttpsProxy": False, "httpsProxy": ""}, "true", "env-proxy.example.invalid"),
        ({"useHttpsProxy": False}, "false", None),
        ({"useHttpsProxy": False}, None, None),
        (
            {"useHttpsProxy": True, "httpsProxy": "http://file-proxy.example.invalid:3128"},
            "true",
            "file-proxy.example.invalid",
        ),
        ({"useHttpsProxy": True}, "true", None),
        (None, "true", "env-proxy.example.invalid"),
        ({"readTimeout": 3000}, "true", "env-proxy.example.invalid"),
        (None, None, None),
        (None, "false", None),
        ({"useEnvProxy": True}, None, "env-proxy.example.invalid"),
        ({"useEnvProxy": False}, "true", None),
    ],
)
def test_factory_applies_proxy_precedence_to_token_request(
    proxy_config, env_enabled, proxy_host, monkeypatch, tmp_path
):
    if env_enabled is not None:
        monkeypatch.setenv("IDAAS_USE_HTTPS_PROXY", env_enabled)
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.example.invalid:3128 ")
    monkeypatch.setenv("TEST_PROXY_CLIENT_SECRET", "offline-secret")
    config = {
        "idaasInstanceId": "test-instance",
        "clientId": "test-client",
        "issuer": "https://token.example.invalid",
        "tokenEndpoint": "https://token.example.invalid/token",
        "scope": "urn:cloud:idaas:pam|.all",
        "authnConfiguration": {
            "authnMethod": "CLIENT_SECRET_BASIC",
            "clientSecretEnvVarName": "TEST_PROXY_CLIENT_SECRET",
        },
    }
    if proxy_config is not None:
        config["httpConfiguration"] = proxy_config
    config_path = tmp_path / "client-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    observed = []

    def send(pool, **kwargs):
        assert kwargs["method"] == "POST"
        if isinstance(pool, urllib3.ProxyManager):
            assert pool.proxy.scheme == "http"
            observed.append(pool.proxy.host)
        else:
            observed.append(None)
        return urllib3.HTTPResponse(
            status=200, body=b'{"access_token":"offline-token","token_type":"Bearer","expires_in":3600}'
        )

    monkeypatch.setattr(urllib3.PoolManager, "request", send)
    factory = IDaaSCredentialProviderFactory
    factory.reset()
    try:
        factory.init(str(config_path))
        assert factory.get_idaas_credential_provider().get_bearer_token() == "offline-token"
        assert observed == [proxy_host]
    finally:
        factory.reset()


def test_invalid_environment_switch_reports_a_configuration_error(monkeypatch):
    monkeypatch.setenv("IDAAS_USE_HTTPS_PROXY", "invalid")
    with pytest.raises(ConfigException, match=r"\bIDAAS_USE_HTTPS_PROXY must be true or false$"):
        DefaultHttpClient()


def test_lowercase_proxy_variables_are_used_with_warnings(monkeypatch, caplog):
    settings = {
        "IDAAS_USE_HTTPS_PROXY": "true",
        "HTTPS_PROXY": "http://user:synthetic-secret@proxy.example.invalid:3129",
    }
    for name, value in settings.items():
        monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(name.lower(), value)

    client = DefaultHttpClient()

    assert client._get_http("https://token.example.invalid").proxy.host == "proxy.example.invalid"
    assert caplog.messages == [
        f"Using lowercase proxy environment variable {name.lower()}. Prefer {name}." for name in settings
    ]


@pytest.mark.parametrize("address", ["http://preferred.example.invalid:3128", ""])
def test_uppercase_proxy_variables_override_lowercase_including_empty_values(address, monkeypatch, caplog):
    monkeypatch.setenv("IDAAS_USE_HTTPS_PROXY", "true")
    monkeypatch.setenv("HTTPS_PROXY", address)
    monkeypatch.setenv("idaas_use_https_proxy", "false")
    monkeypatch.setenv("https_proxy", "http://ignored.example.invalid:3128")

    client = DefaultHttpClient()

    assert client._proxies == {"https": address}
    assert caplog.messages == []


def test_file_proxy_configuration_is_copied_without_exposing_proxy_url():
    config = HttpConfiguration.from_dict(
        {"useHttpsProxy": True, "httpsProxy": "http://user:secret@proxy.example.invalid:3128"}
    )
    copy = HttpConfiguration.copy(config)
    assert copy == config
    assert hash(copy) == hash(config)
    copy.https_proxy = "http://different.invalid:3128"
    assert copy != config
    assert config.https_proxy == "http://user:secret@proxy.example.invalid:3128"
    assert "secret" not in repr(config)


def test_proxy_selection_and_environment_snapshot(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3129")
    monkeypatch.setenv("https_proxy", "http://ignored.example.invalid:3130")
    client = DefaultHttpClient(2000, 3000, use_env_proxy=True)
    monkeypatch.setenv("HTTPS_PROXY", "http://later.example.invalid:9999")
    proxy = client._get_http("https://token.example.invalid:443")
    assert proxy.proxy.host == "proxy.example.invalid"
    assert client._get_http("https://pam.example.invalid") is proxy
    assert proxy.connection_pool_kw["timeout"].connect_timeout == 2
    assert proxy.connection_pool_kw["timeout"].read_timeout == 3
    retries = proxy.connection_pool_kw["retries"]
    assert getattr(retries, "total", retries) is False
    assert proxy.connection_pool_kw["cert_reqs"] == client._http.connection_pool_kw["cert_reqs"]
    assert DefaultHttpClient()._get_http("https://token.example.invalid").__class__.__name__ == "PoolManager"


@pytest.mark.parametrize("file_enabled", [False, True])
def test_legacy_bypass_settings_do_not_affect_https_routing(monkeypatch, file_enabled):
    for name in ("IDAAS_NO_PROXY", "idaas_no_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "*")
    proxy_address = "http://proxy.example.invalid:3128"
    monkeypatch.setenv("IDAAS_USE_HTTPS_PROXY", "true")
    monkeypatch.setenv("HTTPS_PROXY", proxy_address)
    config = HttpConfiguration.from_dict({"useHttpsProxy": file_enabled, "httpsProxy": proxy_address, "noProxy": "*"})

    client = DefaultHttpClient(proxy_configuration=config)

    assert not hasattr(config, "no_proxy")
    assert client._get_http("https://pam.example.invalid").proxy.host == "proxy.example.invalid"


def test_proxy_auth_is_only_sent_to_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass%40word@proxy.example.invalid:3129")
    client = DefaultHttpClient(use_env_proxy=True)
    proxy = client._get_http("https://token.example.invalid")
    assert proxy.proxy.auth is None
    assert "proxy-authorization" in proxy.proxy_headers
    assert "proxy-authorization" not in client._http.headers


def test_only_https_destinations_use_the_environment_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://ignored.example.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3129")
    client = DefaultHttpClient(use_env_proxy=True)

    assert client._get_http("http://service.example.invalid") is client._http
    manager = client._get_http("https://service.example.invalid")
    assert isinstance(manager, urllib3.ProxyManager)
    assert manager.proxy.scheme == "http"
    assert manager.proxy.host == "proxy.example.invalid"


def test_https_proxy_address_requires_idaas_switch(monkeypatch):
    monkeypatch.setenv("USE_HTTPS_PROXY", "true")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3128")
    client = DefaultHttpClient()
    assert client._get_http("https://service.example.invalid") is client._http


def test_unsupported_proxy_addresses_are_ignored_when_enabled(monkeypatch):
    monkeypatch.setenv("IDAAS_USE_HTTPS_PROXY", "true")
    monkeypatch.setenv("HTTP_PROXY", "http://ignored.example.invalid:3128")
    monkeypatch.setenv("IDAAS_HTTPS_PROXY", "http://ignored.example.invalid:3128")
    client = DefaultHttpClient()
    assert client._get_http("https://service.example.invalid") is client._http


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize(
    "host",
    [
        "100.100.100.200",
        "169.254.169.254",
        "[fd00:ec2::254]",
        "[fd00:0ec2:0:0:0:0:0:0254]",
        "metadata.google.internal",
        "METADATA.GOOGLE.INTERNAL.",
        "[fd20:ce::254]",
        "[fd20:00ce:0:0:0:0:0:0254]",
        "metadata.tencentyun.com",
        "METADATA.TENCENTYUN.COM.",
        "169.254.0.23",
        "169.254.10.10",
    ],
)
def test_instance_metadata_remains_direct(scheme, host, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3129")
    client = DefaultHttpClient(use_env_proxy=True)
    assert client._get_http(f"{scheme}://{host}/latest/meta-data/") is client._http
    assert isinstance(client._get_http("https://metadata.tencentyun.com.example.invalid"), urllib3.ProxyManager)
    assert isinstance(client._get_http("https://metadata.google.internal.example.invalid"), urllib3.ProxyManager)


def test_proxy_failure_is_sanitized_without_direct_fallback(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3129")
    client = DefaultHttpClient(use_env_proxy=True)
    url = "https://token.example.invalid"
    proxy = client._get_http(url)

    def fail_proxy(**kwargs):
        raise urllib3.exceptions.ProxyError("private proxy detail", OSError("private credential"))

    def unexpected_direct(**kwargs):
        pytest.fail("Proxy failure fell back to a direct request")

    monkeypatch.setattr(proxy, "request", fail_proxy)
    monkeypatch.setattr(client._http, "request", unexpected_direct)
    with pytest.raises(HttpException) as error:
        client.send(HttpRequest.builder().url(url).build())
    assert "private" not in str(error.value)
    assert error.value.error_code == "ProxyError"
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
