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
| httpConfiguration | `connectTimeout` and `readTimeout` default to 5000 and 10000 milliseconds respectively. See [HTTPS proxy](#https-proxy) for proxy configuration. `unsafeIgnoreSslCert` defaults to `false` and must stay `false` for `HUMAN`. See the [User-Agent settings](docs/migration-0.0.7b0.md#http-与-user-agent) (Chinese). |

### HTTPS proxy

Core checks the client configuration file first, then the process environment. It connects directly when neither enables a proxy.

#### Enable the proxy in the client configuration file

Merge these fields into `httpConfiguration` in your existing `client-config.json`. Use a JSON boolean for `useHttpsProxy` and a full proxy URL for `httpsProxy`.

```json
{
    "httpConfiguration": {
        "useHttpsProxy": true,
        "httpsProxy": "http://proxy.example.com:3128"
    }
}
```

When the file enables the proxy, the SDK uses the proxy address from the file. If the file enables the proxy with an empty address, the SDK connects directly.

#### Enable the proxy with environment variables

If the file sets `useHttpsProxy` to `false` or omits it, the SDK checks the environment at initialization. You can keep the following defaults in the file.

```json
{
    "httpConfiguration": {
        "useHttpsProxy": false,
        "httpsProxy": ""
    }
}
```

To enable the proxy, set the following variables in the application's environment before initializing the SDK.

```bash
export IDAAS_USE_HTTPS_PROXY=true
export HTTPS_PROXY="http://proxy.example.com:3128"
```

Core connects directly if `IDAAS_USE_HTTPS_PROXY` is unset or `false`, or if the proxy address is empty.

For each variable, Core reads the uppercase name first. If it is absent, Core falls back to `idaas_use_https_proxy` or `https_proxy`, respectively, and logs a warning. When `useHttpsProxy` and `httpsProxy` are omitted, the legacy `useEnvProxy` switch can still control whether the SDK reads the proxy address from the environment.

For an HTTP CONNECT proxy such as Squid, use a URL such as `http://proxy.example.com:3128`. The application uses HTTP to establish the CONNECT tunnel, then sends the IDaaS request over HTTPS inside it. Use an `https://` URL if the proxy listener itself uses TLS. HTTP destinations and instance metadata always use direct connections.

Google Compute Engine HTTPS metadata requests go directly to `metadata.google.internal`, `169.254.169.254`, or `[fd20:ce::254]`.

Call `close()` on a `DefaultHttpClient` you create when you are done with it. Closing rejects new requests and clears the client's direct and proxy connection pools once in-flight pooled requests finish. Calling `close()` more than once is safe.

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

## Upgrading to Core 0.0.10b0

### Error handling

Use `status_code` or the HTTP exception type for status checks. A service code such as `Throttling.User` can now replace the fallback `error_code="400"`. HTTP 4xx still maps to `ClientException` and 5xx to `ServerException`. A POP HTTP 200 response with top-level `code=401` and no token payload is treated as a 401 client error.

```python
from cloud_idaas.core import ClientException, ErrorKind, classify_error

exc = ClientException("Throttling.User", "Rate limit reached", status_code=400)
info = classify_error(exc)
assert info.kind == ErrorKind.THROTTLING
assert info.status_code == 400 and info.is_throttling and info.is_retryable
```

Pass the caught exception directly to `classify_error`. It follows wrapped causes and returns `kind`, `status_code`, `error_code`, `request_id` and both flags. The shortcuts `is_throttling_error(exc)` and `is_retryable_error(exc)` are also available from `cloud_idaas.core`. A 500 `UnauthorizedOperation` is an authorization denial and cannot be retried. Correlate failures using `request_id`, including values from `X-IDaaS-Request-Id`. Keep raw responses and tokens out of logs.

### Startup and renewal

If the first request for a non-default scope fails with a valid `Retry-After`, the factory remembers the original deadline for that scope. Repeating the request before the deadline fails locally without extending the wait. Other scopes remain available.

When a throttled Akless STS request qualifies for a short retry, the SDK waits for the longest of the jittered backoff, the remaining token cooldown and the server delay. If that wait exceeds the available budget, the SDK returns the failure without sending an early retry.

Allow time for up to four default-scope warmup attempts during `init()` or `init_with_config()`. Only throttling and transient failures trigger retries. Local backoffs range from 250–500, 500–1000 and 1000–2000 ms. A valid `Retry-After` may extend an individual wait to 5 seconds. A larger hint ends the retries. If warmup fails, the factory stays uninitialized and raises the failure. Disable automatic retries in any custom HTTP client.

Concurrent callers share a refresh. A failed first fetch has no local cooldown. A valid server delay can still block the next call. Ordinary renewal failures, including HTTP 401/403, preserve usable tokens. The provider makes no blocking retries during renewal.

- Before the stale threshold, both modes can return a valid token after a failed prefetch. From that threshold, only the default `LENIENT` can fall back on failure or during cooldown. Set `failureMode` to `STRICT` to surface the error.
- A successful refresh that would shorten the credential lifetime keeps the eligible current value. Both modes can use it until the next attempt. Consecutive shorter results defer refresh by 1, 2, 4, 8 and then 10 seconds plus up to 20% jitter. Entering the stale window permits one earlier attempt. Actual failures follow the separate cooldown below.
- Failed renewals use cooldown bases of 1, 2, 4, 8 and then 10 seconds plus up to 20% jitter. The cache sends no requests during cooldown. At expiry, it clears the local delay and count once and honors any remaining server delay (up to 60 seconds). The first eligible call starts a shared refresh. Failure restarts cooldown at 1 second. Neither mode returns expired credentials.

### HUMAN sessions

The target application uses `client_credentials` with the personal access token as `client_assertion`. The historical `id-token-bearer` label does not require an ID token. Failover, throttling, timeouts and an HTTP 401/403 alone do not invalidate the login. An explicit application denial or scope revocation blocks only the affected tokens, even in `LENIENT`. If personal refresh fails with `invalid_grant`, Core first looks for rotated credentials from the same login. Only an unrecoverable, invalid login blocks all associated tokens and requires authentication again.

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
