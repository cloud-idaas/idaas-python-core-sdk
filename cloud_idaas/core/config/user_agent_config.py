"""Request-local SDK and source diagnostics. Never performs network discovery."""

import logging
import platform
import re
import socket
import sys
from collections.abc import Iterable
from importlib import metadata
from typing import TYPE_CHECKING, Any, Optional

from cloud_idaas.core.exceptions import ConfigException

if TYPE_CHECKING:
    from cloud_idaas.core.config.http_configuration import HttpConfiguration

logger = logging.getLogger(__name__)

_MAX_USER_AGENT_BYTES = 512
_MAX_METADATA_LENGTH = 128
_SAFE_METADATA_RE = re.compile(r"^[A-Za-z0-9._+-]{1,128}$")
_DISALLOWED_METADATA_CHARS_RE = re.compile(r"[^A-Za-z0-9._+-]+")


class UserAgentConfig:
    """Builds and sanitizes SDK User-Agent headers without blocking authentication."""

    _user_agent_message = None

    @staticmethod
    def validate_header(value: str) -> str:
        """Deprecated: Validate printable ASCII User-Agent header; kept for compatibility."""
        if not isinstance(value, str) or any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise ConfigException("InvalidUserAgent", "User-Agent must contain printable ASCII characters")
        return value

    @staticmethod
    def is_valid_user_agent(value: Any) -> bool:
        """Return whether ``value`` is a non-empty printable ASCII User-Agent within 512 bytes."""
        return UserAgentConfig.normalize_user_agent_override(value) is not None

    @staticmethod
    def normalize_user_agent_override(value: Any) -> Optional[str]:
        """Return trimmed override when printable ASCII and <= 512 bytes, else None."""
        if not isinstance(value, str):
            return None
        if any(ord(char) < 0x20 or ord(char) > 0x7E for char in value):
            return None
        stripped = value.strip()
        if not stripped or len(stripped.encode("utf-8")) > _MAX_USER_AGENT_BYTES:
            return None
        return stripped

    @staticmethod
    def _sanitize_metadata(value: Any, field_name: str) -> Optional[str]:
        """Sanitize optional diagnostic metadata; log field name only on modification or omission."""
        if value is None:
            return None
        if not isinstance(value, str):
            logger.warning("Ignoring non-string User-Agent metadata field: %s", field_name)
            return None
        trimmed = value.strip()
        if not trimmed:
            return None
        if (
            _SAFE_METADATA_RE.fullmatch(trimmed)
            and "--" not in trimmed
            and not trimmed.startswith("-")
            and not trimmed.endswith("-")
        ):
            return trimmed
        ascii_only = "".join(char for char in trimmed if 0x20 <= ord(char) <= 0x7E)
        replaced = _DISALLOWED_METADATA_CHARS_RE.sub("-", ascii_only)
        collapsed = re.sub(r"-{2,}", "-", replaced).strip("-")
        cleaned = collapsed[:_MAX_METADATA_LENGTH].rstrip("-")
        logger.warning("Sanitized User-Agent metadata field: %s", field_name)
        return cleaned or None

    @staticmethod
    def _sanitize_extra(value: Any) -> Optional[str]:
        """Sanitize legacy user_agent_extra without blocking on invalid characters."""
        if value is None:
            return None
        if not isinstance(value, str):
            logger.warning("Ignoring non-string User-Agent metadata field: %s", "user_agent_extra")
            return None
        trimmed = value.strip()
        if not trimmed:
            return None
        cleaned = "".join(char for char in trimmed if 0x20 <= ord(char) <= 0x7E).strip()
        if cleaned != trimmed:
            logger.warning("Sanitized User-Agent metadata field: %s", "user_agent_extra")
        return cleaned or None

    @staticmethod
    def _sanitize_os_part(value: Any) -> str:
        """Sanitize an OS name or architecture token, falling back to 'unknown'."""
        if not isinstance(value, str):
            return "unknown"
        trimmed = value.strip()
        if not trimmed or len(trimmed) > 64:
            return "unknown"
        ascii_only = "".join(char for char in trimmed if 0x20 <= ord(char) <= 0x7E)
        cleaned = re.sub(r"[();]+", "-", ascii_only).strip(" -")
        return cleaned or "unknown"

    @staticmethod
    def component(repository: str, distribution: str) -> tuple[str, str]:
        """Return repository and installed version, using unknown when unavailable."""
        try:
            version = metadata.version(distribution)
            if not isinstance(version, str) or not _SAFE_METADATA_RE.fullmatch(version) or version == "0.0.0-dev":
                version = "unknown"
        except Exception:
            version = "unknown"
        return repository, version

    @classmethod
    def _init_user_agent(cls) -> None:
        cls._user_agent_message = cls.get_user_agent_message()

    @classmethod
    def get_user_agent_message(
        cls,
        configuration: Optional["HttpConfiguration"] = None,
        components: Iterable[tuple[str, str]] = (),
        *,
        primary_component: Optional[tuple[str, str]] = None,
    ) -> str:
        """Build the validated User-Agent from local runtime and configured sources."""
        override = getattr(configuration, "user_agent", None)
        if override is not None:
            normalized_override = cls.normalize_user_agent_override(override)
            if normalized_override is not None:
                return normalized_override
            logger.warning("Ignoring invalid User-Agent metadata field: %s", "user_agent")

        base_fragments = cls._component_fragments(configuration, components, primary_component=primary_component)
        base_fragments.extend(cls._runtime_fragments())

        optional_fragments: list[str] = []
        hostname = cls._resolve_hostname(configuration)
        if hostname is not None:
            optional_fragments.append(f"hostname/{hostname}")

        for field, label in (
            ("application_name", "app"),
            ("application_version", "app-version"),
            ("deployment_environment", "deployment"),
        ):
            raw_value = getattr(configuration, "user_agent_" + field, None)
            cleaned = cls._sanitize_metadata(raw_value, "user_agent_" + field)
            if cleaned is not None:
                optional_fragments.append(f"{label}/{cleaned}")

        extra = cls._sanitize_extra(getattr(configuration, "user_agent_extra", None))
        if extra is not None:
            optional_fragments.append(extra)

        return cls._assemble_with_budget(base_fragments, optional_fragments)

    @classmethod
    def _runtime_fragments(cls) -> list[str]:
        try:
            py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            if not _SAFE_METADATA_RE.fullmatch(py_ver):
                py_ver = "unknown"
        except Exception:
            py_ver = "unknown"
        try:
            os_name = cls._sanitize_os_part(platform.system())
        except Exception:
            os_name = "unknown"
        try:
            os_arch = cls._sanitize_os_part(platform.machine())
        except Exception:
            os_arch = "unknown"
        return [f"Python/{py_ver}", f"OS({os_name}; {os_arch})"]

    @classmethod
    def _component_fragments(
        cls,
        configuration: Optional["HttpConfiguration"],
        components: Iterable[tuple[str, str]],
        primary_component: Optional[tuple[str, str]] = None,
    ) -> list[str]:
        core = cls.component("idaas-python-core-sdk", "cloud-idaas-core")
        raw_components: list[Any] = []
        if primary_component is not None:
            raw_components.append(primary_component)
        if components is not None:
            try:
                raw_components.extend(components)
            except TypeError:
                logger.warning("Ignoring invalid User-Agent metadata field: %s", "components")
        if primary_component is None:
            raw_components.insert(0, core)
        else:
            raw_components.append(core)

        config_components = getattr(configuration, "user_agent_components", ())
        if config_components is not None:
            if isinstance(config_components, (str, bytes)):
                logger.warning("Ignoring invalid User-Agent metadata field: %s", "user_agent_components")
            else:
                try:
                    raw_components.extend(config_components)
                except TypeError:
                    logger.warning("Ignoring invalid User-Agent metadata field: %s", "user_agent_components")

        fragments: list[str] = []
        seen: set[tuple[str, str]] = set()
        for component in raw_components:
            normalized = cls._normalize_component(component)
            if normalized is None or normalized in seen:
                continue
            seen.add(normalized)
            fragments.append(f"{normalized[0]}/{normalized[1]}")
        return fragments

    @classmethod
    def _normalize_component(cls, component: Any) -> Optional[tuple[str, str]]:
        if not isinstance(component, (tuple, list)) or len(component) != 2:
            logger.warning("Ignoring invalid User-Agent metadata field: %s", "user_agent_components")
            return None
        repository, version = component
        if not isinstance(repository, str) or not isinstance(version, str):
            logger.warning("Ignoring invalid User-Agent metadata field: %s", "user_agent_components")
            return None
        clean_repo = cls._sanitize_metadata(repository, "user_agent_components")
        if clean_repo is None:
            return None
        clean_version = version if _SAFE_METADATA_RE.fullmatch(version) and version != "0.0.0-dev" else "unknown"
        return clean_repo, clean_version

    @classmethod
    def _resolve_hostname(cls, configuration: Optional["HttpConfiguration"]) -> Optional[str]:
        enabled = getattr(configuration, "user_agent_hostname_enabled", True)
        if enabled is None:
            enabled = True
        elif type(enabled) is not bool:
            logger.warning("Ignoring invalid User-Agent metadata field: %s", "user_agent_hostname_enabled")
            # Never enable hostname collection on a malformed opt-out.
            return None
        if not enabled:
            return None
        hostname = getattr(configuration, "user_agent_hostname", None)
        if hostname is not None:
            return cls._sanitize_metadata(hostname, "user_agent_hostname")
        try:
            raw_hostname = socket.gethostname()
        except Exception:
            return None
        return cls._sanitize_metadata(raw_hostname, "hostname")

    @classmethod
    def _assemble_with_budget(cls, base_fragments: list[str], optional_fragments: list[str]) -> str:
        if len(" ".join(base_fragments).encode("utf-8")) > _MAX_USER_AGENT_BYTES:
            base_fragments = [part.split("/", 1)[0] + "/unknown" for part in base_fragments[:-2]] + base_fragments[-2:]
            base_fragments = list(dict.fromkeys(base_fragments))
            for index in range(len(base_fragments) - 3, 0, -1):
                if len(" ".join(base_fragments).encode("utf-8")) <= _MAX_USER_AGENT_BYTES:
                    break
                if not base_fragments[index].startswith("idaas-python-core-sdk/"):
                    base_fragments.pop(index)
            logger.warning("Reduced User-Agent component metadata to fit %d-byte limit", _MAX_USER_AGENT_BYTES)
        truncated = False
        while optional_fragments:
            candidate = " ".join([*base_fragments, *optional_fragments])
            if len(candidate.encode("utf-8")) <= _MAX_USER_AGENT_BYTES:
                if truncated:
                    logger.warning("Truncated optional User-Agent metadata to fit %d-byte limit", _MAX_USER_AGENT_BYTES)
                return candidate
            optional_fragments.pop()
            truncated = True
        if truncated:
            logger.warning("Truncated optional User-Agent metadata to fit %d-byte limit", _MAX_USER_AGENT_BYTES)
        return " ".join(base_fragments)
