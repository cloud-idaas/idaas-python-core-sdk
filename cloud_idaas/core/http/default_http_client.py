"""
IDaaS Python SDK - Default HTTP Client Implementation
"""

import logging
import os
import ssl
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, NamedTuple, Optional
from urllib.parse import urlencode

import urllib3

from cloud_idaas.core.config.http_configuration import HttpConfiguration
from cloud_idaas.core.constants import HttpConstants
from cloud_idaas.core.exceptions import (
    ConfigException,
    HttpException,
    IDaaSException,
)
from cloud_idaas.core.http._deadline_request import cancellation_event, interruptible_send, request_with_deadline
from cloud_idaas.core.http._diagnostics import call_external, request_secrets
from cloud_idaas.core.http._environment_proxy import resolve_proxies, select_proxy
from cloud_idaas.core.http._response import (
    check_pop_embedded_auth_error,
    custom_response_error,
    handle_response,
    response_error,
)
from cloud_idaas.core.http._retry_hint import skip_credential_backoff
from cloud_idaas.core.http._transport_errors import transport_failure
from cloud_idaas.core.http.content_type import ContentType
from cloud_idaas.core.http.http_client import HttpClient, _HttpTransport
from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse

logger = logging.getLogger(__name__)


def _resolve_user_agent_header(
    raw_headers: Optional[Mapping[str, Any]],
    default_supplier: Callable[[], str],
) -> str:
    """Normalize duplicate/case-variant User-Agent headers or fall back to default UA."""
    from cloud_idaas.core.config.user_agent_config import UserAgentConfig

    if not raw_headers:
        return default_supplier()
    ua_values = [value for key, value in raw_headers.items() if key.lower() == "user-agent"]
    if not ua_values:
        return default_supplier()
    if len(ua_values) > 1:
        logger.warning("Multiple User-Agent headers provided; normalizing to a single User-Agent header")
    last_valid = None
    for raw in ua_values:
        for candidate in raw if isinstance(raw, list) else [raw]:
            normalized = UserAgentConfig.normalize_user_agent_override(candidate)
            if normalized is not None:
                last_valid = normalized
            elif candidate is not None:
                logger.warning("Invalid explicit User-Agent header value ignored")
    if last_valid is not None:
        return last_valid
    logger.warning("Invalid explicit User-Agent header; falling back to default User-Agent")
    return default_supplier()


def _get_ca_bundle() -> Optional[str]:
    """
    Get the CA bundle path.

    Tries to find CA certificates in the following order:
    1. Environment variable SSL_CERT_FILE
    2. certifi package (if installed)
    3. System CA bundle (common paths)
    4. None (use system default)

    Returns:
        Path to CA bundle or None to use system default.
    """
    # 1. Check environment variable first
    env_cert = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if env_cert and os.path.exists(env_cert):
        return env_cert

    # 2. Try certifi
    try:
        import certifi

        return certifi.where()
    except ImportError:
        pass

    # 3. Common system CA bundle paths
    system_paths = [
        "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # RHEL/CentOS with update-ca-trust
        "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL/CentOS/Fedora
        "/etc/ssl/certs/ca-certificates.crt",  # Debian/Ubuntu
        "/etc/ssl/ca-bundle.pem",  # OpenSUSE
        "/etc/ssl/cert.pem",  # macOS/BSD
    ]

    for path in system_paths:
        if os.path.exists(path):
            return path

    return None


class DefaultHttpClient(HttpClient):
    """
    Default HTTP client implementation using urllib3.
    """

    def __init__(
        self,
        connect_timeout: int = 5000,
        read_timeout: int = 10000,
        unsafe_ignore_ssl_cert: bool = False,
        *,
        use_env_proxy: Optional[bool] = None,
        proxy_configuration: Optional[HttpConfiguration] = None,
    ):
        """
        Initialize the HTTP client.

        Args:
            connect_timeout: Connect timeout in milliseconds.
            read_timeout: Read timeout in milliseconds.
            proxy_configuration: HTTPS proxy settings shared with another IDaaS client.
        """
        if use_env_proxy is not None and type(use_env_proxy) is not bool:
            raise ValueError("use_env_proxy must be a boolean.")
        if type(unsafe_ignore_ssl_cert) is not bool:
            raise ConfigException("InvalidHttpConfiguration", "TLS switch must be boolean")
        for timeout in (connect_timeout, read_timeout):
            if type(timeout) is not int or not 2000 <= timeout <= 60000:
                raise ConfigException("InvalidHttpConfiguration", "Timeout must be an integer from 2000 to 60000 ms")
        self._connect_timeout = connect_timeout / 1000.0
        self._read_timeout = read_timeout / 1000.0

        # Build PoolManager kwargs
        pool_kwargs: dict[str, Any] = {
            "timeout": urllib3.Timeout(connect=self._connect_timeout, read=self._read_timeout),
            "retries": False,
            "cert_reqs": ssl.CERT_NONE if unsafe_ignore_ssl_cert else ssl.CERT_REQUIRED,
        }

        # Try to find CA bundle
        ca_bundle = _get_ca_bundle()
        if ca_bundle:
            pool_kwargs["ca_certs"] = ca_bundle

        self._pool_options = pool_kwargs
        self._http = urllib3.PoolManager(**pool_kwargs)
        self._proxies = resolve_proxies(proxy_configuration, use_env_proxy)
        self._proxy_clients: dict[str, urllib3.ProxyManager] = {}
        self._pool_lock = threading.RLock()
        self._closed = False
        self._active_requests = 0

    @classmethod
    def _from_configuration(cls, configuration: HttpConfiguration) -> "DefaultHttpClient":
        return cls(
            configuration.connect_timeout,
            configuration.read_timeout,
            configuration.unsafe_ignore_ssl_cert,
            proxy_configuration=configuration,
        )

    def _get_http(self, url: str):
        with self._pool_lock:
            if self._closed:
                raise ConfigException("HttpClientClosed", "HTTP client is closed")
            return select_proxy(
                url, self._proxies, self._proxy_clients, self._pool_lock, self._pool_options, self._http
            )

    def close(self) -> None:
        """Reject new requests and clear owned pools when active requests finish."""
        with self._pool_lock:
            if self._closed:
                return
            self._closed = True
            if not self._active_requests:
                self._clear_pools()

    def _clear_pools(self) -> None:
        self._http.clear()
        for proxy in self._proxy_clients.values():
            proxy.clear()
        self._proxy_clients.clear()

    @contextmanager
    def _borrow_pool(self, url: str) -> Iterator[urllib3.PoolManager]:
        with self._pool_lock:
            pool = self._get_http(url)
            self._active_requests += 1
        try:
            yield pool
        finally:
            with self._pool_lock:
                self._active_requests -= 1
                if self._closed and not self._active_requests:
                    self._clear_pools()

    def send(self, request: HttpRequest) -> HttpResponse:
        """
        Send HTTP request.

        Args:
            request: HTTP request.

        Returns:
            HTTP response.
        """
        headers = self._build_headers(request)
        body = self._build_body(request)
        url = request.url
        if not url:
            raise ConfigException("InvalidHttpRequest", "Request URL is required")

        try:
            method = request.method.value if request.method else "GET"
            options: dict[str, Any] = {"headers": headers, "body": body, "redirect": False}
            with self._borrow_pool(url) as client:
                if request.timeout_seconds is not None:
                    options["timeout"] = urllib3.Timeout(
                        total=request.timeout_seconds, connect=self._connect_timeout, read=self._read_timeout
                    )
                    response = request_with_deadline(
                        self._pool_options,
                        request.timeout_seconds,
                        method,
                        url,
                        manager_factory=lambda: self._new_request_manager(client),
                        **options,
                    )
                else:
                    response = client.request(method=method, url=url, **options)

            return self._handle_response(response, request)

        except IDaaSException:
            raise
        except CancelledError:
            failure = skip_credential_backoff(HttpException("HTTP request failed"))
        except Exception as error:
            failure = transport_failure(error)
        # Raise outside the handler to detach raw transport context.
        raise failure from None

    def _new_request_manager(self, client: urllib3.PoolManager) -> urllib3.PoolManager:
        """Create an isolated transport using the route selected when the request was admitted."""
        if isinstance(client, urllib3.ProxyManager) and client.proxy is not None:
            return urllib3.ProxyManager(client.proxy.url, proxy_headers=client.proxy_headers, **self._pool_options)
        return urllib3.PoolManager(**self._pool_options)

    def _build_headers(self, request: HttpRequest) -> dict[str, str]:
        """
        Build request headers.

        Args:
            request: HTTP request.

        Returns:
            Headers dictionary.
        """
        headers = {}

        if request.headers:
            for key, values in request.headers.items():
                if key.lower() == "user-agent":
                    continue
                # Support both list and string values
                if isinstance(values, list):
                    headers[key] = ",".join(values) if values else ""
                else:
                    headers[key] = str(values)

        if request.content_type:
            headers[HttpConstants.CONTENT_TYPE_HEADER] = str(request.content_type)

        headers["User-Agent"] = _resolve_user_agent_header(request.headers, HttpClientFactory.get_user_agent)

        return headers

    def _build_body(self, request: HttpRequest) -> Optional[str]:
        """
        Build request body.

        Args:
            request: HTTP request.

        Returns:
            Body string or None.
        """
        if request.content_type == ContentType.FORM and request.form_body:
            form_data = {}
            for key, values in request.form_body.items():
                form_data[key] = ",".join(values) if values else ""
            return urlencode(form_data)
        elif request.body:
            return request.body

        return None

    def _handle_response(self, response, request: Optional[HttpRequest] = None) -> HttpResponse:
        return handle_response(response, request, self._response_error)

    _response_error = staticmethod(response_error)


class _HttpRequestContext(NamedTuple):
    transport: _HttpTransport
    user_agent: str
    configuration: Optional[HttpConfiguration]


class HttpClientFactory:
    """
    Factory for creating HTTP client instances.
    """

    _singleton_client: Optional[DefaultHttpClient] = None
    _custom_client: Optional[_HttpTransport] = None
    _configuration: Optional[HttpConfiguration] = None
    _lock = threading.RLock()
    _request_context: ContextVar[Optional[_HttpRequestContext]] = ContextVar("idaas_http_request_context", default=None)

    @classmethod
    def _capture_context(
        cls, *, http_client: Optional[_HttpTransport] = None, require_verified_tls=False
    ) -> _HttpRequestContext:
        with cls._lock:
            transport = http_client if http_client is not None else cls.get_default_http_client()
            if require_verified_tls:
                cls._require_verified_tls(transport)
            context = cls._request_context.get()
            configuration = context.configuration if context is not None else cls._configuration
            return _HttpRequestContext(transport, cls.get_user_agent(), configuration)

    @classmethod
    def _configuration_context(cls, configuration: Optional[HttpConfiguration]) -> _HttpRequestContext:
        """Prepare a transport for warmup without changing other threads' defaults."""
        from cloud_idaas.core.config.user_agent_config import UserAgentConfig

        with cls._lock:
            transport = cls._custom_client
        if transport is None:
            transport = DefaultHttpClient._from_configuration(configuration) if configuration else DefaultHttpClient()
        return _HttpRequestContext(transport, UserAgentConfig.get_user_agent_message(configuration), configuration)

    @classmethod
    @contextmanager
    def _publish_context(
        cls, configuration: Optional[HttpConfiguration], transport: _HttpTransport, committed: Callable[[], bool]
    ) -> Iterator[None]:
        """Commit prepared HTTP defaults with their owning factory generation."""
        with cls._lock:
            previous = cls._configuration, cls._singleton_client
            try:
                cls._configuration = configuration
                cls._singleton_client = transport if isinstance(transport, DefaultHttpClient) else None
                yield
            except BaseException:
                if not committed():
                    cls._configuration, cls._singleton_client = previous
                raise

    @staticmethod
    def _require_verified_tls(transport):
        if isinstance(transport, DefaultHttpClient) and transport._pool_options["cert_reqs"] != ssl.CERT_REQUIRED:
            raise ConfigException("HumanTlsVerificationRequired", "HUMAN authentication requires verified HTTPS")

    @classmethod
    @contextmanager
    def _use_context(cls, context):
        token = cls._request_context.set(context)
        try:
            yield
        finally:
            cls._request_context.reset(token)

    @classmethod
    def set_http_client(cls, client: _HttpTransport) -> None:
        """Replace the transport. It must implement send(HttpRequest) -> HttpResponse."""
        if not callable(getattr(client, "send", None)):
            raise ConfigException("InvalidHttpClient", "HTTP client must implement send")
        with cls._lock:
            cls._custom_client = client

    @classmethod
    def configure(cls, configuration: Optional[HttpConfiguration]) -> None:
        """Store a validated snapshot of the HTTP and User-Agent configuration."""
        from cloud_idaas.core.util.validator_util import ValidatorUtil

        candidate = HttpConfiguration.copy(configuration) if configuration is not None else None
        ValidatorUtil.validate_http_config(candidate)
        with cls._lock:
            cls._configuration = candidate
            cls._singleton_client = None

    @classmethod
    def get_user_agent(
        cls,
        *,
        components: Iterable[tuple[str, str]] = (),
        primary_component: Optional[tuple[str, str]] = None,
    ) -> str:
        """Build the User-Agent for the active configuration, including optional SDK components."""
        from cloud_idaas.core.config.user_agent_config import UserAgentConfig

        context = cls._request_context.get()
        if context is not None:
            if not components and primary_component is None:
                return context.user_agent
            configuration = context.configuration
        else:
            with cls._lock:
                configuration = cls._configuration
        return UserAgentConfig.get_user_agent_message(
            configuration, components=components, primary_component=primary_component
        )

    @classmethod
    def prepare_request(cls, request: HttpRequest) -> HttpRequest:
        """Normalize or add one User-Agent header and return the same request."""
        headers = {key: value for key, value in (request.headers or {}).items() if key.lower() != "user-agent"}
        headers["User-Agent"] = [_resolve_user_agent_header(request.headers, cls.get_user_agent)]
        request.headers = headers
        return request

    @classmethod
    def send(cls, request: HttpRequest, client: Optional[_HttpTransport] = None) -> HttpResponse:
        """Send through the selected transport and reject non-success HTTP responses."""
        transport = client or cls.get_default_http_client()
        cls.prepare_request(request)
        cancelled = cancellation_event()
        if type(transport) is DefaultHttpClient:
            if cancelled is not None and request.timeout_seconds is None:
                request.timeout_seconds = transport._connect_timeout + transport._read_timeout
            return transport.send(request)
        secrets = request_secrets(request)

        def send() -> HttpResponse:
            return call_external(lambda: transport.send(request), secrets=secrets)

        response = send() if cancelled is None else interruptible_send(send, request.timeout_seconds, cancelled)
        status = response.status_code
        if not isinstance(status, int) or not 100 <= status <= 599:
            raise HttpException("Transport returned an invalid HTTP status")
        if not 200 <= status < 300:
            raise custom_response_error(response, status, secrets)
        if type(response) is HttpResponse and status == 200:
            pop_failure = check_pop_embedded_auth_error(status, response.body, response.headers, secrets)
            if pop_failure is not None:
                raise pop_failure
        return response

    @classmethod
    def get_default_http_client(cls, connect_timeout: int = 5000, read_timeout: int = 10000) -> _HttpTransport:
        """
        Get the context-bound, caller-supplied, or singleton default transport.

        Args:
            connect_timeout: Connect timeout in milliseconds.
            read_timeout: Read timeout in milliseconds.

        Returns:
            The selected HTTP transport.
        """
        context = cls._request_context.get()
        if context is not None:
            return context.transport
        with cls._lock:
            if cls._custom_client is not None:
                return cls._custom_client
            if cls._singleton_client is None:
                config = cls._configuration
                cls._singleton_client = (
                    DefaultHttpClient._from_configuration(config)
                    if config is not None
                    else DefaultHttpClient(connect_timeout, read_timeout)
                )
            return cls._singleton_client

    @classmethod
    def get_proxy_configuration(cls) -> Optional[HttpConfiguration]:
        """Copy the active HTTPS routing settings for a client that shares the Core configuration."""
        with cls._lock:
            client = cls.get_default_http_client()
            if not isinstance(client, DefaultHttpClient):
                return HttpConfiguration.copy(cls._configuration)
            configuration = HttpConfiguration()
            configuration.https_proxy = client._proxies.get("https")
            configuration.use_https_proxy = bool(configuration.https_proxy)
            return configuration

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton client (useful for testing)."""
        with cls._lock:
            cls._singleton_client = None
            cls._custom_client = None
            cls._configuration = None
