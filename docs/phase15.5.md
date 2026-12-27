# Phase 15.5 模型规格与上下文可靠性验收

本次在 [Phase 15.1–15.4](phase15.md) 工作区上继续开发。保留 Chat Completions、Responses 和 Messages 三种协议，未加入自动路由。没有改写认证配置、迁移旧会话或提交 Git。

## 默认模型与窗口

主示例使用 `gpt-6.2-sol` 和 OpenAI Responses。旧的 4o 运行入口已迁移，历史验收数据保留原模型名称。涉及 Chat 工具调用的独立对照使用 GPT-5.4 mini。项目本机用户级默认配置经加载确认已是 Sol Responses，自动压缩开启，无需修改。

[Codex 模型目录](https://github.com/openai/codex/blob/main/codex-rs/models-manager/models.json#L322-L356)与本机 Codex 模型缓存一致。Sol 默认工作窗口 500,000，目录中的最大可配置窗口 872,000。按照 [Codex 有效比例](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/openai_models.rs#L380-L384)和[预算公式](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/openai_models.rs#L582-L603)，默认可用输入 475,000，超过 450,000 尝试自动压缩。[模型 API](https://developers.openai.com/api/docs/models/gpt-6.2-sol) 的最大输入 922,000 与最大输出 128,000 单独建模。仅对齐默认值，项目沿用自己的估算、历史保护和压缩流程。

## 代码与行为

- [模型目录](../src/agent_harness/llm/catalog.py)匹配官方端点、协议及 ID，只补齐缺失的规格。模型选择和切换执行预检。旧别名指向变化仍需显式指定模型。
- [预算](../src/agent_harness/agent/management.py)合并工作窗口、预留、输入上限及安全余量。[协议估算](../src/agent_harness/llm/estimation.py)复用请求投影，工具定义比较本地成本和协议成本，计入允许回放的明文推理。签名、密文和遮蔽项只计数量。历史或模型变化导致私有数据不再回放时，其成本同步移除。
- [运行时](../src/agent_harness/agent/agent.py)支持可信的 `[defaults.context].summary_model` 别名，缺省跟随主模型。只有经应用过滤的摘要材料可以送入指定服务。摘要请求不携带工具，按摘要模型校验容量，提交前按主模型重新检查。
- [TUI](../src/agent_harness/tui/app.py)显示可用输入占比，窄屏精简。CLI 和 TUI 的 `/context` 区分当前估算与上次 Run 调用的累计用量。空闲预览不触发自定义投影，不预取未来任务的记忆。
- [错误处理](../src/agent_harness/llm/errors.py)按固定提示区分额度、速率、模型、端点、认证、超时和服务异常。供应商未给出明确原因时仍可能只有通用诊断。详见[配置](context-management.md)及[三协议矩阵](providers.md)。

## 离线验收

使用 Python 3.12.16，Conda 环境 agent-harness。[专项测试](../tests/test_phase155.py)新增 13 项。原有测试继续保留。测试结果分开报告，不累加重叠集。

| 检查 | 结果 |
| --- | --- |
| 15.4 全量基线 | 1,053 通过 |
| 最终 python -m pytest -q | 1,066 通过，148.69 秒 |
| 独立 Preview | 12 通过 |
| 无 Anthropic SDK 的独立环境 | 模型配置、Chat、Responses、Phase 15 和 15.5 专项 106 通过，22 项依赖 SDK 跳过 |
| Ruff 检查、格式和 pip check | 全部通过 |
| Textual Pilot | 切换、任务后刷新、压缩及详情通过。使用本机配置和空历史复核 80、120 列。未手测 Windows Terminal |

长文本边界使用脚本客户端和真实预算代码。约 448K 估算输入正常运行，追加约 3K 后触发一次摘要。单条受保护任务超过 475K 时本地拒绝，主模型与摘要均无请求。仅知道输入上限时也能拦截超限。未向 API 发送接近 500K 的真实请求。

## 真实 Sol 验收

运行 `python -X utf8 -m examples.context_acceptance`。使用[隔离脚本](../examples/context_acceptance.py)、合成标识和带填充的本地乘法工具。为控制成本将测试工作窗口临时设为 8,000，主动线设为初始估算加 220。主请求输出上限 700，摘要 500，超时 45 秒，关闭 SDK 重试。每行对应一次完成的 Responses 请求。实测来自返回的 Usage。

| 请求 | 本地输入估算 | 实际输入 | 实际输出 |
| --- | ---: | ---: | ---: |
| 首轮调用工具 | 1,317 | 828 | 21 |
| 第二轮前自动摘要 | 1,323 | 854 | 114 |
| 压缩后回答 | 1,549 | 635 | 20 |
| 新进程恢复后回答 | 1,671 | 675 | 9 |
| 独立会话手动摘要 | 1,280 | 837 | 98 |
| 手动压缩后回答 | 542 | 183 | 9 |
| 合计 | 7,682 | 4,012 | 271 |

工具只执行一次，结果与标识正确。两次摘要后和跨进程恢复后均找回标识。估算总和约为实际输入的 1.91 倍，样本含大量重复填充和工具包装，不能按这个比例校准其他任务。状态栏的估算可能提前触发压缩，费用应参考服务商计量。没有新增百炼及其他供应商实测，沿用之前的验证范围。

## 复核记录

修复旧验收脚本的 digest 导入，增加示例导入回归。避免空闲刷新执行应用自定义转换。按行组织预算字段，减少阈值与数字分离。针对同名代理端点、历史前缀变化、摘要模型容量不足及错误响应含私密标记增加检查。后续可按自然语言、代码与工具密集任务分别检验估算误差。
