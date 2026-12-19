# IDaaS Python Core SDK 架构

公开配置、调用及错误契约以 [README](README_zh.md) 和
[迁移说明](docs/migration-0.0.7b0.md) 为准；依赖和 Python 版本见 `pyproject.toml`。

- Factory 校验并复制身份配置，默认 scope 认证成功后完成初始化。
  scope 按集合归一化；同 scope 的并发创建合并，不同 scope 的网络调用独立。非默认 scope 首次预热失败后，工厂只保留有效的服务端限制和脱敏摘要，按规范化 scope 隔离，到期允许重新创建，重置工厂时清理。
- 普通 Provider 缓存令牌并后台预取。预取失败不提前触发等待边界；
  等待阶段按 STRICT／LENIENT 处理失败，任何策略均不得交付真实过期的令牌。
- 交换 Provider 逐请求认证和交换，不缓存 subject／actor 令牌。
  显式认证材料只用于当前请求，扩展参数不得覆盖身份、认证及交换字段。
- Kubernetes 来源在重新认证时重读文件；AWS EC2 使用 IMDSv2；
  Alibaba Cloud ECS 获取实例证明。来源失败不自动切换到其它认证方式。
- Provider 固定创建时的 HTTP 和 User-Agent 上下文。默认网络客户端验证 TLS、
  禁止自动重定向；替换客户端通过同一入口接受状态检查和请求头处理。
- `User-Agent` 按 `<primary-sdk>/<own-version>[ <dep-sdk>/<dep-version>...] Python/<ver> OS(<os>; <arch>)`
  构造，可选诊断后缀按 `hostname` / `app` / `app-version` / `deployment` 顺序输出；
  对非法配置、元数据或显式请求头做非阻断清洗或回退默认生成值并记录 `WARN`，按逆序裁剪可选字段至
  512 字节上限，并将重复或大小写变体 `User-Agent` 请求头归一化为单个 `User-Agent`。
- `close()` 和 Factory `reset()` 使旧 Provider 停止交付；reset 后进行中的
  创建结果不会进入新一代缓存，等待者会收到关闭错误。

内部模块按配置、凭据来源、HTTP、缓存和 Provider 分工。认证 Builder 配置及
交换表单构造分别集中于内部辅助模块，公开入口维持原有导入位置。

## 错误分类与初始化

HTTP 层按 `error`、`error_code`、`Code`、`code` 取首个非空候选，保留受限标识符或三位错误状态码。OAuth 响应没有合法错误码时回退到状态码字符串。请求 ID 优先取响应体，再检查 `X-IDaaS-Request-Id`、`X-Acs-Request-Id`、`X-Request-Id` 和 `X-Ca-Request-Id`，兼容 `reqpre_` 等前缀。自动 HTTP 异常摘要只使用受限错误码和固定文本，显式 `error_message` 保留清洗后的描述。

HTTP 4xx 映射到 `ClientException`，5xx 映射到 `ServerException`。POP 返回 HTTP 200、顶层 `code=401` 且缺少业务载荷时按 401 处理。令牌和设备授权响应的读体超时保留 `ReadTimeOut` 分类及可用的安全诊断，包括自定义传输延迟读取 2xx 响应体的情况。注入传输收到明确的 401 或 403 时按对应状态拒绝。

`cloud_idaas.core.classify_error` 对异常链做防环检查，最多解包 8 层。按配置错误、限流、令牌拒绝、授权拒绝、参数错误、瞬态故障、其余 4xx、未知错误的顺序首次命中即停止。HTTP 429 优先判为限流，未命中更高优先级语义的 408 和 5xx 才按状态归为瞬态故障。`ErrorClassification` 同时提供 `kind`、`status_code`、`error_code`、`request_id`、`is_throttling` 和 `is_retryable`。

`IDaaSCredentialProviderFactory.init` 和 `init_with_config` 在默认 Scope 预热遇到 `THROTTLING` 或 `TRANSIENT` 时最多重试 3 次。Equal Jitter 基准依次为 500、1000、2000 毫秒，等待取本地退避和合法 `Retry-After` 的较大值，服务端要求超过 5 秒则停止重试。每次睡眠前记录脱敏 WARN。最终失败时回滚工厂并抛错，由宿主决定是否退出。通用 HTTP 层不叠加自动重试。

## 凭据刷新失败退避与高并发续期保活

机器和人员 Provider 在构造时启用缓存退避，三云 Akless STS Provider 也使用这一机制。通用缓存默认行为不变。协调器按同一缓存合并并发刷新，用单调时钟分别记录本地和服务端期限，取较晚者。限流或 HTTP 429、503 的合法单值 `Retry-After` 最多保留 60 秒。凭据源已在冷却中时，依赖它的缓存继承该绝对截止时间。STS 限流重试在单飞内部遵守 Token 冷却，整轮结束仅继承服务端期限，按自身缓存状态决定本地冷却。

| 状态 | 刷新与交付 |
| --- | --- |
| 从未成功写入 | 整轮失败后不设置本地冷却。无有效服务端限制时，下一次调用可以立即重试。 |
| 未过期 | 普通续期失败保留有效缓存，本轮不阻塞重试。预取失败后至 `stale` 前两种模式均可返回有效值。到达 `stale` 后，等待刷新失败或冷却中只有 `LENIENT` 可回退，`STRICT` 报错。 |
| 硬过期 | 首次达到 `expires_at` 时仅清除一次过期前本地期限及计数，保留有效服务端限制。无限制时首个调用立即发起共享刷新，失败后从 1 秒基准开始冷却。重复读取过期值不重置冷却。 |

续期或过期后，按每轮最终失败计一次，本地基准为 1、2、4、8、10 秒，第五次起基准封顶，另加 0–20% 正抖动。冷却内不发请求，无法回退时快速返回脱敏异常。仅提交未过期且不会缩短现有有效期的新凭据，提交时更新 STS 诊断属性并重置冷却。交付前复核有效期和授权状态。通过公开属性切换机器鉴权方式或更换当前方式所用的认证材料时，缓存会结束旧来源的冷却，旧请求的结果不会进入当前缓存。

连续收到尚有效但更早到期的成功响应时，保留原凭据、主动刷新时间点及关联属性。按同样的基准和正抖动单独记录成功次数和单调期限，不睡眠。间隔内两种模式均可交付仍获准的有效缓存。首次跨入 `stale` 可提前尝试一次，判断依据是上一轮启动时的阶段。真实失败、首次硬过期或写入新的等长或更长有效期凭据时重置该计数。更早到期的成功响应会重置连续失败计数。人员会话保留原 AccessToken 时仍须接收轮换后的 RefreshToken。

协调器先完成有效性校验和 Provider 的提交回调，再发布新值。校验或提交失败时不发布候选值。即使完成流程异常退出，协调器也会释放刷新所有权并通知共享等待方。

### Akless STS 短重试

三个适配包通过 `cold_start_throttling_retry=True` 启用短重试。仅冷启动或硬过期遇到限流时，由共享刷新方最多重试 3 次，Equal Jitter 基准为 300、600、1100 毫秒。等待时长取本地退避、内层 Token 剩余冷却与有效服务端剩余等待的最大值。使用内层单调截止时间，重复命中冷却不延长期限。累计睡眠预算 2 秒，每次按计划和实测睡眠的较大值计入。安排下一次等待前，剩余预算不足则停止，不压缩退避。延迟唤醒使累计睡眠达到或超过 2 秒时，不再安排后续等待。只要 3500 毫秒软预算和上下文允许，仍发出已安排的这次重试。

从本轮首次请求起按单调时钟计入网络耗时和实际睡眠。退避前若已耗时加计划等待达到 3500 毫秒，或唤醒后已达到该值，均不再发起重试。该软预算只限制发起新重试，整轮可以更长，在途请求仍按原网络超时执行，返回的有效结果仍可提交。共享刷新等待沿用各路径的 `shared_refresh_wait`，三云适配包默认未设该等待上限。等待方单独超时不取消共享刷新。

### HUMAN 人员会话与目标授权

人员登录会话持有人员 AccessToken 和 RefreshToken，目标 AccessToken 按登录、应用和 Scope 隔离。联邦请求沿用 `client_credentials`，`client_assertion` 传人员 AccessToken，`id-token-bearer` 为历史名称。

- 主备切换、限流、超时等普通失败保留两层有效缓存。仅凭 401/403 或 `AUTH_DENIED` 不能判定会话或授权失效。
- 当前实现对目标联邦请求的 `403 application_disabled` 停止交付该应用的旧令牌，对 `404 scope_not_found` 仅停用该应用对应 Scope 的旧令牌。两种限制均优先于 `LENIENT` 回退，保留人员会话及其他授权。
- 人员刷新收到 `invalid_grant` 时先尝试恢复同一次登录已轮换的凭据。仅在确认会话失效且无法恢复时停用该登录和全部关联令牌并要求重新认证。同一进程内按会话身份和 `sessionId` 共享失效标记，提交与交付均检查标记。持久化失效在目录锁下仅删除被拒绝的原快照。关闭单个 Provider 不会注销同一登录的其他 Provider。

两种模式都保留持久化会话的原到期时间，首次恢复后的续期失败沿用运行期冷却和交付规则。持久化会话在回退交接时到期，缓存会拒绝交付，同时沿用上游重试截止时间。同登录轮换后若新人员 AccessToken 的有效期更短，则保留原有效 AccessToken 和原到期时间，连同新 RefreshToken 一起写回缓存。

测试使用虚假凭据、可控时间和替换传输。发布检查见
[RELEASING](docs/RELEASING.md)，贡献与安全报告见
[CONTRIBUTING](CONTRIBUTING.md) 和 [SECURITY](SECURITY.md)。
