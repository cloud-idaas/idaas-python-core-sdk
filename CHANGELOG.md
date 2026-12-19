# Changelog

## 0.0.10b0

- Honor the original `Retry-After` deadline across failed provider creation for the same non-default scope.
- Account for the remaining token cooldown when scheduling throttled STS retries within the existing budgets.

- Space out refresh attempts when a successful response expires earlier than the current credential. Release all waiting callers even when validation or commit fails.
- For throttled STS requests without valid credentials, a delayed wake-up consumes future backoff time but preserves the scheduled retry within the 3500 ms soft budget and existing deadlines.
- Preserve validated service codes and request IDs, including `X-IDaaS-Request-Id`. A POP 200 response with `code=401` and no token payload now raises a 401 `ClientException`.
- **Migration** — Replace checks for fallback strings such as `"400"` with `status_code` or the HTTP exception type. Use `classify_error`, `is_throttling_error` and `is_retryable_error` for retry decisions across wrapped errors.
- Allow up to three retries for transient or throttled default-scope warmup. Account for backoff and network time at startup. Avoid automatic retries in custom HTTP clients.
- Keep usable tokens after ordinary renewal failures, including HTTP 401/403. Only `LENIENT` can fall back after a failed synchronous refresh at the stale threshold. Neither mode returns expired tokens.
- Limit HUMAN authorization failures to the affected application or scope. Recover rotated credentials from the same login before requiring authentication again.
- Enable bounded throttling retries for participating Akless STS providers on first fetch or after expiry. The 3500 ms budget only limits the start of new retries.

- Ignore malformed JSON types in User-Agent settings without relaxing TLS or timeout validation.
- Restore HTTP client imports on Python versions that evaluate type annotations eagerly.

- Standardize User-Agent with the initiating SDK first, independent package versions, runtime and OS details, and a 512-byte header budget.
- Sanitize diagnostic labels and fall back safely for invalid overrides; keep shared Core token requests isolated from downstream components.

## 0.0.9b0

- Back off failed credential refreshes using a monotonic clock and eligible Retry-After hints.
- Keep explicit authorization failures and invalid sources from restoring old credentials. Isolate refreshes when the machine authentication method or its active source changes.
- Preserve safe read-timeout and TLS diagnostics, and retain expiration diagnostics after discarding a rejected credential.
- Keep warnings when required refreshes cannot deliver credentials.

## 0.0.8b0

### Added

- Configure HTTPS proxy routing from the client configuration file, with fallback to `IDAAS_USE_HTTPS_PROXY` and `HTTPS_PROXY` when the file does not enable the proxy. Use lowercase aliases with a warning when the corresponding uppercase variables are absent.
- Remove configurable proxy bypass lists. Instance metadata continues to use direct connections.
- Let SDK adapters reuse the active HTTPS proxy settings for their own HTTP clients.

- Share pure endpoint and cloud STS validation through `CloudCredentialUtil`, with complete credential and optional raw-response validation paths.
- Bind optional hard expiration to each `RefreshResult` while preserving the existing three-argument constructor and unbounded cache behavior.
- Expose Token response `scope` and optional machine-provider clocks and caller-owned HTTP transports for non-plugin Token requests.
- Validate PCA intermediate certificate chains and RSA algorithms for private-key JWT assertions before sending requests.

### Fixed

- Report DNS failures as `DnsResolutionError`, refused connections as `ConnectionRefused`, other direct connection failures as `ConnectError`, and proxy connection failures as `ProxyConnectError`. Keep `ConnectTimeOut` for direct connection timeouts.
- Classify TLS and non-connection proxy failures as `TlsError` and `ProxyError`, preserving fixed messages and detached safe causes through credential caches without retrying TLS or CONNECT negotiation failures.

- Preserve classified connection, read-timeout and HTTP failures through cache exceptions with detached, safe cause chains.

- Refuse hard-expired cache entries after lock timeout and at the public return boundary; preserve valid cache entries when prefetch fails.
- Validate exchanged token responses by requested token type and calculate token lifetime from request start and the earliest supplied deadline.
- Hide token values in credential representations and discard sensitive transport causes and contexts from HTTP exceptions.
- Align formatting checks with the project 120-column setting, require coverage before publishing, and exclude OpenSpec and development materials from distributions.
- Distinguish missing `expires_at` from explicit invalid false/zero/empty/null values while preserving the public model default.
- Remove the duplicate Basic client ID form field and reject empty ECS metadata, invalid OIDC sources, and malformed or expired Token responses.
- Refresh within the prefetch window, keep jitter inside the stated stale deadline, and prevent public providers from returning expired Tokens.
- Distinguish HTTP connection and read timeouts and avoid misleading initialization-success logs when file-based prewarming fails.

### Compatibility

- Stricter input and Token response validation can reject inputs previously accepted by the beta SDK.
- Existing constructor arguments remain valid. Optional clocks use production time when omitted; closing a provider does not close its injected HTTP client.
- Existing scope requirements and object/file initialization timing remain unchanged.

# 0.0.7b0（候选）

- 人员联邦支持设备授权、交互提示回调和私有会话缓存。刷新令牌轮换时可恢复写盘，并保护其他进程更新的会话。
- 文件和对象初始化都会获取默认 scope 的首个令牌。scope 须显式指定；同一组权限共享 Provider，工厂重置后须重新获取 Provider。
- 新增 `failureMode`，支持 `STRICT` 和默认的 `LENIENT`，兼容旧配置字段。目标令牌按自身请求时间计算有效期，人员联邦收到目标端点明确的身份或授权拒绝时清除该目标令牌。
- 令牌交换支持单次指定 scope、audience、actor、认证材料和扩展字段。返回值包含实际授予的 scope、令牌类型和有效期。
- 支持进程内签名私钥轮换，修正了 PKCS#1 PEM 格式 RSA 私钥的加载。`PRIVATE_KEY_JWT` 支持 RS256、RS384、RS512，默认 RS256。PCA 校验叶子证书与私钥匹配，并接受 1～5 张中间证书。
- AWS EC2 使用 IMDSv2 获取实例证明，Kubernetes 在重新认证时重读 ServiceAccount 令牌文件。Basic 认证通过 Authorization 请求头传送客户端身份及密钥。
- 客户端支持自定义 HTTP 传输和 User-Agent。认证端点要求 HTTPS。HTTP 异常保留可用的错误码、请求 ID 和经脱敏的错误说明。

升级与回滚步骤见[迁移说明](docs/migration-0.0.7b0.md)。
