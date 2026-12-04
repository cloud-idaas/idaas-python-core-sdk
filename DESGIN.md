# IDaaS Python Core SDK 架构

公开配置、调用及错误契约以 [README](README_zh.md) 和
[迁移说明](docs/migration-0.0.7b0.md) 为准；依赖和 Python 版本见 `pyproject.toml`。

- Factory 校验并复制身份配置，默认 scope 认证成功后完成初始化。
  scope 按集合归一化；同 scope 的并发创建合并，不同 scope 的网络调用独立。
- 普通 Provider 缓存令牌并后台预取。预取失败不提前触发等待边界；
  等待阶段按 STRICT／LENIENT 处理失败，任何策略均不得交付真实过期的令牌。
- 交换 Provider 逐请求认证和交换，不缓存 subject／actor 令牌。
  显式认证材料只用于当前请求，扩展参数不得覆盖身份、认证及交换字段。
- Kubernetes 来源在重新认证时重读文件；AWS EC2 使用 IMDSv2；
  Alibaba Cloud ECS 获取实例证明。来源失败不自动切换到其它认证方式。
- Provider 固定创建时的 HTTP 和 User-Agent 上下文。默认网络客户端验证 TLS、
  禁止自动重定向；替换客户端通过同一入口接受状态检查和请求头处理。
- `close()` 和 Factory `reset()` 使旧 Provider 停止交付；reset 后进行中的
  创建结果不会进入新一代缓存，等待者会收到关闭错误。

内部模块按配置、凭据来源、HTTP、缓存和 Provider 分工。认证 Builder 配置及
交换表单构造分别集中于内部辅助模块，公开入口维持原有导入位置。

测试使用虚假凭据、可控时间和替换传输。发布检查见
[RELEASING](docs/RELEASING.md)，贡献与安全报告见
[CONTRIBUTING](CONTRIBUTING.md) 和 [SECURITY](SECURITY.md)。
