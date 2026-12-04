"""Factory unit tests use a complete offline token response for eager warmup."""

import json

import pytest

from cloud_idaas.core.http.default_http_client import HttpClientFactory
from cloud_idaas.core.http.http_response import HttpResponse


@pytest.fixture(autouse=True)
def offline_warmup(monkeypatch):
    class Transport:
        def send(self, request):
            return HttpResponse(
                200, json.dumps({"access_token": "unit-token", "token_type": "Bearer", "expires_in": 3600})
            )

    monkeypatch.setenv("TEST_SECRET", "unit-secret")
    HttpClientFactory.set_http_client(Transport())
    yield
    HttpClientFactory.reset()
