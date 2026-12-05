"""Credential isolation and transport security; all test credentials are fake."""

import base64
import json
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from urllib3.exceptions import InsecureRequestWarning

from cloud_idaas.core import (
    CacheException,
    ConfigException,
    CredentialException,
    HttpClientFactory,
    HumanFederatedOidcTokenProvider,
    IDaaSClientConfig,
    IDaaSMachineCredentialProvider,
    IDaaSMachineTokenExchangeCredentialProvider,
    IDaaSTokenResponse,
    OAuth2Constants,
    OAuth2TokenUtil,
    StaticClientSecretAssertionProvider,
    StaticPrivateKeyAssertionProvider,
    TokenAuthnMethod,
)
from cloud_idaas.core import (
    IDaaSCredentialProviderFactory as Factory,
)
from cloud_idaas.core.cache.cached_result_supplier import CachedResultSupplier
from cloud_idaas.core.cache.refresh_result import RefreshResult
from cloud_idaas.core.config import HttpConfiguration
from cloud_idaas.core.exceptions import ClientException, HttpException, ServerException
from cloud_idaas.core.http.default_http_client import DefaultHttpClient
from cloud_idaas.core.http.http_request import Builder
from cloud_idaas.core.http.http_response import HttpResponse


@pytest.fixture(autouse=True)
def isolate_factories():
    Factory.reset()
    HttpClientFactory.reset()
    yield
    Factory.reset()
    HttpClientFactory.reset()


def test_plugin_loader_keeps_constructor_diagnostics_out_of_logs(monkeypatch, caplog):
    from cloud_idaas.core.util import plugin_credential_provider_util as registry

    class BrokenEntry:
        name = "test-provider"

        def load(self):
            raise RuntimeError("private-plugin-diagnostic")

    class Entries(list):
        def get(self, group, default):
            return self

    monkeypatch.setattr(registry, "entry_points", lambda **kwargs: Entries([BrokenEntry()]))
    monkeypatch.setattr(registry.PluginCredentialProviderUtil, "_plugin_credential_provider_dict", None)
    registry.PluginCredentialProviderUtil._init_plugin_credential_provider_dict()
    assert "Failed to load plugin test-provider" in caplog.text
    assert "private-plugin-diagnostic" not in caplog.text


def token_body():
    return json.dumps(
        {
            "access_token": "fake-access",
            "token_type": "Bearer",
            "expires_in": 300,
            "scope": "api|read",
            "issued_token_type": OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
        }
    )


@contextmanager
def loopback_server(tmp_path, tls=False):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            seen.append((dict(self.headers), body))
            payload = token_body().encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"{'https' if tls else 'http'}://127.0.0.1:{httpd.server_port}/token", seen
    finally:
        httpd.shutdown()
        thread.join(timeout=2)
        httpd.server_close()


@pytest.mark.parametrize("mode", ["machine", "exchange", "utility", "device"])
def test_http_authentication_is_rejected_before_network(tmp_path, mode):
    with loopback_server(tmp_path) as (url, seen):
        with pytest.raises(ConfigException, match="HTTPS"):
            if mode == "machine":
                IDaaSMachineCredentialProvider("fake-client", "api|read", url)
            elif mode == "exchange":
                IDaaSMachineTokenExchangeCredentialProvider("fake-client", "api|read", url)
            elif mode == "utility":
                OAuth2TokenUtil.token_exchange_with_client_secret_basic(
                    "fake-client", "fake-secret", "fake-subject", "type", "type", url, "api|read"
                )
            else:
                OAuth2TokenUtil.get_device_code("fake-client", "api|read", url)
        assert seen == []


@pytest.mark.parametrize(
    "endpoint",
    [
        None,
        3,
        "",
        "ftp://example.test",
        "https://user:secret@example.test",
        "https://example.test/#fragment",
        "https://example.test:0",
        "https://a\n.test",
    ],
)
def test_invalid_authentication_endpoint_is_rejected_without_echoing_it(endpoint):
    with pytest.raises(ConfigException, match="HTTPS") as caught:
        OAuth2TokenUtil.validate_token_endpoint(endpoint)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_tls_switch_requires_boolean_at_all_public_entries(value):
    with pytest.raises(ConfigException, match="boolean"):
        HttpClientFactory.configure(HttpConfiguration.from_dict({"unsafeIgnoreSslCert": value}))
    with pytest.raises(ConfigException, match="boolean"):
        DefaultHttpClient(unsafe_ignore_ssl_cert=value)


@pytest.mark.parametrize("skip", [False, True])
def test_tls_verification_against_untrusted_loopback_certificate(tmp_path, skip):
    HttpClientFactory.configure(HttpConfiguration.from_dict({"unsafeIgnoreSslCert": skip}))
    with loopback_server(tmp_path, tls=True) as (url, seen):
        if skip:
            with pytest.warns(Warning, match="Unverified HTTPS"):
                token = OAuth2TokenUtil.get_token_with_client_secret_basic(
                    "fake-client", "fake-secret", url, "api|read"
                )
            assert token.access_token == "fake-access"
            assert len(seen) == 1
        else:
            with pytest.raises(Exception, match="TLS connection or certificate validation failed"):
                OAuth2TokenUtil.get_token_with_client_secret_basic("fake-client", "fake-secret", url, "api|read")
            assert seen == []


def test_factory_tls_change_does_not_weaken_existing_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_REVIEW_SECRET", "fake-secret")
    with loopback_server(tmp_path, tls=True) as (url, seen):
        direct = IDaaSMachineCredentialProvider(
            "fake-A",
            "api|read",
            url,
            authn_method=TokenAuthnMethod.CLIENT_SECRET_BASIC,
            client_secret_supplier=lambda: "fake-secret",
        )
        with pytest.raises(CacheException):
            direct.get_credential()
        config = IDaaSClientConfig.from_dict(
            {
                "idaasInstanceId": "fake-instance",
                "clientId": "fake-B",
                "scope": "api|read",
                "issuer": "https://example.test/oauth2",
                "tokenEndpoint": url,
                "authnConfiguration": {
                    "authnMethod": "CLIENT_SECRET_BASIC",
                    "clientSecretEnvVarName": "FAKE_REVIEW_SECRET",
                },
                "httpConfiguration": {"unsafeIgnoreSslCert": True},
            }
        )
        with pytest.warns(InsecureRequestWarning, match=r"Unverified HTTPS request.*127\.0\.0\.1"):
            Factory.init_with_config(config)
        with pytest.raises(CacheException):
            direct.get_credential()
        direct.close()
        assert len(seen) == 1
        assert base64.b64decode(seen[0][0]["Authorization"].split()[1]) == b"fake-B:fake-secret"


@pytest.mark.parametrize("kind", ["token", "request", "builder", "response", "cache"])
def test_sensitive_containers_never_render_authentication_material(kind):
    secret = "fake-sensitive-marker"
    if kind == "token":
        value = IDaaSTokenResponse.from_dict({"access_token": secret, "id_token": secret, "refresh_token": secret})
    elif kind in ("request", "builder"):
        value = Builder().url("https://example.test/?token=" + secret).headers({"Authorization": [secret]}).body(secret)
        value.form_body({"client_secret": [secret], "subject_token": [secret], "actor_token": [secret]})
        if kind == "request":
            value = value.build()
    elif kind == "response":
        value = HttpResponse(200, secret)
        value.headers = {"Set-Cookie": secret}
    else:
        value = RefreshResult(secret)
    assert secret not in repr(value)
    assert "<redacted>" in repr(value)


def test_close_rejects_cached_credentials_and_inflight_refresh():
    entered, release = threading.Event(), threading.Event()

    def supply():
        entered.set()
        assert release.wait(2)
        return RefreshResult("fake-sensitive-marker")

    supplier = CachedResultSupplier(supply)
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(supplier.get)
        try:
            assert entered.wait(2)
            supplier.close()
        finally:
            release.set()
        with pytest.raises(CacheException, match="closed"):
            result.result(timeout=2)
    with pytest.raises(CacheException, match="closed"):
        supplier.get()


class CaptureClient:
    def __init__(self):
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        return HttpResponse(200, token_body())


@pytest.mark.parametrize("exchange", [False, True])
def test_transport_and_ua_remain_bound_to_existing_provider(exchange):
    first, second = CaptureClient(), CaptureClient()
    HttpClientFactory.set_http_client(first)
    HttpClientFactory.configure(HttpConfiguration.from_dict({"userAgentHostname": "first"}))
    cls = IDaaSMachineTokenExchangeCredentialProvider if exchange else IDaaSMachineCredentialProvider
    provider = cls(
        "fake-client", "api|read", "https://example.test/token", client_secret_supplier=lambda: "fake-secret"
    )
    HttpClientFactory.set_http_client(second)
    HttpClientFactory.configure(HttpConfiguration.from_dict({"userAgentHostname": "second"}))
    args = ("fake-subject", "type") if exchange else ()
    assert provider.get_credential(*args).access_token == "fake-access"
    assert len(first.requests) == 1 and second.requests == []
    assert "hostname/first" in first.requests[0].headers["User-Agent"][0]
    provider.close()
    with pytest.raises((CacheException, CredentialException), match="closed"):
        provider.get_credential(*args)


@pytest.mark.parametrize("status", [None, "200", 0, 600])
def test_transport_must_report_valid_http_status(status):
    class IncompleteTransport:
        def send(self, request):
            return HttpResponse(status, token_body())

    HttpClientFactory.set_http_client(IncompleteTransport())
    with pytest.raises(HttpException):
        OAuth2TokenUtil.get_token_with_client_secret_post(
            "client", "test-secret", "https://example.test/token", "api|read"
        )


def test_factory_reset_also_invalidates_exchange_providers(monkeypatch):
    monkeypatch.setenv("FAKE_REVIEW_SECRET", "fake-secret")
    HttpClientFactory.set_http_client(CaptureClient())
    Factory.init_with_config(
        IDaaSClientConfig.from_dict(
            {
                "idaasInstanceId": "fake-instance",
                "clientId": "fake-client",
                "scope": "api|read",
                "issuer": "https://example.test/oauth2",
                "tokenEndpoint": "https://example.test/token",
                "authnConfiguration": {
                    "authnMethod": "CLIENT_SECRET_BASIC",
                    "clientSecretEnvVarName": "FAKE_REVIEW_SECRET",
                },
            }
        )
    )
    provider = Factory.get_idaas_token_exchange_credential_provider()
    Factory.reset()
    with pytest.raises(CredentialException, match="closed"):
        provider.get_credential("fake-subject", "type")


def test_explicit_authentication_checks_human_exchange_transport(monkeypatch):
    transport = DefaultHttpClient(unsafe_ignore_ssl_cert=True)
    send = Mock(side_effect=AssertionError("unverified transport must never send"))
    monkeypatch.setattr(transport, "send", send)
    source = Mock(spec=HumanFederatedOidcTokenProvider)
    HttpClientFactory.set_http_client(transport)
    provider = IDaaSMachineTokenExchangeCredentialProvider(
        "test-client",
        "api|read",
        "https://example.test/token",
        authn_method=TokenAuthnMethod.OIDC,
        oidc_token_provider=source,
        application_federated_credential_name="rule",
    )
    try:
        with pytest.raises(ConfigException) as error:
            provider.get_credential(
                "subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE, authentication={"client_secret": "test"}
            )
        assert error.value.error_code == "HumanTlsVerificationRequired"
        send.assert_not_called()
        source.get_oidc_token.assert_not_called()
    finally:
        provider.close()


def test_exchange_closed_during_request_never_delivers_result():
    entered, release = threading.Event(), threading.Event()

    class BlockingClient(CaptureClient):
        def send(self, request):
            entered.set()
            assert release.wait(2)
            return super().send(request)

    HttpClientFactory.set_http_client(BlockingClient())
    provider = IDaaSMachineTokenExchangeCredentialProvider(
        "fake-client", "api|read", "https://example.test/token", client_secret_supplier=lambda: "fake-secret"
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(provider.get_credential, "fake-subject", "type")
        try:
            assert entered.wait(2)
            provider.close()
        finally:
            release.set()
        with pytest.raises(CredentialException, match="closed"):
            result.result(timeout=2)


@pytest.mark.parametrize("exchange", [False, True], ids=["machine", "exchange"])
@pytest.mark.parametrize(
    "method,option,callback",
    [
        (TokenAuthnMethod.CLIENT_SECRET_POST, "client_secret_supplier", None),
        (TokenAuthnMethod.PRIVATE_KEY_JWT, "client_assertion_provider", "get_client_assertion"),
        (TokenAuthnMethod.PCA, "client_assertion_provider", "get_client_assertion"),
        (TokenAuthnMethod.OIDC, "oidc_token_provider", "get_oidc_token"),
        (TokenAuthnMethod.PKCS7, "attested_document_provider", "get_attested_document"),
    ],
)
@pytest.mark.parametrize("status,category", [(403, ClientException), (503, ServerException)])
def test_credential_source_errors_are_detached(exchange, method, option, callback, status, category):
    source = Mock()
    original = category("SourceUnavailable", "source offline; token=fixture", "req-42", status)
    original.request = object()
    (getattr(source, callback) if callback else source).side_effect = original
    provider_type = IDaaSMachineTokenExchangeCredentialProvider if exchange else IDaaSMachineCredentialProvider
    provider = provider_type(
        client_id="client",
        scope="api|read",
        token_endpoint="https://issuer.invalid/token",
        authn_method=method,
        application_federated_credential_name="federated",
        client_x509_certificate="fixture-leaf",
        x509_cert_chains="fixture-chain",
        **{option: source},
    )
    try:
        with pytest.raises(category if exchange else CacheException) as caught:
            if exchange:
                provider.get_credential("subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE)
            else:
                provider.get_credential()
        error = caught.value if exchange else caught.value.cause
        assert isinstance(error, category) and error is not original
        assert (error.status_code, error.error_code, error.request_id) == (status, "SourceUnavailable", "req-42")
        assert error.error_message == "source offline; token=<redacted>"
        assert not hasattr(error, "request")
        assert error.cause is None and error.__cause__ is None and error.__context__ is None
    finally:
        provider.close()


def test_signing_sources_do_not_propagate_opaque_exception_payloads():
    original = RuntimeError("opaque-fixture")
    source = Mock(side_effect=original)
    with pytest.raises(CredentialException) as caught:
        StaticPrivateKeyAssertionProvider(source)
    assert caught.value.error_code == "CredentialSourceFailed"
    assert caught.value.error_message == "Credential source failed"
    assert caught.value.cause is None and caught.value.__context__ is None

    original.status_code = 503
    original.code = "ServiceUnavailable"
    original.request_id = "req/7"
    original.message = "refresh unavailable; token=fixture"
    provider = StaticClientSecretAssertionProvider(source)
    provider.client_id = "client"
    provider.token_endpoint = "https://issuer.invalid/token"
    with pytest.raises(ServerException) as failed:
        provider.get_client_assertion()
    assert failed.value.error_message == "refresh unavailable; token=<redacted>"
    assert (failed.value.status_code, failed.value.error_code, failed.value.request_id) == (
        503,
        "ServiceUnavailable",
        "req/7",
    )
    assert failed.value.cause is None and failed.value.__context__ is None


def test_cached_source_retains_sanitized_credential_reason_and_request_id():
    original = CredentialException("VaultBusy", "retry later; token=fixture", request_id="req/8")
    source = Mock(side_effect=CacheException("RefreshFailed", "vault refresh failed", cause=original))
    with pytest.raises(CacheException) as error:
        StaticPrivateKeyAssertionProvider(source)
    assert error.value.error_code == "RefreshFailed"
    cause = error.value.cause
    assert isinstance(cause, CredentialException) and cause is not original
    assert (cause.error_code, cause.request_id) == ("VaultBusy", "req/8")
    assert cause.error_message == "retry later; token=<redacted>"
    assert cause.__context__ is None and cause.cause is None


@pytest.mark.parametrize("device", [True, False])
def test_malformed_success_response_preserves_request_id_and_detaches_parser(monkeypatch, device):
    response = HttpResponse(200, '{"ok":')
    response.headers = {"X-ACS-Request-ID": "request-17"}
    monkeypatch.setattr(HttpClientFactory, "send", Mock(return_value=response))
    endpoint = "https://test.invalid/endpoint"
    with pytest.raises(CredentialException) as failure:
        if device:
            OAuth2TokenUtil.get_device_code("client", "openid", endpoint)
        else:
            OAuth2TokenUtil.refresh_token("client", "sample-refresh", endpoint)
    assert failure.value.error_code == ("InvalidDeviceCodeResponse" if device else "InvalidTokenResponse")
    assert failure.value.request_id == "request-17"
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None


def test_concurrent_first_lookup_waits_for_plugin_discovery(monkeypatch):
    from cloud_idaas.core.util import plugin_credential_provider_util as registry

    entered, looking_up, resume = threading.Event(), threading.Event(), threading.Event()

    class Provider(registry.PluginCredentialProvider):
        def get_idaas_credential(self, scope):
            return IDaaSTokenResponse()

    def discover(**kwargs):
        entered.set()
        assert resume.wait(5)
        entries = [SimpleNamespace(name="sample", load=lambda: Provider)]
        return entries if kwargs else {registry.PluginConstants.PLUGIN_GROUP_NAME: entries}

    util = registry.PluginCredentialProviderUtil

    def lookup():
        looking_up.set()
        return util.get_plugin_credential_provider("sample")

    monkeypatch.setattr(util, "_plugin_credential_provider_dict", None)
    monkeypatch.setattr(registry, "entry_points", discover)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(util.get_plugin_credential_provider, "sample")
        try:
            assert entered.wait(2)
            second = workers.submit(lookup)
            assert looking_up.wait(2)
            assert not wait([second], timeout=0.1).done
        finally:
            resume.set()
        assert first.result() is second.result()
