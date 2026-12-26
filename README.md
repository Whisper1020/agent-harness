# Agent Harness

**支持工具调用与会话恢复的 Python Agent 框架。** 可嵌入应用，也可直接在终端使用。

`Python 3.12`　`asyncio`　`Chat Completions`　`Responses`　`MCP`　`SQLite`

[快速开始](#快速开始) · [核心能力](#核心能力) · [运行架构](#运行架构) · [性能实测](#性能实测) · [开发文档](#开发文档)

<!-- 首页录屏位置。录制完成后替换下方示意图和图注，保留可复现的离线示例。 -->
[![离线工具发现示意图：第一轮搜索 multiply，第二轮计算 123 × 456，第三轮返回 56088](docs/assets/tool-discovery.svg)](examples/tool_discovery_demo/run_demo.py)

**计算 123 × 456 时，模型何时能调用乘法工具？** 这张[离线示例](examples/tool_discovery_demo/README.md)流程图展示了三轮请求。第一轮搜索，第二轮获得工具定义并执行计算，第三轮根据结果回答。

## 快速开始

### 不用模型密钥，先跑一次

在仓库根目录运行以下命令。脚本模拟模型决策，Agent Loop 调度并执行本地工具。

```sh
python -m pip install -e .
python -X utf8 -m examples.tool_discovery_demo.run_demo
```

输出中，`multiply` 在第二轮出现。最后的 `()` 表示没有遗留的临时工具定义。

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

切换到要处理的项目目录，再启动 Agent。真实模型请求可能产生费用。

```sh
agent-harness chat --tui
```

试着输入「找到这个项目的测试入口，说明如何运行测试」。默认 `ask` 模式允许直接读取文件，修改文件和执行 Shell 命令前会请求批准。想从只读模式开始，可以追加 `--permission-mode read-only`。

[终端快捷键](docs/tui.md) · [命令行用法](docs/usage.md#日常启动) · [安装与离线测试](docs/usage.md#安装与验证)

## 核心能力

<!-- 实机截图位置。按工具审批、上下文、MCP、长期记忆排列，使用隔离工作区。 -->

| 任务 | 可以怎么做 |
| --- | --- |
| **控制执行** | 查看文件 Diff 和待执行命令，逐项批准或拒绝。运行中按 F6 补充指导，按 F7 排队下一项任务。 |
| **管理长对话** | 用 `/context` 查看预算，`/compact` 压缩历史。保留当前任务，按完整工具调用批次切分，按需回读原始消息。 |
| **恢复与分支** | 用 `--continue` 恢复会话，`/tree` 查看历史，`/fork` 创建分支。工具结果不确定时先核实外部状态，再修复历史。 |
| **发现工具** | 接入本地函数或 MCP 服务。常用工具直接提供，低频工具可配置为按需发现。搜索结果不会授权同一轮的其他调用。 |
| **复用长期知识** | 用 `/memory` 管理用户与项目记忆。可选的后台提取会核对用户原话、重复内容和冲突。另行授权后才允许自动新增项目知识。 |
| **扩展应用** | 用 Python 扩展注册工具与命令，用 Hook 限制调用或过滤上下文，按需加载 Skill。 |

MCP 服务、长期记忆、后台提取和自动新增默认关闭。启用前请了解 [MCP 的权限边界](docs/mcp.md)和[记忆的数据发送范围](docs/memory.md)。Shell 和可信扩展可使用当前用户的系统权限。

## 运行架构

CLI、Textual 和 Python 应用共用同一个运行时。协议适配器将 Chat Completions 和 Responses 的流式输出转换成统一消息。每次模型请求都绑定当时可用的工具集合。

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

## 开发文档

| 方向 | 阅读入口 |
| --- | --- |
| 首次使用 | [完整使用指南](docs/usage.md) · [模型配置模板](config.example.toml) · [终端界面](docs/tui.md) |
| 运行时 | [架构设计](docs/architecture.md) · [会话管理](docs/session-management.md) · [上下文管理](docs/context-management.md) |
| 工具与记忆 | [MCP](docs/mcp.md) · [工具发现](docs/tool-discovery.md) · [长期记忆](docs/memory.md) |
| 自定义行为 | [Extensions](docs/extensions.md) · [Hooks](docs/hooks.md) · [Skills](docs/skills.md) |
| 参与开发 | [路线图](docs/roadmap.md) · [开发约定](AGENTS.md) · [测试用例](tests/) |
