# 0.0.7b0 迁移与公开调用契约

使用阿里云认证插件时，将 Core 与插件（0.0.2b0 起）一起升级。PAM 0.0.5b0 起要求 Core 0.0.7b0 或更新版本。应用应锁定已验证的组合。回滚至 Core 0.0.6b0 时，一并还原原有插件及 PAM 版本。

## 配置与初始化

文件和 `IDaaSCredentialProviderFactory.init_with_config(config)` 采用相同校验，并在默认 scope 的首次令牌获取成功后就绪。失败不发布 Provider，可修正配置或来源后重新初始化。重复成功初始化保留现有身份和缓存。

`scope` 必须显式配置为非空字符串，单次只允许一个资源服务器。旧版本隐含的 PAM 权限已移除；需要维持旧权限的调用方，应在确认授权后显式填写 `urn:cloud:idaas:pam|cloud_account:obtain_access_credential`，其它业务填写自己的资源与权限。不得依赖旧默认值自动获得 PAM 权限。

```json
{
  "scope": "api.example.com|read api.example.com|write",
  "failureMode": "LENIENT",
  "httpConfiguration": {
    "connectTimeout": 5000,
    "readTimeout": 10000,
    "userAgentHostname": "worker-01",
    "userAgentApplicationName": "order-service",
    "userAgentApplicationVersion": "2.3.0",
    "userAgentDeploymentEnvironment": "prod"
  }
}
```

上面是配置片段，其余身份、认证和端点字段沿用已有配置。编程配置使用同名 snake_case 属性。连接与读取超时均为 2000～60000 毫秒。TLS 默认验证证书；`CLIENT` 仅在受控测试中使用 `unsafeIgnoreSslCert: true`，`HUMAN` 配置要求保持证书校验。

`failureMode` 支持 `STRICT`、`LENIENT`，默认 `LENIENT`；编程配置使用 `failure_mode`。旧 `staleValueBehavior` / `stale_value_behavior` 已弃用但继续兼容，旧值 `ALLOW` 按 `LENIENT` 处理。多个字段同时出现时必须语义一致，冲突或非法值均报配置错误，不按字段顺序覆盖。编程对象的两个属性读写同一策略。

新配置使用 `failureMode`。本次弃用仅涉及 Core 配置字段。

同一身份下，scope 顺序、重复项及分隔空白不改变 Provider 与缓存；不同集合隔离，`.all` 与显式集合不会互相替代。首次创建指定 scope 的普通凭据 Provider 同样必须认证成功；同 scope 的并发创建共享结果，其他 scope 的缓存获取不等待此次认证。

插件将工作派发给异步任务前，应调用 `IDaaSCredentialProviderFactory.get_client_config()` 保存本次身份的配置快照。插件回调如需在线程内读取工厂，可通过 `contextvars.copy_context().run` 传递调用上下文。`reset()` 后旧身份上下文失效。如果旧插件回调仍在执行，再次初始化会立即返回 `PreviousPluginCallActive`，待旧回调退出后可以重试。

## 缓存与令牌结果

`AbstractRefreshedCredentialProvider` 的无参构造默认开启后台预取，采用 `LENIENT`。需要保持原有同步刷新和严格失败策略的第三方子类，应显式传入 `async_credential_update_enabled=False` 与 `stale_value_behavior=StaleValueBehavior.STRICT`。

普通令牌默认后台预取。SDK 从实际到期时间分别减去 `expires_in` 的 1/3 和 1/5，得到预取和等待的基准时刻，再施加随机抖动。等待边界之前，暂时性预取失败仍可交付当前有效令牌。到达等待边界后等待刷新完成；此时刷新失败，`STRICT` 抛出 `CacheException`，可通过 `cause` 获取错误诊断。默认 `LENIENT` 在暂时性刷新失败且旧令牌仍有效时允许回退。人员联邦的目标端点明确拒绝认证或授权时，SDK 丢弃该目标令牌。旧 `ALLOW` 配置可继续使用，Core 令牌仍不得越过真实到期时间。

`close()` 后 Provider 不再交付凭据；Factory `reset()` 同时关闭已有的普通和交换 Provider。重新初始化后须获取新引用，进行中的旧刷新结果不会交付。

令牌结果必须有非空 `access_token`、有限正数秒 `expires_in` 和 Bearer 类型 `token_type`；大小写归一为 `Bearer`。`expires_at` 使用 Unix 秒。省略时，SDK 从目标令牌请求开始计算 `expires_in`，取上游断言的耗时不占用目标令牌寿命。显式传入 `expires_at` 时取两个截止时间的较早值，`null` 无效。交付时再次检查该截止时间。插件直接返回未经校验的令牌时，从调用插件开始计时。

`IDaaSTokenResponse.to_dict()` 将绝对到期时间向下取整为 Unix 整秒。内存交付时使用原始精度。

## 令牌交换

```python
import os

from cloud_idaas.core import IDaaSCredentialProviderFactory, OAuth2Constants

IDaaSCredentialProviderFactory.init()
provider = IDaaSCredentialProviderFactory.get_idaas_token_exchange_credential_provider()
result = provider.get_credential(
    subject_token=os.environ["IDAAS_SUBJECT_TOKEN"],
    subject_token_type=OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
    actor_token=os.environ["IDAAS_ACTOR_TOKEN"],
    actor_token_type="urn:cloud:idaas:params:oauth:token-type:agi:actor-token",
    scope="api.example.com|read",
    audience="api.example.com",
    requested_token_type=OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
)
```

actor 及其类型必须成对提供；不用委托时同时省略。`scope` 缺省使用 Provider 的 scope，`requested_token_type` 缺省仍为 AccessToken 类型。scope 须属于单一受众，显式指定的 `audience` 须与该受众相同。空字符串会被拒绝。交换逐请求执行，返回 `IDaaSTokenResponse`，返回实际授予的 `scope` 和有效期，`issued_token_type` 须为 `urn:ietf:params:oauth:token-type:access_token`。`get_issued_token(..., **options)` 兼容只取令牌字符串的调用。

交换 Provider 使用构建时配置的客户端认证方式。也可直接调用公开 `OAuth2TokenUtil.token_exchange_with_*` 方法传入材料及委托、audience、扩展参数。扩展字段用于未单列的表单参数，不能覆盖显式交换字段或认证字段。参数组合的信任与授权由服务端判断。

`get_credential(..., authentication=...)` 可为单次交换显式选择认证材料，跳过配置的凭据来源。传入 `{"client_secret": secret}`，或同时提供 `client_assertion` 和 `client_assertion_type`；断言类型允许服务端支持的自定义值，例如 EDS 会话令牌类型。断言认证还可附带 `application_federated_credential_name`、`client_x509_certificate`、`x509_cert_chains`。不得同时混用密钥与断言，`client_id` 固定使用 Provider 身份。底层直接调用入口是 `OAuth2TokenUtil.token_exchange_with_authentication(...)`。

交换 Provider 的公开返回注解为实际返回的 `IDaaSTokenResponse`；通过 `get_scope()`、`issued_token_type`、`expires_in`、`expires_at` 读取完整结果。现有取令牌字符串的调用保持兼容。

Basic 的客户端身份及密钥只通过 Authorization 传递，原始 UTF-8 值先连接再 Base64，不进行 URL 预编码。

## 凭据来源

Kubernetes 在每次重新认证时读取当前文件，不按 JWT 的过期声明缓存来源内容。文件选择顺序为显式路径、指定的路径环境变量、默认 ServiceAccount 路径；一旦选中来源，其空值或读取失败直接报错。

AWS EC2 使用 IMDSv2：先 PUT 获取会话令牌，再 GET `/latest/dynamic/instance-identity/rsa2048`。失败不降级为 IMDSv1。实例证明的云签名与信任关系仍由服务端验证。

`PRIVATE_KEY_JWT` 的普通及交换 Provider 默认使用 RS256，自定义断言可用 RS256/384/512。通过工厂配置私钥时，每次签发都读取当前进程中指定的环境变量。PCA 保留 EC 签名支持，要求一张完整 PEM 叶子证书和 1～5 张完整 PEM 中间证书。工厂和 PCA HTTP 请求入口校验证书格式与数量。初始化或检测到签名私钥轮换时，工厂校验私钥与配置的叶子证书是否匹配。服务端负责验证证书信任、有效期和路径。

## HTTP 与 User-Agent

```python
from cloud_idaas.core import HttpClientFactory

# 在初始化之前配置；实现 send(HttpRequest) -> HttpResponse。
HttpClientFactory.set_http_client(my_http_client)
```

普通取令牌、交换与内置实例来源使用公开传输入口；阿里云认证插件继续使用官方 OpenAPI 客户端。替换传输收到的 Core 请求已包含 UA；替换实现负责自身网络行为，返回真实 HTTP 状态与响应体。`HttpClientFactory.reset()` 清除替换及 HTTP 配置；Factory 的身份 reset 不主动清除调用方安装的传输。

Provider 创建时固定传输和 UA；后续 HTTP 配置或替换只影响新建 Provider。令牌及设备授权端点统一要求 HTTPS，跳过证书验证也不允许 HTTP 明文认证；固定的实例元数据链路仍使用平台规定的协议。所有公开 TLS 配置入口只接受布尔值。令牌、HTTP 请求／响应及缓存结果的字符串表示不输出凭据内容。

端点及凭据来源属于可信应用配置，不得从不可信请求直接选取。Core 对替换传输返回的非 2xx 状态同样报错，涵盖令牌、设备授权和内置实例元数据请求。

Core 自动 UA 的标识为 `idaas-python-core-sdk/自身制品版本 Python/<版本> OS(<系统>; <架构>)`。从 `0.0.10b0` 起，下游 SDK（PAM Client、阿里云认证插件及三云 Akless 适配包）直接将自身 `<repo>/<自身制品版本>` 置于 Core 之前作为起始标识，不再附带官方 Tea/AlibabaCloud 前缀。版本读取失败时使用 `unknown`。

hostname 默认使用本机名，`userAgentHostname` 指定别名；`userAgentHostnameEnabled: false` 优先关闭。应用名、应用版本及部署标签未配置时不发送，配置时按 `[A-Za-z0-9._+-]` 清洗（单字段最多 128 字符，完整请求头预算 512 字节，超长逆序裁减）。不通过外部请求探测 hostname；自动获取失败时省略。

`userAgentExtra` 默认追加；`userAgent` 为完整替换。参与同一请求的包装 SDK 可通过 `primary_component=(仓库名, 自身版本)` 与 `user_agent_components` 组合适用组件，同仓同版本去重；仅导入或安装的 SDK 不自动加入，组件不跨共享 Core 取票请求传播。非法覆盖值或显式非法请求头字符记录 `WARN` 日志并回退到默认生成值，不再阻断认证。

## 错误兼容

HTTP 4xx 为 `ClientException`，5xx 为 `ServerException`。异常保留 HTTP 状态、服务端错误码、请求 ID 及可用于排障的错误描述。SDK 会遮蔽诊断中的凭据、令牌等敏感值，请求 ID 可使用服务端自己的格式。默认传输不自动跟随重定向。缓存刷新错误保留在 `CacheException.cause`，因此调用方可沿异常链读取 HTTP 诊断字段。

自定义凭据来源（密钥、签名断言、OIDC 或实例身份证明）应通过 SDK 异常或结构化诊断字段提供错误码、请求 ID 和可公开的错误说明。SDK 净化这些字段后向上传递。对于仅携带任意位置参数的第三方异常，SDK 使用通用凭据来源错误，避免将原始请求或凭据带入异常链。
