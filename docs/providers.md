# 模型协议与供应商兼容矩阵

## 选择连接

示例默认 `gpt-6.2-sol` + Responses。官方端点的 Sol 和 GPT-5.4 mini 由[本地目录](../src/agent_harness/llm/catalog.py)补齐缺省规格。兼容端点即使同名也需要自行声明容量。Sol 工具任务使用 Responses，保留 mini 用于独立的 Chat 兼容性验证。详见[窗口与输出限制](context-management.md)。

请求失败时优先判断上下文溢出，其次按状态码和已知错误标记区分认证、额度、限流、模型、端点、超时和上游故障。未知错误保留通用提示。诊断不回显供应商正文，切换模型仍需用户主动操作。

安装基础包即可使用 OpenAI 两种协议。使用 Messages 时安装 `python -m pip install -e ".[anthropic]"`。在可信的用户配置中合并[示例文件](../examples/providers.toml)需要的条目，保留自己的默认模型。百炼的 `ws-example` 是占位符，须使用控制台的真实业务空间 ID。不要将个人地址或凭据放入仓库。

`providers` 描述可信目标、协议与密钥环境变量名。`models` 描述具体模型及能力。同一供应商可以有多个连接。Messages 的 Base URL 不含末尾的 `/v1/messages`，官方 SDK 会添加这段路径。远端必须是 HTTPS，不接受带账号、查询或片段的 URL。使用进程环境或所选配置旁的 .env。三个适配器禁用自动重定向和环境代理，拒绝 SDK 环境自定义请求头。没有自动路由、重试换厂商或任意请求参数透传。

| 供应商与模型 | 官方接口说明 | 项目配置 | 离线协议或预检 | 真实 API 状态 |
| --- | --- | --- | --- | --- |
| OpenAI gpt-5.4-mini | [Chat Completions](https://developers.openai.com/api/docs/models/gpt-5.4-mini) | mini | 通过 | 五项任务、重开与切换、终态取消通过 |
| OpenAI gpt-5.4-mini | [Responses](https://developers.openai.com/api/docs/guides/reasoning) | mini_responses | 通过 | 五项任务及切换通过，首轮三项失败原因未定 |
| OpenAI gpt-6.2-sol | [Responses](https://developers.openai.com/api/docs/models/gpt-6.2-sol) | sol | 通过 | 切换后工具调用、终态取消、自动和手动压缩、跨进程恢复通过，见[15.5](phase15.5.md) |
| 北京百炼 qwen3.7-flash | [Chat](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions) | qchat | 通过 | 五项任务及切换通过 |
| 北京百炼 qwen3.7-flash | [Messages](https://help.aliyun.com/zh/model-studio/anthropic-api-messages) | qmessages | 通过 | 五项任务、切换与终态取消通过，允许空签名 |
| 北京百炼 qwen3.6-flash | [Chat](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions)、[Messages](https://help.aliyun.com/zh/model-studio/anthropic-api-messages) | 可显式替换 ID | 协议通过 | 验收账户返回免费额度相关 403，未验证生成 |
| Anthropic claude-opus-4-8 | [Messages](https://platform.claude.com/docs/en/about-claude/models/overview) | claude | 通过 | 无对应凭据，尚未验证 |
| DeepSeek deepseek-flash | [Chat](https://api-docs.deepseek.com/guides/thinking_mode/) | deepseek | 通过 | 无对应凭据，尚未验证 |
| DeepSeek deepseek-flash | [Messages](https://api-docs.deepseek.com/guides/anthropic_api) | deepseek_messages | 协议通过 | 无对应凭据，尚未验证 |
| MiniMax MiniMax-M4 | [Messages](https://platform.minimax.io/docs/api-reference/text-anthropic-api) | minimax | 协议通过 | 无对应凭据，尚未验证 |
| 百炼及 MiniMax 的 Responses 接口 | [百炼](https://help.aliyun.com/zh/model-studio/compatibility-with-openai-responses-api)、[MiniMax](https://platform.minimax.io/docs/guides/text-generation) | 无专用示例 | 仅 OpenAI 通用格式 | 具体模型、可选参数及端点未验证 |

离线列指通用协议模拟流、请求序列化和示例预检。官方说明链接供查阅接口约定，未实测的组合均不能据此推断兼容。五项任务指文本流、同轮双工具、两轮依赖、工具错误与首段取消。各模型独立实测范围见[最终验收](phase15-final.md)。部分兼容的范围包括客户端函数工具和文本，供应商托管工具、异步续跑、音视频及完整多模态不支持。百炼 Messages 通过不能证明 Anthropic 官方端点通过。

## 参数与能力

| 字段 | 用途 |
| --- | --- |
| 连接 `stream_usage` | Chat 请求额外的流式用量尾包。Responses 读取终态，Messages 读取开始及后续累计值。 |
| 连接 `chat_thinking_field` | 默认把 thinking 转成布尔 enable_thinking，可改为 thinking 发送带 type 的对象。 |
| 连接 `signed_thinking` | Messages 默认要求 thinking 块有非空签名。兼容服务允许空签名时可显式设为 false，仍按原值保存。 |
| 模型 `supports_tools`、`supports_tool_choice` | 分别控制工具与工具历史、显式选择。支持 auto、none、指定函数和 required。Messages 分别映射 auto、none、tool、any。模型的实际支持范围需单独确认。 |
| 模型 `supports_reasoning`、`thinking` | 显式禁用推理能力会阻止启用思考。Chat 支持 enabled 和 disabled，沿用旧 disable_thinking。Messages 另支持 adaptive。 |
| 模型 `thinking_budget` | Messages 的 enabled 模式要求预算至少 1024 且小于 max_tokens。开启思考时禁用温度和强制调用。新 Claude 型号优先查阅[思考与工具](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/tool-use)，按型号采用 adaptive。 |
| 模型 `reasoning_effort` | Chat 发送 reasoning_effort，Responses 映射 reasoning.effort。未配置时不发送；具体档位由服务决定。 |
| 模型 `context_window`、`max_output_tokens` | 保留原有预算检查。请求 max_tokens 映射为 Chat 的 output_token_field、Responses 的 max_output_tokens、Messages 的 max_tokens。Messages 未显式指定时取 4096、已知输出上限及窗口八分之一中的最小值。 |
| 模型 `reasoning_replay` | auto 仅回放兼容项。never 不保留新私有项，且不发送旧私有项。required 对含调用的助手轮强制要求推理材料，Chat 暴露工具时还要求全部助手历史具备 reasoning_content。 |

## 同一会话切换

CLI 和 TUI 使用 `/model` 查看、`/model mini_responses` 切换。SDK 通过 `session.change_model("qmessages")` 切换持久会话，临时实例使用 `agent.set_model(config.select_model("mini"))`。在 Run 结束、没有待恢复批次时操作。仅改别名不会自动替换密钥或切换协议。

切换后，新的模型会收到可见的对话、工具结果及已获授权的参考材料。发送前须确认目标服务的数据权限。调用 ID 和错误标记按协议转换。损坏的工具输入无法转换成 Messages 的对象时在本地失败。私有数据随 Session 持久化，可能含敏感信息，分享日志前必须检查。

`provider_data` 保存 Responses 有序输出、Chat reasoning_content 或 Messages 的 thinking、redacted_thinking 和原始签名。新记录额外核对摘要，以发现内容、私有项或身份变化。摘要用于本地一致性检测，不能证明供应商签名真实。恢复、Fork、压缩或更改记忆注入后，实际请求前缀变化会阻止旧私有项回放。required 条件无法满足时，请恢复原始配置及前缀，或开始新会话。只使用经过授权的用户消息提取长期记忆。

## 用量和费用

- Chat 和 Responses 报告的输入总数通常已包括缓存命中。读取 cached_tokens 或 prompt_cache_hit_tokens。输出总数不再加上 reasoning_tokens。
- [Messages 的缓存统计](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)把未缓存输入、cache_read_input_tokens、cache_creation_input_tokens 分列。项目将已提供的三部分相加，保留命中和创建明细。按[流式事件](https://platform.claude.com/docs/en/build-with-claude/streaming)合并后续累计值，不逐包相加。
- Usage 未提供的明细保持 None。跨调用合计只在每次都提供该项时给出数值。AgentResult.usage 包含主调用和摘要，main_usage 与 summary_usage 分列。model_attempt_count、model_call_count、http_requests 分别统计尝试、逻辑提交和实际发起的 HTTP 请求（含 SDK 重试）。summary_http_requests 是其中的摘要子集。未接入 HTTP 观察的客户端该值未知。
- 收到并校验完整 StreamDone 后，先记录 Usage 再通知监听器。此时取消仍阻止提交回复。较早取消导致用量缺失时保留未知。
- 后台提取的 ExtractionStats 独立记录调用、HTTP 请求、用量和缺报次数。旧 input_tokens 和 output_tokens 是已知部分累计值，有 missing_usage 时不能视为账单总数。流式取消或网络失败也可能产生费用。
