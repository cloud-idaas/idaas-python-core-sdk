"""
IDaaS Python SDK - Default HTTP Client Implementation
"""

import os
import socket
import ssl
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional
from urllib.parse import urlencode

import urllib3

from cloud_idaas.core.config.http_configuration import HttpConfiguration
from cloud_idaas.core.constants import ErrorCode, HttpConstants
from cloud_idaas.core.domain import ErrResponse
from cloud_idaas.core.exceptions import ClientException, ConfigException, HttpException, IDaaSException, ServerException
from cloud_idaas.core.http._deadline_request import cancellation_event, interruptible_send, request_with_deadline
from cloud_idaas.core.http._diagnostics import _CERTIFICATE_ERROR, _public_http_error, call_external, request_secrets
from cloud_idaas.core.http.content_type import ContentType
from cloud_idaas.core.http.http_client import HttpClient, _HttpTransport
from cloud_idaas.core.http.http_request import HttpRequest
from cloud_idaas.core.http.http_response import HttpResponse
from cloud_idaas.core.util._safe_text import safe_text
from cloud_idaas.core.util.json_util import JSONUtil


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

    def __init__(self, connect_timeout: int = 5000, read_timeout: int = 10000, unsafe_ignore_ssl_cert: bool = False):
        """
        Initialize the HTTP client.

        Args:
            connect_timeout: Connect timeout in milliseconds.
            read_timeout: Read timeout in milliseconds.
        """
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
            if request.timeout_seconds is not None:
                options["timeout"] = urllib3.Timeout(
                    total=request.timeout_seconds, connect=self._connect_timeout, read=self._read_timeout
                )
                response = request_with_deadline(
                    self._pool_options, request.timeout_seconds, method, url, **options
                )
            else:
                response = self._http.request(method=method, url=url, **options)

            return self._handle_response(response, request)

        except urllib3.exceptions.ConnectTimeoutError as exc:
            failure: IDaaSException = ClientException(
                ErrorCode.CONNECT_TIME_OUT.value, self._network_message("Connect timeout", exc, request)
            )
        except (urllib3.exceptions.TimeoutError, socket.timeout) as exc:
            failure = ServerException(
                ErrorCode.READ_TIME_OUT.value, self._network_message("Read timeout", exc, request)
            )
        except urllib3.exceptions.SSLError as exc:
            certificate_error = exc.args and isinstance(exc.args[0], ssl.SSLCertVerificationError)
            summary = _CERTIFICATE_ERROR if certificate_error else "TLS connection failed"
            failure = HttpException(self._network_message(summary, exc, request))
        except IDaaSException:
            raise
        except Exception as exc:
            failure = HttpException(self._network_message("HTTP request failed", exc, request))
        raise failure

    @staticmethod
    def _network_message(summary: str, error: Exception, request: HttpRequest) -> str:
        detail = error.args[0] if error.args else None
        if isinstance(detail, ssl.SSLCertVerificationError):
            detail = getattr(detail, "verify_message", None)
        reason = safe_text(detail, request_secrets(request))
        return f"{summary}: {reason}" if reason else summary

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
                # Support both list and string values
                if isinstance(values, list):
                    headers[key] = ",".join(values) if values else ""
                else:
                    headers[key] = str(values)

        if request.content_type:
            headers[HttpConstants.CONTENT_TYPE_HEADER] = str(request.content_type)

        from cloud_idaas.core.config.user_agent_config import UserAgentConfig

        ua_keys = [key for key in headers if key.lower() == "user-agent"]
        if len(ua_keys) > 1:
            raise ConfigException("InvalidUserAgent", "Only one User-Agent header is allowed")
        if ua_keys:
            UserAgentConfig.validate_header(headers[ua_keys[0]])
        else:
            headers["User-Agent"] = HttpClientFactory.get_user_agent()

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
        """
        Handle HTTP response.

        Args:
            response: urllib3 response.

        Returns:
            HttpResponse.

        Raises:
            ClientException: For 4xx errors.
            ServerException: For 5xx errors.
        """
        status_code = response.status
        body = response.data.decode("utf-8", errors="replace") if response.data else ""

        headers = getattr(response, "headers", None)
        if 200 <= status_code < 300:
            result = HttpResponse(status_code, body)
            result.headers = dict(headers or {})
            return result
        raise self._response_error(status_code, body, headers, request_secrets(request) if request else ())

    @staticmethod
    def _response_error(status: int, body: str, headers, secrets: tuple[str, ...]) -> IDaaSException:
        fields = {k.lower(): v for k, v in headers.items()} if isinstance(headers, Mapping) else {}
        try:
            data = JSONUtil.parse_object(body, dict)
        except (ValueError, KeyError, TypeError):
            data = {}
            content_type = fields.get("content-type")
            plain = isinstance(content_type, str) and content_type.partition(";")[0].strip().lower() == "text/plain"
            if plain and len(body) <= 1024 and not body.lstrip().startswith(("<", "{", "[")):
                data["error_description"] = body.strip()
        error = ErrResponse.from_dict(data if isinstance(data, dict) else {})
        request_id = (
            error.request_id or fields.get("x-acs-request-id") or fields.get("x-request-id") or fields.get("request-id")
        )
        return _public_http_error(
            ClientException if status < 500 else ServerException,
            error.error, request_id, status, error.error_description, secrets,
        )


class HttpClientFactory:
    """
    Factory for creating HTTP client instances.
    """

    _singleton_client: Optional[DefaultHttpClient] = None
    _custom_client: Optional[_HttpTransport] = None
    _configuration: Optional[HttpConfiguration] = None
    _lock = threading.RLock()
    _request_context: ContextVar[Optional[tuple[_HttpTransport, str]]] = ContextVar(
        "idaas_http_request_context", default=None
    )

    @classmethod
    def _capture_context(cls, *, require_verified_tls=False):
        with cls._lock:
            transport = cls.get_default_http_client()
            if require_verified_tls:
                cls._require_verified_tls(transport)
            return transport, cls.get_user_agent()

    @classmethod
    def _configuration_context(cls, configuration: Optional[HttpConfiguration]) -> tuple[_HttpTransport, str]:
        """Prepare a transport for warmup without changing other threads' defaults."""
        from cloud_idaas.core.config.user_agent_config import UserAgentConfig

        with cls._lock:
            transport = cls._custom_client
        if transport is None:
            cfg = configuration or HttpConfiguration()
            transport = DefaultHttpClient(cfg.connect_timeout, cfg.read_timeout, cfg.unsafe_ignore_ssl_cert)
        return transport, UserAgentConfig.get_user_agent_message(configuration)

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
        from cloud_idaas.core.config import UserAgentConfig
        from cloud_idaas.core.util.validator_util import ValidatorUtil

        candidate = HttpConfiguration.copy(configuration) if configuration is not None else None
        ValidatorUtil.validate_http_config(candidate)
        UserAgentConfig.get_user_agent_message(candidate)
        with cls._lock:
            cls._configuration = candidate
            cls._singleton_client = None

    @classmethod
    def get_user_agent(cls) -> str:
        """Return the User-Agent for the active request context or configuration."""
        from cloud_idaas.core.config.user_agent_config import UserAgentConfig

        context = cls._request_context.get()
        if context is not None:
            return context[1]
        with cls._lock:
            configuration = cls._configuration
        return UserAgentConfig.get_user_agent_message(configuration)

    @classmethod
    def prepare_request(cls, request: HttpRequest) -> HttpRequest:
        """Validate or add one User-Agent header and return the same request."""
        from cloud_idaas.core.config.user_agent_config import UserAgentConfig

        headers = dict(request.headers or {})
        keys = [key for key in headers if key.lower() == "user-agent"]
        if len(keys) > 1:
            raise ConfigException("InvalidUserAgent", "Only one User-Agent header is allowed")
        if keys:
            value = headers[keys[0]]
            UserAgentConfig.validate_header(",".join(value) if isinstance(value, list) else value)
        else:
            headers["User-Agent"] = [cls.get_user_agent()]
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
            raise DefaultHttpClient._response_error(status, response.body or "", response.headers, secrets)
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
            return context[0]
        with cls._lock:
            if cls._custom_client is not None:
                return cls._custom_client
            if cls._singleton_client is None:
                config = cls._configuration
                cls._singleton_client = DefaultHttpClient(
                    config.connect_timeout if config else connect_timeout,
                    config.read_timeout if config else read_timeout,
                    config.unsafe_ignore_ssl_cert if config else False,
                )
            return cls._singleton_client

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton client (useful for testing)."""
        with cls._lock:
            cls._singleton_client = None
            cls._custom_client = None
            cls._configuration = None
