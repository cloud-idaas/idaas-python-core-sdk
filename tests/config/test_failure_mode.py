"""Failure policy names must not silently weaken the requested cache behavior."""

import json
import time
from datetime import datetime, timezone

import pytest

import cloud_idaas.core.cache.cached_result_supplier as cache_module
from cloud_idaas.core import CacheException, ConfigException, IDaaSClientConfig, StaleValueBehavior
from cloud_idaas.core.cache.strategy.non_blocking_prefetch_strategy import NonBlockingPrefetchStrategy
from cloud_idaas.core.exceptions import ServerException
from cloud_idaas.core.factory.idaas_credential_provider_factory import IDaaSCredentialProviderFactory as Factory
from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_response import HttpResponse

POLICY_KEYS = ("failureMode", "failure_mode", "staleValueBehavior", "stale_value_behavior")


@pytest.mark.parametrize("key", POLICY_KEYS)
@pytest.mark.parametrize("mode", ["STRICT", "LENIENT"])
def test_policy_name_selects_requested_behavior(key, mode):
    config = IDaaSClientConfig.from_dict({key: mode})
    assert config.stale_value_behavior == mode
    assert config.failure_mode == mode


def test_required_field_selects_strict():
    assert IDaaSClientConfig.from_dict({"failureMode": "STRICT"}).stale_value_behavior == "STRICT"


@pytest.mark.parametrize("key", ["staleValueBehavior", "stale_value_behavior"])
def test_legacy_allow_retains_lenient_semantics(key):
    assert IDaaSClientConfig.from_dict({key: "ALLOW"}).failure_mode == "LENIENT"


@pytest.mark.parametrize("mode", ["STRICT", "LENIENT"])
@pytest.mark.parametrize("reverse", [False, True])
def test_equivalent_aliases_are_order_independent(mode, reverse):
    items = [(key, mode) for key in POLICY_KEYS]
    config = IDaaSClientConfig.from_dict(dict(reversed(items) if reverse else items))
    assert config.failure_mode == mode
    assert config.stale_value_behavior == mode


@pytest.mark.parametrize(
    "pair",
    [
        ("failureMode", "staleValueBehavior"),
        ("failureMode", "failure_mode"),
        ("staleValueBehavior", "stale_value_behavior"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_aliases_are_rejected(pair, reverse):
    items = [(pair[0], "STRICT"), (pair[1], "LENIENT")]
    with pytest.raises(ConfigException) as error:
        IDaaSClientConfig.from_dict(dict(reversed(items) if reverse else items))
    assert error.value.error_code == "ConflictingFailureMode"


def test_legacy_allow_agrees_with_canonical_lenient():
    config = IDaaSClientConfig.from_dict({"failureMode": "LENIENT", "staleValueBehavior": "ALLOW"})
    assert config.failure_mode == "LENIENT"


@pytest.mark.parametrize("key", POLICY_KEYS)
@pytest.mark.parametrize("value", [None, True, 1, [], {}, "", "strict", "UNKNOWN_FAKE_CREDENTIAL"])
def test_invalid_policy_is_rejected_without_echoing_value(key, value):
    with pytest.raises(ConfigException) as error:
        IDaaSClientConfig.from_dict({key: value})
    assert "UNKNOWN_FAKE_CREDENTIAL" not in str(error.value)
    assert "UNKNOWN_FAKE_CREDENTIAL" not in repr(error.value)


@pytest.mark.parametrize("key", ["failureMode", "failure_mode"])
def test_canonical_field_does_not_expand_required_values_to_allow(key):
    with pytest.raises(ConfigException):
        IDaaSClientConfig.from_dict({key: "ALLOW"})


def test_programmatic_alias_uses_one_policy_and_copies_it():
    config = IDaaSClientConfig()
    assert config.failure_mode == "LENIENT"
    config.failure_mode = "STRICT"
    assert config.stale_value_behavior == "STRICT"
    copied = IDaaSClientConfig()
    copied.assign(config)
    assert copied.failure_mode == "STRICT"
    assert copied == config and hash(copied) == hash(config)
    config.stale_value_behavior = StaleValueBehavior.ALLOW
    assert config.failure_mode == "LENIENT"
    assert copied.failure_mode == "STRICT"


def test_invalid_programmatic_policy_does_not_replace_valid_value():
    config = IDaaSClientConfig()
    config.failure_mode = "STRICT"
    with pytest.raises(ConfigException):
        config.failure_mode = "UNKNOWN_FAKE_CREDENTIAL"
    assert config.failure_mode == "STRICT"


class TokenTransport:
    def __init__(self):
        self.calls = 0
        self.unavailable = False

    def send(self, request):
        self.calls += 1
        if self.unavailable:
            raise ServerException("upstream_down", "Simulated unavailability", status_code=503)
        return HttpResponse(
            200, json.dumps({"access_token": "DUMMY_ACCESS", "token_type": "Bearer", "expires_in": 120})
        )


@pytest.fixture
def transport_and_clock(monkeypatch):
    Factory.reset()
    HttpClientFactory.reset()
    clock = [1893456000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(cache_module, "_get_current_time", lambda: datetime.fromtimestamp(clock[0], timezone.utc))
    monkeypatch.setattr(cache_module.random, "random", lambda: 0)
    # Isolate the synchronous failure decision from background scheduling.
    monkeypatch.setattr(NonBlockingPrefetchStrategy, "prefetch", lambda self, action: None)
    monkeypatch.setenv("FAILURE_MODE_FAKE_SECRET", "DUMMY_SECRET")
    transport = TokenTransport()
    HttpClientFactory.set_http_client(transport)
    try:
        yield transport, clock
    finally:
        Factory.reset()
        HttpClientFactory.reset()


def configuration(**policy):
    return {
        "idaasInstanceId": "test-instance",
        "clientId": "test-client",
        "issuer": "https://example.test/oauth2",
        "tokenEndpoint": "https://example.test/oauth2/token",
        "scope": "api|read",
        "authnConfiguration": {
            "authnMethod": "CLIENT_SECRET_POST",
            "clientSecretEnvVarName": "FAILURE_MODE_FAKE_SECRET",
        },
        **policy,
    }


@pytest.mark.parametrize("entry", ["file", "object"])
@pytest.mark.parametrize(
    "policy, strict",
    [
        ({"failureMode": "STRICT"}, True),
        ({"failureMode": "LENIENT"}, False),
        ({"staleValueBehavior": "STRICT"}, True),
        ({"staleValueBehavior": "ALLOW"}, False),
        ({}, False),
    ],
)
def test_public_factory_applies_policy_to_refresh_and_hard_expiry(entry, policy, strict, transport_and_clock, tmp_path):
    transport, clock = transport_and_clock
    data = configuration(**policy)
    if entry == "file":
        path = tmp_path / "client-config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        Factory.init(str(path))
    else:
        Factory.init_with_config(IDaaSClientConfig.from_dict(data))
    provider = Factory.get_idaas_credential_provider()
    assert provider.get_credential().access_token == "DUMMY_ACCESS"
    assert transport.calls == 1

    clock[0] += 110  # Past the wait boundary, before the actual 120-second expiry.
    transport.unavailable = True
    if strict:
        with pytest.raises(CacheException) as caught:
            provider.get_credential()
        error = caught.value
        assert error.error_code == "upstream_down"
        assert error.cause is error.__cause__
        assert error.cause.status_code == 503
    else:
        assert provider.get_credential().access_token == "DUMMY_ACCESS"
    assert transport.calls == 2

    clock[0] += 11
    with pytest.raises(CacheException) as caught:
        provider.get_credential()
    error = caught.value
    assert error.error_code == "ExpiredCredential"
    assert error.cause is error.__cause__
    assert error.cause.error_code == "upstream_down"
    assert error.status_code == error.cause.status_code == 503


@pytest.mark.parametrize(
    "policy", [{"failureMode": "STRICT", "staleValueBehavior": "LENIENT"}, {"failureMode": "UNKNOWN_FAKE_CREDENTIAL"}]
)
def test_invalid_policy_fails_before_factory_authentication(policy, transport_and_clock, tmp_path):
    transport, _ = transport_and_clock
    path = tmp_path / "client-config.json"
    path.write_text(json.dumps(configuration(**policy)), encoding="utf-8")
    with pytest.raises(ConfigException) as error:
        Factory.init(str(path))
    assert transport.calls == 0
    assert "UNKNOWN_FAKE_CREDENTIAL" not in str(error.value)
