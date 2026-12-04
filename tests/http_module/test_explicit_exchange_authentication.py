"""Explicit exchange authentication must neither consult other sources nor override identity."""

import json
import socket

import pytest

from cloud_idaas.core import HttpClientFactory, IDaaSMachineTokenExchangeCredentialProvider, OAuth2TokenUtil
from cloud_idaas.core.http.http_response import HttpResponse

EDS_TYPE = "urn:cloud:idaas:params:oauth:client-assertion-type:eds:session-token-bearer"
ACCESS_TYPE = "urn:ietf:params:oauth:token-type:access_token"


@pytest.fixture
def requests(monkeypatch):
    recorded = []

    class Transport:
        def send(self, request):
            recorded.append(request)
            return HttpResponse(
                200,
                json.dumps(
                    {
                        "access_token": "DUMMY_ISSUED",
                        "token_type": "Bearer",
                        "scope": "api|read",
                        "issued_token_type": ACCESS_TYPE,
                        "expires_in": 120,
                    }
                ),
            )

    def deny_network(*args, **kwargs):
        pytest.fail("Unexpected network connection")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    HttpClientFactory.reset()
    HttpClientFactory.set_http_client(Transport())
    yield recorded
    HttpClientFactory.reset()


@pytest.mark.parametrize(
    "authentication",
    [
        {"client_secret": "DUMMY_秘密"},
        {"client_assertion": "DUMMY_ASSERTION", "client_assertion_type": EDS_TYPE},
        {
            "client_assertion": "DUMMY_ASSERTION",
            "client_assertion_type": "urn:custom:assertion",
            "application_federated_credential_name": "federated",
            "client_x509_certificate": "DUMMY_CERT\nLINE2",
            "x509_cert_chains": "DUMMY_CHAIN",
        },
    ],
)
def test_explicit_provider_authentication_bypasses_default_source_and_preserves_fields(requests, authentication):
    def forbidden_source():
        pytest.fail("Explicit authentication invoked the default source")

    provider = IDaaSMachineTokenExchangeCredentialProvider(
        "client",
        "api|default",
        "https://example.invalid/token",
        client_secret_supplier=forbidden_source,
    )
    try:
        result = provider.get_credential(
            "DUMMY_SUBJECT",
            ACCESS_TYPE,
            authentication=authentication,
            scope="api|read",
            actor_token="DUMMY_ACTOR",
            actor_token_type="urn:custom:actor",
            audience="api",
            extra_parameters={"custom_extension": "value"},
        )
        assert result.get_access_token() == "DUMMY_ISSUED"
        assert result.get_scope() == "api|read"
        assert result.issued_token_type == ACCESS_TYPE
        assert result.expires_in == 120
        form = requests[0].form_body
        wire_names = {"client_x509_certificate": "client_x509", "x509_cert_chains": "client_x509_chain"}
        for name, value in authentication.items():
            assert form[wire_names.get(name, name)] == [value]
        assert "client_x509_certificate" not in form
        assert "x509_cert_chains" not in form
        assert form["client_id"] == ["client"]
        assert form["scope"] == ["api|read"]
        assert form["actor_token"] == ["DUMMY_ACTOR"]
        assert form["audience"] == ["api"]
        assert form["custom_extension"] == ["value"]
        assert "DUMMY" not in repr(requests[0])
    finally:
        provider.close()


@pytest.mark.parametrize(
    "authentication",
    [
        {},
        [],
        {"client_id": "forged"},
        {"client_assertion": "DUMMY_ASSERTION"},
        {"client_assertion_type": EDS_TYPE},
        {"client_secret": ""},
        {"client_secret": 12},
        {"client_secret": "DUMMY_SECRET", "client_assertion": "DUMMY_ASSERTION", "client_assertion_type": EDS_TYPE},
    ],
)
def test_invalid_explicit_authentication_is_rejected_before_network(requests, authentication):
    with pytest.raises(ValueError) as caught:
        OAuth2TokenUtil.token_exchange_with_authentication(
            "client",
            "https://example.invalid/token",
            "api|read",
            "DUMMY_SUBJECT",
            ACCESS_TYPE,
            authentication=authentication,
        )
    assert "DUMMY" not in str(caught.value)
    assert not requests


@pytest.mark.parametrize(
    "field",
    [
        "client_id",
        "client_assertion_type",
        "client_secret",
        "scope",
        "grant_type",
        "client_x509_certificate",
        "x509_cert_chains",
        "client_x509",
        "client_x509_chain",
    ],
)
def test_extension_fields_cannot_override_explicit_authentication_or_exchange(requests, field):
    with pytest.raises(ValueError):
        OAuth2TokenUtil.token_exchange_with_authentication(
            "client",
            "https://example.invalid/token",
            "api|read",
            "DUMMY_SUBJECT",
            ACCESS_TYPE,
            authentication={"client_secret": "DUMMY_SECRET"},
            extra_parameters={field: "forged"},
        )
    assert not requests


def test_explicit_authentication_still_requires_client_identity(requests):
    with pytest.raises(ValueError, match="client_id"):
        OAuth2TokenUtil.token_exchange_with_authentication(
            "",
            "https://example.invalid/token",
            "api|read",
            "DUMMY_SUBJECT",
            ACCESS_TYPE,
            authentication={"client_secret": "DUMMY_SECRET"},
        )
    assert not requests
