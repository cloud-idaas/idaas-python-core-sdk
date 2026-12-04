"""Request-local SDK and source diagnostics. Never performs network discovery."""

import platform
import socket
import sys
from collections.abc import Iterable
from importlib import metadata
from typing import TYPE_CHECKING, Optional

from cloud_idaas.core.exceptions import ConfigException

if TYPE_CHECKING:
    from cloud_idaas.core.config.http_configuration import HttpConfiguration


class UserAgentConfig:
    _user_agent_message = None

    @staticmethod
    def validate_header(value: str) -> str:
        """Reject values that cannot be safely used in a User-Agent header."""
        if not isinstance(value, str) or any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise ConfigException("InvalidUserAgent", "User-Agent must contain printable ASCII characters")
        return value

    @staticmethod
    def component(repository: str, distribution: str) -> tuple[str, str]:
        """Return repository and installed version, using unknown when unavailable."""
        try:
            version = metadata.version(distribution)
            UserAgentConfig.validate_header(version)
            if not version or any(char.isspace() for char in version):
                version = "unknown"
        except Exception:
            version = "unknown"
        return repository, version

    @classmethod
    def _init_user_agent(cls) -> None:
        cls._user_agent_message = cls.get_user_agent_message()

    @classmethod
    def get_user_agent_message(
        cls, configuration: Optional["HttpConfiguration"] = None, components: Iterable[tuple[str, str]] = ()
    ) -> str:
        """Build the validated User-Agent from local runtime and configured sources."""
        override = getattr(configuration, "user_agent", None)
        if override is not None:
            return cls.validate_header(override)
        fragments = cls._component_fragments(configuration, components)
        try:
            runtime = (
                f"Python/{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} "
                f"OS({platform.system()}; {platform.machine()})"
            )
            fragments.append(cls.validate_header(runtime))
        except Exception:
            pass
        fragments.extend(cls._hostname_fragments(configuration))
        for field, label in (
            ("application_name", "app"),
            ("application_version", "app-version"),
            ("deployment_environment", "deployment"),
        ):
            value = getattr(configuration, "user_agent_" + field, None)
            if value is not None:
                fragments.append(label + "/" + cls.validate_header(value))
        extra = getattr(configuration, "user_agent_extra", None)
        if extra is not None:
            fragments.append(cls.validate_header(extra))
        return " ".join(fragments)

    @classmethod
    def _component_fragments(cls, configuration, components: Iterable[tuple[str, str]]) -> list[str]:
        core = cls.component("idaas-python-core-sdk", "cloud-idaas-core")
        applicable = [core, *components, *getattr(configuration, "user_agent_components", ())]
        fragments = []
        seen = set()
        for component in applicable:
            if not isinstance(component, (tuple, list)) or len(component) != 2:
                raise ConfigException("InvalidUserAgent", "SDK components must be repository/version pairs")
            repository, version = component
            if not isinstance(repository, str) or not isinstance(version, str):
                raise ConfigException("InvalidUserAgent", "SDK component names and versions must be strings")
            key = (repository, version)
            if key not in seen:
                seen.add(key)
                fragments.append(cls.validate_header(f"{repository}/{version}"))
        return fragments

    @classmethod
    def _hostname_fragments(cls, configuration) -> list[str]:
        if not getattr(configuration, "user_agent_hostname_enabled", True):
            return []
        hostname = getattr(configuration, "user_agent_hostname", None)
        if hostname is not None:
            return ["hostname/" + cls.validate_header(hostname)]
        try:
            hostname = cls.validate_header(socket.gethostname())
            return ["hostname/" + hostname] if hostname else []
        except Exception:
            return []
