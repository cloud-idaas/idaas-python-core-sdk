"""
Tests for UserAgentConfig class
"""

import logging
import unittest
from unittest.mock import patch

from cloud_idaas.core import ConfigException, UserAgentConfig
from cloud_idaas.core.config import HttpConfiguration


class TestUserAgentConfig(unittest.TestCase):
    """Test cases for UserAgentConfig class"""

    def test_get_user_agent_message(self):
        """Test get_user_agent_message returns a valid string"""
        message = UserAgentConfig.get_user_agent_message()
        self.assertIsInstance(message, str)
        self.assertTrue(message.startswith("idaas-python-core-sdk/"))
        self.assertIn("Python/", message)
        self.assertIn("OS(", message)

    def test_get_user_agent_message_cached(self):
        """Test that user agent message is consistent across calls"""
        message1 = UserAgentConfig.get_user_agent_message()
        message2 = UserAgentConfig.get_user_agent_message()
        self.assertEqual(message1, message2)

    def test_primary_component_precedes_core_and_deduplicates(self):
        config = HttpConfiguration()
        primary = ("idaas-python-pam-client-sdk", "1.2.3")
        extra_dep = ("dep-sdk", "0.9.0")
        config.user_agent_components = (primary, ("extra-sdk", "2.0.0"))
        message = UserAgentConfig.get_user_agent_message(
            config,
            components=(extra_dep, primary),
            primary_component=primary,
        )
        tokens = message.split()
        self.assertEqual(tokens[0], "idaas-python-pam-client-sdk/1.2.3")
        self.assertEqual(tokens[1], "dep-sdk/0.9.0")
        self.assertTrue(tokens[2].startswith("idaas-python-core-sdk/"))
        self.assertEqual(tokens[3], "extra-sdk/2.0.0")
        self.assertEqual(tokens.count("idaas-python-pam-client-sdk/1.2.3"), 1)

    def test_metadata_sanitization_and_omission_logs_without_raw_values(self):
        config = HttpConfiguration.from_dict(
            {
                "userAgentHostname": "bad\r\nhost / name",
                "userAgentApplicationName": "你好世界",
                "userAgentApplicationVersion": "---///---",
                "userAgentDeploymentEnvironment": "a" * 150,
            }
        )
        config.user_agent_extra = "extra\r\nvalue"
        with self.assertLogs("cloud_idaas.core.config.user_agent_config", level=logging.WARNING) as logs:
            message = UserAgentConfig.get_user_agent_message(config)
        log_output = "\n".join(logs.output)
        self.assertIn("hostname/badhost-name", message)
        self.assertNotIn("app/", message)
        self.assertNotIn("app-version/", message)
        self.assertIn("deployment/" + ("a" * 128), message)
        self.assertIn("extravalue", message)
        self.assertNotIn("\r", message)
        self.assertNotIn("\n", message)
        self.assertNotIn("bad\r\nhost", log_output)
        self.assertNotIn("你好世界", log_output)
        self.assertNotIn("a" * 129, log_output)

    def test_non_string_metadata_and_malformed_components_do_not_raise(self):
        config = HttpConfiguration()
        config.user_agent_hostname = 12345  # type: ignore[assignment]
        config.user_agent_application_name = ["invalid"]  # type: ignore[assignment]
        config.user_agent_extra = 999  # type: ignore[assignment]
        config.user_agent_components = ("not-a-pair", ("valid-sdk", "1.0.0"), ("bad\r\nsdk", 1))  # type: ignore[assignment]
        with self.assertLogs("cloud_idaas.core.config.user_agent_config", level=logging.WARNING):
            message = UserAgentConfig.get_user_agent_message(config)
        self.assertIn("valid-sdk/1.0.0", message)
        self.assertNotIn("hostname/", message)
        self.assertNotIn("app/", message)

    def test_512_byte_budget_drops_optional_tokens_in_reverse_order(self):
        config = HttpConfiguration.from_dict(
            {
                "userAgentHostname": "h" * 110,
                "userAgentApplicationName": "a" * 110,
                "userAgentApplicationVersion": "v" * 110,
                "userAgentDeploymentEnvironment": "d" * 110,
            }
        )
        config.user_agent_extra = "e" * 110
        with self.assertLogs("cloud_idaas.core.config.user_agent_config", level=logging.WARNING) as logs:
            message = UserAgentConfig.get_user_agent_message(config)
        self.assertLessEqual(len(message.encode("utf-8")), 512)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("hostname/" + ("h" * 110), message)
        self.assertNotIn("deployment/", message)
        self.assertNotIn("e" * 110, message)

    def test_invalid_user_agent_override_falls_back_to_generated_ua(self):
        for bad_override in ("", "   ", "bad\r\noverride", "你好", "x" * 513, 123):
            config = HttpConfiguration()
            config.user_agent = bad_override  # type: ignore[assignment]
            with self.assertLogs("cloud_idaas.core.config.user_agent_config", level=logging.WARNING) as logs:
                message = UserAgentConfig.get_user_agent_message(config)
            self.assertTrue(message.startswith("idaas-python-core-sdk/"))
            self.assertNotIn("bad\r\noverride", "\n".join(logs.output))

    def test_validate_header_compat_helper(self):
        self.assertEqual(UserAgentConfig.validate_header("custom-ua/1.0"), "custom-ua/1.0")
        with self.assertRaises(ConfigException) as ctx:
            UserAgentConfig.validate_header("bad\r\nua")
        self.assertEqual(ctx.exception.error_code, "InvalidUserAgent")

    def test_runtime_os_and_hostname_fallback_to_unknown_without_raising(self):
        with (
            patch("platform.system", side_effect=OSError("boom")),
            patch("platform.machine", return_value=""),
            patch("socket.gethostname", side_effect=OSError("no host")),
        ):
            message = UserAgentConfig.get_user_agent_message()
        self.assertIn("OS(unknown; unknown)", message)
        self.assertNotIn("hostname/", message)

    def test_malformed_json_user_agent_types_isolate_and_fail_closed_for_hostname(self):
        from cloud_idaas.core.util.validator_util import ValidatorUtil

        with self.assertLogs("cloud_idaas.core.config.http_configuration", level=logging.WARNING):
            malformed = HttpConfiguration.from_dict(
                {
                    "userAgent": {"bad": 1},
                    "userAgentHostnameEnabled": "false",
                    "userAgentHostname": ["bad"],
                    "userAgentApplicationName": 123,
                    "userAgentComponents": [["valid-sdk", "1.0.0"], ["bad", 2], "nope"],
                }
            )
        ValidatorUtil.validate_http_config(malformed)
        self.assertFalse(malformed.user_agent_hostname_enabled)
        self.assertIsNone(malformed.user_agent)
        self.assertIsNone(malformed.user_agent_hostname)
        self.assertEqual(malformed.user_agent_components, (("valid-sdk", "1.0.0"),))
        self.assertIsInstance(hash(malformed), int)
        with patch("socket.gethostname", return_value="local-node"):
            ua = UserAgentConfig.get_user_agent_message(malformed)
        self.assertNotIn("hostname/", ua)
        self.assertIn("valid-sdk/1.0.0", ua)

        # Direct programmatic non-bool opt-out must also fail closed and stay hashable.
        direct = HttpConfiguration()
        direct.user_agent = {"bad": 1}  # type: ignore[assignment]
        direct.user_agent_hostname_enabled = "false"  # type: ignore[assignment]
        ValidatorUtil.validate_http_config(direct)
        self.assertIsInstance(hash(direct), int)
        with (
            patch("socket.gethostname", return_value="local-node"),
            self.assertLogs("cloud_idaas.core.config.user_agent_config", level=logging.WARNING),
        ):
            direct_ua = UserAgentConfig.get_user_agent_message(direct)
        self.assertNotIn("hostname/", direct_ua)

        # Explicit JSON null keeps hostname auto-detection enabled without raising.
        null_cfg = HttpConfiguration.from_dict({"userAgent": None, "userAgentHostnameEnabled": None})
        ValidatorUtil.validate_http_config(null_cfg)
        self.assertTrue(null_cfg.user_agent_hostname_enabled)
        with patch("socket.gethostname", return_value="local-node"):
            self.assertIn("hostname/local-node", UserAgentConfig.get_user_agent_message(null_cfg))


def test_component_budget_preserves_core_and_primary_identity():
    config = HttpConfiguration()
    config.user_agent_hostname_enabled = False
    config.user_agent_components = tuple(("dependency-" + str(i), "v" * 128) for i in range(20))
    ua = UserAgentConfig.get_user_agent_message(config, primary_component=("idaas-python-pam-client-sdk", "v" * 600))
    assert len(ua.encode("ascii")) <= 512
    assert ua.startswith("idaas-python-pam-client-sdk/unknown ")
    assert " idaas-python-core-sdk/" in ua and " Python/" in ua and " OS(" in ua
    config.user_agent_components = tuple(("idaas-python-core-sdk", str(i)) for i in range(50))
    assert len(UserAgentConfig.get_user_agent_message(config).encode("ascii")) <= 512
    for value in (None, 123):
        config.user_agent_components = value
        from cloud_idaas.core.http.default_http_client import HttpClientFactory

        HttpClientFactory.configure(config)
    HttpClientFactory.configure(HttpConfiguration())


if __name__ == "__main__":
    unittest.main()
