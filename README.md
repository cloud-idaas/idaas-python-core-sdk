# cloud-idaas-core

For 0.0.7b0 configuration, initialization, caching, exchange and User-Agent changes, see the [migration guide](docs/migration-0.0.7b0.md) (Chinese). Maintainers: see the [release procedure](docs/RELEASING.md).

[![Python Version](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](LICENSE)
[![Development Status](https://img.shields.io/badge/status-Beta-orange)](https://pypi.org/project/cloud-idaas-core/)

[简体中文](README_zh.md) | English

Python SDK for IDaaS (Identity as a Service) M2M products, providing convenient machine-to-machine authentication capabilities for developers.

## Features

- **Multiple Authentication Methods**: Supports various M2M authentication methods including JWT Client Secret, JWT Private Key, OIDC Token, PKCS7 Attested Document, etc.
- **Plugin Extension**: Supports custom credential providers to meet special scenario requirements
- **Intelligent Caching Mechanism**: Built-in credential caching strategy with prefetch and stale value handling to reduce unnecessary network requests
- **Flexible Configuration**: Supports configuration files, environment variables, and programmatic configuration
- **Token Exchange (RFC 8693)**: Supports token exchange to obtain access tokens with different scopes or audiences, suitable for token downgrading and service-to-service call scenarios

## Requirements

- Python >= 3.9
- Dependencies:
  - requests >= 2.31.0
  - cryptography >= 44.0.0
  - PyJWT >= 2.8.0
  - urllib3 >= 2.5.0

## Installation

```sh
python -m pip install cloud-idaas-core
```

See [available versions](https://pypi.org/project/cloud-idaas-core/#history) to pin a specific release.

## Select a configuration file

The factory reads the path passed to `init(path)`, then the path in `CLOUD_IDAAS_CONFIG_PATH` if no argument was supplied. The default is `~/.cloud_idaas/client-config.json`.

```sh
export CLOUD_IDAAS_CONFIG_PATH="/path/to/client-config.json"
```

## Configuration File Description

Configuration file example:

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "failureMode": "LENIENT",
    "openApiEndpoint": "eiam.[region_id].aliyuncs.com",
    "developerApiEndpoint": "eiam-developerapi.[region_id].aliyuncs.com",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "CLIENT_SECRET_POST",
        "clientSecretEnvVarName": "IDAAS_CLIENT_SECRET"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

### Parameter Description

| Field Name | Description |
|------------|-------------|
| idaasInstanceId | Required, IDaaS EIAM instance ID. |
| clientId | Required, IDaaS application ID, can be viewed in the corresponding IDaaS application. |
| issuer | Authorization server issuer. Optional for `PLUGIN`. |
| tokenEndpoint | HTTPS token endpoint. Optional for `PLUGIN`. |
| deviceAuthorizationEndpoint | HTTPS device authorization endpoint for the human client. Required for `HUMAN`. |
| failureMode | Optional: `STRICT` or `LENIENT` (default). Programmatic attribute: `failure_mode`. The deprecated `staleValueBehavior` / `stale_value_behavior` aliases remain supported; conflicting policy fields are rejected. |
| scope | Required. Use `audience\|permission` values granted to the target application. Separate permissions for the same audience with spaces. |
| openApiEndpoint | Optional, IDaaS OpenAPI address, used when using OpenAPI authentication. Service address can be obtained from [IDaaS EIAM - Alibaba Cloud OpenAPI Developer Portal](https://api.aliyun.com/product/Eiam). <br>If the application is deployed in Alibaba Cloud VPC and in the same region as the IDaaS instance, it can be accessed via intranet VPC address, see VPC address in Alibaba Cloud OpenAPI Developer Portal. |
| developerApiEndpoint | Optional, IDaaS DeveloperAPI address, used when obtaining STS Token or credentials of RAM roles hosted in IDaaS. Service address can be obtained from [IDaaS EIAM - Alibaba Cloud OpenAPI Developer Portal](https://api.aliyun.com/product/Eiam). <br>If the application is deployed in Alibaba Cloud VPC and in the same region as the IDaaS instance, it can be accessed via intranet VPC address, see VPC address in Alibaba Cloud OpenAPI Developer Portal. |
| authnConfiguration | `authnMethod` is required. `identityType` defaults to `CLIENT`. For local development with a human identity, select `HUMAN`. See the [human federation guide](docs/human-federation.md). |
| httpConfiguration | `connectTimeout` and `readTimeout` default to 5000 and 10000 milliseconds respectively. `unsafeIgnoreSslCert` defaults to `false` and must stay `false` for `HUMAN`. See the [User-Agent settings](docs/migration-0.0.7b0.md#http-与-user-agent) (Chinese). |

### authnMethod Field Values and authnConfiguration Field Mapping

| Authentication method | `authnConfiguration` field | Usage |
| --- | --- | --- |
| `CLIENT_SECRET_BASIC`, `CLIENT_SECRET_POST`, `CLIENT_SECRET_JWT` | `clientSecretEnvVarName` | Name of the environment variable containing the application client secret. |
| `PRIVATE_KEY_JWT`, `PCA` | `privateKeyEnvVarName` | Name of the environment variable containing the signing key. |
| `PKCS7`, `OIDC`, `PCA` | `applicationFederatedCredentialName` | Name of the federated credential configured on the target application. |
| `PKCS7` | `clientDeployEnvironment` | `ALIBABA_CLOUD_ECS` or `AWS_EC2`. |
| `OIDC` | `clientDeployEnvironment` | Use `KUBERNETES` with `CLIENT` to read a service account token, or `COMPUTER` with `HUMAN` for device authorization. |
| `OIDC` | `humanAuthenticateClientId` | Device authorization client ID for `HUMAN`. Defaults to `iap_developer`. The top-level `clientId` identifies the target application. |
| `OIDC` | `oidcTokenFilePath`, `oidcTokenFilePathEnvVarName` | Kubernetes only. The explicit path takes precedence over the path in the named environment variable. If both settings are omitted, the SDK uses `/var/run/secrets/kubernetes.io/serviceaccount/token`. |
| `PCA` | `clientX509Certificate` | One PEM-encoded leaf certificate. |
| `PCA` | `x509CertChains` | One to five PEM-encoded intermediate CA certificates separated by newlines. |
| `PLUGIN` | `pluginName` | Name of an installed credential plugin. For Alibaba Cloud OpenAPI authentication, use `alibabacloudPluginCredentialProvider`. See the [RAM permissions guide](https://help.aliyun.com/zh/idaas/eiam/developer-reference/alibaba-cloud-openapi-authentication). |

## Configuration Examples

Configuration examples for different authentication methods.

### Client Secret Credential Configuration Example

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "CLIENT_SECRET_BASIC",
        "clientSecretEnvVarName": "IDAAS_CLIENT_SECRET"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

### Private Key Credential Configuration Example

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "PRIVATE_KEY_JWT",
        "privateKeyEnvVarName": "ENV_PRIVATE_KEY"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

### PKCS7 Federated Credential Configuration Example

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "PKCS7",
        "applicationFederatedCredentialName": "your_pkcs7_federated_credential_name",
        "clientDeployEnvironment": "ALIBABA_CLOUD_ECS"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

### OIDC Federated Credential Configuration Example

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "OIDC",
        "applicationFederatedCredentialName": "your_oidc_federated_credential_name",
        "clientDeployEnvironment": "KUBERNETES",
        "oidcTokenFilePath": "/var/run/secrets/kubernetes.io/serviceaccount/token"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

### PCA Federated Credential Configuration Example

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "PCA",
        "applicationFederatedCredentialName": "your_pca_federated_credential_name",
        "clientX509Certificate": "-----BEGIN CERTIFICATE-----\nxxxxxx\n-----END CERTIFICATE-----",
        "x509CertChains": "-----BEGIN CERTIFICATE-----\nxxxxxx\n-----END CERTIFICATE-----\n-----BEGIN CERTIFICATE-----\nxxxxxx\n-----END CERTIFICATE-----",
        "privateKeyEnvVarName": "ENV_PRIVATE_KEY"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

### OpenAPI Authentication Configuration Example

```json
{
    "idaasInstanceId": "idaas_ue2jvisn35ea5lmthk267xxxxx",
    "clientId": "app_mkv7rgt4d7i4u7zqtzev2mxxxx",
    "issuer": "https://xxx/api/v2/iauths_system/oauth2",
    "tokenEndpoint": "https://xxx/api/v2/iauths_system/oauth2/token",
    "scope": "api.example.com|read:file",
    "openApiEndpoint": "eiam.[region_id].aliyuncs.com",
    "authnConfiguration": {
        "identityType": "CLIENT",
        "authnMethod": "PLUGIN",
        "pluginName": "alibabacloudPluginCredentialProvider"
    },
    "httpConfiguration": {
        "connectTimeout": 5000,
        "readTimeout": 10000
    }
}
```

## Get an access token

Call `init()` to load the configuration file or `init_with_config(config)` to supply a configuration object. Both acquire the first token for the configured scope before returning successfully.

```python
from cloud_idaas.core import IDaaSCredentialProviderFactory

IDaaSCredentialProviderFactory.init()
provider = IDaaSCredentialProviderFactory.get_idaas_credential_provider()
access_token = provider.get_bearer_token()
```

For another granted scope, use `get_idaas_credential_provider_by_scope("api.example.com|read:file")` on the same factory. Repeated calls reuse the provider for that scope. See the [client secret example](samples/client_secret_authentication.py).

## Token Exchange

Token Exchange (RFC 8693) allows you to exchange a subject token for a new access token with different scopes or audiences. This is useful for token downgrading and service-to-service access scenarios.

The [Python example](samples/token_exchange_with_client_secret_authentication.py) reads `IDAAS_SUBJECT_TOKEN` and exchanges it for the configured scope. Supply a user access token issued by the same IDaaS instance for the calling application. See the [migration guide](docs/migration-0.0.7b0.md#令牌交换) for additional parameters.

### Token Exchange Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| subject_token | str | Yes | The token to exchange |
| subject_token_type | str | Yes | Subject token type (e.g., `urn:ietf:params:oauth:token-type:access_token`) |
| requested_token_type | str | No | Requested token type (default is access token) |

### Use Cases

1. **Token Downgrading**: Exchange a token with broader permissions for a token with limited scope
2. **Service-to-Service Access**: Pass the same user identity between services to obtain the required access token

## Support and Feedback

- **Email**: cloudidaas@list.alibaba-inc.com
- **Issues**: Please submit an Issue for questions or suggestions

See [Contributing](CONTRIBUTING.md) for development checks and [Security](SECURITY.md) for private vulnerability reports.

## License

This project is licensed under the [Apache License 2.0](LICENSE).
