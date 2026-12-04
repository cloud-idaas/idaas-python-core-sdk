"""
IDaaS Python SDK - IDaaS Client Configuration
"""

from typing import Optional

from cloud_idaas.core.config.http_configuration import HttpConfiguration
from cloud_idaas.core.config.identity_authentication_configuration import IdentityAuthenticationConfiguration
from cloud_idaas.core.exceptions import ConfigException


class IDaaSClientConfig:
    """
    IDaaS client configuration class.
    """

    def __init__(self):
        self._idaas_instance_id: Optional[str] = None
        self._client_id: Optional[str] = None
        self._scope: Optional[str] = None
        self._issuer: Optional[str] = None
        self._token_endpoint: Optional[str] = None
        self._device_authorization_endpoint: Optional[str] = None
        self._developer_api_endpoint: Optional[str] = None
        self._openapi_endpoint: Optional[str] = None
        self._authn_configuration: Optional[IdentityAuthenticationConfiguration] = None
        self._http_configuration: Optional[HttpConfiguration] = HttpConfiguration()
        self.stale_value_behavior = "LENIENT"  # Deprecated configuration alias; use failure_mode.

    @property
    def failure_mode(self) -> str:
        """Return the failure policy; stale_value_behavior is a deprecated configuration alias."""
        return self._normalize_failure_mode(self.stale_value_behavior, allow_legacy=True)

    @failure_mode.setter
    def failure_mode(self, value: str) -> None:
        self.stale_value_behavior = self._normalize_failure_mode(value)

    @staticmethod
    def _normalize_failure_mode(value: object, *, allow_legacy: bool = False) -> str:
        policy = getattr(value, "value", value)
        allowed = ("STRICT", "LENIENT", "ALLOW") if allow_legacy else ("STRICT", "LENIENT")
        if not isinstance(policy, str) or policy not in allowed:
            code = "InvalidStaleValueBehavior" if allow_legacy else "InvalidFailureMode"
            raise ConfigException(code, "Failure policy must be STRICT or LENIENT")
        return "LENIENT" if policy == "ALLOW" else policy

    @classmethod
    def _failure_mode_from_dict(cls, data: dict) -> str:
        policy = None
        for key, value in data.items():
            if key not in ("failureMode", "failure_mode", "staleValueBehavior", "stale_value_behavior"):
                continue
            normalized = cls._normalize_failure_mode(value, allow_legacy=key.startswith("stale"))
            if policy is not None and policy != normalized:
                raise ConfigException("ConflictingFailureMode", "Failure policy fields must agree")
            policy = normalized
        return policy if policy is not None else "LENIENT"

    @property
    def idaas_instance_id(self) -> Optional[str]:
        return self._idaas_instance_id

    @idaas_instance_id.setter
    def idaas_instance_id(self, value: str):
        self._idaas_instance_id = value

    @property
    def client_id(self) -> Optional[str]:
        return self._client_id

    @client_id.setter
    def client_id(self, value: str):
        self._client_id = value

    @property
    def scope(self) -> Optional[str]:
        return self._scope

    @scope.setter
    def scope(self, value: str):
        self._scope = value

    @property
    def issuer(self) -> Optional[str]:
        return self._issuer

    @issuer.setter
    def issuer(self, value: Optional[str]):
        self._issuer = value

    @property
    def token_endpoint(self) -> Optional[str]:
        return self._token_endpoint

    @token_endpoint.setter
    def token_endpoint(self, value: Optional[str]):
        self._token_endpoint = value

    @property
    def device_authorization_endpoint(self) -> Optional[str]:
        return self._device_authorization_endpoint

    @device_authorization_endpoint.setter
    def device_authorization_endpoint(self, value: Optional[str]):
        self._device_authorization_endpoint = value

    @property
    def developer_api_endpoint(self) -> Optional[str]:
        return self._developer_api_endpoint

    @developer_api_endpoint.setter
    def developer_api_endpoint(self, value: Optional[str]):
        self._developer_api_endpoint = value

    @property
    def openapi_endpoint(self) -> Optional[str]:
        return self._openapi_endpoint

    @openapi_endpoint.setter
    def openapi_endpoint(self, value: Optional[str]):
        self._openapi_endpoint = value

    @property
    def authn_configuration(self) -> Optional[IdentityAuthenticationConfiguration]:
        return self._authn_configuration

    @authn_configuration.setter
    def authn_configuration(self, value: IdentityAuthenticationConfiguration):
        self._authn_configuration = value

    @property
    def http_configuration(self) -> Optional[HttpConfiguration]:
        return self._http_configuration

    @http_configuration.setter
    def http_configuration(self, value: Optional[HttpConfiguration]):
        self._http_configuration = value

    def __repr__(self) -> str:
        """
        Return a string representation of the IDaaS client configuration.

        Returns:
            String representation of the configuration.
        """
        return (
            f"IDaaSClientConfig(idaas_instance_id={self._idaas_instance_id!r}, "
            f"client_id={self._client_id!r}, scope={self._scope!r}, "
            f"issuer={self._issuer!r}, token_endpoint={self._token_endpoint!r}, "
            f"device_authorization_endpoint={self._device_authorization_endpoint!r}, "
            f"developer_api_endpoint={self._developer_api_endpoint!r}, "
            f"openapi_endpoint={self._openapi_endpoint!r}, "
            f"authn_configuration={self._authn_configuration}, "
            f"http_configuration={self._http_configuration})"
        )

    def __eq__(self, other) -> bool:
        """
        Check if two IDaaSClientConfig objects are equal.

        Args:
            other: Another object to compare with.

        Returns:
            True if equal, False otherwise.
        """
        if not isinstance(other, IDaaSClientConfig):
            return NotImplemented
        return (
            self._idaas_instance_id == other._idaas_instance_id
            and self._client_id == other._client_id
            and self._scope == other._scope
            and self.stale_value_behavior == other.stale_value_behavior
            and self._issuer == other._issuer
            and self._token_endpoint == other._token_endpoint
            and self._device_authorization_endpoint == other._device_authorization_endpoint
            and self._developer_api_endpoint == other._developer_api_endpoint
            and self._openapi_endpoint == other._openapi_endpoint
            and self._authn_configuration == other._authn_configuration
            and self._http_configuration == other._http_configuration
        )

    def __hash__(self) -> int:
        """
        Return a hash value for the IDaaSClientConfig object.

        Returns:
            Hash value.
        """
        return hash(
            (
                self._idaas_instance_id,
                self._client_id,
                self._scope,
                self.stale_value_behavior,
                self._issuer,
                self._token_endpoint,
                self._device_authorization_endpoint,
                self._developer_api_endpoint,
                self._openapi_endpoint,
                self._authn_configuration,
                self._http_configuration,
            )
        )

    def assign(self, other: "IDaaSClientConfig") -> None:
        """
        Assign values from another configuration.

        Args:
            other: The source configuration to copy from.
        """
        if other is None:
            return
        self._idaas_instance_id = other._idaas_instance_id
        self._client_id = other._client_id
        self._scope = other._scope
        self.stale_value_behavior = other.stale_value_behavior
        self._issuer = other._issuer
        self._token_endpoint = other._token_endpoint
        self._device_authorization_endpoint = other._device_authorization_endpoint
        self._developer_api_endpoint = other._developer_api_endpoint
        self._openapi_endpoint = other._openapi_endpoint
        if other._authn_configuration is not None:
            self._authn_configuration = IdentityAuthenticationConfiguration.copy(other._authn_configuration)
        else:
            self._authn_configuration = None
        if other._http_configuration is not None:
            self._http_configuration = HttpConfiguration.copy(other._http_configuration)
        else:
            self._http_configuration = None

    @classmethod
    def from_dict(cls, data: dict) -> "IDaaSClientConfig":
        """
        Create an IDaaSClientConfig instance from a dictionary.

        Supports both camelCase (JSON config style) and snake_case (Python style) keys.

        Args:
            data: Dictionary containing IDaaSClientConfig properties.

        Returns:
            An IDaaSClientConfig instance with values from the dictionary.
        """
        from cloud_idaas.core.config.http_configuration import HttpConfiguration
        from cloud_idaas.core.config.identity_authentication_configuration import IdentityAuthenticationConfiguration
        from cloud_idaas.core.util.string_util import StringUtil

        config = cls()
        if data is not None:
            config.failure_mode = cls._failure_mode_from_dict(data)
            # Normalize keys: convert camelCase to snake_case for lookup
            normalized_data = {StringUtil.camel_to_snake(key): value for key, value in data.items()}
            for field in (
                "idaas_instance_id",
                "client_id",
                "scope",
                "issuer",
                "token_endpoint",
                "device_authorization_endpoint",
                "developer_api_endpoint",
            ):
                if field in normalized_data:
                    setattr(config, field, normalized_data[field])
            if "open_api_endpoint" in normalized_data:
                config.openapi_endpoint = normalized_data["open_api_endpoint"]
            if normalized_data.get("authn_configuration") is not None:
                config.authn_configuration = IdentityAuthenticationConfiguration.from_dict(
                    normalized_data["authn_configuration"]
                )
            if "http_configuration" in normalized_data:
                if normalized_data["http_configuration"] is not None:
                    config.http_configuration = HttpConfiguration.from_dict(normalized_data["http_configuration"])
                else:
                    config.http_configuration = None
        return config
