"""Human session, private cache and factory behavior."""

import json
import os
import socket
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from urllib3.connection import HTTPConnection

from cloud_idaas.core import (
    CacheException,
    ClientException,
    ConfigException,
    CredentialException,
    DeviceCodeResponse,
    HttpClientFactory,
    HttpResponse,
    HumanFederatedOidcTokenProvider,
    IDaaSClientConfig,
    IDaaSTokenResponse,
    OAuth2TokenUtil,
    ServerException,
)
from cloud_idaas.core import (
    IDaaSCredentialProviderFactory as Factory,
)
from cloud_idaas.core.constants import OAuth2Constants, TokenAuthnMethod
from cloud_idaas.core.implementation.authentication.oidc import human_federated_oidc_token_provider as human
from cloud_idaas.core.implementation.authentication.oidc._human_session_cache import HumanSessionCache
from cloud_idaas.core.implementation.idaas_machine_credential_provider import IDaaSMachineCredentialProvider
from cloud_idaas.core.implementation.idaas_machine_token_exchange_credential_provider import (
    IDaaSMachineTokenExchangeCredentialProvider,
)

requires_disk_cache = pytest.mark.skipif(os.name != "posix", reason="Private session files require POSIX")


def credential(ttl=3600, refresh="synthetic-refresh"):
    return IDaaSTokenResponse.from_dict(
        {
            "access_token": "synthetic-human",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": time.time() + ttl,
            "refresh_token": refresh,
        }
    )


def device(**overrides):
    return DeviceCodeResponse.from_dict(
        {
            "device_code": "synthetic-private-device",
            "user_code": "TEST-CODE",
            "verification_uri": "https://login.invalid/device",
            "expires_in": 600,
            "interval": 1,
            **overrides,
        }
    )


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUD_IDAAS_HUMAN_CREDENTIAL_CACHE_PATH", str(tmp_path / "session.json"))
    HttpClientFactory.reset()
    Factory.reset()
    clock = [100.0]
    monkeypatch.setattr(human.time, "monotonic", lambda: clock[0])

    def advance(self, interval, deadline):
        self._ensure_open()
        clock[0] += interval
        if clock[0] >= deadline:
            raise CredentialException("DeviceAuthorizationTimeout", "Device authorization expired")

    monkeypatch.setattr(HumanFederatedOidcTokenProvider, "_wait", advance)
    authorize = Mock(return_value=device())
    poll = Mock(return_value=credential())
    refresh = Mock(return_value=credential())
    monkeypatch.setattr(OAuth2TokenUtil, "get_device_code", authorize)
    monkeypatch.setattr(OAuth2TokenUtil, "get_token_by_device_code", poll)
    monkeypatch.setattr(OAuth2TokenUtil, "refresh_token", refresh)
    yield tmp_path, authorize, poll, refresh, clock
    Factory.reset()
    HttpClientFactory.reset()


def provider(path=None, **kwargs):
    return HumanFederatedOidcTokenProvider(
        "human-client",
        "https://login.invalid/token",
        "https://login.invalid/device",
        idaas_instance_id="instance",
        cache_path=path,
        user_code_handler=kwargs.pop("user_code_handler", lambda *_: None),
        **kwargs,
    )


def test_human_construction_is_lazy_and_concurrent_reads_coalesce(session):
    _, authorize, poll, _, _ = session
    with provider() as source:
        authorize.assert_not_called()
        with ThreadPoolExecutor(max_workers=10) as workers:
            values = list(workers.map(lambda _: source.get_bearer_token(), range(10)))
        assert values == ["synthetic-human"] * 10
        authorize.assert_called_once_with(
            "human-client", "openid offline_access", "https://login.invalid/device", timeout_seconds=180
        )
        poll.assert_called_once()
        assert 0 < poll.call_args.kwargs["timeout_seconds"] < 180


@requires_disk_cache
def test_returned_token_is_independent_and_reused_after_restart(session):
    _, authorize, _, _, _ = session
    with provider() as source:
        value = source.get_credential()
        assert (session[0] / "session.json").stat().st_mode & 0o777 == 0o600
        value.access_token = "caller-mutated"
        assert source.get_bearer_token() == "synthetic-human"
    with provider() as source:
        assert source.get_bearer_token() == "synthetic-human"
    assert authorize.call_count == 1


@pytest.mark.parametrize(
    "field,expected",
    [
        ("client_id", "human-client"),
        ("idaas_instance_id", "instance"),
        ("token_endpoint", "https://login.invalid/token"),
        ("device_authorization_endpoint", "https://login.invalid/device"),
    ],
)
def test_human_session_identity_is_read_only(session, field, expected):
    with provider() as source:
        assert getattr(source, field) == expected
        with pytest.raises(AttributeError):
            setattr(source, field, "other")


def test_host_prompt_http_failure_retains_request_id_and_status(session):
    def prompt(uri, code):
        raise ClientException("Display.Denied", f"Screen locked; user_code={code}", "display-17", 403)

    with provider(user_code_handler=prompt) as source, pytest.raises(CacheException) as caught:
        source.get_credential()
    error = caught.value.cause
    assert isinstance(error, ClientException)
    assert (error.error_code, error.request_id, error.status_code) == ("Display.Denied", "display-17", 403)
    assert error.error_message == "Screen locked; user_code=<redacted>"
    assert error.__context__ is None


def test_host_prompt_failure_preserves_description_and_redacts_prompt_material(session):
    def prompt(uri, code):
        raise RuntimeError(f"UI diagnostic: {uri} {code}")

    with provider(user_code_handler=prompt) as source, pytest.raises(CacheException) as caught:
        source.get_credential()
    failure = caught.value.cause
    assert isinstance(failure, CredentialException)
    assert failure.error_code == "DeviceAuthorizationPromptFailed"
    assert failure.__cause__ is None and failure.__context__ is None
    diagnostics = "".join(traceback.format_exception(type(failure), failure, failure.__traceback__))
    assert "UI diagnostic" in diagnostics
    assert "TEST-CODE" not in diagnostics and "https://login.invalid/device" not in diagnostics


@pytest.mark.parametrize(
    "mode,ttl,error,deliver",
    [
        ("LENIENT", 60, ServerException("server_error", "fixture", status_code=503), True),
        ("LENIENT", 60, ClientException("temporarily_unavailable", "fixture", status_code=429), True),
        ("STRICT", 60, ServerException("server_error", "fixture", status_code=503), False),
        ("LENIENT", -1, ServerException("server_error", "fixture", status_code=503), False),
        ("LENIENT", 60, ClientException("access_denied", "fixture", status_code=403), False),
        ("LENIENT", 60, ClientException("ConnectTimeOut", "fixture", status_code=403), True),
        ("LENIENT", 60, ClientException("invalid_grant", "fixture", status_code=403), False),
        ("LENIENT", -1, ClientException("invalid_grant", "fixture", status_code=429), False),
        ("LENIENT", 60, ClientException("ProxyError", "CONNECT rejected"), False),
        ("LENIENT", 60, ClientException("ProxyConnectError", "fixture", status_code=403), True),
        *[
            (mode, ttl, ClientException(code, "fixture"), deliver)
            for code in (
                "ConnectTimeOut",
                "DnsResolutionError",
                "ConnectionRefused",
                "ConnectError",
                "ProxyConnectError",
            )
            for mode, ttl, deliver in (("LENIENT", 60, True), ("LENIENT", -1, False), ("STRICT", 60, False))
        ],
    ],
)
@requires_disk_cache
def test_restart_fallback_checks_delivery_expiration_and_refresh_error(session, mode, ttl, error, deliver):
    _, authorize, _, refresh, _ = session
    with provider() as previous:
        stored = credential(ttl=ttl)
        previous._session.write(stored)
    refresh.side_effect = error
    with provider(failure_mode=mode) as current:
        if deliver:
            assert current.get_credential().expires_at == stored.expires_at
        else:
            with pytest.raises(CacheException) as caught:
                current.get_credential()
            assert caught.value.cause is not error
            assert caught.value.cause.error_code == error.error_code
            assert caught.value.__cause__ is caught.value.cause
    refresh.assert_called_once()
    authorize.assert_not_called()


@requires_disk_cache
def test_restart_fallback_keeps_upstream_cooldown_through_expiry(session, monkeypatch):
    from cloud_idaas.core.cache import cached_result_supplier
    from cloud_idaas.core.http import _retry_hint

    _, authorize, _, refresh, _ = session
    with provider() as previous:
        stored = credential(ttl=60)
        previous._session.write(stored)
    clock = [100.0]
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(_retry_hint.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cached_result_supplier.random, "random", lambda: 0.0)
    refresh.side_effect = _retry_hint.attach_retry_hint(
        ServerException("FixtureDown", "Temporarily unavailable", status_code=503),
        _retry_hint.retry_hint(503, {"Retry-After": "120"}),
    )
    with provider(failure_mode="LENIENT") as current:
        assert current.get_credential().expires_at == stored.expires_at
        clock[0] = 159
        assert current.get_credential().expires_at == stored.expires_at
        assert stored.expires_at is not None
        monkeypatch.setattr(_retry_hint.time, "time", lambda: stored.expires_at)
        current.get_cached_result_supplier()._clock = lambda: datetime.fromtimestamp(stored.expires_at, timezone.utc)
        with pytest.raises(CacheException) as expired:
            current.get_credential()
        assert expired.value._cooling_down.until == 160
        with IDaaSMachineCredentialProvider(**_target_arguments(current)) as target:
            with pytest.raises(CacheException) as downstream:
                target.get_bearer_token()
            assert downstream.value._cooling_down.until == 160
            assert target.get_cached_result_supplier()._refresh_coordinator._failure_count == 0
    refresh.assert_called_once()
    authorize.assert_not_called()


@requires_disk_cache
def test_restart_fallback_expiring_before_publication_keeps_retry_after(session, monkeypatch):
    from cloud_idaas.core.cache import cached_result_supplier
    from cloud_idaas.core.http import _retry_hint

    _, authorize, _, refresh, clock = session
    with provider() as previous:
        stored = credential(ttl=60)
        assert previous._session.write(stored)
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(cached_result_supplier.random, "random", lambda: 0.0)
    refresh.side_effect = _retry_hint.attach_retry_hint(
        ServerException("FixtureDown", "Temporarily unavailable", "fixture-id", status_code=503),
        _retry_hint.retry_hint(503, {"Retry-After": "120"}),
    )

    with provider(failure_mode="LENIENT") as current:
        cache = current.get_cached_result_supplier()
        can_use_fallback = current._can_use_disk_fallback

        def expire_after_fallback_check(value, error):
            allowed = can_use_fallback(value, error)
            cache._clock = lambda: datetime.fromtimestamp(stored.expires_at, timezone.utc)
            return allowed

        monkeypatch.setattr(current, "_can_use_disk_fallback", expire_after_fallback_check)
        for now in (100.0, 106.0, 159.0):
            clock[0] = now
            with pytest.raises(CacheException) as caught:
                current.get_credential()
            error = caught.value
            assert error.error_code == "ExpiredCredential"
            assert error.cached_credential_expired
            assert (error.status_code, error.request_id) == (503, "fixture-id")
            assert error._cooling_down.until == 160
    refresh.assert_called_once()
    authorize.assert_not_called()


@requires_disk_cache
@pytest.mark.parametrize("failure_mode", ["STRICT", "LENIENT"])
def test_completed_prefetch_requiring_interaction_stops_delivery(session, monkeypatch, failure_mode):
    _, authorize, _, refresh, _ = session
    with provider(user_code_handler=None, failure_mode=failure_mode) as current:
        assert current._session.write(credential())
        assert current.get_bearer_token() == "synthetic-human"
        cache = current.get_cached_result_supplier()
        now = cache._cached_value.prefetch_time
        cache._clock = lambda: now
        queued = []
        monkeypatch.setattr(cache._prefetch_strategy, "prefetch", queued.append)
        monkeypatch.setattr(human.sys.stdout, "isatty", lambda: False)
        refresh.side_effect = ClientException("invalid_grant", "Revoked", status_code=400)
        assert current.get_bearer_token() == "synthetic-human"
        with pytest.raises(CredentialException, match="DeviceAuthorizationInteractionRequired"):
            queued.pop()()
        with pytest.raises(CredentialException, match="DeviceAuthorizationInteractionRequired"):
            current.get_bearer_token()
    refresh.assert_called_once()
    authorize.assert_not_called()


@requires_disk_cache
def test_prefetch_reauthorization_failure_discards_rejected_session_and_keeps_cooldown(session, monkeypatch):
    from cloud_idaas.core.cache import cached_result_supplier
    from cloud_idaas.core.http import _retry_hint

    _, authorize, _, refresh, clock = session
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(cached_result_supplier.random, "random", lambda: 0.0)
    with provider(failure_mode="LENIENT") as current:
        assert current._session.write(credential())
        assert current.get_bearer_token() == "synthetic-human"
        cache = current.get_cached_result_supplier()
        now = cache._cached_value.prefetch_time
        cache._clock = lambda: now
        queued = []
        monkeypatch.setattr(cache._prefetch_strategy, "prefetch", queued.append)
        refresh.side_effect = ClientException("invalid_grant", "Revoked", status_code=400)
        authorize.side_effect = _retry_hint.attach_retry_hint(
            ServerException("FixtureDown", "Temporarily unavailable", status_code=503),
            _retry_hint.retry_hint(503, {"Retry-After": "120"}),
        )

        assert current.get_bearer_token() == "synthetic-human"
        with pytest.raises(CacheException) as failed:
            queued.pop()()
        with pytest.raises(CacheException) as cooled:
            current.get_bearer_token()
        for error in (failed.value, cooled.value):
            assert error.status_code == 503
            assert error._cooling_down.until == 160
    refresh.assert_called_once()
    authorize.assert_called_once()


def test_contended_directory_lock_preserves_memory_session(session):
    fcntl = pytest.importorskip("fcntl")
    root, _, poll, _, _ = session
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with provider() as source, ThreadPoolExecutor(1) as workers:
            try:
                assert workers.submit(source.get_bearer_token).result(2) == "synthetic-human"
                assert not (root / "session.json").exists()
            finally:
                fcntl.flock(directory, fcntl.LOCK_UN)
            assert source.get_bearer_token() == "synthetic-human"
            poll.assert_called_once()
    finally:
        os.close(directory)


def test_pending_and_slow_down_increase_following_interval(session):
    _, _, poll, _, clock = session
    poll.side_effect = [
        ClientException("authorization_pending", "pending"),
        ClientException("slow_down", "wait"),
        credential(),
    ]
    with provider() as source:
        assert source.get_bearer_token() == "synthetic-human"
    assert poll.call_count == 3
    assert clock[0] == 108  # 1 second, 1 second, then 6 seconds.


@pytest.mark.parametrize("code", ["access_denied", "expired_token", "invalid_client"])
def test_terminal_device_error_does_not_retry(session, code):
    _, authorize, poll, _, _ = session
    poll.side_effect = ClientException(code, "request rejected")
    with provider() as source, pytest.raises((CacheException, CredentialException)):
        source.get_credential()
    assert poll.call_count == 1 and authorize.call_count == 1


@pytest.mark.parametrize("code,status", [("authorization_pending", 403), ("slow_down", 429)])
def test_device_business_error_cannot_override_http_status(session, code, status):
    _, _, poll, _, _ = session
    poll.side_effect = ClientException(code, "fixture", status_code=status)
    with provider() as source, pytest.raises(CacheException) as failure:
        source.get_credential()
    assert failure.value.cause.status_code == status
    poll.assert_called_once()


def test_deadline_stops_pending_polling(session):
    _, authorize, poll, _, _ = session
    authorize.return_value = device(expires_in=3)
    poll.side_effect = ClientException("authorization_pending", "pending")
    with provider() as source, pytest.raises((CacheException, CredentialException)):
        source.get_credential()
    assert poll.call_count == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("device_code", None),
        ("user_code", "bad\ncode"),
        ("verification_uri", "http://login.invalid"),
        ("verification_uri", "https://user:password@login.invalid"),
        ("expires_in", 0),
        ("expires_in", True),
        ("expires_in", float("inf")),
        ("interval", -1),
    ],
)
def test_malformed_device_response_never_prompts_or_polls(session, field, value):
    _, authorize, poll, _, _ = session
    authorize.return_value = device(**{field: value})
    prompt = Mock()
    with provider(user_code_handler=prompt) as source, pytest.raises((CacheException, CredentialException)):
        source.get_credential()
    prompt.assert_not_called()
    poll.assert_not_called()


def test_default_interval_and_public_prompt_only(session, capsys, monkeypatch):
    monkeypatch.setattr(human.sys.stdout, "isatty", lambda: True)
    _, authorize, _, _, clock = session
    authorize.return_value = device(interval=None)
    with provider(user_code_handler=human._display) as source:
        source.get_credential()
    output = capsys.readouterr().out
    assert "TEST-CODE" in output and "https://login.invalid/device" in output
    assert "synthetic-private-device" not in output and "synthetic-human" not in output
    assert clock[0] == 105


@pytest.mark.parametrize("new_refresh", [None, "synthetic-rotated"])
@requires_disk_cache
def test_expired_persisted_session_refreshes_and_preserves_rotation(session, new_refresh):
    _, authorize, _, refresh, _ = session
    with provider() as source:
        source._session.write(credential(ttl=-1))
    refresh.return_value = credential(refresh=new_refresh)
    with provider() as source:
        result = source.get_credential()
        assert result.refresh_token == (new_refresh or "synthetic-refresh")
    refresh.assert_called_once_with("human-client", "synthetic-refresh", "https://login.invalid/token")
    authorize.assert_not_called()


@requires_disk_cache
def test_invalid_grant_reauthorizes_but_other_errors_do_not(session):
    _, authorize, _, refresh, _ = session
    with provider() as source:
        source._session.write(credential(ttl=-1))
    refresh.side_effect = ClientException("server_error", "service failed")
    with provider() as source, pytest.raises((CacheException, CredentialException)):
        source.get_credential()
    authorize.assert_not_called()
    refresh.side_effect = ClientException("invalid_grant", "revoked")
    with provider() as source:
        assert source.get_bearer_token() == "synthetic-human"
    assert authorize.call_count == 1


@pytest.mark.parametrize("same_login", [True, False])
@requires_disk_cache
def test_retired_refresh_uses_only_a_newer_generation_of_the_same_login(session, same_login):
    _, authorize, poll, refresh, _ = session
    with provider() as first, provider() as second:
        poll.return_value = credential(ttl=7200)
        first._session.write(credential())
        first.get_credential()
        second.get_credential()
        for source in (first, second):
            source.get_cached_result_supplier()._clock = lambda: datetime.now(timezone.utc) + timedelta(seconds=3601)
        refresh.side_effect = [
            credential(ttl=7200, refresh="fixture-next"),
            ClientException("invalid_grant", "retired", status_code=400),
        ]
        first.get_credential()
        if not same_login:
            second._session.write(credential(ttl=7200, refresh="fixture-another-login"))
        if same_login:
            assert second.get_credential().refresh_token == "fixture-next"
            authorize.assert_not_called()
        else:
            assert second.get_credential().refresh_token != "fixture-another-login"
            authorize.assert_called_once()
        assert refresh.call_count == 2


def test_redirected_prompt_reports_fixed_error_without_writing_codes(session, capsys):
    _, authorize, poll, _, _ = session
    with provider(user_code_handler=None) as source, pytest.raises(CredentialException) as error:
        source.get_credential()
    assert error.value.error_code == "DeviceAuthorizationInteractionRequired"
    with pytest.raises(CredentialException) as error:
        Factory.init_with_config(config())
    assert error.value.error_code == "DeviceAuthorizationInteractionRequired"
    authorize.assert_not_called()
    poll.assert_not_called()
    assert capsys.readouterr().out == ""


def test_session_exception_preserves_safe_transport_diagnostics(monkeypatch):
    message = "device authorization disabled; user_code=fixture-short"
    transport = Mock(send=Mock(side_effect=ClientException("access_denied", message, "device-request", 403)))
    monkeypatch.setattr(HttpClientFactory, "_custom_client", transport)
    with pytest.raises(ClientException) as error:
        OAuth2TokenUtil.get_device_code("human", "openid offline_access", "https://login.invalid/device")
    assert error.value.error_code == "access_denied" and error.value.status_code == 403
    assert error.value.error_message == "device authorization disabled; user_code=<redacted>"
    assert error.value.request_id == "device-request" and error.value.__context__ is None


def test_cold_start_waiters_share_success_after_generic_cache_timeout(tmp_path, monkeypatch):
    import cloud_idaas.core.cache.cached_result_supplier as cache

    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(cache, "BLOCKING_REFRESH_MAX_WAIT", timedelta(milliseconds=10))
    monkeypatch.setattr(OAuth2TokenUtil, "get_device_code", Mock(return_value=device()))
    poll = Mock(return_value=credential())
    monkeypatch.setattr(OAuth2TokenUtil, "get_token_by_device_code", poll)

    def wait(self, *_):
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(HumanFederatedOidcTokenProvider, "_wait", wait)
    with provider(str(tmp_path / "session.json")) as source, ThreadPoolExecutor(2) as workers:
        first = workers.submit(source.get_credential)
        assert entered.wait(1)
        second = workers.submit(source.get_credential)
        try:
            assert not threading.Event().wait(0.05) and not second.done()
        finally:
            release.set()
        assert first.result(1).access_token == second.result(1).access_token
        poll.assert_called_once()


def test_device_http_deadline_interrupts_slow_stream_and_releases_socket(monkeypatch):
    from cloud_idaas.core import DefaultHttpClient, HttpRequest, ServerException

    request = HttpRequest()
    request.url = "http://fixture.invalid/health"
    request.timeout_seconds = 0.15
    local, peer = socket.socketpair()
    monkeypatch.setattr(HTTPConnection, "_new_conn", lambda self: local)

    def stream():
        with peer, suppress(BrokenPipeError, ConnectionResetError):
            peer.settimeout(2)
            peer.recv(4096)
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 30\r\nConnection: close\r\n\r\n")
            for _ in range(30):
                time.sleep(0.04)
                peer.sendall(b"x")

    with ThreadPoolExecutor(1) as workers:
        server = workers.submit(stream)
        start = time.monotonic()
        with pytest.raises(ServerException) as error:
            DefaultHttpClient().send(request)
        assert error.value.error_code == "ReadTimeOut"
        assert time.monotonic() - start < 1
        server.result(1)


def test_close_interrupts_device_wait_and_rejects_old_handle(session, monkeypatch):
    _, _, poll, _, _ = session
    entered = threading.Event()

    def wait(self, *_):
        entered.set()
        self._stopped.wait(5)
        self._ensure_open()

    monkeypatch.setattr(HumanFederatedOidcTokenProvider, "_wait", wait)
    source = provider()
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(source.get_credential)
        assert entered.wait(2)
        source.close()
        with pytest.raises((CacheException, CredentialException)):
            pending.result(timeout=2)
    with pytest.raises(CredentialException):
        source.get_bearer_token()
    poll.assert_not_called()
    source.close()


@pytest.mark.parametrize("change", ["instanceId", "clientId", "tokenEndpoint", "scope", "deviceAuthorizationEndpoint"])
@requires_disk_cache
def test_cache_is_bound_to_complete_identity(session, change):
    with provider() as source:
        source._session.write(credential())
        identity = {**source._session.identity, change: "different"}
        assert HumanSessionCache(identity).read() is None


@pytest.mark.parametrize("fault", ["mode", "symlink", "directory", "corrupt", "oversize", "token-shape", "null-expiry"])
@requires_disk_cache
def test_unsafe_cache_is_ignored_without_exposing_data(session, fault):
    path, _, _, _, _ = session
    file = path / "session.json"
    with provider() as source:
        source._session.write(credential())
        if fault == "mode":
            file.chmod(0o644)
        elif fault == "symlink":
            target = path / "target"
            file.rename(target)
            file.symlink_to(target)
        elif fault == "directory":
            file.unlink()
            file.mkdir()
        elif fault == "corrupt":
            file.write_text("bad JSON")
        elif fault == "oversize":
            file.write_bytes(b" " * (1024 * 1024 + 1))
        elif fault in ("token-shape", "null-expiry"):
            data = json.loads(file.read_text())
            data["token"]["expires_at"] = True if fault == "token-shape" else None
            file.write_text(json.dumps(data))
        assert source._session.read() is None


@requires_disk_cache
def test_cache_rejects_unsafe_parent_and_target_writes(session, caplog):
    path, _, _, _, _ = session
    parent = path / "public"
    parent.mkdir()
    parent.chmod(0o755)
    with provider(str(parent / "session.json")) as source:
        source._session.write(credential())
        assert not (parent / "session.json").exists()
    target = path / "target"
    target.write_text("unmodified")
    file = path / "session.json"
    file.symlink_to(target)
    with provider() as source:
        source._session.write(credential())
        assert target.read_text() == "unmodified"
    assert "synthetic-refresh" not in caplog.text
    assert "synthetic-human" not in caplog.text


def config(**auth):
    return IDaaSClientConfig.from_dict(
        {
            "idaasInstanceId": "instance",
            "clientId": "machine-client",
            "issuer": "https://login.invalid",
            "tokenEndpoint": "https://login.invalid/token",
            "deviceAuthorizationEndpoint": "https://login.invalid/device",
            "scope": "pam|role",
            "authnConfiguration": {
                "identityType": "HUMAN",
                "authnMethod": "OIDC",
                "clientDeployEnvironment": "COMPUTER",
                "humanAuthenticateClientId": "human-client",
                "applicationFederatedCredentialName": "human-federation",
                **auth,
            },
        }
    )


def test_public_factory_uses_human_as_assertion_with_independent_machine_scope(session):
    _, authorize, _, _, _ = session
    requests = []

    class Transport:
        def send(self, request):
            requests.append(request)
            return HttpResponse(
                200, json.dumps({"access_token": "synthetic-machine", "token_type": "Bearer", "expires_in": 3600})
            )

    HttpClientFactory.set_http_client(Transport())
    prompt = Mock()
    Factory.init_with_config(config(), user_code_handler=prompt)
    prompt.assert_called_once_with("https://login.invalid/device", "TEST-CODE")
    assert Factory.get_idaas_credential_provider().get_bearer_token() == "synthetic-machine"
    assert Factory.get_idaas_credential_provider_by_scope("pam|other").get_bearer_token() == "synthetic-machine"
    assert authorize.call_count == 1 and len(requests) == 2
    assert [r.form_body["scope"] for r in requests] == [["pam|role"], ["pam|other"]]
    for request in requests:
        assert request.form_body["client_id"] == ["machine-client"]
        assert request.form_body["client_assertion"] == ["synthetic-human"]
        assert request.form_body["grant_type"] == ["client_credentials"]
        assert request.form_body["client_assertion_type"][0].endswith(":id-token-bearer")
        assert request.form_body["application_federated_credential_name"] == ["human-federation"]
    source = Factory._human_federate_credential_oidc_token_provider
    Factory.reset()
    with pytest.raises(CredentialException):
        source.get_credential()


def _target_arguments(source):
    return {
        "client_id": "application",
        "scope": "api|read",
        "token_endpoint": "https://login.invalid/token",
        "authn_method": TokenAuthnMethod.OIDC,
        "application_federated_credential_name": "federation",
        "oidc_token_provider": source,
    }


def _target_response(token="target"):
    return HttpResponse(
        200,
        json.dumps(
            {
                "access_token": token,
                "expires_in": 60,
                "token_type": "Bearer",
                "scope": "api|read",
                "issued_token_type": OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
            }
        ),
    )


def test_target_response_latency_does_not_postpone_refresh_thresholds(session, monkeypatch):
    start = 1_900_000_000
    clock = [start]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def send(request):
        clock[0] += 50
        return _target_response()

    HttpClientFactory.set_http_client(Mock(send=send))
    with provider() as source, IDaaSMachineCredentialProvider(**_target_arguments(source)) as target:
        monkeypatch.setattr(source, "get_oidc_token", lambda: "human-assertion")
        result = target._refresh_credential()
        assert result.prefetch_time.timestamp() == start + 40
        assert result.stale_time.timestamp() == start + 48
        assert result.expires_at.timestamp() == start + 60


@pytest.mark.parametrize("exchange", [False, True])
@pytest.mark.parametrize("source_delay, target_delay", [(70, 0), (0, 70)])
def test_target_lifetime_starts_with_target_request(session, monkeypatch, exchange, source_delay, target_delay):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def assertion():
        clock[0] += source_delay
        return "human-assertion"

    def send(_):
        clock[0] += target_delay
        return _target_response()

    HttpClientFactory.set_http_client(Mock(send=send))
    with provider() as source:
        monkeypatch.setattr(source, "get_oidc_token", assertion)
        if exchange:
            target = IDaaSMachineTokenExchangeCredentialProvider(**_target_arguments(source))
            args = ("subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE)
        else:
            target = IDaaSMachineCredentialProvider(**_target_arguments(source))
            args = ()
        try:
            if target_delay:
                with pytest.raises((CacheException, CredentialException)) as caught:
                    target.get_credential(*args)
                assert (caught.value.cause or caught.value).error_code == "InvalidTokenResponse"
            else:
                assert target.get_credential(*args).expires_at == clock[0] + 60
        finally:
            target.close()


@pytest.mark.parametrize(
    "human_source, status, code",
    [
        (True, 400, "invalid_scope"),
        (True, 400, "invalid_client_assertion"),
        (True, 400, "invalid_application_federated_credential_name"),
        (True, 400, "operation_denied_by_license"),
        (True, 400, "invalid_client_assertion_type"),
        (True, 404, "application_federated_credential_not_found"),
        (False, 404, "scope_not_found"),
        (True, 403, "primary_instance_in_transition"),
        (True, 403, "backup_instance_not_accessible"),
        (True, 404, "unknown_error"),
        (True, 429, "invalid_application_federated_credential_name"),
        (True, 401, "invalid_client"),
        (True, 403, "access_denied"),
        (True, 429, "temporarily_unavailable"),
        (True, 503, "server_error"),
        (False, 403, "access_denied"),
    ],
)
def test_target_refresh_preserves_unexpired_machine_token_on_http_failures(session, human_source, status, code):
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    with provider() as human:
        source = human if human_source else Mock()
        source.get_oidc_token = Mock(return_value="local-assertion")
        with IDaaSMachineCredentialProvider(**_target_arguments(source)) as target:
            assert target.get_bearer_token() == "target"
            cache = target.get_cached_result_supplier()
            expires = cache._cached_value.expires_at
            now = cache._cached_value.stale_time
            cache._clock = lambda: now
            transport.send.return_value = HttpResponse(status, json.dumps({"error": code}))
            assert target.get_bearer_token() == "target"
            assert cache._cached_value is not None
            cache._clock = lambda: expires
            with patch.object(time, "time", return_value=expires.timestamp()):
                with pytest.raises(CacheException) as caught:
                    target.get_bearer_token()
            assert caught.value.cause.status_code == status


@pytest.mark.parametrize(
    "status,code", [(403, "access_denied"), (400, "invalid_application_federated_credential_name")]
)
def test_target_prefetch_denial_preserves_unexpired_value_and_recovers(session, status, code, monkeypatch):
    from cloud_idaas.core.cache import cached_result_supplier

    clock = [100.0]
    monkeypatch.setattr(cached_result_supplier, "_monotonic", lambda: clock[0])
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    with provider() as source, IDaaSMachineCredentialProvider(**_target_arguments(source)) as target:
        source.get_oidc_token = Mock(return_value="local-assertion")
        assert target.get_bearer_token() == "target"
        cache = target.get_cached_result_supplier()
        now = cache._cached_value.prefetch_time
        cache._clock = lambda: now
        queued = []
        cache._prefetch_strategy.prefetch = queued.append
        assert target.get_bearer_token() == "target"
        transport.send.return_value = HttpResponse(status, json.dumps({"error": code}))
        queued.pop()()
        attempts = transport.send.call_count
        assert target.get_bearer_token() == "target"
        assert transport.send.call_count == attempts
        stale = cache._cached_value.stale_time
        cache._clock = lambda: stale
        transport.send.return_value = _target_response("recovered")
        clock[0] += 30
        assert target.get_bearer_token() == "recovered"


def test_exchange_checks_human_target_transport_before_using_source(session):
    from cloud_idaas.core.config import HttpConfiguration

    with provider() as source:
        source.get_oidc_token = Mock(return_value="local-assertion")
        config = HttpConfiguration()
        config.unsafe_ignore_ssl_cert = True
        HttpClientFactory.configure(config)
        target = IDaaSMachineTokenExchangeCredentialProvider(**_target_arguments(source))
        try:
            with pytest.raises(ConfigException) as caught:
                target.get_credential("subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE)
            assert caught.value.error_code == "HumanTlsVerificationRequired"
            source.get_oidc_token.assert_not_called()
        finally:
            target.close()


def test_reset_keeps_inflight_creation_bound_to_the_closed_source(session, monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    create = Factory._create_credential_provider
    requests = []

    class Transport:
        def send(self, request):
            requests.append(request.form_body["scope"][0])
            return HttpResponse(200, json.dumps({"access_token": "fixture", "token_type": "Bearer", "expires_in": 600}))

    def pause_other_scope(cls, scope, config, source):
        if scope == "pam|other":
            entered.set()
            assert resume.wait(2)
        return create(scope, config, source)

    transport = Transport()
    HttpClientFactory.set_http_client(transport)
    Factory.init_with_config(config(), user_code_handler=Mock())
    monkeypatch.setattr(Factory, "_create_credential_provider", classmethod(pause_other_scope))
    with ThreadPoolExecutor(1) as worker:
        pending = worker.submit(Factory.get_idaas_credential_provider_by_scope, "pam|other")
        try:
            assert entered.wait(1)
            Factory.reset()
            HttpClientFactory.set_http_client(transport)
            Factory.init_with_config(config(), user_code_handler=Mock())
        finally:
            resume.set()
        with pytest.raises((CacheException, CredentialException, ConfigException)):
            pending.result(1)
    assert requests == ["pam|role", "pam|role"]


@pytest.mark.parametrize(
    "auth",
    [
        {"identityType": "CLIENT"},
        {"humanAuthenticateClientId": ""},
        {"humanAuthenticateClientId": 123},
        {"applicationFederatedCredentialName": ""},
        {"clientDeployEnvironment": "KUBERNETES"},
    ],
)
def test_invalid_human_configuration_fails_before_device_authorization(session, auth):
    _, authorize, poll, _, _ = session
    with pytest.raises(ConfigException):
        Factory.init_with_config(config(**auth))
    authorize.assert_not_called()
    poll.assert_not_called()


def test_factory_failed_initialization_cleans_human_source_and_can_retry(session):
    _, _, poll, _, _ = session
    poll.side_effect = ClientException("access_denied", "denied")
    with pytest.raises((CacheException, CredentialException)):
        Factory.init_with_config(config(), user_code_handler=Mock())
    assert Factory._human_federate_credential_oidc_token_provider is None
    assert not Factory._initialized


@pytest.mark.parametrize(
    "kwargs",
    [
        {"client_id": ""},
        {"token_endpoint": "http://login.invalid"},
        {"device_authorization_endpoint": "http://login.invalid"},
        {"user_code_handler": 123},
        {"failure_mode": "ALLOW"},
    ],
)
def test_invalid_provider_inputs_fail_locally(kwargs):
    args = {
        "client_id": "human-client",
        "token_endpoint": "https://login.invalid/token",
        "device_authorization_endpoint": "https://login.invalid/device",
        **kwargs,
    }
    with pytest.raises(ConfigException):
        HumanFederatedOidcTokenProvider(**args)


@pytest.mark.parametrize("manual", [None, "https://login.invalid/manual"])
def test_prompt_prefers_complete_verification_uri_when_available(session, manual):
    _, authorize, poll, _, clock = session
    authorize.return_value = device(
        verification_uri=manual,
        verification_uri_complete="https://login.invalid/verify?user_code=TEST",
        user_code=None,
        expires_in=None,
        interval=None,
    )
    prompt = Mock()
    with provider(user_code_handler=prompt) as source:
        assert source.get_oidc_token() == "synthetic-human"
    prompt.assert_called_once_with("https://login.invalid/verify?user_code=TEST", "")
    assert clock[0] == 105
    poll.assert_called_once()


@pytest.mark.parametrize(
    "invalid", [{"verification_uri": "http://login.invalid"}, {"user_code": 123}, {"expires_at": 1}]
)
def test_complete_uri_does_not_bypass_optional_field_validation(session, invalid):
    _, authorize, poll, _, _ = session
    authorize.return_value = device(verification_uri_complete="https://login.invalid/verify", **invalid)
    prompt = Mock()
    with provider(user_code_handler=prompt) as source, pytest.raises((CacheException, CredentialException)):
        source.get_credential()
    prompt.assert_not_called()
    poll.assert_not_called()


def test_successful_token_response_is_rejected_after_device_deadline(session):
    _, _, poll, _, clock = session

    def response(*_, **__):
        clock[0] += 200
        return credential()

    poll.side_effect = response
    with provider() as source:
        with pytest.raises(CacheException) as failure:
            source.get_bearer_token()
        assert failure.value.cause.error_code == "DeviceAuthorizationTimeout"


def test_reset_interrupts_factory_device_wait(session, monkeypatch):
    _, _, poll, _, _ = session
    entered = threading.Event()

    def wait(self, *_):
        entered.set()
        self._stopped.wait(5)
        self._ensure_open()

    monkeypatch.setattr(HumanFederatedOidcTokenProvider, "_wait", wait)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(Factory.init_with_config, config(), user_code_handler=Mock())
        assert entered.wait(2)
        Factory.reset()
        with pytest.raises((CacheException, CredentialException)):
            pending.result(timeout=2)
    assert not Factory._initialized
    poll.assert_not_called()


@requires_disk_cache
def test_nearly_expired_persisted_session_refreshes_on_startup(session):
    _, authorize, _, refresh, _ = session
    with provider() as source:
        source._session.write(credential(ttl=60))
    refresh.return_value = credential(refresh="synthetic-rotated")
    with provider() as source:
        assert source.get_credential().refresh_token == "synthetic-rotated"
    refresh.assert_called_once()
    authorize.assert_not_called()


@pytest.mark.parametrize("code", ["authorization_pending", "slow_down"])
def test_device_transport_preserves_opt_in_polling_errors_and_legacy_none(monkeypatch, code):
    sender = Mock(side_effect=ClientException(code, "synthetic device response"))
    monkeypatch.setattr(HttpClientFactory, "send", sender)
    assert OAuth2TokenUtil.get_token_by_device_code("human", "synthetic", "https://login.invalid/token") is None
    with pytest.raises(ClientException) as failure:
        OAuth2TokenUtil.get_token_by_device_code(
            "human", "synthetic", "https://login.invalid/token", raise_polling_errors=True
        )
    assert failure.value.error_code == code
    assert sender.call_count == 2
    request = sender.call_args.args[0]
    assert request.form_body["device_code"] == ["synthetic"]


@pytest.mark.parametrize("body", ["invalid synthetic-private-device JSON", "[]", "null"])
def test_invalid_device_json_does_not_retain_response_material(monkeypatch, body):
    monkeypatch.setattr(HttpClientFactory, "send", Mock(return_value=HttpResponse(200, body)))
    with pytest.raises(CredentialException) as failure:
        OAuth2TokenUtil.get_device_code("human", "openid offline_access", "https://login.invalid/device")
    assert failure.value.error_code == "InvalidDeviceCodeResponse"
    assert "synthetic-private-device" not in str(failure.value)
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None
    assert failure.value.__suppress_context__


def test_reset_before_human_source_creation_discards_candidate_without_polling(session, monkeypatch):
    creating, resume = threading.Event(), threading.Event()
    _, authorize, poll, _, _ = session
    initialize_source = Factory._init_human_source

    def delayed_source(cls, configuration, user_code_handler):
        creating.set()
        assert resume.wait(2)
        return initialize_source(configuration, user_code_handler)

    monkeypatch.setattr(Factory, "_init_human_source", classmethod(delayed_source))
    with ThreadPoolExecutor(1) as worker:
        initializing = worker.submit(Factory.init_with_config, config(), user_code_handler=Mock())
        try:
            assert creating.wait(2)
            Factory.reset()
        finally:
            resume.set()
        with pytest.raises(ConfigException, match="CredentialProviderClosed"):
            initializing.result(timeout=2)
    assert not Factory._initialized
    authorize.assert_not_called()
    poll.assert_not_called()


def test_interrupted_warmup_cleans_candidate_identity_and_transport(session):
    from cloud_idaas.core.config import HttpConfiguration

    HttpClientFactory.configure(HttpConfiguration.from_dict({"userAgent": "current-config"}))
    candidate = config()
    candidate.http_configuration.user_agent = "candidate-config"
    prompt = Mock(side_effect=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        Factory.init_with_config(candidate, user_code_handler=prompt)
    assert Factory._human_federate_credential_oidc_token_provider is None
    assert HttpClientFactory.get_user_agent() == "current-config"
    with pytest.raises(ConfigException):
        Factory.get_client_config()
    Factory.reset()


@pytest.mark.parametrize("phase", ["device", "target"])
def test_reset_interrupts_inflight_human_transport(tmp_path, monkeypatch, phase):
    entered, resume, returned = threading.Event(), threading.Event(), threading.Event()

    class Transport:
        def send(self, request):
            entered.set()
            assert resume.wait(3)
            returned.set()
            return HttpResponse(503, "")

    monkeypatch.setenv("CLOUD_IDAAS_HUMAN_CREDENTIAL_CACHE_PATH", str(tmp_path / "session.json"))
    if phase == "target":
        monkeypatch.setattr(OAuth2TokenUtil, "get_device_code", Mock(return_value=device()))
        monkeypatch.setattr(OAuth2TokenUtil, "get_token_by_device_code", Mock(return_value=credential()))
        monkeypatch.setattr(HumanFederatedOidcTokenProvider, "_wait", lambda *_: None)
    Factory.reset()
    HttpClientFactory.set_http_client(Transport())
    try:
        with ThreadPoolExecutor(1) as worker:
            initializing = worker.submit(Factory.init_with_config, config(), user_code_handler=Mock())
            try:
                assert entered.wait(1)
                Factory.reset()
                with pytest.raises((CacheException, CredentialException, ConfigException)):
                    initializing.result(timeout=1)
                assert not Factory._initialized
                assert not returned.is_set()
            finally:
                resume.set()
                assert returned.wait(1)
    finally:
        Factory.reset()
        HttpClientFactory.reset()


@requires_disk_cache
def test_late_successful_refresh_preserves_new_login(session):
    _, _, _, refresh, _ = session
    with provider() as first, provider() as restarted:
        first._session.write(credential(ttl=-1))

        def rotated(*_):
            restarted._session.write(credential(refresh="other-login"))
            return credential(refresh="old-login-renewed")

        refresh.side_effect = rotated
        assert first.get_credential().refresh_token == "old-login-renewed"
        assert restarted.get_credential().refresh_token == "other-login"


@requires_disk_cache
def test_rejected_provider_recovers_late_same_login_without_retrying_rejected_token(session):
    _, authorize, _, refresh, _ = session
    with provider(user_code_handler=None) as source:
        source._session.write(credential(ttl=-1))
        _, session_id = source._session.read()
        refresh.side_effect = ClientException("invalid_grant", "fixture", status_code=400)
        with pytest.raises(CredentialException) as error:
            source.get_credential()
        assert error.value.error_code == "DeviceAuthorizationInteractionRequired"
        source._session.write(credential(refresh="late-successor"), session_id)
        assert source.get_credential().refresh_token == "late-successor"
        assert refresh.call_count == 1
        cache = source.get_cached_result_supplier()
        stale = cache._cached_value.stale_time
        cache._clock = lambda: stale
        refresh.side_effect = ServerException("FixtureDown", "Temporarily unavailable", status_code=503)
        assert source.get_credential().refresh_token == "late-successor"
        assert refresh.call_count == 2
        authorize.assert_not_called()


def test_blocked_ui_returns_at_device_deadline(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(OAuth2TokenUtil, "get_device_code", Mock(return_value=device(expires_in=1)))
    poll = Mock()
    monkeypatch.setattr(OAuth2TokenUtil, "get_token_by_device_code", poll)
    try:
        with provider(str(tmp_path / "session"), user_code_handler=lambda *_: release.wait(6)) as source:
            started = time.monotonic()
            with pytest.raises(CacheException) as error:
                source.get_credential()
            assert error.value.cause.error_code == "DeviceAuthorizationTimeout"
            assert time.monotonic() - started < 4
            poll.assert_not_called()
    finally:
        release.set()


@requires_disk_cache
def test_rotation_persists_after_a_peer_changes_only_the_access_token(session):
    _, _, _, refresh, _ = session
    with provider() as source:
        source._session.write(credential(ttl=-1))
        _, login = source._session.read()

        def rotate(*_):
            peer = credential()
            peer.access_token = "peer-access"
            source._session.write(peer, login)
            return credential(refresh="next-generation")

        refresh.side_effect = rotate
        assert source.get_credential().refresh_token == "next-generation"
        assert source._session.read()[0].refresh_token == "next-generation"


def test_human_rejects_disabled_certificate_verification(session):
    from cloud_idaas.core.config import HttpConfiguration

    _, authorize, _, _, _ = session
    http = HttpConfiguration()
    http.unsafe_ignore_ssl_cert = True
    cfg = config()
    cfg.http_configuration = http
    with pytest.raises(ConfigException) as error:
        Factory.init_with_config(cfg)
    assert error.value.error_code == "HumanTlsVerificationRequired"

    HttpClientFactory.configure(http)
    with pytest.raises(ConfigException) as error:
        provider()
    assert error.value.error_code == "HumanTlsVerificationRequired"
    authorize.assert_not_called()


@pytest.mark.parametrize("field", ["interval", "expires_in", "expires_at"])
def test_explicit_null_device_timing_is_rejected(monkeypatch, field):
    body = json.dumps({"device_code": "fixture", field: None})
    monkeypatch.setattr(HttpClientFactory, "send", Mock(return_value=HttpResponse(200, body)))
    with pytest.raises(CredentialException) as error:
        OAuth2TokenUtil.get_device_code("human", "openid offline_access", "https://login.invalid/device")
    assert error.value.error_code == "InvalidDeviceCodeResponse"


def test_session_uses_memory_without_posix_cache(session, monkeypatch):
    from types import SimpleNamespace

    from cloud_idaas.core.implementation.authentication.oidc import _human_session_cache

    path, authorize, *_ = session
    monkeypatch.setattr(_human_session_cache, "os", SimpleNamespace(name="nt"))
    with provider(str(path / "session.json")) as source:
        assert source.get_bearer_token() == source.get_bearer_token() == "synthetic-human"
    authorize.assert_called_once()
    assert not (path / "session.json").exists()


@requires_disk_cache
@pytest.mark.parametrize("failed_write", ["login", "refresh"])
def test_rotation_recovers_after_single_failed_write(session, monkeypatch, failed_write):
    _, _, poll, refresh, _ = session
    poll.return_value = credential(refresh="first")
    refresh.side_effect = [credential(refresh="second"), credential(refresh="third")]
    with provider() as source:
        lock = Mock(side_effect=OSError("cache lock unavailable"))
        if failed_write == "login":
            with monkeypatch.context() as patch:
                patch.setattr(source._session, "_lock_directory", lock)
                assert source.get_credential().refresh_token == "first"
            assert source._refresh_credential().value.refresh_token == "second"
        else:
            assert source.get_credential().refresh_token == "first"
            with monkeypatch.context() as patch:
                patch.setattr(source._session, "_lock_directory", lock)
                assert source._refresh_credential().value.refresh_token == "second"
        assert source._refresh_credential().value.refresh_token == "third"
    with provider() as restarted:
        assert restarted.get_credential().refresh_token == "third"


@requires_disk_cache
def test_restarted_session_preserves_original_refresh_thresholds(session, monkeypatch):
    now = 1_900_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    with provider() as writer:
        token = credential(ttl=500)
        token.expires_in = 1000
        writer._session.write(token)
    with provider(failure_mode="STRICT") as reader:
        schedule = reader._refresh_credential()
        assert schedule.prefetch_time.timestamp() - now == pytest.approx(500 - 1000 / 3)
        assert schedule.stale_time.timestamp() - now == 300
        assert schedule.expires_at.timestamp() - now == 500


@requires_disk_cache
@pytest.mark.parametrize("field,value", [("id_token", {}), ("refresh_token", "   "), ("expires_at", 1_900_000_000_000)])
def test_invalid_persisted_fields_trigger_fresh_login(session, field, value):
    root, authorize, *_ = session
    file = root / "session.json"
    with provider() as writer:
        writer._session.write(credential())
    data = json.loads(file.read_text())
    data["token"][field] = value
    file.write_text(json.dumps(data))
    with provider() as reader:
        assert reader.get_bearer_token() == "synthetic-human"
    authorize.assert_called_once()


@pytest.mark.parametrize("scope,audience", [("api|read openid", None), ("api|read b|read", None), ("api|read", "b")])
def test_exchange_rejects_invalid_target_before_acquiring_assertion(session, scope, audience):
    transport = Mock()
    HttpClientFactory.set_http_client(transport)
    with provider() as source:
        target = IDaaSMachineTokenExchangeCredentialProvider(**_target_arguments(source))
        try:
            with pytest.raises(ConfigException):
                target.get_credential(
                    "subject", OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE, scope=scope, audience=audience
                )
        finally:
            target.close()
    session[1].assert_not_called()
    transport.send.assert_not_called()


@requires_disk_cache
@pytest.mark.parametrize("peer_change", ["none", "new-login", "rotate", "renew-access"])
def test_relogin_recovers_missed_write_only_over_original_snapshot(session, monkeypatch, peer_change):
    _, authorize, poll, refresh, _ = session
    with provider() as source:
        prior = credential(ttl=-1, refresh="previous")
        source._session.write(prior)
        _, prior_login = source._session.read()
        poll.return_value = credential(refresh="replacement")
        refresh.side_effect = [
            ClientException("invalid_grant", "Expired session", status_code=400),
            credential(refresh="replacement-rotated"),
        ]
        with monkeypatch.context() as patch:
            patch.setattr(source._session, "_lock_directory", Mock(side_effect=OSError("lock unavailable")))
            assert source.get_credential().refresh_token == "replacement"
        peer = credential(refresh="previous" if peer_change == "renew-access" else "peer-refresh")
        peer.access_token = "peer-access"
        if peer_change != "none":
            source._session.write(peer, None if peer_change == "new-login" else prior_login)
        assert source._refresh_credential().value.refresh_token == "replacement-rotated"
    with provider() as restarted:
        expected = "replacement-rotated" if peer_change == "none" else peer.refresh_token
        saved = restarted._session.read()[0]
        if peer_change != "none":
            assert saved == peer
        assert saved.refresh_token == expected
        assert restarted.get_credential().refresh_token == expected
    authorize.assert_called_once()


@pytest.mark.parametrize("status,code", [(403, "application_disabled"), (404, "scope_not_found")])
def test_human_target_rejection_is_isolated(session, status, code):
    _, authorize, _, _, clock = session
    transport = Mock()
    transport.send.side_effect = [_target_response(t) for t in ("AX", "AY", "BX")]
    HttpClientFactory.set_http_client(transport)
    with provider() as source:

        def target(app, scope):
            return IDaaSMachineCredentialProvider(**dict(_target_arguments(source), client_id=app, scope=scope))

        with target("A", "X") as ax, target("A", "Y") as ay, target("B", "X") as bx:
            assert [p.get_bearer_token() for p in (ax, ay, bx)] == ["AX", "AY", "BX"]
            cache = ax.get_cached_result_supplier()
            cache._clock = lambda now=cache._cached_value.stale_time: now
            transport.send.side_effect = None
            transport.send.return_value = HttpResponse(status, json.dumps({"error": code}))
            for _ in range(2):
                with pytest.raises(CacheException) as err:
                    ax.get_bearer_token()
                assert err.value.cause.error_code == code
            assert transport.send.call_count == 4
            if status == 403:
                with pytest.raises(CacheException):
                    ay.get_bearer_token()
            else:
                assert ay.get_bearer_token() == "AY"
            assert bx.get_bearer_token() == "BX"
            assert source.get_bearer_token() == "synthetic-human"
            authorize.assert_called_once()
            clock[0] += 2
            transport.send.return_value = _target_response("AX-new")
            assert ax.get_bearer_token() == "AX-new"


@requires_disk_cache
@pytest.mark.parametrize("rotated", [True, False])
def test_human_rotation_before_retiring_linked_targets(session, rotated):
    _, authorize, _, refresh, _ = session
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    with provider() as source, IDaaSMachineCredentialProvider(**_target_arguments(source)) as target:
        assert target.get_bearer_token() == "target"
        cache = source.get_cached_result_supplier()
        cache._clock = lambda now=cache._cached_value.stale_time: now
        refresh.side_effect = ClientException("invalid_grant", "rejected", status_code=400)
        if rotated:
            replacement = credential(ttl=3700, refresh="rotated")
            replacement.access_token = "rotated-human"
            assert source._session.write(replacement, source._session_id)
            assert source.get_bearer_token() == "rotated-human"
            assert target.get_bearer_token() == "target"
            authorize.assert_called_once()
        else:
            authorize.side_effect = ServerException("service_unavailable", "fixture", status_code=503)
            with pytest.raises(CacheException):
                source.get_bearer_token()
            with pytest.raises(CacheException):
                target.get_bearer_token()
            assert authorize.call_count == 2
        transport.send.assert_called_once()
        refresh.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        ClientException("primary_instance_in_transition", "switch", status_code=403),
        ClientException("backup_instance_not_accessible", "switch", status_code=403),
        ClientException("Throttling.Api", "busy", status_code=400),
        ServerException("ReadTimeOut", "timeout"),
        ClientException("access_denied", "ambiguous", status_code=403),
    ],
)
def test_human_transient_or_ambiguous_failures_keep_both_layers(session, error):
    _, authorize, _, refresh, _ = session
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    with provider() as source, IDaaSMachineCredentialProvider(**_target_arguments(source)) as target:
        assert target.get_bearer_token() == "target"
        for current in (source, target):
            cache = current.get_cached_result_supplier()
            cache._clock = lambda now=cache._cached_value.stale_time: now
        refresh.side_effect = error
        transport.send.side_effect = error
        for _ in range(2):
            assert source.get_bearer_token() == "synthetic-human"
            assert target.get_bearer_token() == "target"
        authorize.assert_called_once()
        refresh.assert_called_once()
        assert transport.send.call_count == 2


@pytest.mark.parametrize("disk", [False, pytest.param(True, marks=requires_disk_cache)])
def test_shared_login_revocation_blocks_peer_and_linked_target(session, monkeypatch, disk):
    _, authorize, _, refresh, _ = session
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    with provider() as first, provider() as peer, IDaaSMachineCredentialProvider(**_target_arguments(peer)) as target:
        snapshot = (credential(), uuid.uuid4().hex)
        if disk:
            assert first._session.write(*snapshot)
        else:
            monkeypatch.setattr(HumanSessionCache, "read", lambda self: snapshot)
        assert first.get_bearer_token() == peer.get_bearer_token() == "synthetic-human"
        assert target.get_bearer_token() == "target"
        cache = first.get_cached_result_supplier()
        cache._clock = lambda now=cache._cached_value.stale_time: now
        refresh.side_effect = ClientException("invalid_grant", "rejected", status_code=400)
        authorize.side_effect = ServerException("service_unavailable", "fixture", status_code=503)
        with pytest.raises(CacheException):
            first.get_bearer_token()
        if disk:
            assert peer._session.read() is None
        with pytest.raises(CacheException):
            peer.get_bearer_token()
        with pytest.raises(CacheException):
            target.get_bearer_token()
        with provider() as reopened, pytest.raises(CacheException):
            reopened.get_bearer_token()
        refresh.assert_called_once()
        transport.send.assert_called_once()


@pytest.mark.parametrize("status,code", [(403, "application_disabled"), (404, "scope_not_found")])
def test_shared_target_denial_isolated_from_provider_close(session, monkeypatch, status, code):
    snapshot = (credential(), uuid.uuid4().hex)
    monkeypatch.setattr(HumanSessionCache, "read", lambda self: snapshot)
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    with provider() as first, provider() as peer:
        left = IDaaSMachineCredentialProvider(**_target_arguments(first))
        with left as a, IDaaSMachineCredentialProvider(**_target_arguments(peer)) as b:
            assert a.get_bearer_token() == b.get_bearer_token() == "target"
            with provider() as other:
                assert other.get_bearer_token() == "synthetic-human"
            assert b.get_bearer_token() == "target"
            assert transport.send.call_count == 2
            cache = a.get_cached_result_supplier()
            cache._clock = lambda now=cache._cached_value.stale_time: now
            transport.send.return_value = HttpResponse(status, json.dumps({"error": code}))
            with pytest.raises(CacheException):
                a.get_bearer_token()
            first.close()
            assert peer.get_bearer_token() == "synthetic-human"
            with pytest.raises(CacheException):
                b.get_bearer_token()


@pytest.mark.parametrize("mode", ["STRICT", "LENIENT"])
@pytest.mark.parametrize("ttl", [60, -1])
def test_persisted_session_first_refresh_cools_down_before_redelivery(session, monkeypatch, mode, ttl):
    _, authorize, _, refresh, _ = session
    snapshot = (credential(ttl=ttl), uuid.uuid4().hex)
    monkeypatch.setattr(HumanSessionCache, "read", lambda self: snapshot)
    refresh.side_effect = ClientException("primary_instance_in_transition", "fixture", status_code=403)
    with provider(failure_mode=mode) as reader:
        for _ in range(2):
            if mode == "LENIENT" and ttl > 0:
                assert reader.get_bearer_token() == "synthetic-human"
            else:
                with pytest.raises(CacheException) as caught:
                    reader.get_bearer_token()
                assert caught.value.cause.error_code == "primary_instance_in_transition"
                assert caught.value.cached_credential_expired == (ttl < 0)
        assert (reader.get_cached_result_supplier()._cached_value is not None) == (ttl > 0)
    refresh.assert_called_once()
    authorize.assert_not_called()


def test_strict_persisted_session_cooldown_does_not_consume_factory_warmup_attempts(session, monkeypatch):
    _, authorize, _, refresh, _ = session
    snapshot = (credential(ttl=60), uuid.uuid4().hex)
    monkeypatch.setattr(HumanSessionCache, "read", lambda self: snapshot)
    transient = ClientException("primary_instance_in_transition", "fixture", status_code=403)
    refresh.side_effect = [transient, transient, credential()]
    transport = Mock()
    transport.send.return_value = _target_response()
    HttpClientFactory.set_http_client(transport)
    settings = config()
    settings.failure_mode = "STRICT"
    sleeps = []
    Factory.init_with_config(settings, sleeper=sleeps.append, random_source=lambda: 0.0)
    assert sleeps == [0.25, 0.5]
    assert refresh.call_count == 3
    assert Factory.get_idaas_credential_provider().get_bearer_token() == "target"
    transport.send.assert_called_once()
    authorize.assert_not_called()


@pytest.mark.parametrize("from_disk", [True, False])
@requires_disk_cache
def test_shorter_rotation_preserves_longer_assertion_and_latest_refresh(session, monkeypatch, from_disk):
    _, authorize, _, refresh, _ = session
    now = [1_900_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    prior = credential(ttl=600 if from_disk else 3600, refresh="R1")
    prior.access_token = "longer-assertion"
    with provider() as source:
        assert source._session.write(prior)
        cache = source.get_cached_result_supplier()
        cache._clock = lambda: datetime.fromtimestamp(now[0], timezone.utc)
        if not from_disk:
            assert source.get_bearer_token() == "longer-assertion"
            now[0] += 3000
        short = credential(ttl=60, refresh="R2")
        short.access_token = "shorter-assertion"
        refresh.return_value = short
        delivered = source.get_credential()
        persisted, login = source._session.read()
        assert login == source._session_id
        for value in (delivered, persisted, cache._cached_value.value, source._last_token):
            assert value.access_token == "longer-assertion"
            assert value.expires_at == prior.expires_at
            assert value.refresh_token == "R2"
        for _ in range(5):
            assert source.get_credential().refresh_token == "R2"
        refresh.assert_called_once_with("human-client", "R1", source.token_endpoint)
    with provider() as restarted:
        restarted.get_cached_result_supplier()._clock = lambda: datetime.fromtimestamp(now[0], timezone.utc)
        refresh.side_effect = ClientException("primary_instance_in_transition", "fixture", status_code=403)
        assert restarted.get_bearer_token() == "longer-assertion"
        refresh.assert_called_with("human-client", "R2", restarted.token_endpoint)
    authorize.assert_not_called()


@requires_disk_cache
def test_same_login_rotation_recovery_retains_longer_assertion(session):
    _, authorize, _, refresh, _ = session
    with provider() as source:
        prior = credential(ttl=600, refresh="R1")
        prior.access_token = "longer-assertion"
        session_id = uuid.uuid4().hex
        assert source._session.write(prior, session_id)

        def rotate(*_):
            short = credential(ttl=60, refresh="R2")
            short.expires_in = 60
            assert source._session.write(short, session_id)
            raise ClientException("invalid_grant", "rotated", status_code=400)

        refresh.side_effect = rotate
        delivered = source.get_credential()
        assert (delivered.access_token, delivered.expires_at, delivered.refresh_token) == (
            "longer-assertion",
            prior.expires_at,
            "R2",
        )
        assert source._session.read() == (delivered, session_id)
    refresh.assert_called_once()
    authorize.assert_not_called()


@requires_disk_cache
@pytest.mark.parametrize("revoked", [False, True])
def test_same_login_expired_rotation_preserves_only_eligible_assertion(session, monkeypatch, revoked):
    _, authorize, _, refresh, clock = session
    now = [1_900_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    with provider(failure_mode="STRICT") as source:
        prior = credential(refresh="R1")
        prior.access_token = "A"
        login = uuid.uuid4().hex
        assert source._session.write(prior, login)
        cache = source.get_cached_result_supplier()
        cache._clock = lambda: datetime.fromtimestamp(now[0], timezone.utc)
        cache._random_source = lambda: 0.0
        assert source.get_bearer_token() == "A"
        original = cache._cached_value
        now[0] += 3000

        def rotate(_, secret, endpoint):
            if secret == "R1":
                expired = credential(ttl=-1, refresh="R2")
                expired.access_token = "B"
                assert source._session.write(expired, login)
                if revoked:
                    source._login.revoked.set()
                raise ClientException("invalid_grant", "rotated", status_code=400)
            if secret == "R2":
                short = credential(ttl=60, refresh="R3")
                short.expires_in = 60
                short.access_token = "C"
                return short
            assert secret == "R3"
            return credential(refresh="R4")

        refresh.side_effect = rotate
        delivered = source.get_credential()
        persisted, session_id = source._session.read()
        assert session_id == login
        for value in (delivered, persisted, cache._cached_value.value, source._last_token):
            assert value.access_token == ("C" if revoked else "A")
            assert value.refresh_token == "R3"
            assert value.expires_at == (now[0] + 60 if revoked else prior.expires_at)
        assert [call.args[1] for call in refresh.call_args_list] == ["R1", "R2"]
        if not revoked:
            assert cache._cached_value.stale_time == original.stale_time
            assert cache._cached_value.prefetch_time == original.prefetch_time
            for _ in range(5):
                assert source.get_credential().refresh_token == "R3"
            assert refresh.call_count == 2
            clock[0] += 1
            assert source.get_credential().refresh_token == "R4"
            refresh.assert_called_with("human-client", "R3", source.token_endpoint)
    authorize.assert_not_called()
