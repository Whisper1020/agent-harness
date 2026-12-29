# Agent Harness 使用指南

[返回首页](../README.md) · [安装与验证](#安装与验证) · [首次配置](#首次配置) · [终端操作](#从终端使用-agent) · [SDK 示例](#运行-agent) · [恢复会话](#恢复会话与分支)

除非另有说明，安装及示例命令在仓库根目录执行。终端应用则从要处理的工作目录启动。

## 设计目标

- 核心使用统一的内部消息协议，通过适配器对接不同模型服务商。
- 自行实现 Agent Loop、工具调度、上下文与会话管理，优先使用 async/await。
- 核心独立于界面和具体工具。具有外部副作用的工具须经过明确授权。

## 安装与验证

项目当前支持 Python 3.12.x，使用 Conda 管理开发环境。首次配置时，在支持 Conda 的终端中创建环境。

```powershell
conda create -n agent-harness python=3.12 pip
```

每次打开新终端时激活项目环境。

```sh
conda activate agent-harness
```

在包含 `pyproject.toml` 的项目根目录执行以下命令。第一条命令以可编辑模式安装项目及开发依赖，后四条用于验收。

```sh
python -m pip install -e ".[dev]"
python -c "import agent_harness"
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

可编辑安装后，修改 `src/agent_harness/` 中的源码即可在下次导入时生效。当前检查无需配置模型密钥。

参见[架构说明](architecture.md)、[开发路线图](roadmap.md)和[开发约定](../AGENTS.md)。

## 使用子 Agent

在可信用户配置的 `[subagents]` 表内设 `enabled = true`。默认关闭，普通 CLI 和 Textual 共用同一选项。可输入“分别委派两个子任务读取 alpha.txt 和 beta.txt，等两者完成后汇总”。文件必须是允许发送给模型的数据。现有取消入口同时取消未完成的子任务。额外模型请求可能产生费用。

用 `python -X utf8 -m examples.subagents` 运行免密钥演示。SDK 可以传入 SubagentPolicy 和只读工具实例，通过 `async with agent.delegation()` 管理批次。参见[配置、角色和完整示例](subagents.md)。

## 使用长期记忆

默认关闭。普通持久会话可在可信 TOML 中设置 `[memory]` 和 `enabled = true`。CLI 和 Textual 输入 `/memory` 查看、搜索和管理记录。用户级跨项目共享，项目级按工作目录隔离。启用后相关记忆可发送到模型服务，模型申请写入时需要独立确认。只允许读取可设 `write_policy = "disabled"`。

```powershell
python -X utf8 -m examples.memory_demo.run_demo
python -X utf8 -m examples.memory_demo.runtime_demo
python -X utf8 -m examples.memory_demo.extraction_demo
```

Phase 14.3–14.4 的提取和自动新增分别默认关闭。需要在上述配置之后另设 `[memory.extraction]` 和 `enabled = true`。默认每 5 个合格 Run 批量评估，启动时可处理此前授权的一批引用，可能产生额外模型费用。明确设置 `auto_add = true` 才允许新增有直接证据的低风险项目知识。`write_memory` 仍需独立确认。

开启提取后，单次 `run` 成功时默认最多等待 5 秒让已调度的工作完成。对退出延迟敏感的脚本可在 `[memory.extraction]` 设置 `exit_timeout = 0`。未完成的授权引用可在后续启动时处理。已有 `/memory` 详情可查看自动提取的来源。撤回、冲突保护及局限见[长期记忆](memory.md)。

以上离线示例均使用临时库。详见[长期记忆配置、SDK 与删除边界](memory.md)及[检索评估](../examples/memory_demo/README.md)。

## 使用 MCP 工具

可选安装官方 SDK，运行本机双服务演示。演示使用脚本化模型，无需模型密钥。

```powershell
python -m pip install -e ".[dev,tui,mcp]"
python -X utf8 examples/mcp_demo/run_demo.py
```

只在可信 TOML 中显式启用服务。stdio 会立即执行指定程序。Ask 模式在每次实际工具调用前另行审批。通过 `/mcp` 查看服务、刷新、重连或切换工具。Phase 13.2 增加默认关闭的 `resources_enabled` 和 `prompts_enabled`。开启后可通过 `/resources`、`/templates`、`/prompts` 预览外部内容，TUI 用 Ctrl+G 保留当前草稿。离线演示运行 `python -X utf8 -m examples.mcp_demo.capabilities`。参见[配置、安全与 SDK 示例](mcp.md)。

## 使用 Textual 全屏界面

完成下方首次配置后，可选择打开全屏对话。在源码目录安装，进入实际工作目录后启动。

```powershell
conda activate agent-harness
python -m pip install -e ".[dev,tui]"
agent-harness chat --tui
```

`agent-harness`、`agent-harness chat` 和单次 `run` 保留原有行为。TUI 默认保存会话，可追加 `--continue`、`--session UUID` 或 `--no-session`。Enter 发送，F2 换行，Esc 取消，Ctrl+Q 退出。审批目标与原因固定在选项上方，按 End 查看详情。↑ / ↓ 选择，Enter 确认，默认拒绝。每次批准仅针对当前请求。完整说明见 [Textual 界面](tui.md)。

输入 `/` 并用 ↑ / ↓ 选择，Tab 补全，Enter 确认。大部分命令与原 CLI 共用，TUI 中的 `/model`、`/resume`、`/tree`、`/fork`、`/skills`、`/permission` 打开可搜索的内联选择器。用 `/context` 查看用量，用 `/compact` 手动压缩。工具审批直接使用界面里的纵向选项。

运行中 Enter 保留草稿，F6 追加当前任务指导，F7 排队后续任务。状态栏按实际接收窗口提示快捷键，分开显示追加与后续的待处理数量。Ctrl+R 搜索本次输入历史，`@目录/` 仅补全工作区路径。

## 从终端使用 Agent

### 首次配置

安装后，在用户主目录创建 `.agent-harness` 文件夹。Windows PowerShell 可执行以下命令，然后用编辑器填写 UTF-8 配置文件。若已有配置，请编辑需要调整的字段。

```powershell
$agentDir = Join-Path $HOME ".agent-harness"
New-Item -ItemType Directory -Force $agentDir | Out-Null
notepad (Join-Path $agentDir "config.toml")
```

以下最小配置选择 OpenAI 官方模型。其他供应商可沿用相同的 providers 和 models 表结构。

```toml
[defaults]
model = "official"
max_turns = 20

[defaults.request_options]
timeout = 60
max_retries = 0

[providers.openai]
base_url = "https://api.openai.com/v1"
api_protocol = "openai-responses"
api_key_env = "OPENAI_API_KEY"

[models.official]
id = "gpt-6.2-sol"
provider = "openai"
supports_tools = true
```

在系统或当前终端设置 `OPENAI_API_KEY`，也可以手动在 `~/.agent-harness/.env` 中填写一行 `OPENAI_API_KEY=你的密钥`。进程环境变量优先。CLI 从选定配置文件所在目录读取可选的 `.env`，不会自动迁移项目凭据。

多模型用户可从[三协议配置](../examples/providers.toml)选取条目。Messages 需要额外安装 `python -m pip install -e ".[anthropic]"`。同一会话内用 `/model` 查看别名，空闲后用 `/model mini_responses` 切换。新服务会收到当前可见历史，请先确认发送权限。详见[配置与兼容矩阵](providers.md)。

### 日常启动

激活环境后可在任意工作目录运行。真实模型请求会产生费用。

```powershell
conda activate agent-harness
agent-harness
agent-harness chat --model official
agent-harness run "你好"
agent-harness chat --demo-tools --max-turns 5
```

配置路径按 `--config PATH`、`HARNESS_CONFIG`（绝对路径）、`~/.agent-harness/config.toml` 的顺序选择。只有显式传入 `--config .\config.toml` 才按此相对路径加载工作目录配置。Agent Home 保存用户配置与可选凭据，工具工作目录是启动命令时所在目录。

### 在项目目录使用 Coding Agent

激活 Conda 环境，进入要处理的项目目录。默认模型和其 provider 协议都应支持函数调用。

```powershell
agent-harness
agent-harness chat --permission-mode read-only
agent-harness run "读取 calculator.py 并解释 add 的行为" --permission-mode read-only
```

首次试用可以输入“读取 calculator.py 和测试，修正加法函数，然后运行测试”。默认 `ask` 允许直接读文件。修改文件或运行命令前，终端显示工作目录、目标、变更或完整命令。核对后输入 `/approve 请求ID` 或 `/deny 请求ID`。每次批准仅适用于这一项操作，等待 60 秒后请求失效。

`/permission` 显示模式和工具；空闲时用 `/permission read-only` 或 `/permission ask` 切换。`auto-approve` 允许模型以当前用户权限直接修改文件和执行 Shell，仅用于可信项目。配置默认值可在 `[defaults]` 中设置 `permission_mode = "ask"`，命令行参数优先。非交互式 `run` 在 Ask 模式下会拒绝需要确认的调用。纯聊天可用 `--no-tools`，仅演示乘法可用 `--demo-tools`。

GPT-6.2 Sol 的官方函数调用使用 Responses。已有用户若默认别名为 `official`、模型 ID 为 `gpt-6.2-sol`、provider 为 `openai`，打开 `~/.agent-harness/config.toml`，在已有 `[providers.openai]` 表中将协议行替换为：

```toml
api_protocol = "openai-responses"
```

保存后进入工作目录运行 `agent-harness`。原有模型别名、base_url 和认证环境变量可继续使用。若其他模型仍需 Chat Completions，请保留原表，参照 config.example.toml 新增 `[providers.openai_responses]`，仅将 Sol 模型的 `provider` 改为 `"openai_responses"`。示例配置中的 `sol` 和 `official` 都指向 Sol Responses。`chat` 用于 GPT-5.4 mini 的 Chat Completions 兼容性检查。若旧会话的别名指向其他模型，恢复时须显式指定 `--model official`，先确认可见历史允许发送给该服务。用 `/context` 查看[当前预算](context-management.md)。

输入 `/cancel` 可中断审批等待或执行中的操作。若终端提示结果不确定，请先检查文件和外部进程，再按 `/recover` 提示修复消息历史。`/exit` 退出。Shell 可访问当前用户能访问的其他目录和网络资源。路径限制仅适用于文件工具。详见[内置工具及权限边界](architecture.md#内置工具与权限)。

模型选择顺序为 `--model`、`HARNESS_MODEL`、`[defaults].model`。两个模式均支持用 `--max-turns`、`--timeout`（秒）、`--max-retries`、`--max-tokens` 和 `--temperature` 覆盖本次运行的对应默认值。缺省轮数为 20，单次请求超时 60 秒，SDK 重试次数为 0。选定文件缺失或无效时，按错误中显示的路径修正，或用 `--config` 指定另一份可信配置。

`run` 可在管道中运行。默认 stdout 只输出成功的最终回复，统计和诊断写入 stderr。`--stream` 在 stdout 实时输出各轮的模型文本，可能包含中间回复或中断的草稿。脚本应检查退出码：0 表示完成，1 表示运行失败或非正常停止，2 表示参数或启动配置错误，130 表示取消。Windows 下重定向中文时，接收端应使用与 Python 一致的编码，例如设置 `$env:PYTHONIOENCODING = "utf-8"` 并按 UTF-8 读取。

chat 按确认输入时的运行状态路由。空闲时按 Enter 发起 Run；运行时按 Enter 提交 Steering，当前工具批次仍会执行完毕。接收窗口已关闭时，界面提示提交失败，并把原文放回输入框，由用户决定是否再次提交。

交互草稿最多占输入区上方一行，正式回复仍完整显示。单次模式使用 `--stream` 时，若正式回复仅增加后缀，stdout 会补齐该后缀；若正式回复改写了已输出的草稿，stderr 会提示修订，stdout 随后另起一行输出完整正式文本。

| 操作 | 用途 |
| --- | --- |
| `/help`、`/status` | 查看帮助或当前模型、轮次、历史与队列数量及最近结果 |
| `/model`、`/model 别名` | 列出模型，或空闲时切换模型并保留历史 |
| `/follow 内容` | 在本次 Run 自然完成当前任务后追加任务，共享轮数预算 |
| `/cancel`、Esc、Ctrl+C | 运行时请求取消；空闲时 Esc 清空输入，Ctrl+C 清空输入或在空输入时退出 |
| `/reset` | 空闲时清空对话；有待恢复工具调用时须先恢复 |
| `/recover` | 检查中断批次，补齐可确认的工具历史 |
| `/exit` | 请求取消当前 Run，等待清理并退出 |

若存在执行状态未知的工具，先核实外部操作，再输入 `/recover --acknowledge-uncertain-execution`。恢复仅补齐历史。输入状态按消息 ID 展示为 queued、committed 或 unprocessed；默认将正式历史保存在 Agent Home，使用 `--no-session` 可关闭持久化。终端兼容性及验收边界见[架构说明](architecture.md)。

## 使用 Python 扩展

只加载自己审阅过的 Python 文件，导入阶段就可以执行代码。默认不扫描工作区。下面的离线示例使用模拟模型，第二条命令使用已有 CLI 配置并显式启用示例工具。

```powershell
python -m examples.extension_demo.run_demo
agent-harness chat --extension ./examples/extension_demo/demo_extension.py --enable-extension-tool word_count
```

输入 `/extensions` 查看来源及实际启用状态，`/ext-status` 查看本次启动后观察到的调用。Ask 模式仍需要单次审批。只传 `--extension` 会加载监听器和命令，工具默认关闭。可信全局配置、项目目录授权与 SDK 示例见[扩展开发说明](extensions.md)。

## 按需发现工具

现有工具仍默认直接提供给模型。用 `@tool(exposure="deferred")` 或 MCP Server 的 `exposure = "deferred"` 显式启用按需发现。模型可以搜索已启用的工具，在后续请求取得定义，实际调用仍需独立授权。运行 `python -X utf8 -m examples.tool_discovery_demo.run_demo` 可离线验证。详见[工具发现、预算和执行边界](tool-discovery.md)。

Phase 13.4 在动态刷新及重连时保留 SDK 选定的工具子集和单工具暴露策略。模型资源请求遇到结果不确定的传输故障时暂停批次，先核实外部状态再恢复。运行 `python -X utf8 -m examples.tool_discovery_demo.relevance` 可离线检查多服务同名工具的搜索结果。

## 定义和执行本地工具

运行 `python examples/tool_execution.py` 即可离线执行一次乘法，得到内容为 `56088`、调用 ID 为 `call_001` 的工具结果消息。自定义工具可使用以下任一入口。

```python
from agent_harness.tools import Tool, ToolArgs, tool


@tool
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


class MultiplyArgs(ToolArgs):
    a: int
    b: int = 2


def by_model(args: MultiplyArgs) -> int:
    return args.a * args.b


modeled = Tool.from_model(
    name="by_model",
    description="Multiply integers.",
    args_model=MultiplyArgs,
    handler=by_model,
)


def by_schema(a, b):
    return a * b


manual = Tool.from_schema(
    name="by_schema",
    description="Multiply integers.",
    handler=by_schema,
    parameters={
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        "required": ["a", "b"],
        "additionalProperties": False,
    },
)
```

用 `registry.register(multiply)` 注册，用 `registry.select(["multiply"])` 创建启用快照。将快照的 `get_definitions()` 提供给模型；收到完整工具调用后，将同一快照、调用块和可信的 `ToolContext` 交给 `ToolExecutor.execute()`。无权限策略的默认执行器适合可信本地计算；接入有外部副作用的工具时，调用方须提供明确授权策略。完整流程见 [离线示例](../examples/tool_execution.py)。

## 运行模型示例

这些脚本在项目根目录读取示例配置，与终端应用默认的用户级配置分开。只在文件不存在时复制模板，再核对服务地址、模型 ID 和凭据来源。

```powershell
if (-not (Test-Path config.toml)) { Copy-Item config.example.toml config.toml }
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在 `[providers.<连接名>]` 填写基础 URL、协议和密钥环境变量名，在 `[models.<模型别名>]` 填写该连接名与真实模型 ID。多个模型可共用连接。通过 `[defaults].model` 选择默认别名，或在终端设置 `$env:HARNESS_MODEL`。示例默认读取当前目录的 `config.toml`，也可用 `HARNESS_CONFIG` 指定路径。系统环境变量优先于该文件旁的 `.env`。未选用的连接可以留空密钥。

以下脚本会访问所选服务，可能产生费用。前两个各调用一次，乘法示例在收到预期工具请求后进行第二次调用。

```powershell
python examples/basic_chat.py
python examples/stream_chat.py
python examples/tool_call.py
```

普通调用使用 `await client.complete(model, context)`。流式调用使用 `async with aclosing(client.stream(model, context)) as events` 后异步迭代，最后一个事件携带完整消息。乘法示例只处理指定整数，使用模型返回的调用 ID 回传本地计算结果 56088。模板里的服务地址和模型 ID 是配置示例，真实服务兼容性待验证。

## 运行 Agent

应用创建一次 Agent 后，通过 `await agent.run(prompt, on_progress=callback)` 启动运行。一次 Run 可包含多次模型推理，每次推理生成的工具调用在进入下一轮前按顺序执行。对同一个 Agent 再次调用 run 即可沿用历史。完整构造代码见 [单次运行](../examples/agent_run.py) 和 [跨 Run 对话](../examples/agent_chat.py)。

`on_progress` 接受普通同步回调。工具调用批次提交后仍可调用 `agent.cancel()`，清理完成后再通过 `agent.recover_interrupted_run()` 补齐缺失结果。正常回复提交后，Agent 会在接收窗口关闭前检查监听者追加的输入。没有待处理输入时，本次 Run 确定为 `completed`。如果调用方自身的任务此时被取消，仍可从 `agent.state.last_result` 读取已完成的结果。

在项目根目录准备配置后运行下列模块。每个示例都会访问所选模型服务并可能产生费用。

```sh
python -m examples.agent_run
python -m examples.agent_chat
python -m examples.verify_agent_live
```

第三个命令独立执行五组真实验收，包含六次 Run。每个 Run 最多 5 轮，每次请求最多 256 个输出 Token，SDK 重试次数为 0。在已有的 `config.toml` 中可添加以下连接和模型，把 `HARNESS_MODEL` 设为 `official` 可用当前模型重跑任务。历史报告保留原测试模型，结果可能不同。凭证使用本地 `.env` 或环境变量中的 `OPENAI_API_KEY`。

```toml
[providers.openai]
base_url = "https://api.openai.com/v1"
api_protocol = "openai-responses"
api_key_env = "OPENAI_API_KEY"

[models.official]
provider = "openai"
id = "gpt-6.2-sol"
supports_tools = true
```

## 订阅事件与追加输入

```python
from agent_harness.agent.progress import RunStart


def control(event):
    if isinstance(event, RunStart):
        steering_id = agent.steer("请用十进制报告结果")
        follow_up_id = agent.follow_up("随后用乘法工具将答案乘以 2")
        print(steering_id, follow_up_id)


unsubscribe = agent.subscribe(control)
try:
    result = await agent.run("用乘法工具计算 12 × 7")
finally:
    unsubscribe()
```

当前工具批次完成后，在下一条排队消息写入历史前成功接收的 Steering 享有优先权。Follow-up 在当前任务自然结束后逐条处理，共享本次 Run 的轮数预算。终止原因一旦确定，追加输入会被拒绝，`agent.cancel()` 返回 `False`。异常或轮数用尽时，可从结果的 `pending_steering` 与 `pending_follow_up` 读取尚未提交的消息。取消时可从 `agent.state.last_result` 读取。同步监听者应快速返回。

在项目根目录使用 PowerShell 可运行交互示例和三组独立的官方 API 验收。以下命令使用本地 `.env` 中的 `OPENAI_API_KEY`，会产生模型调用费用。

```powershell
$env:HARNESS_CONFIG = (Resolve-Path "config.example.toml").Path
$env:HARNESS_MODEL = "official"
python -m examples.agent_interactive
python -m examples.verify_interaction_live
```

离线验收使用 `python -m pytest` 和 `python examples/tool_execution.py`。取消、状态快照和历史恢复接口见[架构说明](architecture.md)。

## 请求校验与统计

设置模型或切换会话前检查输出额度、工具支持、工具选择和已知协议限制。若 `max_tokens` 超过已配置的 `max_output_tokens`，请降低请求额度。关闭工具后也要移除 `tool_choice`。已有工具消息的对话仍需兼容工具历史的模型。已知配置错误在启动 Run 前抛出 `ModelCompatibilityError`，不会写入本次用户输入。自定义上下文转换产生的不兼容可能在 Run 中才被发现，此时结果为 `configuration_error`。

CLI 的 `model_attempts` 表示进入模型客户端的尝试次数，`model_calls` 表示提交给内置 SDK 的逻辑请求数。SDK 对应 `AgentResult.model_attempt_count` 和 `model_call_count`。两项均含本次 Run 内自动摘要。服务端拒绝计入逻辑请求，纯本地拒绝不计入。SDK 内部重试不会单独计数。手动压缩在独立事件中报告。

## 恢复会话与分支

在同一项目目录重新启动时，`agent-harness --continue` 恢复最近修改的会话。如果该会话损坏、被占用或 Fork 未完成，命令会报告原因并停止。`agent-harness --resume` 列出可选会话，`agent-harness --session UUID` 直接恢复指定 ID。交互中用 `/session` 查看 ID，`/name NAME` 命名，`/tree` 查看历史，`/fork ENTRY_ID` 从某个安全节点派生独立会话。`/new` 和持久化模式的 `/reset` 保留旧日志。恢复历史后请重新核对工作目录中的文件。格式、隐私、异常恢复和全部命令见[本地会话管理](session-management.md)。

绑定后请通过 Agent 修改消息和提示，通过 AgentSession 切换模型、命名或导航。直接写入已绑定的 SessionManager 会被拒绝。遇到冻结或文件长度异常时请先关闭并重新打开检查，不要直接重试工具。

持久化模式将完整正文保存在 JSONL 中，打开时逐条校验并建立内存索引。恢复已压缩会话时只装入目标有效历史。SDK 中 `agent.active_history()` 仍会读取完整活动历史，单条查阅使用 `manager.get_entry(entry_id)` 或 `manager.get_message(message_id)`。关闭会话前完成读取。`--no-session` 继续在内存保存原始历史。

在项目根目录执行 `python examples/history_storage.py` 可用模拟模型和临时会话复测约 1,000 和 10,000 条消息的存储开销。示例还会测量完整 `/tree` 的渲染开销。树缩进最多 12 层，更深节点显示实际深度。也可用 `python examples/history_storage.py 1000` 只跑小规模。指标和限制见[长会话验收](session-management.md#长会话验收)。

## 上下文用量与压缩

`/context` 查看系统提示、消息和工具 Schema 的估算占用；`/compact [额外摘要指导]` 在空闲时手动压缩。启动时 CLI 读取当前目录的 AGENTS.md（前 16 KiB）。配置模型的真实 `context_window` 后可自动按预算压缩；窗口未知时仍可手动压缩。SDK 对应入口为 `await agent.context_usage()` 与 `await agent.compact()`。配置、统计和真实验收示例见[上下文管理](context-management.md)。

## 使用控制型 Hook

SDK 可用 `agent.register_hook(name, handler)`，Python 扩展用 `api.register_hook(name, handler)`。支持 before_run、before_tool_call、transform_context、before_compaction。运行 `python -m examples.hook_demo.run_demo` 可在临时目录离线验证工具拦截、强制审批、上下文转换及压缩指导。详见[Hook 开发说明](hooks.md)。

## 使用技能（Phase 11.3）

默认不扫描技能。先用 `python -m examples.skill_demo.run_demo` 离线体验。配置模型后，在项目根目录执行 `agent-harness chat --skill-dir ./examples/skill_demo/skills`，输入 `/skills` 查看目录。可以直接提出任务让模型决定是否加载，也可以输入 `/skill:text-report 整理进度：已完成测试，下一步发布` 显式提供技能。已激活技能会从可加载目录移除，全部加载后本次请求不再展示加载工具。下一次运行会把旧技能快照标为历史参考。只启用可信来源。详见[技能编写、配置与权限说明](skills.md)。
