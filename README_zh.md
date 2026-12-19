# cloud-idaas-core

[![Python Version](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](LICENSE)
[![Development Status](https://img.shields.io/badge/status-Beta-orange)](https://pypi.org/project/cloud-idaas-core/)

简体中文 | [English](README.md)

IDaaS（身份即服务）M2M 产品的 Python SDK，为开发者提供便捷的机器对机器认证能力。

早期版本 0.0.7b0 的配置与调用变化见[迁移与公开契约](docs/migration-0.0.7b0.md)，包括显式 scope、初始化预热、缓存失败策略、交换参数及 User-Agent 配置。维护者参见[发布流程](docs/RELEASING.md)。

## 功能特性

- **多种认证方式**：支持 JWT Client Secret、JWT 私钥、OIDC Token、PKCS7 认证文档等多种 M2M 认证方式
- **插件扩展**：支持自定义凭证提供器，满足特殊场景需求
- **智能缓存机制**：内置凭证缓存策略，支持预取和过期值处理，减少不必要的网络请求
- **灵活配置**：支持配置文件、环境变量和编程式配置
- **令牌交换（RFC 8693）**：支持令牌交换以获取不同 scope 或 audience 的访问令牌，适用于令牌降权和服务间调用场景

## 环境要求

- Python >= 3.9
- 依赖：
  - requests >= 2.31.0
  - cryptography >= 44.0.0
  - PyJWT >= 2.8.0
  - urllib3 >= 2.5.0

## 安装

```sh
python -m pip install cloud-idaas-core
```

需要固定版本时，可从[发布历史](https://pypi.org/project/cloud-idaas-core/#history)选择已发布版本。

## 指定配置文件

工厂优先使用 `init(path)` 指定的路径。无参调用时使用环境变量 `CLOUD_IDAAS_CONFIG_PATH`，缺省路径为 `~/.cloud_idaas/client-config.json`。

```sh
export CLOUD_IDAAS_CONFIG_PATH="/path/to/client-config.json"
```

## 配置文件说明

配置文件示例如下：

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

### 参数说明

| 字段名 | 备注 |
|--------|------|
| idaasInstanceId | 必填，IDaaS EIAM 的实例 ID。 |
| clientId | 必填，IDaaS 应用的应用 ID，可在对应 IDaaS 应用中查看。 |
| issuer | 授权服务器的 Issuer。使用 `PLUGIN` 时可省略。 |
| tokenEndpoint | HTTPS 令牌端点。使用 `PLUGIN` 时可省略。 |
| deviceAuthorizationEndpoint | `HUMAN` 必填，人员客户端使用的 HTTPS 设备授权端点。 |
| failureMode | 可选，`STRICT` 或 `LENIENT`（默认）；编程属性为 `failure_mode`。旧名称 `staleValueBehavior` / `stale_value_behavior` 已弃用但继续兼容，多个策略字段冲突时拒绝配置。 |
| scope | 必填，填写已授予目标应用的 `受众标识\|权限标识`。多个权限用空格分隔，须属于同一受众。 |
| openApiEndpoint | 可选，IDaaS 的 OpenAPI 地址，使用 OpenAPI 认证时使用。服务地址从 [云身份服务 (IDaaS EIAM)-阿里云OpenAPI开发者门户](https://api.aliyun.com/product/Eiam) 中获取。<br>若应用部署在阿里云 VPC 中，且与 IDaaS 实例在同一地域，则可以通过内网 VPC 地址访问，见阿里云 OpenAPI 开发者门户中的 VPC 地址。 |
| developerApiEndpoint | 可选，IDaaS 的 DeveloperAPI 地址，获取托管到 IDaaS 的 RAM 角色的 STS Token 或凭据时使用。服务地址从 [云身份服务 (IDaaS EIAM)-阿里云OpenAPI开发者门户](https://api.aliyun.com/product/Eiam) 中获取。<br>若应用部署在阿里云 VPC 中，且与 IDaaS 实例在同一地域，则可以通过内网 VPC 地址访问，见阿里云 OpenAPI 开发者门户中的 VPC 地址。 |
| authnConfiguration | `authnMethod` 必填。`identityType` 默认为 `CLIENT`。本地人员联邦选择 `HUMAN`，详见[人员联邦指南](docs/human-federation.md)。 |
| httpConfiguration | `connectTimeout` 和 `readTimeout` 默认分别为 5000 和 10000 毫秒。代理的配置见 [HTTPS 代理](#https-代理)。`unsafeIgnoreSslCert` 默认 `false`，`HUMAN` 要求保持此值。User-Agent 配置见[迁移说明](docs/migration-0.0.7b0.md#http-与-user-agent)。 |

### HTTPS 代理

Core 先检查客户端配置文件，再检查进程的代理环境变量。两处都未启用代理时，Core 直连。

#### 在客户端配置文件中开启

将下面的字段合并到现有 `client-config.json` 的 `httpConfiguration` 中。`useHttpsProxy` 使用 JSON 布尔值，`httpsProxy` 填写完整的代理 URL。

```json
{
    "httpConfiguration": {
        "useHttpsProxy": true,
        "httpsProxy": "http://proxy.example.com:3128"
    }
}
```

文件开启代理时，SDK 使用文件中的代理地址。开启后若代理地址为空，则直连。

#### 通过环境变量开启

文件中的 `useHttpsProxy` 为 `false` 或省略时，SDK 在初始化时检查环境变量。可在配置文件中保留下面的默认写法：

```json
{
    "httpConfiguration": {
        "useHttpsProxy": false,
        "httpsProxy": ""
    }
}
```

需要启用代理时，在 SDK 初始化前为应用进程设置以下变量。

```bash
export IDAAS_USE_HTTPS_PROXY=true
export HTTPS_PROXY="http://proxy.example.com:3128"
```

当 `IDAAS_USE_HTTPS_PROXY` 未设置、为 `false` 或代理地址为空时，走直连。

每个变量优先读取大写名称。对应的大写变量未设置时，分别回退到 `idaas_use_https_proxy` 和 `https_proxy`，并记录告警。旧配置在省略 `useHttpsProxy` 和 `httpsProxy` 时，仍可用 `useEnvProxy` 控制是否读取环境中的代理地址。

Squid 等 HTTP CONNECT 代理的地址可以写成 `http://proxy.example.com:3128`。`http://` 表示应用和代理之间使用 HTTP 建立 CONNECT 隧道，隧道中的 IDaaS 请求仍使用 HTTPS。代理入口本身使用 TLS 时，填写 `https://` URL。HTTP 目标和实例元数据始终直连。

Google Compute Engine 的 HTTPS 元数据地址 `metadata.google.internal`、`169.254.169.254` 和 `[fd20:ce::254]` 均走直连。

自行创建的 `DefaultHttpClient` 使用完毕后，请调用 `close()`。关闭后会拒绝新请求，并在正在使用连接池的请求结束后清理直连池和代理池。可以重复调用 `close()`。

### authnMethod 字段值和 authnConfiguration 字段对应关系

| 认证方式 | `authnConfiguration` 字段 | 用法 |
| --- | --- | --- |
| `CLIENT_SECRET_BASIC`、`CLIENT_SECRET_POST`、`CLIENT_SECRET_JWT` | `clientSecretEnvVarName` | 保存应用 Client Secret 的环境变量名。 |
| `PRIVATE_KEY_JWT`、`PCA` | `privateKeyEnvVarName` | 保存签名私钥的环境变量名。 |
| `PKCS7`、`OIDC`、`PCA` | `applicationFederatedCredentialName` | 目标应用上已配置的联邦凭证名称。 |
| `PKCS7` | `clientDeployEnvironment` | `ALIBABA_CLOUD_ECS` 或 `AWS_EC2`。 |
| `OIDC` | `clientDeployEnvironment` | `CLIENT` 使用 `KUBERNETES` 读取 ServiceAccount 令牌；`HUMAN` 使用 `COMPUTER` 进行设备授权。 |
| `OIDC` | `humanAuthenticateClientId` | `HUMAN` 的设备授权客户端 ID，默认 `iap_developer`。顶层 `clientId` 仍填写目标应用 ID。 |
| `OIDC` | `oidcTokenFilePath`、`oidcTokenFilePathEnvVarName` | 仅用于 Kubernetes。优先使用显式路径，其次读取指定环境变量中的路径。两项均省略时使用 `/var/run/secrets/kubernetes.io/serviceaccount/token`。 |
| `PCA` | `clientX509Certificate` | 一张完整的 PEM 叶子证书。 |
| `PCA` | `x509CertChains` | 1～5 张 PEM 中间 CA 证书，证书之间用换行分隔。 |
| `PLUGIN` | `pluginName` | 已安装的凭据插件名。阿里云 OpenAPI 认证使用 `alibabacloudPluginCredentialProvider`，见[RAM 权限配置](https://help.aliyun.com/zh/idaas/eiam/developer-reference/alibaba-cloud-openapi-authentication)。 |

## 配置参数示例

不同认证方式下的具体的配置示例。

### Client Secret 凭证配置示例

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

### 公私钥凭证配置示例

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

### PKCS7 联邦凭证配置示例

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

### OIDC 联邦凭证配置示例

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

### PCA 联邦凭证配置示例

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

### OpenAPI 认证配置示例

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

## 获取访问令牌

使用 `init()` 加载配置文件，或使用 `init_with_config(config)` 传入配置对象。两个入口都在成功取得默认 scope 的首个令牌后返回。

```python
from cloud_idaas.core import IDaaSCredentialProviderFactory

IDaaSCredentialProviderFactory.init()
provider = IDaaSCredentialProviderFactory.get_idaas_credential_provider()
access_token = provider.get_bearer_token()
```

访问其他已授权的 scope 时，调用同一工厂的 `get_idaas_credential_provider_by_scope("api.example.com|read:file")`。同一 scope 会复用 Provider。参见[客户端密钥示例](samples/client_secret_authentication.py)。

## 升级到 Core 0.0.10b0

### 错误处理

判断 HTTP 状态请使用 `status_code` 或异常类型。原来兜底的 `error_code="400"` 现在可能是 `Throttling.User` 等服务端错误码。HTTP 4xx 仍对应 `ClientException`，5xx 对应 `ServerException`。POP 返回 HTTP 200、顶层 `code=401` 且没有令牌载荷时，按 401 客户端错误处理。

```python
from cloud_idaas.core import ClientException, ErrorKind, classify_error

exc = ClientException("Throttling.User", "Rate limit reached", status_code=400)
info = classify_error(exc)
assert info.kind == ErrorKind.THROTTLING
assert info.status_code == 400 and info.is_throttling and info.is_retryable
```

可将捕获的异常直接传给 `classify_error`。它沿异常链提取 `kind`、`status_code`、`error_code`、`request_id` 和两个布尔标志。`cloud_idaas.core` 也提供 `is_throttling_error(exc)` 和 `is_retryable_error(exc)`。例如，HTTP 500 的 `UnauthorizedOperation` 属于权限拒绝，不可重试。可用 `request_id` 关联排查，包括来自 `X-IDaaS-Request-Id` 的值。不要记录原始响应或令牌。

### 初始化和续期

非默认 Scope 首次获取凭据失败且带有有效的 `Retry-After` 时，工厂会为该 Scope 保留原截止时间。期限内再次请求会在本地快速失败，等待时间不会延长，其他 Scope 不受影响。

Akless STS 请求遇到限流且符合短重试条件时，SDK 在带抖动的退避时间、Token 剩余冷却时间和服务端要求的等待时间中取最大值。剩余预算不足时，SDK 返回失败，不会提前重试。

请为 `init()` 和 `init_with_config()` 的默认 Scope 预热预留最多 4 次尝试的时间。仅限流和瞬态失败触发重试，本地退避依次为 250–500、500–1000、1000–2000 毫秒。有效的 `Retry-After` 可将单次等待延长至 5 秒，超过 5 秒则停止重试。预热最终失败时工厂回滚到未初始化状态并抛出异常。自定义 HTTP 客户端应关闭自动重试。

并发调用共享同一轮刷新。首次获取失败没有本地冷却，仍有效的服务端期限可限制下一次请求。普通续期失败（包括 401/403）保留有效令牌，本轮不做阻塞重试。

- 预取失败后，进入 `stale` 前两种模式均可返回有效令牌。进入 `stale` 后，等待刷新失败或处于冷却时仅默认的 `LENIENT` 可回退。需要此时立即报错可将 `failureMode` 设为 `STRICT`。
- 续期成功但新凭据更早过期时，两种模式均可继续使用有效且允许交付的原值。连续出现这种结果时，下次刷新间隔依次为 1、2、4、8、10 秒，之后保持 10 秒，另加最多 20% 正抖动。进入 `stale` 时可提前尝试一次。真实失败单独按下述冷却规则处理。
- 续期失败后的冷却基准依次为 1、2、4、8、10 秒，之后保持 10 秒，另加最多 20% 抖动。冷却期间不发请求。硬过期时仅重置一次本地期限和计数，保留有效的服务端限制（最长 60 秒）。首个符合条件的调用发起共享刷新，失败后从 1 秒起重新冷却。两种模式均不返回过期凭据。

### HUMAN 人员会话

目标应用使用 `client_credentials`，以人员 AccessToken 作为 `client_assertion`。`id-token-bearer` 是历史命名，无需传入 ID Token。主备切换、限流、超时或单独的 HTTP 401/403 不会使登录失效。明确拒绝应用授权或撤销某个 Scope 时，仅停用受影响的令牌，`LENIENT` 也不能回退。人员会话刷新收到 `invalid_grant` 时，Core 先尝试恢复同一次登录已轮换的凭据。仅在登录明确失效且无法恢复时停用全部关联令牌并要求重新认证。

## 令牌交换

令牌交换（RFC 8693）允许您将主体令牌交换为具有不同范围或受众的新访问令牌。这对于令牌降级和服务间访问场景非常有用。

[完整 Python 示例](samples/token_exchange_with_client_secret_authentication.py) 从环境变量 `IDAAS_SUBJECT_TOKEN` 读取由同一 IDaaS 实例签发、受众为调用方应用的用户访问令牌，并为已配置的 scope 换取访问令牌。扩展参数见[迁移说明](docs/migration-0.0.7b0.md#令牌交换)。

### 令牌交换参数

| 参数 | 类型 | 必填 | 描述 |
|------|------|------|------|
| subject_token | str | 是 | 要交换的令牌 |
| subject_token_type | str | 是 | 主体令牌类型（如 `urn:ietf:params:oauth:token-type:access_token`） |
| requested_token_type | str | 否 | 请求的令牌类型（默认为访问令牌） |

### 使用场景

1. **令牌降级**：将具有较宽权限的令牌交换为具有有限范围的令牌
2. **服务间访问**：在服务之间传递相同的用户身份以获取所需的访问令牌

## 支持与反馈

- **邮箱**：cloudidaas@list.alibaba-inc.com
- **问题反馈**：如有问题或建议，请提交 Issue

开发检查见[贡献指南](CONTRIBUTING.md)，漏洞请按[安全说明](SECURITY.md)私下反馈。

## 许可证

本项目基于 [Apache License 2.0](LICENSE) 许可证授权。
