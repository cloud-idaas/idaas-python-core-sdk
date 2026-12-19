"""Exercise the refresh coordinator with deterministic clocks and no network."""

import logging
from asyncio import CancelledError as AsyncCancelledError
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from ssl import SSLCertVerificationError
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from urllib3._collections import HTTPHeaderDict
from urllib3.exceptions import ReadTimeoutError

from cloud_idaas.core import CacheException, ClientException, CredentialException, HttpException, ServerException
from cloud_idaas.core.cache import CachedResultSupplier, RefreshResult, StaleValueBehavior, _refresh_coordinator
from cloud_idaas.core.cache import cached_result_supplier as cache_module
from cloud_idaas.core.cache.strategy.non_blocking_prefetch_strategy import NonBlockingPrefetchStrategy
from cloud_idaas.core.exceptions import _DeviceAuthorizationInteractionRequired
from cloud_idaas.core.http import _retry_hint as hint_module
from cloud_idaas.core.http._diagnostics import read_credential_source
from cloud_idaas.core.http._retry_hint import attach_retry_hint, retry_hint
from cloud_idaas.core.http.default_http_client import DefaultHttpClient, HttpClientFactory
from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse


def _cache_with_backoff(*args, **kwargs):
    cache = CachedResultSupplier(*args, **kwargs)
    cache._enable_failure_backoff()
    return cache


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(mono=100.0, wall=datetime(2030, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(cache_module, "_monotonic", lambda: clock.mono)
    monkeypatch.setattr(hint_module.time, "monotonic", lambda: clock.mono)
    monkeypatch.setattr(hint_module.time, "time", lambda: clock.wall.timestamp())
    monkeypatch.setattr(cache_module.random, "random", lambda: 0.0)
    return clock


def test_retired_identity_releases_cached_value_outside_cache_lock():
    lock_is_free = []

    class CachedValue:
        def __del__(self):
            acquired = cache._state_lock.acquire(blocking=False)
            lock_is_free.append(acquired)
            if acquired:
                cache._state_lock.release()

    with closing(_cache_with_backoff(lambda: RefreshResult(CachedValue()))) as cache:
        cache.get()
        cache._replace_refresh_identity(lambda: True)
        assert lock_is_free == [True]


@pytest.mark.parametrize(
    "jitter, delays",
    [(0.0, (1.0, 2.0, 4.0, 8.0, 10.0, 10.0)), (1.0, (1.2, 2.4, 4.8, 9.6, 12.0, 12.0))],
)
def test_failure_cooldown_saturates_and_success_resets(clock, monkeypatch, jitter, delays):
    monkeypatch.setattr(cache_module.random, "random", lambda: jitter)
    fail = True
    calls = 0

    def issue():
        nonlocal calls
        calls += 1
        if fail:
            raise ConnectionError("fixture offline")
        return RefreshResult("ok", expires_at=clock.wall + timedelta(seconds=1))

    cache = _cache_with_backoff(issue, clock=lambda: clock.wall)
    fail = False
    assert cache.get() == "ok"
    clock.wall += timedelta(seconds=1)
    fail = True
    for count, delay in enumerate(delays, start=2):
        with pytest.raises(CacheException) as first:
            cache.get()
        with pytest.raises(CacheException) as second:
            cache.get()
        assert first.value is not second.value
        assert not hasattr(first.value, "retry_after_seconds")
        assert first.value.cause is not second.value.cause
        assert first.value._cooling_down.until == pytest.approx(clock.mono + delay)
        assert calls == count
        clock.mono += delay
    fail = False
    assert cache.get() == "ok"
    fail = True
    clock.wall += timedelta(seconds=1)
    with pytest.raises(CacheException) as expired:
        cache.get()
    assert expired.value.cached_credential_expired
    assert expired.value._cooling_down.until == pytest.approx(clock.mono + delays[0])


@pytest.mark.parametrize("policy", [StaleValueBehavior.STRICT, StaleValueBehavior.LENIENT])
def test_cooling_does_not_allow_hard_expiry(clock, policy):
    calls = 0

    def issue():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ServerException("FixtureDown", "Unavailable", status_code=503)
        return RefreshResult.from_expiration("old", clock.wall, clock.wall + timedelta(seconds=30))

    cache = _cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=policy)
    assert cache.get() == "old"
    clock.wall += timedelta(seconds=28)
    if policy is StaleValueBehavior.LENIENT:
        assert cache.get() == "old"
        assert cache.get() == "old"
    else:
        with pytest.raises(CacheException):
            cache.get()
    assert calls == 2
    clock.wall += timedelta(seconds=2)
    # Crossing hard expires_at resets residual pre-expiry local cooldown for 1 rescue attempt.
    for _ in range(2):
        with pytest.raises(CacheException, match="ExpiredCredential"):
            cache.get()
    assert calls == 3


@pytest.mark.parametrize(
    "policy, elapsed, expected_level",
    [
        (StaleValueBehavior.STRICT, 22, logging.INFO),
        (StaleValueBehavior.STRICT, 28, logging.WARNING),
        (StaleValueBehavior.LENIENT, 28, logging.INFO),
        (StaleValueBehavior.LENIENT, None, logging.WARNING),
        (StaleValueBehavior.LENIENT, 30, logging.WARNING),
    ],
    ids=["strict-prefetch", "strict-required-refresh", "lenient-fallback", "lenient-cold", "lenient-expired"],
)
def test_refresh_failure_logs_once_at_the_expected_level(clock, caplog, policy, elapsed, expected_level):
    calls = 0

    def issue():
        nonlocal calls
        calls += 1
        if elapsed is None or calls > 1:
            raise ServerException("FixtureDown", "Unavailable", status_code=503)
        return RefreshResult.from_expiration("old", clock.wall, clock.wall + timedelta(seconds=30))

    caplog.set_level(logging.INFO, logger=cache_module.__name__)
    with closing(_cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=policy)) as cache:
        if elapsed is not None:
            assert cache.get() == "old"
            clock.wall += timedelta(seconds=elapsed)
        for _ in range(2):
            if expected_level == logging.WARNING:
                with pytest.raises(CacheException):
                    cache.get()
            else:
                assert cache.get() == "old"

    assert calls == 2
    assert [
        record.levelno for record in caplog.records if getattr(record, "event", None) == "credential_refresh_failed"
    ] == [expected_level] * (2 if elapsed is None else 1)


def test_strict_prefetch_cancellation_preserves_original_error_when_clock_changes(clock):
    def issue():
        if clock.wall.second == 22:
            clock.wall = clock.wall.replace(tzinfo=None)
            raise AsyncCancelledError
        return RefreshResult.from_expiration("old", clock.wall, clock.wall + timedelta(seconds=30))

    with closing(
        _cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.STRICT)
    ) as cache:
        assert cache.get() == "old"
        clock.wall += timedelta(seconds=22)
        with pytest.raises(AsyncCancelledError):
            cache.get()


def test_strict_refresh_requiring_interaction_logs_warning(caplog):
    def issue():
        raise _DeviceAuthorizationInteractionRequired

    with closing(_cache_with_backoff(issue, stale_value_behavior=StaleValueBehavior.STRICT)) as cache:
        with pytest.raises(_DeviceAuthorizationInteractionRequired):
            cache.get()

    assert [
        record.levelno for record in caplog.records if getattr(record, "event", None) == "credential_refresh_failed"
    ] == [logging.WARNING]


def test_recursive_refresh_leaves_no_cooldown(clock):
    reenter = True

    def issue():
        if reenter:
            return cache.get()
        return RefreshResult("ready")

    cache = _cache_with_backoff(issue)
    with pytest.raises(CacheException, match="RecursiveRefresh"):
        cache.get()
    reenter = False
    assert cache.get() == "ready"


def test_one_refresh_at_cooldown_boundary_under_64_concurrent_reads(clock):
    count = 0
    start = Barrier(64)

    def issue():
        nonlocal count
        count += 1
        if count == 1:
            raise ServerException("FixtureDown", "Unavailable", status_code=503)
        return RefreshResult("ready")

    def read():
        start.wait(5)
        return cache.get()

    cache = _cache_with_backoff(issue)
    try:
        with pytest.raises(CacheException):
            cache.get()
        clock.mono += 1.0
        with ThreadPoolExecutor(64) as workers:
            candidates = [workers.submit(read) for _ in range(64)]
            assert [candidate.result(5) for candidate in candidates] == ["ready"] * 64
        assert count == 2
    finally:
        cache.close()


@pytest.mark.parametrize("wrap_error", [False, True])
def test_upstream_cooldown_is_inherited_without_extending_it(clock, wrap_error):
    calls = []

    def issue_token():
        calls.append("token")
        if len(calls) == 1:
            raise attach_retry_hint(
                ServerException("FixtureDown", "Unavailable", status_code=503),
                retry_hint(503, {"Retry-After": "120"}),
            )
        return RefreshResult("token")

    source = _cache_with_backoff(issue_token)
    with pytest.raises(CacheException):
        source.get()

    def issue_sts():
        try:
            source.get()
        except CacheException as error:
            if wrap_error:
                raise CredentialException("SourceFailed", "Fixture source failed", cause=error) from None
            raise
        calls.append("sts")
        return RefreshResult("role")

    role = _cache_with_backoff(issue_sts)
    clock.mono = 159
    with pytest.raises(CacheException) as error:
        role.get()
    assert error.value._cooling_down.until == 160
    assert role._refresh_coordinator._failure_count == 0
    assert calls == ["token"]
    clock.mono = 160
    assert role.get() == "role"
    assert calls == ["token", "token", "sts"]


@pytest.mark.parametrize("status, code", [(401, "invalid_token"), (403, "AccessDenied")])
@pytest.mark.parametrize("seconds", [70, 90], ids=["synchronous-prefetch", "stale"])
def test_explicit_denial_preserves_unexpired_credentials_and_enters_cooldown(clock, status, code, seconds):
    calls = 0

    def issue():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ClientException(code, "Request denied", status_code=status)
        return RefreshResult.from_expiration(
            "old" if calls == 1 else "recovered", clock.wall, clock.wall + timedelta(seconds=100)
        )

    cache = _cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.LENIENT)
    assert cache.get() == "old"
    clock.wall += timedelta(seconds=seconds)
    assert cache.get() == "old"
    assert cache.get() == "old"
    assert calls == 2
    assert cache._refresh_coordinator._retry_at == clock.mono + 1.0
    clock.mono += 1.0
    if seconds < 80:
        clock.wall += timedelta(seconds=80 - seconds)
    assert cache.get() == "recovered"
    assert calls == 3


def test_non_retryable_tls_prefetch_failure_is_only_attempted_once(clock):
    calls = 0

    def issue():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ClientException("TlsError", "TLS verification failed")
        return RefreshResult.from_expiration("still valid", clock.wall, clock.wall + timedelta(seconds=100))

    cache = _cache_with_backoff(issue, clock=lambda: clock.wall)
    assert cache.get() == "still valid"
    clock.wall += timedelta(seconds=75)
    for _ in range(8):
        assert cache.get() == "still valid"
    assert calls == 2


@pytest.mark.parametrize("header", ["30", "Tue, 01 Jan 2030 00:00:30 GMT"])
def test_cold_server_deadline_has_no_local_jitter(clock, monkeypatch, header):
    def issue():
        raise attach_retry_hint(
            ServerException("FixtureDown", "Unavailable", status_code=503),
            retry_hint(503, {"Retry-After": header}),
        )

    deadlines = set()
    for index in range(80):
        samples = iter((0.0, index / 79))
        monkeypatch.setattr(cache_module.random, "random", lambda samples=samples: next(samples))
        cache = _cache_with_backoff(issue)
        with pytest.raises(CacheException) as first:
            cache.get()
        deadline = first.value._cooling_down.until
        deadlines.add(deadline)
        clock.wall += timedelta(days=1)
        with pytest.raises(CacheException) as second:
            cache.get()
        assert second.value._cooling_down.until == deadline
        clock.wall -= timedelta(days=1)
        cache.close()
    assert deadlines == {130}


def test_close_releases_followers_while_supplier_is_running(clock, monkeypatch):
    entered, joined, resume = Event(), Event(), Event()
    wait = _refresh_coordinator.wait

    def observe_wait(futures, timeout):
        joined.set()
        return wait(futures, timeout)

    def issue():
        entered.set()
        assert resume.wait(3)
        return RefreshResult("closed")

    monkeypatch.setattr(_refresh_coordinator, "wait", observe_wait)
    cache = _cache_with_backoff(issue)
    with ThreadPoolExecutor(2) as workers:
        owner = workers.submit(cache.get)
        try:
            assert entered.wait(2)
            follower = workers.submit(cache.get)
            assert joined.wait(2)
            cache.close()
            with pytest.raises(CacheException, match="CredentialProviderClosed"):
                follower.result(2)
        finally:
            resume.set()
        with pytest.raises(CacheException, match="CredentialProviderClosed"):
            owner.result(2)


@pytest.mark.parametrize(
    "value",
    ["0", " 120\t", "Tue, 01 Jan 2030 00:02:00 GMT", "Tuesday, 01-Jan-30 00:02:00 GMT", "Tue Jan  1 00:02:00 2030"],
)
def test_retry_after_valid_formats(clock, value):
    assert retry_hint(503, {"rEtRy-AfTeR": value}).not_before == (100 if value == "0" else 220)


@pytest.mark.parametrize("value", ["+1", "-1", "2.5", "120, 120", "1\r\n", "0" * 129, "9" * 128, "１", "bad"])
def test_retry_after_invalid_keeps_local_policy(clock, value):
    assert retry_hint(503, {"Retry-After": value}) is None


def test_retry_after_duplicate_and_non_retry_status_are_ignored(clock):
    headers = HTTPHeaderDict([("Retry-After", "60"), ("retry-after", "120")])
    assert retry_hint(429, headers) is None
    assert retry_hint(403, {"Retry-After": "120"}) is None


def test_retry_after_obsolete_date_uses_a_rolling_year_window(clock):
    clock.wall = datetime(2026, 1, 1, tzinfo=timezone.utc)
    date = datetime(2075, 1, 1, tzinfo=timezone.utc)
    assert retry_hint(503, {"Retry-After": "Tuesday, 01-Jan-75 00:00:00 GMT"}).not_before == (
        100 + (date - clock.wall).total_seconds()
    )
    assert retry_hint(503, {"Retry-After": "XYZ, 01 Jan 2030 00:00:00 GMT"}) is None


@pytest.mark.parametrize("body", [b"", b"invalid json", b"\xff"])
def test_actual_response_decode_preserves_retry_after(clock, body):
    client = DefaultHttpClient()
    try:
        with pytest.raises(ServerException) as error:
            client._handle_response(
                SimpleNamespace(status=503, headers={"Retry-After": "120", "X-Request-Id": "fixture-id"}, data=body)
            )
        assert error.value.status_code == 503
        assert error.value.request_id == "fixture-id"
        assert error.value._retry_hint.not_before == 220
    finally:
        client.close()


@pytest.mark.parametrize("code,status", [("ConnectError", 503), ("ReadTimeOut", 408)])
def test_custom_transport_preserves_legacy_server_exception_mapping(code, status):
    transport = Mock()
    transport.send.side_effect = ClientException(code, "fixture", request_id="req_fixture", status_code=status)
    with pytest.raises(ServerException) as caught:
        HttpClientFactory.send(HttpRequest.builder().url("https://fixture.invalid").build(), transport)
    assert (caught.value.error_code, caught.value.status_code, caught.value.request_id) == (code, status, "req_fixture")


def test_reader_overlapping_denied_prefetch_preserves_valid_value_until_expiry(clock, monkeypatch):
    issue = Mock(
        side_effect=[
            RefreshResult.from_expiration("old", clock.wall, clock.wall + timedelta(seconds=60)),
            ClientException("invalid_client", "fixture", request_id="req_denial", status_code=400),
            ClientException("invalid_client", "fixture", request_id="req_denial", status_code=400),
        ]
    )
    strategy = NonBlockingPrefetchStrategy()
    cache = _cache_with_backoff(
        issue, prefetch_strategy=strategy, clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.LENIENT
    )
    original_run = strategy._run_with_cleanup
    original_prefetch = strategy.prefetch
    finished = Event()

    def signal_worker_completion(update):
        try:
            original_run(update)
        finally:
            finished.set()

    def wait_after_enqueue(update):
        original_prefetch(update)
        assert finished.wait(timeout=3)

    monkeypatch.setattr(strategy, "_run_with_cleanup", signal_worker_completion)
    monkeypatch.setattr(strategy, "prefetch", wait_after_enqueue)
    try:
        assert cache.get() == "old"
        clock.wall += timedelta(seconds=41)
        assert cache.get() == "old"
        assert cache.get() == "old"
        assert issue.call_count == 2
        clock.wall += timedelta(seconds=19)
        for _ in range(2):
            with pytest.raises(CacheException) as caught:
                cache.get()
            error = caught.value
            assert (error.error_code, error.status_code, error.request_id) == ("ExpiredCredential", 400, "req_denial")
            assert error.cause.error_code == "invalid_client"
        assert issue.call_count == 3
    finally:
        cache.close()


def test_source_delivery_block_survives_a_transient_error_across_caches(clock):
    expires_at = clock.wall + timedelta(seconds=60)
    rejected = ClientException("invalid_grant", "fixture", status_code=400)
    vars(rejected)["_rejected_cached_value"] = True
    source = Mock(
        side_effect=[
            "original-source",
            rejected,
            ServerException("503", "fixture", status_code=503),
            "recovered-source",
        ]
    )

    def issue(source_operation):
        return RefreshResult.from_expiration(read_credential_source(source_operation), clock.wall, expires_at)

    intermediate = _cache_with_backoff(
        lambda: RefreshResult.from_expiration(source(), clock.wall, expires_at),
        clock=lambda: clock.wall,
        stale_value_behavior=StaleValueBehavior.LENIENT,
    )
    downstream = _cache_with_backoff(
        lambda: issue(intermediate.get), clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.LENIENT
    )
    try:
        assert downstream.get() == "original-source"
        clock.wall += timedelta(seconds=50)
        with pytest.raises(CacheException) as denied:
            intermediate.get()
        assert denied.value.status_code == 400
        clock.mono += 1.0
        with pytest.raises(CacheException) as unavailable:
            intermediate.get()
        with pytest.raises(CacheException) as inherited:
            downstream.get()
        assert unavailable.value.status_code == inherited.value.status_code == 503
        assert unavailable.value._cooling_down == inherited.value._cooling_down
        assert source.call_count == 3
        clock.mono += 2.0
        assert downstream.get() == "recovered-source"
    finally:
        downstream.close()
        intermediate.close()


def test_source_cancellation_does_not_start_downstream_cooldown(clock):
    valid = RefreshResult("ok", expires_at=clock.wall + timedelta(seconds=60))
    issue = Mock(side_effect=[CancelledError(), valid])
    source = _cache_with_backoff(issue, clock=lambda: clock.wall)
    downstream = _cache_with_backoff(
        lambda: RefreshResult(read_credential_source(source.get), expires_at=valid.expires_at),
        clock=lambda: clock.wall,
    )
    try:
        with pytest.raises(CacheException) as cancelled:
            downstream.get()
        assert getattr(cancelled.value, "_cooling_down", None) is None
        assert downstream.get() == "ok"
        assert issue.call_count == 2
    finally:
        downstream.close()
        source.close()


def test_source_denial_preserves_expired_credential_diagnostics(clock):
    deadline = clock.wall + timedelta(seconds=60)
    source = Mock(side_effect=["old", ClientException("invalid_client", "fixture", "req_denial", 400)])

    def issue():
        return RefreshResult.from_expiration(read_credential_source(source), clock.wall, deadline)

    cache = _cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.LENIENT)
    try:
        assert cache.get() == "old"
        clock.wall = deadline
        with pytest.raises(CacheException) as caught:
            cache.get()
        error = caught.value
        assert error.error_code == "ExpiredCredential"
        assert error.cached_credential_expired
        assert (error.status_code, error.request_id) == (400, "req_denial")
    finally:
        cache.close()


def test_body_read_failure_keeps_http_exception_and_detaches_raw_context(clock, monkeypatch):
    raw = RuntimeError("private transport detail")

    class Response:
        status = 503
        headers = {"Retry-After": "120", "X-Request-Id": "fixture-id"}

        @property
        def data(self):
            raise raw

    client = DefaultHttpClient()
    monkeypatch.setattr(client._http, "request", lambda **kwargs: Response())
    try:
        with pytest.raises(HttpException) as error:
            client.send(HttpRequest.builder().url("https://fixture.invalid").build())
        assert error.value.__context__ is None
        assert error.value.cause.status_code == 503
        assert error.value.cause.request_id == "fixture-id"
        assert error.value._retry_hint.not_before == 220
    finally:
        client.close()


@pytest.mark.parametrize("through_factory", [False, True])
def test_body_read_timeout_keeps_server_exception_and_http_diagnostics(clock, monkeypatch, through_factory):
    class Response:
        status = 503
        headers = {"Retry-After": "120", "X-Request-Id": "fixture-id"}

        @property
        def data(self):
            raise ReadTimeoutError(None, "https://fixture.invalid", "private transport detail")

    class DerivedHttpClient(DefaultHttpClient):
        pass

    client = DerivedHttpClient() if through_factory else DefaultHttpClient()
    monkeypatch.setattr(client._http, "request", lambda **kwargs: Response())
    request = HttpRequest.builder().url("https://fixture.invalid").build()
    try:
        with pytest.raises(ServerException) as caught:
            if through_factory:
                HttpClientFactory.send(request, client)
            else:
                client.send(request)
        error = caught.value
        assert error.error_code == "ReadTimeOut"
        assert error.status_code == 503
        assert error.request_id == "fixture-id"
        assert error._retry_hint.not_before == 220
        assert error.__context__ is None
        assert "private transport detail" not in str(error)
    finally:
        client.close()


def test_error_body_decoder_failure_does_not_replace_status_or_retry_after(clock, monkeypatch):
    from cloud_idaas.core.util.json_util import JSONUtil

    def decode(*args):
        raise RecursionError("fixture decoder failure")

    monkeypatch.setattr(JSONUtil, "parse_object", decode)
    response = SimpleNamespace(status=429, headers={"Retry-After": "120"}, data=b"{}")
    client = DefaultHttpClient()
    monkeypatch.setattr(client._http, "request", lambda **kwargs: response)
    try:
        with pytest.raises(ClientException) as error:
            client.send(HttpRequest.builder().url("https://fixture.invalid").build())
        assert error.value.status_code == 429
        assert error.value._retry_hint.not_before == 220
    finally:
        client.close()


def test_expired_cache_keeps_denial_diagnostics_after_hard_expiry(clock):
    calls = 0

    def issue():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise HttpException("Unreadable response", ClientException("HTTP_401", "Denied", "fixture-id", 401))
        return RefreshResult("old", expires_at=clock.wall + timedelta(seconds=1))

    cache = _cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.LENIENT)
    assert cache.get() == "old"
    clock.wall += timedelta(seconds=1)
    for _ in range(2):
        with pytest.raises(CacheException) as caught:
            cache.get()
        error = caught.value
        assert (error.error_code, error.status_code, error.request_id) == ("ExpiredCredential", 401, "fixture-id")
        assert error.cached_credential_expired
    assert calls == 2


@pytest.mark.parametrize("status", [403, 429])
def test_custom_response_with_unreadable_body_keeps_http_classification(clock, status):
    class UnreadableResponse(HttpResponse):
        @property
        def body(self):
            raise RuntimeError("fixture read failed")

    class Client:
        def send(self, request):
            response = UnreadableResponse(status)
            response.headers = {"Retry-After": "120", "X-Request-Id": "fixture-id"}
            return response

    request = HttpRequest.builder().url("https://fixture.invalid").build()
    with pytest.raises(ClientException) as caught:
        HttpClientFactory.send(request, client=Client())
    error = caught.value
    assert (error.status_code, error.request_id, error.__context__) == (status, "fixture-id", None)
    if status == 429:
        assert error._retry_hint.not_before == 220
    else:
        assert not hasattr(error, "_retry_hint")


@pytest.mark.parametrize("status", [408, 429, 503])
def test_custom_response_body_timeout_retains_safe_diagnostics(clock, status):
    class UnreadableResponse(HttpResponse):
        @property
        def body(self):
            raise ReadTimeoutError(None, "/private", "private transport detail")

    response = UnreadableResponse(status)
    response.headers = {"Retry-After": "120", "X-Request-Id": "fixture-id"}
    client = Mock()
    client.send.return_value = response
    request = HttpRequest.builder().url("https://fixture.invalid").build()
    with pytest.raises(ServerException) as caught:
        HttpClientFactory.send(request, client)
    error = caught.value
    assert (error.error_code, error.status_code, error.request_id) == ("ReadTimeOut", status, "fixture-id")
    assert error._retry_hint.not_before == 220
    assert error.__context__ is None
    assert "private transport detail" not in str(error)


def test_custom_response_body_tls_failure_does_not_start_cooldown(clock):
    class UnreadableResponse(HttpResponse):
        @property
        def body(self):
            raise SSLCertVerificationError(1, "private TLS diagnostic")

    response = UnreadableResponse(503)
    response.headers = {"Retry-After": "120", "X-Request-Id": "fixture-id"}
    client = Mock()
    client.send.return_value = response
    request = HttpRequest.builder().url("https://fixture.invalid").build()
    with closing(
        _cache_with_backoff(lambda: HttpClientFactory.send(request, client), clock=lambda: clock.wall)
    ) as cache:
        for _ in range(2):
            with pytest.raises(CacheException) as caught:
                cache.get()
            error = caught.value
            assert (error.error_code, error.status_code, error.request_id) == ("TlsError", 503, "fixture-id")
            assert not hasattr(error, "_cooling_down")
            assert "private TLS diagnostic" not in str(error.cause)
        assert client.send.call_count == 2


@pytest.mark.parametrize("mode", [StaleValueBehavior.STRICT, StaleValueBehavior.LENIENT])
@pytest.mark.parametrize("sts", [False, True])
def test_earlier_expiry_stale_streak_and_hard_rescue(clock, mode, sts):
    start = clock.wall
    calls, published = [], []

    def issue():
        now = int((clock.wall - start).total_seconds())
        calls.append(now)
        if now == 0:
            result = RefreshResult("old", start + timedelta(seconds=60), expires_at=start + timedelta(seconds=100))
        elif now < 100:
            result = RefreshResult("short", expires_at=start + timedelta(seconds=99))
        else:
            result = RefreshResult("rescue", expires_at=start + timedelta(seconds=200))
        result._on_commit = lambda: published.append(result.value)
        return result

    def read(_):
        barrier.wait(3)
        return cache.get()

    with (
        closing(
            _cache_with_backoff(
                issue, clock=lambda: clock.wall, stale_value_behavior=mode, cold_start_throttling_retry=sts
            )
        ) as cache,
        ThreadPoolExecutor(8) as workers,
    ):
        assert cache.get() == "old"
        for second in range(70, 101):
            clock.wall = start + timedelta(seconds=second)
            clock.mono = 100 + second
            barrier = Barrier(8)
            expected = "old" if second < 100 else "rescue"
            assert list(workers.map(read, range(8))) == [expected] * 8
            assert cache.get() == expected
    assert calls == [0, 70, 71, 73, 77, 85, 95, 100]
    assert published == ["old", "rescue"]


@pytest.mark.parametrize("jitter", [0.0, 1.0])
def test_earlier_expiry_prefetch_uses_monotonic_interval_and_resets_on_commit(clock, jitter):
    start = clock.wall
    long = RefreshResult.from_expiration("old", start, start + timedelta(seconds=300))
    short = RefreshResult("short", expires_at=start + timedelta(seconds=299))
    longer = RefreshResult.from_expiration("new", start, start + timedelta(seconds=360))
    issue = Mock(side_effect=[long, *([short] * 6), longer, short, longer])
    with closing(_cache_with_backoff(issue, clock=lambda: clock.wall, random_source=lambda: jitter)) as cache:
        assert cache.get() == "old"
        clock.wall += timedelta(seconds=201)
        for count, base in enumerate((1, 2, 4, 8, 10, 10), 2):
            assert cache.get() == "old"
            until = clock.mono + base * (1.0 + 0.2 * jitter)
            clock.mono = until - 0.001
            assert cache.get() == "old"
            assert issue.call_count == count
            clock.mono = until
        assert cache.get() == "new"
        clock.wall = start + timedelta(seconds=241)
        assert cache.get() == "new"
        assert issue.call_count == 9
        clock.mono += 1.0 + 0.2 * jitter
        assert cache.get() == "new"
        assert issue.call_count == 10


@pytest.mark.parametrize("mode", [StaleValueBehavior.STRICT, StaleValueBehavior.LENIENT])
def test_earlier_prefetch_finishing_at_stale_bypassed_once_then_real_failure(clock, mode):
    start = clock.wall
    calls = []

    def issue():
        calls.append(clock.mono)
        if len(calls) == 1:
            return RefreshResult.from_expiration("old", start, start + timedelta(seconds=100))
        if len(calls) == 2:
            clock.wall = start + timedelta(seconds=80)
        if len(calls) in (4, 6):
            raise ServerException("Unavailable", "fixture", status_code=503)
        return RefreshResult("short", expires_at=start + timedelta(seconds=95))

    def read_failure():
        if mode == StaleValueBehavior.STRICT:
            with pytest.raises(CacheException) as info:
                cache.get()
            assert info.value._cooling_down.until == clock.mono + 1
        else:
            assert cache.get() == "old"

    with closing(_cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=mode)) as cache:
        assert cache.get() == "old"
        clock.wall += timedelta(seconds=70)
        assert cache.get() == "old"
        assert cache.get() == "old"
        clock.mono += 1.99
        for _ in range(5):
            assert cache.get() == "old"
        assert calls == [100, 100, 100]
        clock.mono = 102
        read_failure()
        read_failure()
        clock.mono = 103
        assert cache.get() == "old"
        assert cache.get() == "old"
        clock.mono = 104
        read_failure()
        assert calls == [100, 100, 100, 102, 103, 104]


def test_earlier_success_does_not_bypass_subsequent_server_deadline(clock):
    start = clock.wall
    failure = attach_retry_hint(
        ServerException("Unavailable", "fixture", status_code=503), retry_hint(503, {"Retry-After": "5"})
    )
    issue = Mock(
        side_effect=[
            RefreshResult.from_expiration("old", start, start + timedelta(seconds=100)),
            RefreshResult("short", expires_at=start + timedelta(seconds=99)),
            failure,
            RefreshResult("rescue", expires_at=start + timedelta(seconds=200)),
        ]
    )
    with closing(
        _cache_with_backoff(issue, clock=lambda: clock.wall, stale_value_behavior=StaleValueBehavior.STRICT)
    ) as cache:
        assert cache.get() == "old"
        clock.wall += timedelta(seconds=70)
        assert cache.get() == "old"
        clock.mono += 1
        assert cache.get() == "old"
        for second in (80, 100):
            clock.wall = start + timedelta(seconds=second)
            with pytest.raises(CacheException):
                cache.get()
            assert issue.call_count == 3
        clock.mono = 105
        assert cache.get() == "rescue"


@pytest.mark.parametrize("fault", ["clock", "validation", "commit", "cancel"])
def test_finish_exception_releases_waiters_without_partial_publication(clock, monkeypatch, fault):
    entered, resume = Event(), Event()
    joined = Barrier(3)
    wait = _refresh_coordinator.wait
    fail_clock = False

    def now():
        nonlocal fail_clock
        if fail_clock:
            fail_clock = False
            raise ValueError("private-clock")
        return clock.wall

    def observe_wait(futures, timeout):
        assert timeout is None
        joined.wait(3)
        return wait(futures, 3)

    def fail_commit():
        if fault == "cancel":
            raise AsyncCancelledError
        raise ValueError("private-commit")

    def issue():
        nonlocal fail_clock
        entered.set()
        assert resume.wait(4)
        fail_clock = fault == "clock"
        candidate = RefreshResult("rejected")
        if fault in ("commit", "cancel"):
            candidate._on_commit = fail_commit
        return candidate

    monkeypatch.setattr(_refresh_coordinator, "wait", observe_wait)
    original = RefreshResult.from_expiration("old", clock.wall, clock.wall + timedelta(seconds=100))
    supplier = Mock(return_value=original)
    with closing(_cache_with_backoff(supplier, clock=now, stale_value_behavior=StaleValueBehavior.STRICT)) as cache:
        assert cache.get() == "old"
        clock.wall += timedelta(seconds=90)
        supplier.side_effect = issue
        coordinator = cache._refresh_coordinator
        validate = coordinator._validate_fetched_deadline
        if fault == "validation":
            monkeypatch.setattr(
                coordinator, "_validate_fetched_deadline", Mock(side_effect=ValueError("private-check"))
            )
        with ThreadPoolExecutor(3) as workers:
            leader = workers.submit(cache.get)
            try:
                assert entered.wait(2)
                flight = coordinator._flight
                waiters = [workers.submit(cache.get) for _ in range(2)]
                joined.wait(3)
            finally:
                resume.set()
            with pytest.raises(AsyncCancelledError if fault == "cancel" else CacheException):
                leader.result(3)
            for waiter in waiters:
                with pytest.raises(CacheException) as error:
                    waiter.result(3)
                assert "private" not in str(error.value)
            assert flight.done() and flight.result() is not None
            assert coordinator._owner is coordinator._flight is None
            assert cache._cached_value is original

        monkeypatch.setattr(coordinator, "_validate_fetched_deadline", validate)
        supplier.side_effect = None
        supplier.return_value = RefreshResult("recovered")
        clock.mono += 2
        assert cache.get() == "recovered"
