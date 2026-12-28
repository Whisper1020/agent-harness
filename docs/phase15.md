# Phase 15 多模型协议适配与供应商兼容验收

> 文中 Git 版本号对应整理署名后的等价提交。原始实验快照独立保存，复核时以当时的输入、配置和源码指纹为准。

本文保留 15.1–15.4 的验收口径。后续工作见 [15.5 上下文可靠性](phase15.5.md) 和 [Phase 15 最终验收及 27 项逐项结果](phase15-final.md)。

基线为 `2625727`，开始时 main 工作区干净。Phase 15.1–15.4 在本地连续实现，未提交、未推送。范围限定为文本、客户端工具、推理回放、计量与同一会话内选模。未加入自动路由、故障转移、托管工具、并行执行或 Phase 16 评测。

## 1　实现与文件

| 范围 | 文件和决策 |
| --- | --- |
| 15.1 Messages | `pyproject.toml` 新增可选 anthropic 依赖。`llm/adapters/anthropic_messages.py` 延迟导入 SDK、映射历史、参数与累计用量，按状态机解析流。`llm/client.py` 注册协议。`llm/functions.py` 从最终请求核对工具定义和可执行集合。 |
| 15.2 配置、回放与计量 | `config.py`、`llm/types.py`、`core/messages.py`、`llm/history.py`、`llm/accounting.py`、`llm/adapters/openai_*.py`。复用原协议枚举和模型配置，新增有限字段。通过前缀、身份和内容摘要核对私有数据。保留旧 Session 与旧 Usage 形状。 |
| 15.3 运行边界 | `agent/agent.py`、`agent/loop.py`、`agent/state.py`、`agent/management.py`、`session/agent_session.py`、`memory/extraction.py`。临时 Agent 和持久会话都要在空闲且无未恢复批次时换模。主调用、摘要和辅助请求分别计量。沿用 CLI/TUI 的 Dispatch 入口。 |
| 15.4 验证 | [测试](../tests/test_phase15.py)、[配置回归](../tests/test_model_config.py)、[示例连接](../examples/providers.toml)、[真实脚本](../examples/verify_protocols_live.py)、[兼容矩阵](providers.md)，更新 README、架构、使用指南与路线图。原来把合法的 anthropic-messages 当作未知协议的用例改测错拼值，并增加合法 TOML 和 SDK 缺失断言。 |

源码路径相对 `src/agent_harness/`。完整的数据边界与参数见[架构](architecture.md)和[协议说明](providers.md)。客户端工具调用仍先提交完整助手消息，再由既有执行器验证和审批。模型一次返回多个调用时执行器仍串行运行。

## 2　离线与安装验收

Windows，Conda agent-harness，Python 3.12.16，OpenAI SDK 2.54.0，Anthropic SDK 0.125.0。使用独立的旧版 MCP 解释器执行对应兼容测试。安装时 pip check 发现环境原有 pywinauto 缺少 six，补齐环境依赖，未将其加入项目运行依赖。

| 操作 | 结果 |
| --- | --- |
| 开发前全量 pytest | 1014 通过，148.68 秒 |
| 开发后全量 pytest | 1053 通过，147.41 秒，新增 39 项 |
| 三协议 SDK、工具与跨协议专项 | 86 通过，含在全量内 |
| 无 Anthropic SDK 独立 venv | 模型配置、Chat、Responses 和 Phase 15 专项 94 通过，21 项需 SDK 跳过；缺依赖诊断通过 |
| CLI 与 TUI 单独复测 | 75 通过，含在全量内 |
| 独立 Textual Preview | 12 通过，未手测 Windows Terminal |
| 可编辑安装、导入、pip check、Ruff check 和 format --check | 通过 |

在仓库根目录执行下列命令。全量回归包含 MCP、Direct/Deferred/Hidden、工具审批和拒绝、Skills、Context Compression、记忆检索与自动提取、Steering、Follow-up、取消、恢复与界面测试。各旧功能复用了已有测试，未对每个供应商逐项做真实交叉验证。

```powershell
python -m pip install -e ".[dev,anthropic,tui,mcp]"
python -c "import agent_harness"
python -m pip check
python -m pytest
python -m pytest tests/test_model_stream.py tests/test_openai_responses.py tests/test_exposure_wire.py tests/test_phase15.py
python -m pytest examples/tui_preview/test_preview.py
python -m ruff check .
python -m ruff format --check .
git diff --check
```

## 3　真实 API 验收

仅使用已授权的 OpenAI 官方和北京百炼业务空间，真实 SDK + 临时目录、临时 Session、独立 SQLite、禁止记忆写入。工具只有一个本地合成库存函数。未发送私人会话、真实订单、文件、MCP 目录或长期记忆。每次请求最多 1536 输出 Token，I/O 超时 50 秒，最多 4 轮，SDK 重试为 0。用首次文本增量触发取消，断言取消的回答没有提交。其他场景核对可见增量、答案中的预期值、实际调用 SKU、错误次数和多轮顺序。

| 轮次 | 场景通过 | HTTP 请求 | 已知输入 | 已知输出 |
| --- | ---: | ---: | ---: | ---: |
| 首轮，含 qwen3.6-flash | 12/27 | 37 | 3599 | 341 |
| 最短请求诊断，共 8 次 | 3 次成功 | 8 | 38 | 347 |
| 定向复测，使用 qwen3.7-flash | 22/22 | 39 | 12642 | 2605 |
| 合计，含失败、取消和重复场景 | 不合并通过率 | 84 | 16279 | 3293 |

首轮每个 Chat 场景均成功。OpenAI Responses 的同轮双工具、取消、首次切换三个场景出现 model_error，当时没有记录 HTTP 明细，不能据此断定服务端或协议缺陷。百炼 qwen3.6-flash 两种接口均未生成，独立探测均为 HTTP 403，错误指向免费额度不足。qwen3.5-flash、qwen3.6-plus、qwen-plus 的 Chat 探测也返回相同类别。未改动计费或额度设置。另三个成功探测为 OpenAI Responses 及 qwen3.7-flash 两种协议。验收脚本随后明确改用该型号，增加筛选和脱敏错误类别，运行时不自动换模。

| 已通过的功能组合 | 文本流 | 同轮两调用 | 两轮依赖调用 | 工具错误 | 运行中取消 | 恢复后切换并调用新工具 |
| --- | --- | --- | --- | --- | --- | --- |
| OpenAI Chat gpt-5.4-mini | 通过 | 通过 | 通过 | 通过 | 通过 | 通过 |
| OpenAI Responses gpt-5.4-mini，low | 通过 | 通过 | 通过 | 通过 | 通过 | 通过 |
| OpenAI Responses gpt-6.2-sol | 未单测 | 未单测 | 未单测 | 未单测 | 未单测 | 通过 |
| 百炼 Chat qwen3.7-flash，thinking enabled | 通过 | 通过 | 通过 | 通过 | 通过 | 通过 |
| 百炼 Messages qwen3.7-flash，thinking enabled | 通过 | 通过 | 通过 | 通过 | 通过 | 通过 |

首轮保留 OpenAI Chat 5 项，复测覆盖其余 22 项，合计覆盖 27 个场景。两次运行使用不同的百炼型号。复测实际观察到两条工具调用位于同一助手消息，两个依赖调用分别位于两轮；脚本也输出 batches 便于核查。Responses 和百炼两个接口都曾返回私有推理项。没有依据签名或可见文本推算隐藏 Token。

复测从 Chat 写入合成批次号，关闭后重开同一 Session 并复述，再依次切到同模型 Responses、同连接 Sol、百炼 Chat、百炼 Messages 和原 OpenAI Chat。五次切换都正确返回原批次号与新库存值。压缩后切换、Fork、私有材料隔离和未恢复批次保护由离线测试验证。

计量只累加可获得的完整场景统计和探测返回值，部分中断场景的成功前序调用也可能未计入 Token。未知值不按零收费处理。HTTP 次数含 SDK 发起的失败与取消，不代表收费次数。未核对账单、延迟或吞吐量。

## 4　复现

以下命令会产生实际费用。脚本只读进程环境和用户级 `~/.agent-harness/.env`。使用 OPENAI_API_KEY、DASHSCOPE_API_KEY 和北京控制台复制的 DASHSCOPE_BASE_URL。Base URL 可为北京业务空间主机或两个受支持的接口前缀，无需写入代码。只测一家可选 `--live openai` 或 `--live bailian`。

```powershell
python -X utf8 -m examples.verify_protocols_live --live both
python -X utf8 -m examples.verify_protocols_live --live both --suite responses qchat messages switch
```

第一条运行当前 27 项矩阵，第二条定向复测 22 项。当前脚本选用 qwen3.7-flash，首轮早期型号及手动诊断不自动重复。输出仅有安全状态、指标与配置中的公开模型名。程序退出后临时目录自动删除。

## 5　评审和边界

- 修复了 Chat 重构绕过原请求构造观察点的问题。保留最终投影收窄、强制工具缺失阻断，以及旧的无配置历史转换入口。
- 修复了 Usage 旧字段序列化与部分缺报语义、Responses 把兼容错误误归为通用协议错误的问题。校验推理项身份、终态工具参数、重复块和签名完整性。
- 在真实复测后补强逆序结果按 ID 配对、拒绝服务端间接调用、必需推理项的选模预检及异常计量，最终代码通过全量离线回归。这些边界补强未另行发起付费复跑。
- Anthropic 官方、DeepSeek、MiniMax 缺少凭据。官方签名、各地端点与厂商扩展仍需各自验收。百炼和 MiniMax 的 Responses 扩展未测。真实测试使用 SDK，未手动操作 CLI/TUI。
- 现有上下文估算不精确计算加密项。强制回放模式遇到跨供应商历史、改写或不完整材料可能需要新会话。私有项保存在本地 Session，需按敏感材料保管。
- Phase 16 可以直接沿用可重复的工作区、会话切换、工具轨迹与分项用量。当前验证只判断协议行为，不据此评价模型任务能力或生产可用性。
