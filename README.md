# Agent Harness

[![CI](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)](pyproject.toml)
[![Apache License 2.0](https://img.shields.io/badge/License-Apache--2.0-26735D)](LICENSE)

[English](README.en.md) · [贡献指南](CONTRIBUTING.md) · [安全说明](SECURITY.md)

**支持工具调用与会话恢复的 Python Agent 框架。** 可嵌入应用，也可直接在终端使用。

`Python 3.12`　`asyncio`　`Chat Completions`　`Responses`　`Anthropic Messages`　`MCP`　`SQLite`

[运行实录](#运行实录) · [快速开始](#快速开始) · [核心能力](#核心能力) · [运行架构](#运行架构) · [性能实测](#性能实测) · [Agent 评测](#agent-评测) · [开发文档](#开发文档)

## 运行实录

同一商户重复投递了一笔支付，另一家商户恰好也使用了相同的事件 ID。Agent 通过 MCP 读取批次 `B-1042`，按商户和事件 ID 组合去重，保留了另一家商户的合法付款。

[![Agent Harness 在 Windows Terminal 中核对订单、展示代码差异并运行回归测试](docs/assets/order-audit.gif)](docs/assets/order-audit.gif)

批次净额从 **310 元修正为 181 元**。修复前 6 项测试中有 4 项失败，修复后 **6 项全部通过**。

实录使用 `gpt-6.2-sol`、本地 MCP 服务和合成订单。项目说明预设了去重规则和操作步骤，模型生成工具调用和补丁，脚本负责输入任务并按白名单审批。GIF 缩短了等待时间。

<details>
<summary>查看 6 张终端截图（点击图片放大）</summary>

| MCP 批次读取 | 代码变更审批 |
| --- | --- |
| [![读取批次](docs/assets/orders-mcp-call.png)](docs/assets/orders-mcp-call.png) | [![查看 Diff](docs/assets/orders-diff.png)](docs/assets/orders-diff.png) |
| **回归测试结果** | **上下文预算** |
| [![任务结果](docs/assets/orders-result.png)](docs/assets/orders-result.png) | [![上下文用量](docs/assets/orders-context.png)](docs/assets/orders-context.png) |
| **MCP 工具目录** | **项目记忆（预置示例）** |
| [![MCP 工具](docs/assets/orders-mcp-tools.png)](docs/assets/orders-mcp-tools.png) | [![项目记忆](docs/assets/orders-memory.png)](docs/assets/orders-memory.png) |

</details>

## 快速开始

### 不用模型密钥，先跑一次

在仓库根目录运行这个独立的[工具发现示例](examples/tool_discovery_demo/README.md)。脚本模拟模型决策，Agent Loop 实际执行本地乘法工具。

```sh
python -m pip install -e .
python -X utf8 -m examples.tool_discovery_demo.run_demo
```

[查看三轮请求示意图](docs/assets/tool-discovery.svg)。输出中，`multiply` 在第二轮出现。最后的 `()` 表示没有遗留的临时工具定义。

```text
Turn 1 ['current_unit', 'search_tools']
Turn 2 ['current_unit', 'search_tools', 'multiply']
Turn 3 ['current_unit', 'search_tools', 'multiply']
Result 56088 · after Run ()
```

还可以运行[跨会话记忆示例](examples/memory_demo/README.md)，观察一条项目约束如何在新会话中生效。示例使用临时数据库和模拟模型。

### 连接模型，打开终端

在仓库根目录安装 Textual 界面，然后按[首次配置](docs/usage.md#首次配置)设置模型连接和本地凭据。

```sh
python -m pip install -e ".[tui]"
```

示例默认使用 OpenAI GPT-6.2 Sol 和 Responses。TUI 状态栏显示估算输入、可用预算和占用比例。用 `/context` 查看占用明细。Sol 默认工作窗口 500K，可用输入 475K，估算超过 450K 时尝试自动压缩。详见[预算与配置](docs/context-management.md)和[实测结果](docs/phase15.5.md)。

使用 Anthropic Messages 或兼容端点时，额外运行 `python -m pip install -e ".[anthropic]"`。参照[多供应商配置](examples/providers.toml)设置模型别名，在会话空闲时用 `/model 别名` 切换。切换后可见历史会发给新服务，请先确认数据授权。[协议与实测矩阵](docs/providers.md)区分离线覆盖和真实验证。

切换到要处理的项目目录，再启动 Agent。真实模型请求可能产生费用。

```sh
agent-harness chat --tui
```

试着输入「找到这个项目的测试入口，说明如何运行测试」。默认 `ask` 模式允许直接读取文件，修改文件和执行 Shell 命令前会请求批准。想从只读模式开始，可以追加 `--permission-mode read-only`。

[终端快捷键](docs/tui.md) · [命令行用法](docs/usage.md#日常启动) · [安装与离线测试](docs/usage.md#安装与验证)

## 核心能力

| 任务 | 可以怎么做 |
| --- | --- |
| **控制执行** | 查看文件 Diff 和待执行命令，逐项批准或拒绝。运行中按 F6 补充指导，按 F7 排队下一项任务。 |
| **管理长对话** | 用 `/context` 查看预算，`/compact` 压缩历史。保留当前任务，按完整工具调用批次切分，按需回读原始消息。 |
| **恢复与分支** | 用 `--continue` 恢复会话，`/tree` 查看历史，`/fork` 创建分支。工具结果不确定时先核实外部状态，再修复历史。 |
| **发现工具** | 接入本地函数或 MCP 服务。常用工具直接提供，低频工具可配置为按需发现。搜索结果不会授权同一轮的其他调用。 |
| **复用长期知识** | 用 `/memory` 管理用户与项目记忆。可选的后台提取会核对用户原话、重复内容和冲突。另行授权后才允许自动新增项目知识。 |
| **扩展应用** | 用 Python 扩展注册工具与命令，用 Hook 限制调用或过滤上下文，按需加载 Skill。 |

父 Agent 可将只读任务委派给单层[子 Agent](docs/subagents.md) 并发执行，父 Agent 通过工具等待或取消，按任务树查看用量。运行 `python -X utf8 -m examples.subagents` 体验离线委派。[Phase 18 验收](docs/phase18.md)单列模拟调度与真实模型结果。

多角色任务可以用 [Workflow SDK](docs/orchestration.md) 串行传递证据、并行核查后汇总，或由模型提出委派和交接建议。运行 `python -X utf8 -m examples.multi_agent` 无需密钥即可查看五个离线示例。追加 `--cases E --trace` 可看审核返工的模拟轨迹。参见 [Phase 19 验收](docs/phase19.md)。

需要并行改文件时，宿主可以通过 [Workspace SDK](docs/workspaces.md) 为开发角色指定文件或目录。普通目录可直接并行写入，也可以选择 Git Worktree 隔离提交，在独立工作树集成并测试。子任务默认只读。运行 `python -X utf8 -m examples.workspaces --cases A` 无需 Git 或密钥。去掉 `--cases A` 可演示集成、冲突和一次返工，详见 [Phase 19.5 验收](docs/phase19.5.md)。

**Phase 19.5 是当前项目主要功能开发的最后一个阶段。** [路线图](docs/roadmap.md)保留 Phase 20（Agent Service 与 Web 应用）作为暂缓的可选扩展。下一阶段直接进入 Phase 21 的最终交付与技术复盘。

子 Agent、MCP 服务、长期记忆、后台提取和自动新增默认关闭。启用前请了解 [MCP 的权限边界](docs/mcp.md)和[记忆的数据发送范围](docs/memory.md)。Shell 和可信扩展可使用当前用户的系统权限。

## 运行架构

CLI、Textual 和 Python 应用共用同一个运行时。协议适配器将 Chat Completions、Responses 和 Messages 的流式输出转换成统一消息。每次模型请求都绑定当时可用的工具集合。

```mermaid
flowchart TD
    A["Python SDK · CLI · Textual"] --> B["Agent Runtime"]
    B --> C["Agent Loop"]
    C --> D["上下文预算与工具定义"]
    D --> E["ModelClient · 流式推理"]
    E -->|完整回复| C
    C -->|工具调用| F["ToolExecutor · 校验与审批"]
    F --> G["本地函数 · 扩展 · MCP"]
    G -->|调用结果| C
    C -->|提交历史| H["Session · JSONL"]
    B -.->|运行完成后| I["可选的记忆提取"]
    I -.->|核验证据后新增| J["Memory · SQLite"]
    J -.->|检索与版本复核| D
```

**中断后怎么恢复？** 持久会话会在工具处理器启动前写入开始标记。若进程退出时只有开始标记、没有结果，框架会将执行结果标为不确定，避免自动重放可能已经生效的操作。[查看恢复机制](docs/session-management.md)

### 在 Python 中注册工具

```python
from agent_harness.tools import ToolRegistry, tool


@tool(exposure="deferred")
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


registry = ToolRegistry()
registry.register(multiply)
active_tools = registry.select(["multiply"])
```

`deferred` 让工具经搜索后再向模型提供定义。省略该参数则默认直接提供。参见[注册与执行](examples/tool_execution.py)、[构造 Agent](examples/agent_run.py)和[订阅事件](docs/usage.md#订阅事件与追加输入)。

## 性能实测

| 场景 | 对照结果 | 测量范围 |
| --- | --- | --- |
| [长会话打开](docs/session-management.md#长会话验收) | 127.65 → 6.87 MiB | 10,002 条合成消息，压缩后 2 条有效。统计 Python 分配峰值 |
| [SQLite 记忆写入](docs/benchmarks.md#批量写入) | 50.955 → 4.488 秒 | 10,000 条短记录，每批 100 条，修正同主题冲突查询 |
| [按需工具发现](docs/benchmarks.md#工具发现) | 2,301 → 717 输入 token | 20 个工具，同一任务各跑一次。多一次模型请求，耗时由 3.037 增至 8.310 秒 |

[测量方法与复测命令](docs/benchmarks.md) · [工具检索评估](docs/tool-discovery.md) · [记忆质量评估](examples/memory_demo/README.md)

## Agent 评测

[Phase 17](docs/phase17.md) 引入 BM25F 工具检索和压缩规划。36 次真实 Dev 试验中，100 工具组的目标可见率从 45/64 提高到 50/64，总 Token 增加 20.60%。在 15,000 Token 压力线下，相比旧压缩策略，摘要请求从 31 次降到 17 次，总 Token 减少 20.36%，两组严格成功均为 2/8。

以下为 Phase 16 正式基线，压缩组以完整历史为对照。

独立的 [evals 框架](docs/evaluation.md)使用冻结任务、隔离环境和可恢复的尝试记录。Phase 16 正式执行 444 次 GPT-6.2 Sol / Responses 试验，432 次有效，另有 45 次确定性试验。下表按有效样本计分，Token 变化按同题同次、用量完整的配对计算。

| 实验 | 结果与限制 |
| --- | --- |
| BFCL V4 指定多轮子集 | 30 道题，官方 33/89（37.1%），严格 28/89（31.5%） |
| 工具发现，100 个工具 | 43 对总 Token 减少 64.75%，严格通过 15/44 → 9/44，平均多 4.64 秒 |
| 上下文压缩 | 30 对计入摘要后总 Token 减少 52.31%，平均多 43.82 秒 |
| 跨会话记忆 | 空库关闭 → 自动提取，完整任务通过 3/30 → 13/30（10.0% → 43.3%） |
| 确定性可靠性 | 15 个场景各重复三次，45/45 通过 |

[正式结果与统计口径](docs/phase16.4.md) · [评测集与 BFCL 依赖](docs/evaluation-suites.md) · [Dev 对照与 Minimal Loop](docs/phase16.3.1.md) · [运行、恢复与复算](docs/evaluation-live.md)

安装后可运行以下离线示例，无需密钥或 BFCL。10 个本地任务包含刻意设置的失败样例，输出目录的 `report.md` 提供轨迹入口。模型响应和用量均为模拟数据。

```powershell
python -X utf8 -m evals validate --config examples/eval_demo.json
python -X utf8 -m evals run --config examples/eval_demo.json --mock
```

## 开发文档

| 方向 | 阅读入口 |
| --- | --- |
| 首次使用 | [完整使用指南](docs/usage.md) · [模型配置模板](config.example.toml) · [终端界面](docs/tui.md) |
| 模型 | [协议与供应商](docs/providers.md) · [多模型示例](examples/providers.toml) · [Phase 15 最终验收](docs/phase15-final.md) |
| 运行时 | [架构设计](docs/architecture.md) · [会话管理](docs/session-management.md) · [上下文管理](docs/context-management.md) |
| 工具与记忆 | [MCP](docs/mcp.md) · [工具发现](docs/tool-discovery.md) · [长期记忆](docs/memory.md) |
| 自定义行为 | [Extensions](docs/extensions.md) · [Hooks](docs/hooks.md) · [Skills](docs/skills.md) |
| 参与开发 | [路线图](docs/roadmap.md) · [开发约定](AGENTS.md) · [测试用例](tests/) |

## 许可

本项目采用 [Apache License 2.0](LICENSE)。外部 BFCL 任务与评判代码的来源、使用方式及依赖许可见[第三方材料](THIRD_PARTY.md)。
