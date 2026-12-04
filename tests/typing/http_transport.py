"""Check public HTTP contracts against an installed wheel with strict mypy."""

from cloud_idaas.core import HttpClient, HttpClientFactory, HttpRequest, HttpResponse
from cloud_idaas.core.config import HttpConfiguration


class DuckTransport:
    def send(self, message: HttpRequest, /) -> HttpResponse:
        return HttpResponse(200, "OK")


def install(transport: HttpClient, configuration: HttpConfiguration) -> None:
    HttpClientFactory.configure(configuration)
    HttpClientFactory.set_http_client(transport)
    HttpClientFactory.reset()


def user_agent() -> str:
    return HttpClientFactory.get_user_agent()


def prepare(request: HttpRequest) -> HttpRequest:
    return HttpClientFactory.prepare_request(request)


def send(request: HttpRequest) -> HttpResponse:
    transport = DuckTransport()
    HttpClientFactory.set_http_client(transport)
    HttpClientFactory.get_default_http_client().send(request)
    return HttpClientFactory.send(request, client=transport)


def component_configuration() -> HttpConfiguration:
    config = HttpConfiguration()
    config.user_agent_components = (("sample-sdk", "1.0"),)
    return config
