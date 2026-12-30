# Agent Harness

[![CI](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)](pyproject.toml)
[![Apache License 2.0](https://img.shields.io/badge/License-Apache--2.0-26735D)](LICENSE)

[English](README.en.md) · [贡献指南](CONTRIBUTING.md) · [安全说明](SECURITY.md)

**面向多轮工具调用、长程任务及多智能体协作的通用 Python Agent Harness。** 应用可以直接嵌入 SDK，也可以从 CLI 或 Textual TUI 启动。三种入口共用自研异步循环，核心运行机制不依赖 LangChain 或 LangGraph。

[运行实录](#运行实录) · [核心能力](#核心能力) · [架构](#架构) · [快速开始](#快速开始) · [离线示例](#离线示例) · [性能与评测](#性能与评测) · [文档](docs/README.md) · [限制](#限制)

## 运行实录

同一商户重复投递了一笔支付，另一家商户恰好也使用了相同的事件 ID。Agent 通过 MCP 读取批次 `B-1042`，按商户和事件 ID 组合去重，保留了另一家商户的合法付款。

[![Agent Harness 在 Windows Terminal 中核对订单、展示代码差异并运行回归测试](docs/assets/order-audit.gif)](docs/assets/order-audit.gif)

批次净额从 **310 元修正为 181 元**。修复前 6 项测试中有 4 项失败，修复后 **6 项全部通过**。

实录使用 `gpt-6.2-sol`、本地 MCP 服务和临时项目中的合成订单。项目说明预设了去重规则和操作步骤，模型生成工具调用和补丁，脚本负责输入任务并按白名单审批。GIF 缩短了等待时间。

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

## 核心能力

| 方向 | 机制 |
| --- | --- |
| **Agent Runtime** | `asyncio` 循环以流式响应为主，将 Chat Completions、Responses、Anthropic Messages 映射到统一消息和事件。工具结果回填后继续推理，运行中支持 Steering、Follow-up 和取消。 |
| **Context Engineering** | 按请求核算 Token 预算，用 BM25F 多字段检索发现工具，固定本轮工具快照。压缩按高低水位规划，防抖减少重复摘要请求。 |
| **Reliable Execution** | JSONL 会话树用字节偏移按需读取历史，支持分支、Fork 和恢复。审批与启动记录保护有副作用的调用。SQLite 长期记忆支持用户范围和项目隔离。 |
| **Multi-Agent** | 单层子任务有独立上下文，异步并发并传播取消。Pipeline、Parallel、Supervisor、Handoff 通过 SharedState、CollaborationMessage 和 Artifact 传递结果，支持反馈返工。 |
| **Workspace Management** | 子任务默认只读。宿主可通过 SDK 开启共享写入，按范围占用、文件锁和版本检查协调修改，无需 Git。可选 Git Worktree 产生 ChangeSet，由宿主集成、测试并处理冲突，最多返工一次。 |
| **Evaluation Framework** | 独立管理 BFCL V4 指定子集、消融对照、尝试与重试、执行轨迹、失败归因和报告复算。 |

## 架构

```mermaid
flowchart TB
  E["Evaluation Framework<br/>independent trials"] -.->|SDK driver| A["Python SDK<br/>CLI · Textual TUI"]
  A -->|run / steer / cancel| R["Agent Runtime<br/>Agent Loop · Message"]
  R -.->|Event| A
  R --> C["Context · Tool Discovery<br/>budget &amp; request snapshot"]
  C -.->|request| M["Model Adapter"]
  M <-->|stream| P["LLM Provider"]
  R --> T["ToolExecutor<br/>Permission &amp; validation"]
  T --> B["Local tools · MCP"]
  R --> H["Session · JSONL"]
  H -.->|history| C
  D["Memory · SQLite"] -.-> C
  X["Skills · Extensions · Hooks"] -.-> C
  A -->|optional SDK| W["WorkflowRunner"]
  W -->|delegation| S["SubagentManager"]
  R <-->|spawn / child run| S
  S -->|optional| Q["WorkspaceManager"]
  Q --> G["Shared directory<br/>or Git Worktree"]
  W -->|optional| I["IntegrationManager"]
  G -.->|Git ChangeSet| I
  classDef ext fill:#e8f4f2,stroke:#24796b,color:#163f39
  classDef focus fill:#203e68,stroke:#203e68,color:#fff
  class R focus
  class W,S,Q,I,G,D,X,E ext
```

蓝色是每个 Agent 的执行循环。实线表示调用或控制，虚线表示事件、输入或结果。普通请求可以直接从 SDK 进入循环。委派使用独立的子实例，复用同一循环。编排、工作区和 Git 均按需启用，评测从框架外驱动试验。

**工具执行到一半进程退出，会重做吗？** 持久会话在进入处理器前写入启动标记。如果只有标记、没有结果，恢复时会标记为结果不确定，避免自动重复副作用。详见[会话恢复](docs/session-management.md)和[执行链路](docs/core-execution-flows.md)。

## 快速开始

### A　无需密钥的离线体验

使用 Python 3.12.x 虚拟环境，在仓库根目录运行。安装时可能需要联网获取依赖。示例使用模拟模型，真正执行本地工具。

```sh
python -m pip install -e .
python -X utf8 -m examples.tool_discovery_demo.run_demo
```

```text
Turn 1 ['current_unit', 'search_tools']
Turn 2 ['current_unit', 'search_tools', 'multiply']
Turn 3 ['current_unit', 'search_tools', 'multiply']
Result 56088 · after Run ()
```

第一轮模型看不到 `multiply`。搜索后从第二轮开始可用，`()` 表示本次 Run 结束后未遗留临时定义。[查看三轮请求](docs/assets/tool-discovery.svg)

### B　连接真实模型

按[首次配置](docs/usage.md#首次配置)在用户目录的 `.agent-harness/config.toml` 设置 Provider、协议、模型别名和 `api_key_env`。例如为 Responses 配置 `OPENAI_API_KEY`，密钥值由环境变量提供。不要把凭据写进仓库。**真实请求可能产生费用。**

基础安装包含 CLI。按需安装 Textual、Anthropic Messages 或 MCP 支持。

```sh
python -m pip install -e ".[tui]"
python -m pip install -e ".[anthropic]"
python -m pip install -e ".[mcp]"
```

切到目标项目目录，任选一种入口启动。以下示例显式使用只读模式。

```sh
agent-harness chat --permission-mode read-only
agent-harness chat --tui --permission-mode read-only
```

默认 `ask` 允许读取文件，写入和 Shell 调用需审批。空闲时用 `/model 别名` 切换[已配置模型](examples/providers.toml)，先确认允许把可见历史发给新服务。用 `/context` 查看预算，`/compact` 压缩历史，`/tree` 和 `/fork` 查看会话树和创建分支。

## 离线示例

以下均从仓库根目录启动，使用模拟模型和合成数据，无需 API Key。工具发现只在内存中加载定义，其余示例在退出时自动清理临时目录、数据库或测试仓库。运行完整工作区示例时需安装 Git。

| 示例与命令 | Git | 预期结果 |
| --- | --- | --- |
| [Tool Discovery](examples/tool_discovery_demo/README.md) · `python -X utf8 -m examples.tool_discovery_demo.run_demo` | 否 | 第二轮加载乘法工具，得到 `56088`。 |
| [Memory](examples/memory_demo/README.md) · `python -X utf8 -m examples.memory_demo.extraction_demo` | 否 | A 会话提取，B 会话注入 `HARNESS-7429`，检查重复、删除和 Fork。 |
| [Subagent](docs/subagents.md) · `python -X utf8 -m examples.subagents` | 否 | 并发委派两个只读任务，父级收到 `A17`、`B23`，不接收完整文件。 |
| [Multi-Agent](docs/orchestration.md) · `python -X utf8 -m examples.multi_agent` | 否 | 五例均为 `checks=True`。E 经一次反馈得到 `42`。 |
| [Shared Writable](docs/workspaces.md) · `python -X utf8 -m examples.workspaces --cases A` | 否 | 两个角色分别修改 east、west 库存并释放写入范围。 |
| [Git Worktree](examples/workspaces.py) · `python -X utf8 -m examples.workspaces` | 是 | 包含 A。B 隔离提交后集成，C 触发文本冲突，返工一次后测试通过。 |

## 性能与评测

以下均为历史记录。点击各行可查看版本、样本和对照条件。

| 场景 | 结果与适用范围 |
| --- | --- |
| [长会话](docs/session-management.md#长会话验收) | 10,002 条合成消息，压缩后有效历史仅 2 条。打开会话的 Python 分配峰值从 127.65 降至 6.87 MiB，未测整体进程 RSS。 |
| [工具发现](docs/phase17.md) | 500 工具、30 条离线回放，建索引耗时 22.12 ms，热查询中位数 7.598 → 0.273 ms（约 27.8 倍），Recall@5 均为 40.35%。另一次 100 工具真实 Dev 中，目标可见 45/64 → 50/64，严格通过 3/10 → 4/10，Token 增加 20.60%，端到端平均延迟增加 8.86%。 |
| [上下文压缩](docs/phase17.md#e3-压缩) | 真实 Dev 压力条件，主动阈值 15,000 Token，4 题、每组 8 次。相对旧策略，摘要 31 → 17（减少 45.16%），重复摘要 23 → 9（减少 60.87%），含摘要的总 Token 减少 20.36%。两组严格通过均为 2/8，常规负载收益未知。 |
| [正式 Test](docs/phase16.4.md) | 444 次真实 Trial 中 432 次有效，另有 45 次确定性故障试验。BFCL V4 指定多轮子集官方通过 33/89，严格通过 28/89。100 工具从直接提供改为按需发现，43 对总 Token 减少 64.75%，严格通过从 15/44 降至 9/44。与后续 Dev 对照分开解释。 |

[Phase 18](docs/phase18.md) 用固定等待模拟任务检查并发调度。[Phase 19](docs/phase19.md) 真实协作首轮通过 2/5，修改提示后只复测其余三例，均通过。[Phase 19.5](docs/phase19.5.md) 的三个合成项目案例预设任务拆分和部分顺序，由真实模型改文件。7 次开发角色执行，峰值并发 2，产生 5 个开发提交，遇到 1 次文本冲突并成功返工 1 次。真实案例早于最终加固，交付版以离线回归验证。样本无法估计通用成功率。

## 文档

- [文档总索引](docs/README.md) · [SDK 与 CLI](docs/usage.md) · [Textual](docs/tui.md) · [协议验证矩阵](docs/providers.md)
- [架构审查](docs/final-architecture-review.md) · [14 条执行链路](docs/core-execution-flows.md) · [19 项设计取舍](docs/design-decisions.md)
- [评测框架](docs/evaluation.md) · [实验解读](docs/evaluation-highlights.md) · [工程验收](docs/final-validation.md) · [路线图](docs/roadmap.md)

## 限制

- Anthropic 官方、DeepSeek、MiniMax 尚未完成真实 API 验证。Token 估算有误差，摘要可能遗漏信息，长期记忆验证样本有限。
- 子 Agent、MCP 和长期记忆默认关闭。调度限单进程、单层委派，无全局实时 Token 硬上限、运行中自由通信或崩溃后自动续跑子推理。
- 文件锁主要协调同进程受管操作，共享写入失败可能保留部分修改。Git Worktree 不提供系统级沙箱，语义冲突仍需测试和审查。Shell 与可信扩展可使用当前用户权限。详见[已知限制](docs/known-limitations.md)。

主要功能止于 Phase 19.5，工程交付止于 Phase 21.2。Phase 20 暂缓，后续依次为技术复盘（21.4）、面试准备（21.5）和简历整理（21.3）。
