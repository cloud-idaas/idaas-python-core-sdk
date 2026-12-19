"""89014092: public configuration, token, transport and lifecycle contracts."""

import base64
import json
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
import pytest
import urllib3
from cryptography.hazmat.primitives.asymmetric import rsa

from cloud_idaas.core import (
    CacheException,
    ConfigException,
    CredentialException,
    IDaaSClientConfig,
    IDaaSMachineTokenExchangeCredentialProvider,
    IDaaSTokenResponse,
    OAuth2Constants,
    OAuth2TokenUtil,
    RefreshResult,
    StaleValueBehavior,
)
from cloud_idaas.core import (
    IDaaSCredentialProviderFactory as Factory,
)
from cloud_idaas.core.cache import cached_result_supplier as cache_module
from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier
from cloud_idaas.core.cache.strategy.non_blocking_prefetch_strategy import NonBlockingPrefetchStrategy
from cloud_idaas.core.config import HttpConfiguration, UserAgentConfig
from cloud_idaas.core.constants import AuthenticationConstants
from cloud_idaas.core.exceptions import ClientException, ServerException
from cloud_idaas.core.http.default_http_client import DefaultHttpClient, HttpClientFactory
from cloud_idaas.core.http.http_method import HttpMethod
from cloud_idaas.core.http.http_request import Builder
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.implementation.authentication.oidc.file_oidc_token_provider import FileOidcTokenProvider
from cloud_idaas.core.implementation.authentication.pkcs7.aws_ec2_pkcs7_attested_document_provider import (
    AwsEc2Pkcs7AttestedDocumentProvider,
)

TEST_CLIENT_SECRET = "test-only-key-with-special-chars-sëcret+&=%:"


def response_data(**changes):
    return dict(
        access_token="access",
        token_type="bearer",
        expires_in=100,
        scope="api|read",
        issued_token_type=OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
        **changes,
    )


class Capture:
    def __init__(self):
        self.requests = []
        self.fail = False

    def send(self, request):
        self.requests.append(request)
        if request.url.startswith(("http://169.254.169.254/", "http://100.100.100.200/")):
            return HttpResponse(200, "session" if request.method == HttpMethod.PUT else "signed-document")
        if self.fail:
            raise ClientException("invalid_client", "Authentication failed", status_code=401)
        return HttpResponse(200, json.dumps(response_data()))


@pytest.fixture
def transport(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    capture = Capture()
    HttpClientFactory.set_http_client(capture)
    monkeypatch.setenv("CONTRACT_SECRET", TEST_CLIENT_SECRET)
    yield capture
    Factory.reset()
    HttpClientFactory.reset()


def configuration(**changes):
    data = {
        "idaasInstanceId": "instance",
        "clientId": "client",
        "issuer": "https://example.test/oauth2",
        "tokenEndpoint": "https://example.test/oauth2/token",
        "scope": "api|read",
        "authnConfiguration": {"authnMethod": "CLIENT_SECRET_BASIC", "clientSecretEnvVarName": "CONTRACT_SECRET"},
    }
    data.update(changes)
    return IDaaSClientConfig.from_dict(data)


@pytest.mark.parametrize("method", ["CLIENT_SECRET_BASIC", "CLIENT_SECRET_POST", "CLIENT_SECRET_JWT"])
def test_public_initialization_authenticates_and_uses_special_characters(transport, method):
    config = configuration(
        clientId="clïent+&=%", authnConfiguration={"authnMethod": method, "clientSecretEnvVarName": "CONTRACT_SECRET"}
    )
    Factory.init_with_config(config)
    request = transport.requests[0]
    assert Factory._initialized
    assert Factory.get_idaas_credential_provider().get_bearer_token() == "access"
    assert len(transport.requests) == 1
    assert "idaas-python-core-sdk/" in request.headers["User-Agent"][0]
    if method == "CLIENT_SECRET_BASIC":
        assert "client_id" not in request.form_body and "client_secret" not in request.form_body
        encoded = request.headers["Authorization"][0].split()[1]
        assert base64.b64decode(encoded).decode() == f"clïent+&=%:{TEST_CLIENT_SECRET}"
    elif method == "CLIENT_SECRET_POST":
        assert request.form_body["client_secret"] == [TEST_CLIENT_SECRET]
    else:
        assertion = request.form_body["client_assertion"][0]
        assert (
            jwt.decode(assertion, TEST_CLIENT_SECRET, algorithms=["HS256"], audience=config.token_endpoint)["sub"]
            == config.client_id
        )


def test_initialization_failure_is_retryable_and_does_not_publish_provider(transport):
    transport.fail = True
    with pytest.raises(CacheException):
        Factory.init_with_config(configuration())
    assert not Factory._initialized and not Factory._credential_providers
    transport.fail = False
    Factory.init_with_config(configuration())
    assert Factory.get_idaas_credential_provider().get_bearer_token() == "access"


def test_file_and_object_have_same_warmup_and_configuration(transport, tmp_path):
    config = configuration()
    config.http_configuration.user_agent_hostname = "worker"
    Factory.init_with_config(config)
    object_request = transport.requests[-1]
    Factory.reset()
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "idaasInstanceId": "instance",
                "clientId": "client",
                "issuer": "https://example.test/oauth2",
                "tokenEndpoint": "https://example.test/oauth2/token",
                "scope": "api|read",
                "authnConfiguration": {
                    "authnMethod": "CLIENT_SECRET_BASIC",
                    "clientSecretEnvVarName": "CONTRACT_SECRET",
                },
                "httpConfiguration": {"userAgentHostname": "worker"},
            }
        )
    )
    Factory.init(str(path))
    assert transport.requests[-1].form_body == object_request.form_body
    assert transport.requests[-1].headers == object_request.headers


def test_equivalent_scopes_and_concurrent_first_creation_share_provider(transport):
    Factory.init_with_config(configuration(scope="api|read api|write"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        providers = list(
            pool.map(Factory.get_idaas_credential_provider_by_scope, [" api|write\tapi|read api|read "] * 16)
        )
    assert all(provider is Factory.get_idaas_credential_provider() for provider in providers)
    with ThreadPoolExecutor(max_workers=8) as pool:
        others = list(pool.map(Factory.get_idaas_credential_provider_by_scope, ["api|other"] * 16))
    assert all(provider is others[0] for provider in others)
    assert len(transport.requests) == 2
    assert Factory.get_idaas_credential_provider_by_scope("api|.all") is not providers[0]
    assert len(transport.requests) == 3


@pytest.mark.parametrize("scope", [None, "", " \t ", 42, "a|read b|write"])
def test_missing_or_invalid_scope_fails_before_authentication(transport, scope):
    with pytest.raises(ConfigException):
        Factory.init_with_config(configuration(scope=scope))
    assert not transport.requests and not Factory._initialized


@pytest.mark.parametrize(
    "field,value",
    [
        ("connect_timeout", 1999),
        ("read_timeout", 60001),
        ("read_timeout", None),
        ("connect_timeout", True),
        ("unsafe_ignore_ssl_cert", "false"),
    ],
)
def test_object_http_validation_precedes_authentication(transport, field, value):
    config = configuration()
    setattr(config.http_configuration, field, value)
    with pytest.raises(ConfigException):
        Factory.init_with_config(config)
    assert not transport.requests


def test_malformed_user_agent_metadata_sanitizes_without_blocking_authentication(transport):
    config = configuration()
    config.http_configuration.user_agent_application_name = "bad\r\nHeader: injected"
    config.http_configuration.user_agent = "invalid\r\noverride"
    config.http_configuration.user_agent_hostname_enabled = "false"
    Factory.init_with_config(config)
    assert len(transport.requests) == 1
    ua = transport.requests[0].headers["User-Agent"][0]
    assert ua.startswith("idaas-python-core-sdk/")
    assert "hostname/" not in ua
    assert "app/badHeader-injected" in ua
    assert "\r" not in ua and "\n" not in ua


@pytest.mark.parametrize(
    "auth",
    [
        {"authnMethod": "UNKNOWN"},
        {"authnMethod": ""},
        {"authnMethod": "CLIENT_SECRET_BASIC", "clientSecretEnvVarName": " "},
        {"authnMethod": "PLUGIN", "pluginName": "not-installed"},
        {"authnMethod": "OIDC", "applicationFederatedCredentialName": "fcp", "clientDeployEnvironment": "UNKNOWN"},
        {"authnMethod": "CLIENT_SECRET_BASIC", "clientSecretEnvVarName": "CONTRACT_SECRET", "identityType": "UNKNOWN"},
    ],
)
def test_invalid_authentication_configuration_is_rejected(transport, auth):
    with pytest.raises(ConfigException):
        Factory.init_with_config(configuration(authnConfiguration=auth))
    assert not transport.requests


@pytest.mark.parametrize(
    "field,value",
    [
        ("access_token", " "),
        ("access_token", 1),
        ("token_type", None),
        ("token_type", "Basic"),
        ("expires_in", 0),
        ("expires_in", -1),
        ("expires_in", True),
        ("expires_in", "100"),
        ("expires_in", float("nan")),
        ("expires_in", float("inf")),
        ("expires_at", 0),
        ("expires_at", float("inf")),
    ],
)
def test_invalid_token_results_are_rejected(field, value):
    data = response_data()
    data[field] = value
    with pytest.raises(CredentialException):
        IDaaSTokenResponse.from_dict(data).validate(time.time())


def test_token_deadline_uses_request_start_and_earlier_server_time():
    now = time.time()
    token = IDaaSTokenResponse.from_dict(response_data())
    assert token.validate(now - 30).expires_at == now + 70
    assert token.token_type == "Bearer"
    data = response_data()
    data["expires_at"] = now + 10
    assert IDaaSTokenResponse.from_dict(data).validate(now).expires_at == now + 10
    with pytest.raises(CredentialException):
        IDaaSTokenResponse.from_dict(response_data()).validate(now - 200)


def test_plugin_results_share_core_validation(transport):
    plugin = Mock()
    plugin.get_idaas_credential.return_value = IDaaSTokenResponse.from_dict(response_data())
    with patch(
        "cloud_idaas.core.util.plugin_credential_provider_util.PluginCredentialProviderUtil."
        "get_plugin_credential_provider",
        return_value=plugin,
    ):
        Factory.init_with_config(configuration(authnConfiguration={"authnMethod": "PLUGIN", "pluginName": "plugin"}))
        assert Factory.get_idaas_credential_provider().get_credential().token_type == "Bearer"
        assert not transport.requests
        plugin.get_idaas_credential.return_value = IDaaSTokenResponse()
        with pytest.raises(CredentialException):
            OAuth2TokenUtil.get_token_with_plugin("plugin", "api|read")


def test_plugin_transport_diagnostics_preserve_public_error_class(monkeypatch):
    plugin = Mock()
    plugin.get_idaas_credential.side_effect = ServerException("server_error", "plugin diagnostic", status_code=502)
    monkeypatch.setattr(
        "cloud_idaas.core.util.plugin_credential_provider_util.PluginCredentialProviderUtil.get_plugin_credential_provider",
        Mock(return_value=plugin),
    )
    with pytest.raises(ServerException) as caught:
        OAuth2TokenUtil.get_token_with_plugin("plugin", "api|read")
    assert (caught.value.status_code, caught.value.error_code) == (502, "server_error")
    assert caught.value.error_message == "plugin diagnostic" and caught.value.__context__ is None


@pytest.mark.parametrize("status,category", [(403, ClientException), (503, ServerException)])
@pytest.mark.parametrize("chain", ["sdk", "python"])
def test_plugin_wrapped_http_failure_has_an_independent_sanitized_cause(monkeypatch, status, category, chain):
    original = category("Denied", "scope unavailable; access_token=example-secret", "reqpre_42", status)
    nested = CredentialException("SourceFailed", "source error", cause=original)
    outer = CredentialException("PluginFailed", "plugin failed", cause=nested if chain == "sdk" else None)
    if chain == "python":
        outer.__cause__ = nested
    nested.__cause__ = outer  # A secondary cycle must not hide the classified SDK cause.
    plugin = Mock()
    plugin.get_idaas_credential.side_effect = outer
    monkeypatch.setattr(
        "cloud_idaas.core.util.plugin_credential_provider_util.PluginCredentialProviderUtil.get_plugin_credential_provider",
        Mock(return_value=plugin),
    )
    with pytest.raises(CredentialException) as caught:
        OAuth2TokenUtil.get_token_with_plugin("plugin", "api|read")
    assert caught.value.error_code == "PluginFailed"
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    cause = caught.value.cause
    assert isinstance(cause, category) and cause is not original
    assert (cause.status_code, cause.error_code, cause.request_id) == (status, "Denied", "reqpre_42")
    assert cause.error_message == "scope unavailable; access_token=<redacted>"
    assert cause.cause is None and cause.__traceback__ is None


def test_plugin_preserves_config_exception_for_existing_callers(monkeypatch):
    plugin = Mock()
    plugin.get_idaas_credential.side_effect = ConfigException("InvalidEndpoint", "bad endpoint; token=fixture")
    monkeypatch.setattr(
        "cloud_idaas.core.util.plugin_credential_provider_util.PluginCredentialProviderUtil.get_plugin_credential_provider",
        Mock(return_value=plugin),
    )
    with pytest.raises(ConfigException) as caught:
        OAuth2TokenUtil.get_token_with_plugin("plugin", "api|read")
    assert caught.value.error_code == "InvalidEndpoint"
    assert caught.value.error_message == "bad endpoint; token=<redacted>"


def test_plugin_unclassified_cycle_does_not_expose_original_exception(monkeypatch):
    plugin = Mock()
    original = RuntimeError("signing failed; x-acs-security-token: fixture")
    original.__cause__ = original
    plugin.get_idaas_credential.side_effect = original
    monkeypatch.setattr(
        "cloud_idaas.core.util.plugin_credential_provider_util.PluginCredentialProviderUtil.get_plugin_credential_provider",
        Mock(return_value=plugin),
    )
    with pytest.raises(CredentialException) as caught:
        OAuth2TokenUtil.get_token_with_plugin("plugin", "api|read")
    assert caught.value.cause is None and caught.value.__context__ is None
    assert caught.value.error_message == "signing failed; x-acs-security-token: <redacted>"


def test_exchange_is_per_request_and_preserves_delegation_and_results(transport):
    Factory.init_with_config(configuration())
    provider = Factory.get_idaas_token_exchange_credential_provider()
    for subject in ("subject-1", "subject-2"):
        result = provider.get_credential(
            subject,
            OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
            actor_token="actor",
            actor_token_type="urn:cloud:idaas:params:oauth:token-type:agi:actor-token",
            audience="api",
            scope="api|write",
            extra_parameters={"custom_parameter": "a+&=%汉字"},
        )
        assert result.scope == "api|read" and result.issued_token_type == OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE
        form = transport.requests[-1].form_body
        assert form["subject_token"] == [subject] and form["actor_token"] == ["actor"]
        assert form["scope"] == ["api|write"] and form["audience"] == ["api"]
        assert form["custom_parameter"] == ["a+&=%汉字"] and "client_id" not in form
    assert len(transport.requests) == 3


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param("The client cannot exchange its own subject token", id="self-issued"),
        pytest.param("The maximum number of token exchanges has been reached", id="exchange-limit"),
    ],
)
def test_exchange_propagates_eiam_policy_rejection_without_reusing_a_token(transport, monkeypatch, reason):
    Factory.init_with_config(configuration())
    provider = Factory.get_idaas_token_exchange_credential_provider()
    send = Mock(
        side_effect=[
            HttpResponse(200, json.dumps(response_data() | {"access_token": "previous-exchange"})),
            HttpResponse(400, json.dumps({"error": "invalid_request", "error_description": reason})),
            HttpResponse(200, json.dumps(response_data() | {"access_token": "next-exchange"})),
        ]
    )
    monkeypatch.setattr(transport, "send", send)

    assert provider.get_credential("allowed-subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE).access_token == (
        "previous-exchange"
    )
    with pytest.raises(ClientException) as caught:
        provider.get_credential("rejected-subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE)
    assert (caught.value.status_code, caught.value.error_code) == (400, "invalid_request")
    assert caught.value.error_message == reason
    assert "rejected-subject" not in str(caught.value)
    assert provider.get_credential("next-subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE).access_token == (
        "next-exchange"
    )

    forms = [call.args[0].form_body for call in send.call_args_list]
    assert [form["subject_token"] for form in forms] == [["allowed-subject"], ["rejected-subject"], ["next-subject"]]


@pytest.mark.parametrize(
    "options",
    [
        {"actor_token": "actor"},
        {"actor_token_type": "actor-type"},
        {"audience": ""},
        {"scope": ""},
        {"extra_parameters": {"client_secret": "injected"}},
        {"extra_parameters": {"grant_type": "override"}},
        {"extra_parameters": {"extension": 1}},
    ],
)
def test_invalid_exchange_input_fails_before_reading_credentials(transport, options):
    provider = IDaaSMachineTokenExchangeCredentialProvider(
        "client",
        "api|read",
        "https://example.test/token",
        client_secret_supplier=lambda: pytest.fail("must not read secret"),
    )
    with pytest.raises(ValueError):
        provider.get_credential("subject", "type", **options)
    assert not transport.requests


def test_oidc_reads_rotated_file_and_rejects_empty_or_missing(tmp_path):
    path = tmp_path / "token"
    path.write_text(" first ")
    provider = FileOidcTokenProvider(str(path))
    assert provider.get_oidc_token() == "first"
    path.write_text("second")
    assert provider.get_oidc_token() == "second"
    path.write_text(" ")
    with pytest.raises(CredentialException):
        provider.get_oidc_token()
    path.unlink()
    with pytest.raises(CredentialException):
        provider.get_oidc_token()


def test_selected_oidc_environment_missing_does_not_fall_back(transport, monkeypatch):
    monkeypatch.delenv("MISSING_OIDC_PATH", raising=False)
    config = configuration(
        authnConfiguration={
            "authnMethod": "OIDC",
            "clientDeployEnvironment": "KUBERNETES",
            "applicationFederatedCredentialName": "fcp",
            "oidcTokenFilePathEnvVarName": "MISSING_OIDC_PATH",
        }
    )
    with pytest.raises(ConfigException):
        Factory.init_with_config(config)
    assert not transport.requests and not Factory._initialized


def test_ec2_uses_imdsv2_then_rsa2048_without_fallback():
    client = Mock()
    client.send.side_effect = [HttpResponse(200, "session"), HttpResponse(200, " ab\ncd ")]
    assert AwsEc2Pkcs7AttestedDocumentProvider(client).get_attested_document() == "abcd"
    first, second = [call.args[0] for call in client.send.call_args_list]
    assert first.method == HttpMethod.PUT and first.url.endswith("/latest/api/token")
    assert first.headers["X-aws-ec2-metadata-token-ttl-seconds"] == ["21600"]
    assert second.url.endswith("/instance-identity/rsa2048")
    assert second.headers["X-aws-ec2-metadata-token"] == ["session"]
    client.reset_mock()
    client.send.side_effect = [HttpResponse(200, " ")]
    with pytest.raises(CredentialException):
        AwsEc2Pkcs7AttestedDocumentProvider(client).get_attested_document()
    assert client.send.call_count == 1


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param(None, id="matching-proof"),
        pytest.param("The AWS region does not match the trust condition", id="wrong-region"),
        pytest.param("The AWS instance does not match the binding", id="wrong-instance"),
        pytest.param("The signature time is outside the validity window", id="outside-window"),
    ],
)
def test_ec2_factory_submits_rsa2048_with_the_configured_binding(transport, monkeypatch, reason):
    config = configuration(
        authnConfiguration={
            "authnMethod": "PKCS7",
            "clientDeployEnvironment": "AWS_EC2",
            "applicationFederatedCredentialName": "ec2-binding",
        },
    )
    endpoint_response = (
        HttpResponse(200, json.dumps(response_data()))
        if reason is None
        else HttpResponse(400, json.dumps({"error": "invalid_client_assertion", "error_description": reason}))
    )
    send = Mock(
        side_effect=[HttpResponse(200, "test-imds-session"), HttpResponse(200, " U0lH\nTkVE "), endpoint_response]
    )
    monkeypatch.setattr(transport, "send", send)

    if reason is None:
        Factory.init_with_config(config)
        result = Factory.get_idaas_credential_provider().get_credential()
        assert result.access_token == "access" and result.scope == "api|read"
    else:
        with pytest.raises(CacheException) as caught:
            Factory.init_with_config(config)
        error = caught.value.cause
        assert isinstance(error, ClientException)
        assert (error.status_code, error.error_code) == (400, "invalid_client_assertion")
        with pytest.raises(ConfigException):
            Factory.get_idaas_credential_provider()

    session, proof, token = [call.args[0] for call in send.call_args_list]
    assert (session.method, session.url) == (HttpMethod.PUT, "http://169.254.169.254/latest/api/token")
    assert (proof.method, proof.url) == (
        HttpMethod.GET,
        "http://169.254.169.254/latest/dynamic/instance-identity/rsa2048",
    )
    assert proof.headers["X-aws-ec2-metadata-token"] == ["test-imds-session"]
    assert (token.method, token.url) == (HttpMethod.POST, config.token_endpoint)
    assert token.form_body == {
        "client_id": ["client"],
        "client_assertion": ["U0lHTkVE"],
        "client_assertion_type": ["urn:cloud:idaas:params:oauth:client-assertion-type:pkcs7-bearer"],
        "application_federated_credential_name": ["ec2-binding"],
        "grant_type": ["client_credentials"],
        "scope": ["api|read"],
    }


@pytest.mark.parametrize("strict", [False, True])
def test_cache_failure_policy_and_exact_hard_expiry(strict):
    now = [datetime.now(timezone.utc)]
    expired = now[0] + timedelta(seconds=1)
    old = RefreshResult("old", now[0], None, expired)
    supplier = CachedResultSupplier(
        lambda: (_ for _ in ()).throw(ValueError("failure")),
        clock=lambda: now[0],
        stale_value_behavior=StaleValueBehavior.STRICT if strict else StaleValueBehavior.LENIENT,
    )
    supplier._cached_value = old
    if strict:
        with pytest.raises(CacheException):
            supplier.get()
    else:
        assert supplier.get() == "old"
    now[0] = expired
    with pytest.raises(CacheException):
        supplier.get()


def test_prefetch_runs_in_background_and_waiters_share_new_value():
    now = [datetime.now(timezone.utc)]
    entered, release = threading.Event(), threading.Event()

    def refresh():
        entered.set()
        assert release.wait(2)
        return RefreshResult("new", now[0] + timedelta(seconds=1), None, now[0] + timedelta(seconds=2))

    supplier = CachedResultSupplier(
        refresh, NonBlockingPrefetchStrategy(), clock=lambda: now[0], stale_value_behavior=StaleValueBehavior.LENIENT
    )
    supplier._cached_value = RefreshResult(
        "old", now[0] + timedelta(seconds=0.8), now[0], now[0] + timedelta(seconds=1)
    )
    assert supplier.get() == "old" and entered.wait(2)
    now[0] += timedelta(seconds=0.8)
    with ThreadPoolExecutor(max_workers=2) as pool:
        waiter = pool.submit(supplier.get)
        release.set()
        assert waiter.result(2) == "new"
    assert supplier._cached_value.expires_at > now[0]


def test_refresh_timeout_never_delivers_expired_value():
    now = datetime.now(timezone.utc)
    supplier = CachedResultSupplier(
        lambda: pytest.fail("lock not acquired"), clock=lambda: now, stale_value_behavior=StaleValueBehavior.LENIENT
    )
    supplier._cached_value = RefreshResult("expired", now, None, now)
    supplier._refresh_lock = Mock()
    supplier._refresh_lock.acquire.return_value = False
    with pytest.raises(CacheException):
        supplier.get()


def test_strict_background_refresh_failure_is_visible_and_retryable():
    now = datetime.now(timezone.utc)
    clock = [now]
    entered, release = threading.Event(), threading.Event()
    fail = [True]

    def refresh():
        if fail[0]:
            entered.set()
            assert release.wait(2)
            raise ValueError("refresh failed")
        return RefreshResult("new", now + timedelta(seconds=5), None, now + timedelta(seconds=10))

    supplier = CachedResultSupplier(
        refresh, NonBlockingPrefetchStrategy(), clock=lambda: clock[0], stale_value_behavior=StaleValueBehavior.STRICT
    )
    supplier._cached_value = RefreshResult("old", now + timedelta(seconds=5), now, now + timedelta(seconds=10))
    assert supplier.get() == "old" and entered.wait(2)
    release.set()
    with supplier._refresh_lock:
        assert supplier._prefetch_handled_value is supplier._cached_value
    assert supplier.get() == "old"
    clock[0] = now + timedelta(seconds=5)
    with pytest.raises(CacheException):
        supplier.get()
    fail[0] = False
    assert supplier.get() == "new"


def test_short_token_jitter_keeps_prefetch_wait_expiry_order():
    now = datetime.now(timezone.utc)
    supplier = CachedResultSupplier(lambda: None, clock=lambda: now)
    supplier._handle_fetched_success(
        RefreshResult("short", now + timedelta(seconds=0.8), now + timedelta(seconds=0.6), now + timedelta(seconds=1))
    )
    result = supplier._cached_value
    assert now < result.prefetch_time < result.stale_time < result.expires_at


def test_user_agent_sources_components_overrides_and_failure(monkeypatch):
    config = HttpConfiguration.from_dict(
        {
            "userAgentHostname": "worker",
            "userAgentApplicationName": "app",
            "userAgentApplicationVersion": "2",
            "userAgentDeploymentEnvironment": "prod",
        }
    )
    component = ("idaas-python-pam-client-sdk", "1.0.0")
    config.user_agent_components = (component, component, (component[0], "2.0.0"))
    value = UserAgentConfig.get_user_agent_message(config)
    assert value.count("idaas-python-pam-client-sdk/1.0.0") == 1
    assert "idaas-python-pam-client-sdk/2.0.0" in value and "hostname/worker" in value
    assert "app/app app-version/2 deployment/prod" in value
    primary_value = UserAgentConfig.get_user_agent_message(
        config, primary_component=("idaas-python-pam-client-sdk", "1.0.0")
    )
    assert primary_value.startswith("idaas-python-pam-client-sdk/1.0.0 idaas-python-core-sdk/")
    config.user_agent_hostname_enabled = False
    assert "hostname/" not in UserAgentConfig.get_user_agent_message(config)
    config.user_agent = "custom/1"
    assert UserAgentConfig.get_user_agent_message(config) == "custom/1"
    config.user_agent = "invalid\r\noverride"
    assert UserAgentConfig.get_user_agent_message(config).startswith("idaas-python-core-sdk/")
    monkeypatch.setattr("socket.gethostname", Mock(side_effect=OSError()))
    monkeypatch.setattr("importlib.metadata.version", Mock(side_effect=RuntimeError()))
    value = UserAgentConfig.get_user_agent_message()
    assert "idaas-python-core-sdk/unknown" in value and "hostname/" not in value


@pytest.mark.parametrize(
    "status,body", [(HTTPStatus.UNAUTHORIZED, ""), (403, "[]"), (500, "null"), (502, "<html>error</html>")]
)
def test_http_errors_keep_class_status_and_available_code(status, body):
    client = DefaultHttpClient()
    response = SimpleNamespace(status=status, data=body.encode(), headers={})
    with pytest.raises(ClientException if status < 500 else ServerException) as caught:
        client._handle_response(response)
    assert caught.value.status_code == status and caught.value.error_code == str(int(status))


@pytest.mark.parametrize("kind", ["default", "returned-response", "raised-exception"])
def test_oauth_diagnostics_preserve_business_fields_and_mask_request_values(kind, monkeypatch):
    diagnostic = "Basic authentication failed; check the test-key credential"
    request_id = "support-request-05"
    body = json.dumps({"Code": "denied", "Message": diagnostic, "RequestId": request_id})
    if kind == "default":
        transport = DefaultHttpClient()
        monkeypatch.setattr(
            transport._http, "request", Mock(return_value=SimpleNamespace(status=403, data=body.encode()))
        )
    elif kind == "returned-response":
        transport = Mock(send=Mock(return_value=HttpResponse(403, body)))
    else:
        transport = Mock(send=Mock(side_effect=ClientException("denied", diagnostic, request_id, 403)))
    monkeypatch.setattr(HttpClientFactory, "_custom_client", transport)
    with pytest.raises(ClientException) as caught:
        OAuth2TokenUtil.get_token_with_client_secret_post("client", "test-key", "https://example.invalid/token", "read")
    error = caught.value
    assert (error.status_code, error.error_code, error.request_id) == (403, "denied", request_id)
    assert error.error_message == "Basic authentication failed; check the <redacted> credential"
    assert error.__context__ is None


def test_transport_timeouts_tls_and_error_code(transport):
    config = HttpConfiguration.from_dict({"connectTimeout": 2345, "readTimeout": 6789})
    HttpClientFactory.configure(config)
    HttpClientFactory._custom_client = None
    with patch("urllib3.PoolManager") as pool:
        client = HttpClientFactory.get_default_http_client()
        assert pool.call_args.kwargs["cert_reqs"] == ssl.CERT_REQUIRED
        assert pool.call_args.kwargs["timeout"].connect_timeout == 2.345
        assert pool.call_args.kwargs["timeout"].read_timeout == 6.789
        request = Builder().url("https://example.test").build()
        for error, category in (
            (urllib3.exceptions.ConnectTimeoutError("failure"), ClientException),
            (urllib3.exceptions.ReadTimeoutError(None, "/", "failure"), ServerException),
        ):
            client._http.request.side_effect = error
            with pytest.raises(category):
                client.send(request)
    config.unsafe_ignore_ssl_cert = True
    HttpClientFactory.configure(config)
    with patch("urllib3.PoolManager") as pool:
        HttpClientFactory.get_default_http_client()
        assert pool.call_args.kwargs["cert_reqs"] == ssl.CERT_NONE
    with pytest.raises(ClientException) as caught:
        DefaultHttpClient()._handle_response(
            SimpleNamespace(status=403, headers={}, data=b'{"error":"access_denied","request_id":"request"}')
        )
    assert caught.value.error_code == "access_denied" and caught.value.status_code == 403


@pytest.mark.parametrize(
    "method,environment",
    [
        ("PRIVATE_KEY_JWT", None),
        ("PCA", None),
        ("OIDC", "KUBERNETES"),
        ("PKCS7", "AWS_EC2"),
        ("PKCS7", "ALIBABA_CLOUD_ECS"),
    ],
)
def test_factory_authentication_wiring_is_shared_by_normal_and_exchange(
    transport, monkeypatch, tmp_path, method, environment
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    monkeypatch.setenv("CONTRACT_PRIVATE_KEY", pem)
    path = tmp_path / "source"
    path.write_text("oidc-source")
    auth = {
        "authnMethod": method,
        "privateKeyEnvVarName": "CONTRACT_PRIVATE_KEY",
        "applicationFederatedCredentialName": "fcp",
        "clientX509Certificate": "certificate",
        "x509CertChains": "chain",
        "oidcTokenFilePath": str(path),
    }
    if method == "PCA":
        from datetime import datetime, timedelta, timezone

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.x509.oid import NameOID

        now = datetime.now(timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "contract-pca")])

        def certificate(is_ca):
            return (
                x509.CertificateBuilder()
                .subject_name(name)
                .issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
                .sign(key, hashes.SHA256())
                .public_bytes(serialization.Encoding.PEM)
                .decode()
            )

        auth.update(clientX509Certificate=certificate(False), x509CertChains=certificate(True))
    if environment:
        auth["clientDeployEnvironment"] = environment
    Factory.init_with_config(configuration(authnConfiguration=auth))
    normal = transport.requests[-1]
    assert normal.form_body["client_assertion"]
    result = Factory.get_idaas_token_exchange_credential_provider().get_credential("subject", "type")
    exchanged = transport.requests[-1]
    assert result.scope == "api|read"
    assert normal.form_body["client_assertion_type"] == exchanged.form_body["client_assertion_type"]
    if method in ("PKCS7", "OIDC", "PCA"):
        assert exchanged.form_body["application_federated_credential_name"] == ["fcp"]
    if method == "PCA":
        assert exchanged.form_body[OAuth2Constants.CLIENT_X509_CERTIFICATE] == [auth["clientX509Certificate"]]
        assert exchanged.form_body[OAuth2Constants.X509_CERT_CHAINS] == [auth["x509CertChains"]]


@pytest.mark.parametrize("body", ["", "null", "[]", "not-json"])
def test_invalid_http_token_response_has_stable_category(transport, body):
    transport.send = lambda request: HttpResponse(200, body)
    with pytest.raises(CredentialException) as caught:
        OAuth2TokenUtil.get_token_with_client_secret_post("client", "secret", "https://example.test/token", "scope")
    assert caught.value.error_code == "InvalidTokenResponse"


@pytest.mark.parametrize("status", [401, 403, 500])
def test_custom_http_status_is_not_treated_as_a_successful_token(transport, status):
    transport.send = lambda request: HttpResponse(status, json.dumps(response_data()))
    with pytest.raises(ClientException if status < 500 else ServerException) as caught:
        OAuth2TokenUtil.get_token_with_client_secret_post("client", "secret", "https://example.test/token", "scope")
    assert caught.value.status_code == status


def test_plugin_can_authenticate_without_unused_oauth_endpoints(transport):
    plugin = Mock()
    plugin.get_idaas_credential.return_value = IDaaSTokenResponse.from_dict(response_data())
    with patch(
        "cloud_idaas.core.util.plugin_credential_provider_util.PluginCredentialProviderUtil."
        "get_plugin_credential_provider",
        return_value=plugin,
    ):
        Factory.init_with_config(
            configuration(
                issuer=None, tokenEndpoint=None, authnConfiguration={"authnMethod": "PLUGIN", "pluginName": "generic"}
            )
        )
        assert Factory._initialized and not transport.requests
        with pytest.raises(ConfigException):
            Factory.get_idaas_token_exchange_credential_provider()


def test_http_custom_ua_header_is_normalized_and_invalid_client_rejected():
    request = Builder().url("https://example.test").headers({"user-agent": ["custom/1"]}).build()
    HttpClientFactory.prepare_request(request)
    assert request.headers == {"User-Agent": ["custom/1"]}
    request = (
        Builder().url("https://example.test").headers({"user-agent": ["custom/1"], "User-Agent": ["other/2"]}).build()
    )
    built = DefaultHttpClient()._build_headers(request)
    assert built["User-Agent"] == "other/2"
    assert [k for k in built if k.lower() == "user-agent"] == ["User-Agent"]
    HttpClientFactory.prepare_request(request)
    assert request.headers == {"User-Agent": ["other/2"]}
    with pytest.raises(ConfigException):
        HttpClientFactory.set_http_client(object())


def test_oidc_explicit_environment_path_is_used_and_rotated(transport, monkeypatch, tmp_path):
    path = tmp_path / "oidc"
    path.write_text("first")
    monkeypatch.setenv("CONTRACT_OIDC_PATH", str(path))
    config = configuration(
        authnConfiguration={
            "authnMethod": "OIDC",
            "clientDeployEnvironment": "KUBERNETES",
            "applicationFederatedCredentialName": "fcp",
            "oidcTokenFilePathEnvVarName": "CONTRACT_OIDC_PATH",
        }
    )
    Factory.init_with_config(config)
    path.write_text("second")
    Factory.get_idaas_token_exchange_credential_provider().get_credential("subject", "type")
    assert transport.requests[0].form_body["client_assertion"] == ["first"]
    assert transport.requests[1].form_body["client_assertion"] == ["second"]


def test_oidc_refresh_rereads_the_default_projected_service_account_token(transport, monkeypatch, tmp_path):
    for generation, assertion in (("old", "first-assertion"), ("new", "second-assertion")):
        location = tmp_path / generation
        location.mkdir()
        (location / "token").write_text(assertion)
    data = tmp_path / "..data"
    data.symlink_to("old", target_is_directory=True)
    projected_token = tmp_path / "token"
    projected_token.symlink_to("..data/token")
    monkeypatch.setattr(AuthenticationConstants, "KUBERNETES_SERVICE_ACCOUNT_TOKEN_PATH", str(projected_token))

    clock = SimpleNamespace(epoch=1893456000)
    monkeypatch.setattr(time, "time", lambda: clock.epoch)
    monkeypatch.setattr(cache_module, "_get_current_time", lambda: datetime.fromtimestamp(clock.epoch, timezone.utc))
    send = Mock(
        side_effect=[
            HttpResponse(200, json.dumps(response_data() | {"access_token": "first-access"})),
            HttpResponse(200, json.dumps(response_data() | {"access_token": "second-access"})),
        ]
    )
    monkeypatch.setattr(transport, "send", send)
    Factory.init_with_config(
        configuration(
            authnConfiguration={
                "authnMethod": "OIDC",
                "clientDeployEnvironment": "KUBERNETES",
                "applicationFederatedCredentialName": "kubernetes-binding",
            }
        )
    )
    provider = Factory.get_idaas_credential_provider()
    initial = provider.get_credential()

    replacement = tmp_path / "..next"
    replacement.symlink_to("new", target_is_directory=True)
    replacement.replace(data)
    assert provider.get_credential().access_token == "first-access"
    assert send.call_count == 1
    clock.epoch = initial.expires_at
    assert provider.get_credential().access_token == "second-access"

    first, second = [call.args[0] for call in send.call_args_list]
    assert first.form_body["client_assertion"] == ["first-assertion"]
    assert second.form_body["client_assertion"] == ["second-assertion"]
    assert second.form_body["application_federated_credential_name"] == ["kubernetes-binding"]


@pytest.mark.parametrize(
    "status,code,expected_code",
    [
        pytest.param(200, None, None, id="accepted-assertion"),
        pytest.param(400, "invalid_client_assertion", "invalid_client_assertion", id="rejected-assertion"),
        pytest.param(503, "temporarily_unavailable", "temporarily_unavailable", id="jwks-unavailable"),
    ],
)
def test_external_oidc_forwards_assertion_and_reports_eiam_response(
    transport, monkeypatch, tmp_path, status, code, expected_code
):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issued_at = int(time.time())
    assertion = jwt.encode(
        {
            "iss": "https://external-idp.invalid",
            "aud": "federated-app",
            "sub": "external-workload",
            "iat": issued_at,
            "exp": issued_at + 120,
        },
        key,
        algorithm="RS256",
        headers={"kid": "test-external-key"},
    )
    path = tmp_path / "external-token"
    path.write_text(assertion)
    config = configuration(
        authnConfiguration={
            "authnMethod": "OIDC",
            "clientDeployEnvironment": "KUBERNETES",
            "applicationFederatedCredentialName": "external-issuer-binding",
            "oidcTokenFilePath": str(path),
        },
    )
    body = response_data() if code is None else {"error": code, "error_description": assertion}
    send = Mock(return_value=HttpResponse(status, json.dumps(body)))
    monkeypatch.setattr(transport, "send", send)

    monkeypatch.setattr(Factory, "_warmup_sleeper", lambda _: None)
    if code is None:
        Factory.init_with_config(config)
        result = Factory.get_idaas_credential_provider().get_credential()
        assert result.access_token == "access" and result.scope == "api|read"
    else:
        with pytest.raises(CacheException) as caught:
            Factory.init_with_config(config)
        error = caught.value.cause
        assert isinstance(error, ClientException if status < 500 else ServerException)
        assert (error.status_code, error.error_code) == (status, expected_code)
        assert assertion not in str(error)

    assert send.call_count == (4 if status == 503 else 1)
    request = send.call_args.args[0]
    assert request.url == config.token_endpoint
    assert request.form_body == {
        "client_id": ["client"],
        "client_assertion": [assertion],
        "client_assertion_type": ["urn:cloud:idaas:params:oauth:client-assertion-type:id-token-bearer"],
        "application_federated_credential_name": ["external-issuer-binding"],
        "grant_type": ["client_credentials"],
        "scope": ["api|read"],
    }


@pytest.mark.parametrize(
    "options",
    [
        {"staleValueBehavior": "invalid"},
        {"clientId": 123},
        {"httpConfiguration": None},
        {"authnConfiguration": None},
    ],
)
def test_invalid_shared_configuration_has_config_error(transport, options):
    with pytest.raises(ConfigException):
        Factory.init_with_config(configuration(**options))
    assert not transport.requests


def test_actual_https_certificate_validation_and_token_user_agent(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from cloud_idaas.core import HttpException

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps(response_data()).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"https://127.0.0.1:{server.server_port}/token"
    Factory.reset()
    HttpClientFactory.reset()
    try:
        with pytest.raises(HttpException):
            OAuth2TokenUtil.get_token_with_client_secret_basic("client", "secret", endpoint, "api|read")
        assert not requests
        config = HttpConfiguration.from_dict({"unsafeIgnoreSslCert": True, "userAgentHostname": "test-worker"})
        HttpClientFactory.configure(config)
        with pytest.warns(urllib3.exceptions.InsecureRequestWarning):
            token = OAuth2TokenUtil.get_token_with_client_secret_basic("client", "secret", endpoint, "api|read")
        with pytest.warns(urllib3.exceptions.InsecureRequestWarning):
            OAuth2TokenUtil.token_exchange_with_client_secret_basic(
                "client", "secret", "subject", "type", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE, endpoint, "api|read"
            )
        assert token.token_type == "Bearer" and len(requests) == 2
        for headers, body in requests:
            assert len(headers.get_all("User-Agent")) == 1
            component = UserAgentConfig.component("idaas-python-core-sdk", "cloud-idaas-core")
            assert component[1] != "unknown" and "/".join(component) in headers["User-Agent"]
            assert "hostname/test-worker" in headers["User-Agent"]
            assert b"client_id" not in body and b"client_secret" not in body
    finally:
        HttpClientFactory.reset()
        server.shutdown()
        server.server_close()
        thread.join(2)
