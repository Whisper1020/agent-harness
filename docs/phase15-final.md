# Phase 15 最终验收 · 多模型协议与供应商兼容

> 文中 Git 版本号对应整理署名后的等价提交。原始实验快照独立保存，复核时以当时的输入、配置和源码指纹为准。

**Phase 15.1–15.6 已完成本地验收，开发范围冻结。** 正式测试 1,080 项通过。OpenAI 与北京百炼在同一轮完成 27 个合成场景，另有 3 项终态取消实测。通过范围限于列明的模型、端点与任务。

## 1　交付与可复查证据

| 阶段 | 主要成果 | 证据 |
| --- | --- | --- |
| 15.1 | Messages 异步流、文本与工具块、结果回填，SDK 可选 | [适配器](../src/agent_harness/llm/adapters/anthropic_messages.py) |
| 15.2 | 推理私有项、签名、前缀校验及用量 | [历史转换](../src/agent_harness/llm/history.py) · [计量](../src/agent_harness/llm/accounting.py) |
| 15.3 | 会话重开、Fork、跨协议切换和预检 | [Session](../src/agent_harness/session/agent_session.py) · [三协议组合测试](../tests/test_phase15.py#L383) |
| 15.4 | 可复跑的供应商矩阵、失败与定向复测 | [历史记录](phase15.md) · [兼容矩阵](providers.md) |
| 15.5 | Sol Responses 默认配置、模型目录、上下文预算与状态栏 | [预算规则](context-management.md) · [压缩与恢复实测](phase15.5.md) |
| 15.6 | 跨模块集成、终态取消计量、双工具判定及最终复测 | [专项测试](../tests/test_phase156.py) · [真实验收脚本](../examples/verify_protocols_live.py) |

Sol 工作窗口 500K，默认可用输入 475K，估算超过 450K 时尝试压缩。显式请求上限会收紧预算。Chat 工具兼容性对照保留 GPT-5.4 mini。用户配置、旧会话、历史验收记录均保持原样。

## 2　收尾评审与修正

**终态已到达时取消会漏记用量。** 在三种协议的 `StreamDoneEvent` 监听器中立即取消，修正前能观察到服务商 Usage，最终 AgentResult 却丢失该值。[Agent Loop](../src/agent_harness/agent/loop.py#L294) 现在先完成终态校验、幂等确认请求并记录用量，再通知观察者。取消仍然生效，未提交的助手消息不会进入历史。三种协议的[回归用例](../tests/test_phase156.py#L294)修正前全部复现，修正后通过。首段取消未收到完整用量时仍保留未知。

**双工具验收可能误判。** 旧检查只比对 SKU 集合、错误数和答案，分两轮各调用一次也会通过。用模拟流复现后，[脚本](../examples/verify_protocols_live.py)增加工具批次必须为 `[2]` 的约束。[反例](../tests/test_phase156.py#L241)要求 `[1, 1]` 即使答案正确也失败。核对原始记录后确认历史通过项均为 `[2]`，原结论保留。批次描述模型同轮发起调用，工具执行仍按现有调度规则进行。

### 推理与跨模块覆盖

以下为 SDK 模拟传输的离线测试。涉及 Session、SQLite、权限代理和本地 MCP 时使用实际项目实现。

| 路径 | 断言与证据 |
| --- | --- |
| Thinking、签名分片、遮蔽块 | [Messages](../tests/test_phase15.py#L224) 回填保留顺序和配对，签名缺失按配置拒绝或放行。[完整性检查](../tests/test_phase15.py#L535)覆盖兼容端点差异。 |
| Session、Fork、切换与摘要 | [三协议连续切换](../tests/test_phase15.py#L383)验证原服务恢复签名，跨服务不转发私有项。另测 [Chat 重开与压缩](../tests/test_phase156.py#L461)和[有效前缀变化后的成本](../tests/test_phase155.py#L128)。 |
| Discovery、MCP 与 Permission | [真实本地 stdio 服务](../tests/test_phase156.py#L61)先发现再调用，拒绝不执行，批准只执行一次。审批中取消后旧决定失效，重开恢复未执行的调用，工具不滞留下一 Run。 |
| Memory | [完整链路](../tests/test_phase156.py#L152)在临时数据库中从用户证据自动提取，核对原消息身份、无工具及私有块过滤，新会话检索注入，删除后不再发送。 |
| 自动压缩 | [成功与服务失败](../tests/test_phase156.py#L375)验证过滤摘要材料、按主模型校验、费用拆分。失败且仍在硬预算内时可沿用原历史。 |
| 取消与追加输入 | [流式取消、Steering、Follow-up](../tests/test_phase156.py#L206)核对流关闭、草稿不入历史、后续任务时序和继续运行。 |

### Usage 统计口径

- Chat 和 Responses 采用服务商给出的输入和输出总量。缓存读取和推理明细不得再叠加。Chat 兼容 `prompt_cache_hit_tokens`。
- Messages 的输入为未缓存输入加已报缓存读取、缓存创建。流式累计值按字段更新。离线样例每次输入 3 + 11 + 7 = 21，两次合计 42，缓存读 22、写 14。百炼真实样本没有验证非零缓存创建。
- Run 合计包含主调用及摘要，分别提供 `main_usage` 和 `summary_usage`。某字段有任一调用缺报，该项合计未知。全未报可以是 None，部分调用有报告但所有合计字段都不完整时可以是空 Usage。已有的逐条消息仍保留各自数据。[三协议第二次请求失败](../tests/test_phase156.py#L336)覆盖这一边界。
- 请求尝试、逻辑提交和 HTTP 发起次数分列。SDK 重试可以增加 HTTP 次数。实际计费需以供应商账单为准。
- Memory 提取与整合在 [ExtractionStats](../src/agent_harness/memory/extraction.py#L239) 单独累计已知输入输出，失败或缺报会增加 `missing_usage`，缺失的明细保持未知。[辅助请求异常测试](../tests/test_phase156.py#L425)覆盖成功提取、整合失败和后续缺报。

## 3　真实 API 逐项验收

每项按模型别名和场景匹配原始 JSONL，不将重复场景累计为新增能力。mini 为 GPT-5.4 mini，Sol 为 GPT-6.2 Sol。百炼首轮使用 qwen3.6-flash，定向复测与 15.6 使用 qwen3.7-flash。“—”表示该轮未重跑。请求数及输入、输出 Token 仅对应 15.6 的同轮矩阵。

| 序号 | 模型与协议 | 场景 | 首轮 | 定向复测 | 15.6 | HTTP | 输入 / 输出 |
| ---: | --- | --- | --- | --- | --- | ---: | ---: |
| 1 | OpenAI Chat mini | 文本流 | 通过 | — | 通过 | 1 | 149 / 6 |
| 2 | OpenAI Chat mini | 同轮双工具 | 通过 | — | 通过 | 2 | 384 / 49 |
| 3 | OpenAI Chat mini | 两轮依赖 | 通过 | — | 通过 | 3 | 603 / 36 |
| 4 | OpenAI Chat mini | 工具报错 | 通过 | — | 通过 | 2 | 348 / 21 |
| 5 | OpenAI Chat mini | 首段取消 | 通过 | — | 通过 | 1 | 未知 |
| 6 | OpenAI Responses mini | 文本流 | 通过 | 通过 | 通过 | 1 | 67 / 17 |
| 7 | OpenAI Responses mini | 同轮双工具 | 失败 | 通过 | 通过 | 2 | 260 / 104 |
| 8 | OpenAI Responses mini | 两轮依赖 | 通过 | 通过 | 通过 | 3 | 465 / 112 |
| 9 | OpenAI Responses mini | 工具报错 | 通过 | 通过 | 通过 | 2 | 196 / 48 |
| 10 | OpenAI Responses mini | 首段取消 | 失败 | 通过 | 通过 | 1 | 未知 |
| 11 | 百炼 Chat | 文本流 | 失败 | 通过 | 通过 | 1 | 305 / 39 |
| 12 | 百炼 Chat | 同轮双工具 | 失败 | 通过 | 通过 | 2 | 786 / 199 |
| 13 | 百炼 Chat | 两轮依赖 | 失败 | 通过 | 通过 | 3 | 1596 / 394 |
| 14 | 百炼 Chat | 工具报错 | 失败 | 通过 | 通过 | 2 | 765 / 155 |
| 15 | 百炼 Chat | 首段取消 | 失败 | 通过 | 通过 | 1 | 未知 |
| 16 | 百炼 Messages | 文本流 | 失败 | 通过 | 通过 | 1 | 305 / 72 |
| 17 | 百炼 Messages | 同轮双工具 | 失败 | 通过 | 通过 | 2 | 844 / 268 |
| 18 | 百炼 Messages | 两轮依赖 | 失败 | 通过 | 通过 | 3 | 1382 / 248 |
| 19 | 百炼 Messages | 工具报错 | 失败 | 通过 | 通过 | 2 | 723 / 134 |
| 20 | 百炼 Messages | 首段取消 | 失败 | 通过 | 通过 | 1 | 未知 |
| 21 | OpenAI Chat mini | 写入批次号 | 通过 | 通过 | 通过 | 1 | 156 / 6 |
| 22 | OpenAI Chat mini | 重开会话 | 通过 | 通过 | 通过 | 1 | 177 / 6 |
| 23 | OpenAI Responses mini | 切换后调用 | 失败 | 通过 | 通过 | 2 | 332 / 68 |
| 24 | OpenAI Responses Sol | 切换后调用 | 通过 | 通过 | 通过 | 2 | 422 / 26 |
| 25 | 百炼 Chat | 切换后调用 | 失败 | 通过 | 通过 | 2 | 1238 / 206 |
| 26 | 百炼 Messages | 切换后调用 | 失败 | 通过 | 通过 | 2 | 1353 / 37 |
| 27 | OpenAI Chat mini | 切换后调用 | 通过 | 通过 | 通过 | 2 | 973 / 24 |

1–20 分别验证四种配置下的流式文本、同一助手消息的两个调用、依赖前一步结果的两轮调用、工具报错及首段取消。21–27 在同一会话保存合成批次号，重开后核对，再逐次切换模型并核对批次号与工具返回值。Sol 在这张表中只占切换项，其他 Sol 验收分开记录。

**首次失败的处理。** 首轮 OpenAI Responses 的双工具、取消和切换返回 model_error，缺少当时的 HTTP 细节，具体根因未确定。后续脚本增加脱敏错误类别和状态记录，定向复测及本轮均通过。百炼两个协议的 12 项失败对应 qwen3.6-flash，独立探测两者均为免费额度相关 HTTP 403。qwen3.5-flash、qwen3.6-plus、qwen-plus 的 Chat 探测同类失败。改用通过探测的 qwen3.7-flash 后重新验收，未更改计费配置，未将原型号标记为通过。此次两个代码修正都没有被认定为首轮故障的根因。

**时间顺序与范围。** 15.6 的整轮矩阵使用收紧后的双工具判定，启动时尚未修改终态取消计量。矩阵中的取消均在首次文本增量触发。计量修正后单独用以下三个真实请求，在收到完整 StreamDoneEvent 时立即取消。均验证用量与事件一致、只有用户消息入历史、无需恢复、仅一次 HTTP 请求。此边界使用独立临时会话和合成短文本，离线复现见同名回归测试。

| 协议 | 模型 | 输入 / 输出 | 结果 |
| --- | --- | ---: | --- |
| Chat Completions | GPT-5.4 mini | 150 / 6 | 通过 |
| Responses | GPT-6.2 Sol | 68 / 7 | 通过 |
| 百炼 Messages | qwen3.7-flash | 307 / 136 | 通过 |

| 验收批次 | 结果 | HTTP | 已知输入 | 已知输出 |
| --- | --- | ---: | ---: | ---: |
| 15.4 首轮 | 12/27 | 37 | 3,599 | 341 |
| 独立诊断 | 3 次生成成功，5 次 403 | 8 | 38 | 347 |
| 15.4 定向复测 | 22/22 | 39 | 12,642 | 2,605 |
| 15.5 Sol | 自动压缩、恢复、手动压缩通过 | 6 | 4,012 | 271 |
| 15.6 同轮矩阵 | 27/27 | 48 | 13,829 | 2,275 |
| 15.6 终态取消 | 3/3 | 3 | 525 | 149 |
| **仅 15.6 合计** | **两组分计** | **51** | **14,354** | **2,424** |

15.6 有 4 个首段取消请求没有返回完整 Usage，合计只列已知值。未使用推理文本长度、缓存明细或估算值补缺。真实矩阵仅发送合成任务，使用临时会话、隔离存储与本地库存函数。每 Run 最多 4 轮，每请求输出上限 1,536，超时 50 秒，关闭 SDK 重试。真实模型能力与离线集成的验证范围分列。

## 4　最终回归与限制

Windows，Conda agent-harness，Python 3.12.16，openai 2.54.0，anthropic 0.125.0，mcp 2.3.0，httpx 0.29.0。基于本地 `2625727` 后的 Phase 15 工作区。测试集有重叠，分别报告。

| 检查 | 结果 |
| --- | --- |
| 正式测试演进 | 15.1 前 1,014 → 15.4 后 1,053 → 15.6 前复跑 1,066 → 15.6 后 1,080 通过，最终 137.54 秒 |
| 三协议与工具专项 | 113 通过，包含 15.6 新增的 14 项 |
| 独立无 Anthropic SDK 环境 | 模型配置、Chat、Responses 及 15 系列专项 113 通过，29 次预期跳过 |
| 独立 Textual Preview | 12 通过 |
| Ruff、pip check、Git diff --check | 通过 |

正式回归使用 `python -X utf8 -m pytest -q --tb=short`。三协议专项选取 tests 下 test_phase15、test_phase155、test_phase156、test_model_stream、test_openai_responses 和 test_exposure_wire 六个文件。无 Anthropic SDK 专项以 test_model_config 替换 test_exposure_wire。Preview 独立运行 `python -m pytest examples/tui_preview/test_preview.py`。付费矩阵由 `python -X utf8 -m examples.verify_protocols_live --live both` 启动，连接要求见[首次验收](phase15.md)。

**保留的限制**

- Anthropic 官方、DeepSeek 和 MiniMax 未接入真实 API。百炼 Messages 使用允许空签名的兼容配置，无法证明 Anthropic 官方签名可用。百炼与 MiniMax 的 Responses 扩展未验证。官方链接用于说明协议，通用 SDK 模拟结果和供应商实测分列。
- MCP 审批、长期记忆、追加输入等组合使用模拟模型和本地组件。没有向真实模型提供私人历史、MCP 服务目录或真实长期记忆。没有对所有供应商执行组合实测或手工终端验收。
- 私有项保留在本地 Session。严格回放要求可能阻止不兼容的模型切换。容量估算不解密推理项。15.5 合成短样本输入估算约为实际的 1.91 倍，不能据此推算日常误差。大窗口边界仅离线验证。
- 不涵盖托管工具、全多模态、自动路由、延迟吞吐基准及生产稳定性。Phase 16 未启动。
