"""
IDaaS Python SDK - Validator Utility

This module provides validation utilities.
"""

from typing import Optional, TypeVar, Union

from cloud_idaas.core.config.http_configuration import HttpConfiguration
from cloud_idaas.core.config.idaas_client_config import IDaaSClientConfig
from cloud_idaas.core.constants import AuthenticationIdentityEnum, ErrorCode, HttpConstants, TokenAuthnMethod
from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.exceptions import CacheException, ConfigException
from cloud_idaas.core.util.scope_util import ScopeUtil

T = TypeVar("T")


class ValidatorUtil:
    """
    Utility class for validation operations.
    """

    @staticmethod
    def validate_config_not_none(o: Optional[T], error_code: Union[str, ErrorCode], error_message: str) -> None:
        """
        Validate that a configuration value is not None.

        Args:
            o: Value to validate.
            error_code: Error code to use if validation fails.
            error_message: Error message to use if validation fails.

        Raises:
            ConfigException: If the value is None.
        """
        if o is None or (isinstance(o, str) and not o.strip()):
            raise ConfigException(error_code, error_message)

    @staticmethod
    def validate_token_not_none(o: Optional[T], error_code: Union[str, ErrorCode], error_message: str) -> None:
        """
        Validate that a token value is not None.

        Args:
            o: Value to validate.
            error_code: Error code to use if validation fails.
            error_message: Error message to use if validation fails.

        Raises:
            CacheException: If the value is None.
        """
        if o is None:
            raise CacheException(error_code, error_message)

    @staticmethod
    def validate_base_config(idaas_client_config: IDaaSClientConfig) -> None:
        """
        Validate base IDaaS client configuration.

        Args:
            idaas_client_config: The configuration to validate.

        Raises:
            ConfigException: If validation fails.
        """
        ValidatorUtil.validate_config_not_none(
            idaas_client_config.idaas_instance_id, ErrorCode.IDAAS_INSTANCE_ID_NOT_FOUND, "IDaaS Instance ID not found."
        )
        ValidatorUtil.validate_config_not_none(
            idaas_client_config.client_id, ErrorCode.CLIENT_ID_NOT_FOUND, "Client ID not found."
        )
        authn = idaas_client_config.authn_configuration
        if authn is None or authn.authn_method != TokenAuthnMethod.PLUGIN:
            ValidatorUtil.validate_config_not_none(
                idaas_client_config.issuer, ErrorCode.ISSUER_ENDPOINT_NOT_FOUND, "Issuer Endpoint not found"
            )
            ValidatorUtil.validate_config_not_none(
                idaas_client_config.token_endpoint, ErrorCode.TOKEN_ENDPOINT_NOT_FOUND, "Token Endpoint not found."
            )
        for field in (
            "client_id",
            "idaas_instance_id",
            "issuer",
            "token_endpoint",
            "device_authorization_endpoint",
            "developer_api_endpoint",
            "openapi_endpoint",
        ):
            value = getattr(idaas_client_config, field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ConfigException("InvalidConfiguration", f"{field} must be a nonempty string")
        ScopeUtil.validate_scope(idaas_client_config.scope)
        policy = getattr(idaas_client_config.stale_value_behavior, "value", idaas_client_config.stale_value_behavior)
        if policy not in ("STRICT", "LENIENT", "ALLOW"):
            raise ConfigException("InvalidStaleValueBehavior", "Expected STRICT or LENIENT")

    @staticmethod
    def validate_human_config(idaas_client_config: IDaaSClientConfig) -> None:
        """
        Validate human authentication configuration.

        Args:
            idaas_client_config: The configuration to validate.

        Raises:
            ConfigException: If validation fails.
        """
        auth = idaas_client_config.authn_configuration
        if auth is None:
            raise ConfigException(ErrorCode.AUTHN_CONFIGURATION_NOT_FOUND, "Authn Configuration not found.")
        http = idaas_client_config.http_configuration
        if http is not None and http.unsafe_ignore_ssl_cert:
            raise ConfigException("HumanTlsVerificationRequired", "HUMAN authentication requires verified HTTPS")
        ValidatorUtil.validate_config_not_none(
            auth.human_authenticate_client_id,
            ErrorCode.HUMAN_AUTHENTICATE_CLIENT_ID_NOT_FOUND,
            "Human Authenticate Client ID not found.",
        )
        ValidatorUtil.validate_config_not_none(
            idaas_client_config.device_authorization_endpoint,
            ErrorCode.DEVICE_AUTHORIZATION_ENDPOINT_NOT_FOUND,
            "Device Authorization Endpoint not found.",
        )
        from cloud_idaas.core.constants import ClientDeployEnvironmentEnum
        from cloud_idaas.core.http.oauth2_token_util import OAuth2TokenUtil

        if (
            auth.authn_method != TokenAuthnMethod.OIDC
            or auth.client_deploy_environment != ClientDeployEnvironmentEnum.COMPUTER
        ):
            raise ConfigException("InvalidHumanAuthentication", "HUMAN federation requires OIDC and COMPUTER")
        if not isinstance(auth.human_authenticate_client_id, str):
            raise ConfigException("InvalidHumanAuthentication", "Human client ID must be a string")
        OAuth2TokenUtil.validate_token_endpoint(idaas_client_config.device_authorization_endpoint or "")

    @staticmethod
    def validate_client_config(idaas_client_config: IDaaSClientConfig) -> None:
        """
        Validate client authentication configuration.

        Args:
            idaas_client_config: The configuration to validate.

        Raises:
            ConfigException: If validation fails.
        """
        authn_configuration = idaas_client_config.authn_configuration
        if authn_configuration is None:
            raise ConfigException(ErrorCode.AUTHN_CONFIGURATION_NOT_FOUND, "Authn Configuration not found.")

        authn_method = authn_configuration.authn_method
        if authn_method not in tuple(TokenAuthnMethod) or authn_method == TokenAuthnMethod.NONE:
            raise ConfigException(ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD, "Unsupported authentication method")
        if authn_configuration.identity_type not in tuple(AuthenticationIdentityEnum):
            raise ConfigException("InvalidIdentityType", "Unsupported identity type")
        if authn_method == TokenAuthnMethod.PLUGIN:
            from cloud_idaas.core.util.plugin_credential_provider_util import PluginCredentialProviderUtil

            PluginCredentialProviderUtil.get_plugin_credential_provider(authn_configuration.plugin_name)

        if authn_method in (
            TokenAuthnMethod.CLIENT_SECRET_BASIC,
            TokenAuthnMethod.CLIENT_SECRET_POST,
            TokenAuthnMethod.CLIENT_SECRET_JWT,
        ):
            ValidatorUtil.validate_config_not_none(
                authn_configuration.client_secret_env_var_name,
                ErrorCode.CLIENT_SECRET_ENV_VAR_NAME_NOT_FOUND,
                "Client Secret Env Var Name not found.",
            )
        elif authn_method == TokenAuthnMethod.PRIVATE_KEY_JWT:
            ValidatorUtil.validate_config_not_none(
                authn_configuration.private_key_env_var_name,
                ErrorCode.PRIVATE_KEY_ENV_VAR_NAME_NOT_FOUND,
                "Private Key Env Var Name not found.",
            )
        elif authn_method in (TokenAuthnMethod.PKCS7, TokenAuthnMethod.OIDC):
            ValidatorUtil._validate_federated_config(authn_configuration)
        elif authn_method == TokenAuthnMethod.PCA:
            ValidatorUtil._validate_pca_config(authn_configuration)

    @staticmethod
    def _validate_federated_config(authn_configuration) -> None:
        from cloud_idaas.core.constants import ClientDeployEnvironmentEnum

        if authn_configuration.authn_method == TokenAuthnMethod.OIDC:
            for field in ("oidc_token_file_path", "oidc_token_file_path_env_var_name"):
                value = getattr(authn_configuration, field)
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    raise ConfigException("InvalidOidcSource", f"{field} must be nonempty when supplied")
        ValidatorUtil.validate_config_not_none(
            authn_configuration.application_federated_credential_name,
            ErrorCode.APPLICATION_FEDERATED_CREDENTIAL_NAME_NOT_FOUND,
            "Application Federated Credential Name not found.",
        )
        ValidatorUtil.validate_config_not_none(
            authn_configuration.client_deploy_environment,
            ErrorCode.CLIENT_DEPLOY_ENVIRONMENT_NOT_FOUND,
            "Client Deploy Environment not found.",
        )
        allowed = (
            (ClientDeployEnvironmentEnum.KUBERNETES, ClientDeployEnvironmentEnum.COMPUTER)
            if authn_configuration.authn_method == TokenAuthnMethod.OIDC
            else (ClientDeployEnvironmentEnum.ALIBABA_CLOUD_ECS, ClientDeployEnvironmentEnum.AWS_EC2)
        )
        if authn_configuration.client_deploy_environment not in allowed:
            raise ConfigException(ErrorCode.UNSUPPORTED_CLIENT_DEPLOY_ENVIRONMENT, "Unsupported credential source")
        if (
            authn_configuration.client_deploy_environment == ClientDeployEnvironmentEnum.COMPUTER
            and authn_configuration.identity_type != AuthenticationIdentityEnum.HUMAN
        ):
            raise ConfigException("InvalidHumanAuthentication", "COMPUTER OIDC requires HUMAN identity")

    @staticmethod
    def _validate_pca_config(authn_configuration) -> None:
        from cloud_idaas.core.util._authentication_validation import validate_pca_certificates

        ValidatorUtil.validate_config_not_none(
            authn_configuration.application_federated_credential_name,
            ErrorCode.APPLICATION_FEDERATED_CREDENTIAL_NAME_NOT_FOUND,
            "Application Federated Credential Name not found.",
        )
        ValidatorUtil.validate_config_not_none(
            authn_configuration.client_x509_certificate,
            ErrorCode.CLIENT_X509_CERTIFICATE_NOT_FOUND,
            "Client X509 Certificate not found.",
        )
        ValidatorUtil.validate_config_not_none(
            authn_configuration.x509_cert_chains,
            ErrorCode.X509_CERT_CHAINS_NOT_FOUND,
            "X509 Cert Chains not found.",
        )
        ValidatorUtil.validate_config_not_none(
            authn_configuration.private_key_env_var_name,
            ErrorCode.PRIVATE_KEY_ENV_VAR_NAME_NOT_FOUND,
            "Private Key Env Var Name not found.",
        )
        validate_pca_certificates(authn_configuration.client_x509_certificate, authn_configuration.x509_cert_chains)

    @staticmethod
    def validate_http_config(http_configuration: Optional[HttpConfiguration]) -> None:
        """
        Validate HTTP configuration.

        Args:
            http_configuration: The HTTP configuration to validate.

        Raises:
            ConfigException: If validation fails.
        """
        if http_configuration is None:
            raise ConfigException("InvalidHttpConfiguration", "HTTP configuration is required")
        if http_configuration is not None:
            if (
                type(http_configuration.connect_timeout) is not int
                or not 2000 <= http_configuration.connect_timeout <= 60000
            ):
                raise ConfigException(ErrorCode.CONNECT_TIMEOUT_NOT_VALID, "Connect Timeout not valid.")
            if type(http_configuration.read_timeout) is not int or not 2000 <= http_configuration.read_timeout <= 60000:
                raise ConfigException(ErrorCode.READ_TIMEOUT_NOT_VALID, "Read Timeout not valid.")
            if (
                type(http_configuration.unsafe_ignore_ssl_cert) is not bool
                or type(http_configuration.user_agent_hostname_enabled) is not bool
            ):
                raise ConfigException("InvalidHttpConfiguration", "TLS and hostname switches must be boolean")
            from cloud_idaas.core.config.user_agent_config import UserAgentConfig

            for field in http_configuration._USER_AGENT_FIELDS:
                value = getattr(http_configuration, field)
                if field not in ("user_agent_hostname_enabled", "user_agent_components") and value is not None:
                    UserAgentConfig.validate_header(value)
            UserAgentConfig.get_user_agent_message(http_configuration)

    @staticmethod
    def validate_local_token(local_token: IDaaSTokenResponse) -> None:
        """
        Validate local token.

        Args:
            local_token: The token to validate.

        Raises:
            CacheException: If validation fails.
        """
        if not TokenAuthnMethod.equals(local_token.token_type, HttpConstants.BEARER):
            raise CacheException(ErrorCode.INVALID_TOKEN_TYPE, f"Invalid local token type: {local_token.token_type}.")
        ValidatorUtil.validate_token_not_none(
            local_token.access_token, ErrorCode.ACCESS_TOKEN_NOT_FOUND, "Access Token not found."
        )
        ValidatorUtil.validate_token_not_none(local_token.id_token, ErrorCode.ID_TOKEN_NOT_FOUND, "ID Token not found.")
        ValidatorUtil.validate_token_not_none(
            local_token.refresh_token, ErrorCode.REFRESH_TOKEN_NOT_FOUND, "Refresh Token not found."
        )
