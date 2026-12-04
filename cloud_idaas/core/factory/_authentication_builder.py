"""Configure a provider from an identity snapshot without consulting factory state."""

import os
from typing import Optional, TypeVar, Union

from cloud_idaas.core.config import IDaaSClientConfig, IdentityAuthenticationConfiguration
from cloud_idaas.core.constants import AuthenticationConstants, ClientDeployEnvironmentEnum, ErrorCode, TokenAuthnMethod
from cloud_idaas.core.exceptions import ConfigException
from cloud_idaas.core.implementation.authentication.jwt.static_client_secret_assertion_provider import (
    StaticClientSecretAssertionProvider,
)
from cloud_idaas.core.implementation.authentication.jwt.static_private_key_assertion_provider import (
    StaticPrivateKeyAssertionProvider,
)
from cloud_idaas.core.implementation.authentication.oidc.file_oidc_token_provider import FileOidcTokenProvider
from cloud_idaas.core.implementation.authentication.pkcs7.alibaba_cloud_ecs_attested_document_provider import (
    AlibabaCloudEcsAttestedDocumentProvider,
)
from cloud_idaas.core.implementation.authentication.pkcs7.aws_ec2_pkcs7_attested_document_provider import (
    AwsEc2Pkcs7AttestedDocumentProvider,
)
from cloud_idaas.core.implementation.authentication.pkcs7.static_pkcs7_attested_document_provider import (
    StaticPkcs7AttestedDocumentProvider,
)
from cloud_idaas.core.implementation.idaas_machine_credential_provider import IDaaSMachineCredentialProviderBuilder
from cloud_idaas.core.implementation.idaas_machine_token_exchange_credential_provider import (
    IDaaSMachineTokenExchangeCredentialProviderBuilder,
)

BuilderT = TypeVar(
    "BuilderT", IDaaSMachineCredentialProviderBuilder, IDaaSMachineTokenExchangeCredentialProviderBuilder
)


def _authentication(config: IDaaSClientConfig) -> IdentityAuthenticationConfiguration:
    if config.authn_configuration is None:
        raise ConfigException(ErrorCode.AUTHN_CONFIGURATION_NOT_FOUND, "Missing authentication configuration")
    return config.authn_configuration


def _required(value: Optional[str], field: str) -> str:
    if not value:
        raise ConfigException("InvalidConfiguration", f"Missing {field}")
    return value


def _environment_secret(name: Optional[str]) -> str:
    value = os.environ.get(name) if name else None
    if not value:
        raise ConfigException("CredentialSourceNotFound", "Selected credential environment variable is empty")
    return value


def _assertion_provider(config: IDaaSClientConfig, scope: str):
    auth = _authentication(config)
    provider: Union[StaticClientSecretAssertionProvider, StaticPrivateKeyAssertionProvider]
    if auth.authn_method == TokenAuthnMethod.CLIENT_SECRET_JWT:
        provider = StaticClientSecretAssertionProvider(lambda: _environment_secret(auth.client_secret_env_var_name))
    else:
        certificate = auth.client_x509_certificate if auth.authn_method == TokenAuthnMethod.PCA else None
        provider = StaticPrivateKeyAssertionProvider(
            lambda: _environment_secret(auth.private_key_env_var_name), certificate=certificate
        )
    provider.client_id = _required(config.client_id, "clientId")
    provider.token_endpoint = _required(config.token_endpoint, "tokenEndpoint")
    provider.scope = scope
    return provider


def _oidc_source(config: IDaaSClientConfig) -> FileOidcTokenProvider:
    auth = _authentication(config)
    if auth.client_deploy_environment != ClientDeployEnvironmentEnum.KUBERNETES:
        raise ConfigException(ErrorCode.UNSUPPORTED_CLIENT_DEPLOY_ENVIRONMENT, "Unsupported credential source")
    path = auth.oidc_token_file_path
    if not path and auth.oidc_token_file_path_env_var_name:
        path = os.environ.get(auth.oidc_token_file_path_env_var_name)
        if not path or not path.strip():
            raise ConfigException("OidcTokenPathNotFound", "Selected OIDC path environment variable is empty")
    return FileOidcTokenProvider(path or AuthenticationConstants.KUBERNETES_SERVICE_ACCOUNT_TOKEN_PATH)


def _attested_source(config: IDaaSClientConfig):
    environment = _authentication(config).client_deploy_environment
    if environment == ClientDeployEnvironmentEnum.ALIBABA_CLOUD_ECS:
        instance_id = _required(config.idaas_instance_id, "idaasInstanceId")
        return AlibabaCloudEcsAttestedDocumentProvider.builder().idaas_instance_id(instance_id).build()
    if environment == ClientDeployEnvironmentEnum.AWS_EC2:
        return AwsEc2Pkcs7AttestedDocumentProvider()
    return StaticPkcs7AttestedDocumentProvider()


def configure_builder(
    config: IDaaSClientConfig, scope: str, builder: BuilderT, oidc_provider=None
) -> BuilderT:
    """Apply only the selected authentication source to an ordinary or exchange builder."""
    auth = _authentication(config)
    method = auth.authn_method
    builder.client_id(_required(config.client_id, "clientId"))
    builder.scope(scope)
    if config.token_endpoint is not None:
        builder.token_endpoint(config.token_endpoint)
    builder.authn_method(method)
    if method in (TokenAuthnMethod.PKCS7, TokenAuthnMethod.OIDC, TokenAuthnMethod.PCA):
        name = _required(auth.application_federated_credential_name, "applicationFederatedCredentialName")
        builder.application_federated_credential_name(name)
    if method in (TokenAuthnMethod.CLIENT_SECRET_BASIC, TokenAuthnMethod.CLIENT_SECRET_POST):
        if auth.client_secret_env_var_name:
            builder.client_secret_supplier(lambda: _environment_secret(auth.client_secret_env_var_name))
    elif method in (TokenAuthnMethod.CLIENT_SECRET_JWT, TokenAuthnMethod.PRIVATE_KEY_JWT):
        builder.client_assertion_provider(_assertion_provider(config, scope))
    elif method == TokenAuthnMethod.PKCS7:
        builder.attested_document_provider(_attested_source(config))
    elif method == TokenAuthnMethod.OIDC:
        builder.oidc_token_provider(oidc_provider if oidc_provider is not None else _oidc_source(config))
    elif method == TokenAuthnMethod.PCA:
        builder.client_x509_certificate(_required(auth.client_x509_certificate, "clientX509Certificate"))
        builder.x509_cert_chains(_required(auth.x509_cert_chains, "x509CertChains"))
        builder.client_assertion_provider(_assertion_provider(config, scope))
    elif method == TokenAuthnMethod.PLUGIN and not isinstance(
        builder, IDaaSMachineTokenExchangeCredentialProviderBuilder
    ):
        builder.plugin_name(_required(auth.plugin_name, "pluginName"))
    else:
        raise ConfigException(ErrorCode.UNSUPPORTED_AUTHENTICATION_METHOD, "Unsupported authentication method")
    return builder
