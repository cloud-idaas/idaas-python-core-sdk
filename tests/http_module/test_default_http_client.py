"""
Tests for DefaultHttpClient class
"""

import logging
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import MagicMock, patch

import urllib3

from cloud_idaas.core import Builder, ClientException, ConfigException, ContentType, ServerException
from cloud_idaas.core.config import HttpConfiguration
from cloud_idaas.core.http.default_http_client import DefaultHttpClient, HttpClientFactory
from cloud_idaas.core.http.http_method import HttpMethod


class TestDefaultHttpClient(unittest.TestCase):
    """Test cases for DefaultHttpClient class"""

    def setUp(self):
        """Set up test fixtures"""
        HttpClientFactory.reset()

    def test_user_agent_header_type_hints_resolve(self):
        from typing import get_type_hints

        from cloud_idaas.core.http.default_http_client import _resolve_user_agent_header

        self.assertIs(get_type_hints(_resolve_user_agent_header)["return"], str)

    def test_client_initialization(self):
        """Test client initialization with default timeouts"""
        client = DefaultHttpClient()
        self.assertEqual(client._connect_timeout, 5.0)
        self.assertEqual(client._read_timeout, 10.0)

    def test_client_initialization_custom_timeouts(self):
        """Test client initialization with custom timeouts"""
        client = DefaultHttpClient(connect_timeout=3000, read_timeout=5000)
        self.assertEqual(client._connect_timeout, 3.0)
        self.assertEqual(client._read_timeout, 5.0)

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    @patch("cloud_idaas.core.http._environment_proxy.urllib3.ProxyManager")
    def test_close_clears_direct_and_proxy_pools_once(self, mock_proxy_manager, mock_pool_manager):
        configuration = HttpConfiguration.from_dict(
            {"useHttpsProxy": True, "httpsProxy": "http://proxy.example.invalid:3128"}
        )
        client = DefaultHttpClient(proxy_configuration=configuration)
        url = "https://pam.example.invalid"
        self.assertIs(client._get_http(url), mock_proxy_manager.return_value)

        client.close()
        client.close()

        for request_url in ("http://169.254.169.254", url):
            with self.subTest(url=request_url):
                with self.assertRaises(ConfigException) as raised:
                    client.send(Builder().url(request_url).build())
                self.assertEqual(raised.exception.error_code, "HttpClientClosed")
        mock_pool_manager.return_value.clear.assert_called_once_with()
        mock_proxy_manager.return_value.clear.assert_called_once_with()
        mock_proxy_manager.assert_called_once()
        self.assertEqual(client._proxy_clients, {})

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_close_clears_pools_after_an_inflight_request(self, mock_pool_manager):
        entered, release = Event(), Event()

        def send_request(**kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return MagicMock(status=200, data=b"{}")

        mock_pool_manager.return_value.request.side_effect = send_request
        client = DefaultHttpClient(use_env_proxy=False)
        request = Builder().url("https://pam.example.invalid").build()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.send, request)
            try:
                self.assertTrue(entered.wait(5))
                client.close()
                mock_pool_manager.return_value.clear.assert_not_called()
                with self.assertRaises(ConfigException):
                    client.send(request)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5).status_code, 200)
        client.close()
        mock_pool_manager.return_value.request.assert_called_once()
        mock_pool_manager.return_value.clear.assert_called_once_with()

    def test_close_preserves_admitted_deadline_request(self):
        url = "https://pam.example.invalid"
        for proxy_enabled in (False, True):
            with self.subTest(proxy_enabled=proxy_enabled):
                configuration = HttpConfiguration()
                if proxy_enabled:
                    configuration.use_https_proxy = True
                    configuration.https_proxy = "http://test-user:test-password@proxy.example.invalid:3128"
                client = DefaultHttpClient(use_env_proxy=False, proxy_configuration=configuration)
                selected = client._get_http(url)
                create_manager = client._new_request_manager
                entered, release = Event(), Event()

                def create_after_close(selected_route, entered=entered, release=release, create_manager=create_manager):
                    entered.set()
                    self.assertTrue(release.wait(5))
                    return create_manager(selected_route)

                request = Builder().url(url).build()
                request.timeout_seconds = 10
                response = urllib3.HTTPResponse(status=200, body=b"{}")
                with (
                    patch.object(client, "_new_request_manager", side_effect=create_after_close),
                    patch.object(urllib3.PoolManager, "request", autospec=True, return_value=response) as send,
                    ThreadPoolExecutor(max_workers=1) as executor,
                ):
                    pending = executor.submit(client.send, request)
                    try:
                        self.assertTrue(entered.wait(5))
                        client.close()
                        with self.assertRaises(ConfigException) as raised:
                            client.send(request)
                        self.assertEqual(raised.exception.error_code, "HttpClientClosed")
                    finally:
                        release.set()
                    self.assertEqual(pending.result(timeout=5).status_code, 200)
                    self.assertEqual(send.call_count, 1)
                    isolated = send.call_args.args[0]
                    self.assertIsNot(isolated, selected)
                    self.assertEqual(isinstance(isolated, urllib3.ProxyManager), proxy_enabled)
                    if proxy_enabled:
                        self.assertEqual(isolated.proxy, selected.proxy)
                        self.assertEqual(isolated.proxy_headers, selected.proxy_headers)

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_timeout_classification_uses_exception_type(self, mock_pool_manager):
        request = Builder().http_method(HttpMethod.GET).url("http://127.0.0.1/token").build()
        pool = urllib3.HTTPConnectionPool("127.0.0.1")
        cases = (
            (urllib3.exceptions.ReadTimeoutError(pool, "/token", "read timed out"), ServerException, "ReadTimeOut"),
            (urllib3.exceptions.ConnectTimeoutError("connect timed out"), ClientException, "ConnectTimeOut"),
        )
        for error, expected_type, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                mock_pool_manager.return_value.request.side_effect = error
                with self.assertRaises(expected_type) as raised:
                    DefaultHttpClient().send(request)
                self.assertEqual(raised.exception.error_code, expected_code)

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_default_user_agent_reaches_http_transport(self, mock_pool_manager):
        from cloud_idaas.core import __version__

        self.assertTrue(__version__)
        response = MagicMock(status=200, data=b"{}")
        mock_pool_manager.return_value.request.return_value = response
        client = DefaultHttpClient()
        request = Builder().http_method(HttpMethod.POST).url("https://example.com/token").build()
        client.send(request)
        headers = mock_pool_manager.return_value.request.call_args.kwargs["headers"]
        self.assertIn("idaas-python-core-sdk/" + __version__, headers["User-Agent"])
        self.assertIn("Python/", headers["User-Agent"])

    def test_component_user_agent_uses_active_request_configuration(self):
        config = HttpConfiguration.from_dict({"userAgentApplicationName": "bound-app"})
        context = HttpClientFactory._configuration_context(config)

        with HttpClientFactory._use_context(context):
            user_agent = HttpClientFactory.get_user_agent(components=(("sample-sdk", "1.0"),))
            self.assertIn("sample-sdk/1.0", user_agent.split())
            self.assertIn("app/bound-app", user_agent.split())
            self.assertNotIn("sample-sdk/1.0", HttpClientFactory.get_user_agent().split())
            primary_ua = HttpClientFactory.get_user_agent(primary_component=("primary-sdk", "2.0"))
            self.assertTrue(primary_ua.startswith("primary-sdk/2.0 idaas-python-core-sdk/"))
            self.assertIn("app/bound-app", primary_ua.split())

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_explicit_user_agent_is_normalized_case_insensitively(self, mock_pool_manager):
        mock_pool_manager.return_value.request.return_value = MagicMock(status=200, data=b"{}")
        request = (
            Builder()
            .http_method(HttpMethod.POST)
            .url("https://example.com/token")
            .headers({"user-agent": ["caller/1.0"]})
            .build()
        )
        DefaultHttpClient().send(request)
        headers = mock_pool_manager.return_value.request.call_args.kwargs["headers"]
        self.assertEqual(headers["User-Agent"], "caller/1.0")
        self.assertNotIn("user-agent", headers)

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_duplicate_and_invalid_explicit_user_agent_headers_fall_back_safely(self, mock_pool_manager):
        mock_pool_manager.return_value.request.return_value = MagicMock(status=200, data=b"{}")
        request = (
            Builder()
            .http_method(HttpMethod.POST)
            .url("https://example.com/token")
            .headers({"user-agent": ["first/1.0"], "User-Agent": ["second/2.0"]})
            .build()
        )
        with self.assertLogs("cloud_idaas.core.http.default_http_client", level=logging.WARNING):
            DefaultHttpClient().send(request)
        headers = mock_pool_manager.return_value.request.call_args.kwargs["headers"]
        self.assertEqual([k for k in headers if k.lower() == "user-agent"], ["User-Agent"])
        self.assertEqual(headers["User-Agent"], "second/2.0")

        invalid_req = (
            Builder()
            .http_method(HttpMethod.POST)
            .url("https://example.com/token")
            .headers({"user-agent": ["valid/1.0"], "User-Agent": ["bad\r\nHeader: x"]})
            .build()
        )
        with self.assertLogs("cloud_idaas.core.http.default_http_client", level=logging.WARNING):
            HttpClientFactory.prepare_request(invalid_req)
        self.assertEqual(list(invalid_req.headers.keys()), ["User-Agent"])
        self.assertEqual(invalid_req.headers["User-Agent"], ["valid/1.0"])

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_send_get_request(self, mock_pool_manager):
        """Test sending GET request"""
        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.data = b'{"result": "success"}'
        mock_response.headers = {"X-Request-Id": "upstream-id"}
        mock_pool_manager.return_value.request.return_value = mock_response

        client = DefaultHttpClient()
        request = Builder().http_method(HttpMethod.GET).url("https://example.com/api").build()

        response = client.send(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, '{"result": "success"}')
        self.assertEqual(response.headers, {"X-Request-Id": "upstream-id"})
        self.assertIsNot(response.headers, mock_response.headers)

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_send_post_request_with_json(self, mock_pool_manager):
        """Test sending POST request with JSON body"""
        mock_response = MagicMock()
        mock_response.status = 201
        mock_response.data = b'{"id": 1}'
        mock_pool_manager.return_value.request.return_value = mock_response

        client = DefaultHttpClient()
        request = (
            Builder()
            .http_method(HttpMethod.POST)
            .url("https://example.com/api")
            .body('{"name": "test"}')
            .content_type(ContentType.JSON)
            .build()
        )

        response = client.send(request)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.body, '{"id": 1}')

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_send_post_request_with_form(self, mock_pool_manager):
        """Test sending POST request with form body"""
        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.data = b'{"result": "success"}'
        mock_pool_manager.return_value.request.return_value = mock_response

        client = DefaultHttpClient()
        form_body = {"username": ["test"], "password": ["secret"]}
        request = (
            Builder()
            .http_method(HttpMethod.POST)
            .url("https://example.com/api")
            .form_body(form_body)
            .content_type(ContentType.FORM)
            .build()
        )

        response = client.send(request)

        self.assertEqual(response.status_code, 200)

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_4xx_error_raises_client_exception(self, mock_pool_manager):
        """Test 4xx errors raise ClientException"""
        mock_response = MagicMock()
        mock_response.status = 404
        mock_response.data = b'{"error": "not_found", "error_description": "Resource not found"}'
        mock_pool_manager.return_value.request.return_value = mock_response

        client = DefaultHttpClient()
        request = Builder().http_method(HttpMethod.GET).url("https://example.com/api").build()

        with self.assertRaises(ClientException) as context:
            client.send(request)

        self.assertEqual(context.exception.error_code, "not_found")
        self.assertEqual(context.exception.error_message, "Resource not found")

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_5xx_error_raises_server_exception(self, mock_pool_manager):
        """Test 5xx errors raise ServerException"""
        mock_response = MagicMock()
        mock_response.status = 500
        mock_response.data = b'{"error": "internal_error", "error_description": "Server error"}'
        mock_pool_manager.return_value.request.return_value = mock_response

        client = DefaultHttpClient()
        request = Builder().http_method(HttpMethod.GET).url("https://example.com/api").build()

        with self.assertRaises(ServerException) as context:
            client.send(request)

        self.assertEqual(context.exception.error_code, "internal_error")
        self.assertEqual(context.exception.error_message, "Server error")

    @patch("cloud_idaas.core.http.default_http_client.urllib3.PoolManager")
    def test_build_headers(self, mock_pool_manager):
        """Test building request headers"""
        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.data = b"{}"
        mock_pool_manager.return_value.request.return_value = mock_response

        client = DefaultHttpClient()
        headers = {"Authorization": ["Bearer token"], "Accept": ["application/json"]}
        request = (
            Builder()
            .http_method(HttpMethod.GET)
            .url("https://example.com/api")
            .headers(headers)
            .content_type(ContentType.JSON)
            .build()
        )

        client.send(request)

        call_args = mock_pool_manager.return_value.request.call_args
        self.assertIn("headers", call_args.kwargs)
        self.assertEqual(call_args.kwargs["headers"]["Authorization"], "Bearer token")
        self.assertEqual(call_args.kwargs["headers"]["Accept"], "application/json")
        self.assertEqual(call_args.kwargs["headers"]["Content-Type"], "application/json")

    def test_http_client_factory_singleton(self):
        """Test HttpClientFactory returns singleton instance"""
        client1 = HttpClientFactory.get_default_http_client()
        client2 = HttpClientFactory.get_default_http_client()

        self.assertIs(client1, client2)

    def test_http_client_factory_reset(self):
        """Test HttpClientFactory reset"""
        client1 = HttpClientFactory.get_default_http_client()
        HttpClientFactory.reset()
        client2 = HttpClientFactory.get_default_http_client()

        self.assertIsNot(client1, client2)


if __name__ == "__main__":
    unittest.main()
