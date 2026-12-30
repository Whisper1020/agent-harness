# MCP 客户端接入 · Phase 13.1–13.4

Harness 在本地管理 MCP 客户端。模型只看到普通函数定义和工具结果。已验证 Windows、Python 3.12.16、官方 mcp 2.3.0、mcp-types 2.3.0、httpx2 2.18.1、Pydantic 2.14.4、AnyIO 4.16.0、HTTPX 0.29.0。MCP 使用 httpx2，模型请求继续使用 httpx。为控制传输行为变更，暂限定 mcp 2.3.x。参考官方 [Client](https://py.sdk.modelcontextprotocol.io/client/)、[Transport](https://py.sdk.modelcontextprotocol.io/client/transports/) 和 [版本协商](https://py.sdk.modelcontextprotocol.io/protocol-versions/)。

## 快速试用

在仓库根目录执行。第一组仅使用脚本化模型、本地子进程和回环网络。

```powershell
conda activate agent-harness
python -m pip install -e ".[dev,tui,mcp]"
python -X utf8 examples/mcp_demo/run_demo.py
```

第二组会访问模型 API。示例默认启用 stdio。先配置当前进程的 OPENAI_API_KEY，或使用示例配置同目录的私有 .env。可用下面的 PowerShell 从临时工作目录运行，避免把自己的项目文件作为模型上下文。auto-approve 会同时放行内置写入和 Shell，仅在信任配置、模型和运行环境时使用。

```powershell
$cfg = (Resolve-Path .\examples\mcp_demo\config.example.toml).Path
$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))
Push-Location $work
try {
    agent-harness chat --tui --config $cfg --no-session
    agent-harness chat --config $cfg --no-session
    agent-harness run --config $cfg --no-session --permission-mode auto-approve "调用 calculator 的 multiply 计算 123 × 456"
} finally {
    Pop-Location
}
```

在 chat 里输入 `/mcp` 或 `/mcp calculator`。前者显示传输、状态、协商版本、已启用数 / 已发现数及脱敏失败原因。后者还列出原名、模型名、是否启用及简短描述。服务身份与能力可通过 SDK 的 status() 查询。示例实际显示如下。

```text
MCP Servers
calculator  stdio  Ready  2026-07-28  2/5 tools
web  streamable_http  Disabled  -  0/0 tools
```

## 可信配置

沿用 `--config PATH`、绝对路径 `HARNESS_CONFIG`、`~/.agent-harness/config.toml` 的选择顺序，仅读取选中的一份。SDK 通过构造参数显式传入。不会扫描工作区 .mcp.json 或根据会话、模型输出、服务 instructions 启动程序。配置、脚本、程序目录和解释器都需先审阅。

在现有模型 TOML 中追加以下内容。将 `<TRUSTED_DIR>` 替换为可信脚本所在目录的绝对路径。要启动 HTTP 示例，在仓库根目录的另一终端运行 `python examples/mcp_demo/http_server.py`，再启用 web。仅本机测试可使用 http，主机须为 127.0.0.1、localhost 或 [::1]。远程使用 https。

```toml
[mcp_servers.calculator]
transport = "stdio"
command = "python"
args = ["<TRUSTED_DIR>/stdio_server.py"]
enabled = true
required = true
startup_timeout_sec = 10
tool_timeout_sec = 60
enabled_tools = ["multiply", "add", "failure"]
disabled_tools = ["failure"]
env = { PYTHONUTF8 = "1" }
# cwd = "<TRUSTED_DIR>"
# inherit_env = ["DEMO_SERVER_KEY"]

[mcp_servers.web]
transport = "streamable_http"
url = "http://127.0.0.1:8765/mcp"
enabled = false
enabled_tools = ["multiply"]
# bearer_token_env_var = "HARNESS_DEMO_BEARER"
```

- 服务名限定 1–64 个 ASCII 字母、数字、下划线或连字符。拒绝重复表、未知字段、混用传输选项、错误的变量名与非有限正超时。enabled 和 required 默认 false，required=true 必须同时 enabled=true。超时默认分别为 10 和 60 秒。
- stdio 的 cwd 和带目录的相对 command 以可信配置目录为基准。缺省 cwd 为配置目录。args 原样传递，相对脚本由程序按服务 cwd 解析。python 和 python.exe 绑定当前 Python 解释器。其他裸命令从绝对 PATH 条目查找，排除当前工作目录及其子目录。Windows 只接受 .exe。推荐绝对路径。Agent 文件工具仍使用启动时的项目目录。
- SDK 将自身的平台基础环境与显式 env、inherit_env 合并。默认不传模型密钥或整个进程环境。只给每个服务授权确实需要的变量，密钥通过 inherit_env 提供，避免放入参数与明文配置。子进程 stderr 丢弃，常规诊断只保留固定错误。环境筛选不提供沙箱，子进程仍拥有当前用户的文件与网络能力。
- HTTP Bearer 仅取指定进程环境变量。保持证书校验，关闭环境代理，拦截重定向，拒绝带用户名、密码、查询或片段的地址。缺少令牌和认证失败会显示脱敏原因。避免在 URL 路径放秘密。已知凭据会参与目录与结果检查，服务仍可能返回其他私密信息或改写过的秘密。不要将恶意服务当作可信隔离边界。
- `--no-tools`、`--demo-tools` 跳过全部 MCP 启动，含 required。只读模式仍按授权启动服务和发现目录，但不暴露或执行 MCP 工具。切换权限时重建启用快照。Ask 每次审批，非交互 run 在 Ask 下拒绝。auto-approve 仍受筛选与 Hook 约束。服务声明的 readOnlyHint 等不授权。没有 PermissionPolicy 的 ToolExecutor 拒绝执行外部工具。

## 生命周期和目录

每个应用使用一个 MCPManager，按配置顺序启动。每个连接有独立 asyncio 任务，进入与退出 Client、Transport 和 AnyIO 取消域都由同一任务执行。调用方直接等待 SDK 请求，取消只作用于当前请求。单服务启动期限覆盖连接、协议协商及所有发现页，资源清理可能另外耗时。关闭停止新请求，等待已发出的调用结束，再退出上下文。正常退出、启动异常和重复关闭均走同一清理路径。服务跨 Run 和同信任范围的会话复用。变更目录、身份或授权范围时创建新 Manager。

Disabled 表示未启用，Configured 等待启动，Connecting 正在连接或发现，Ready 表示发现成功（允许零工具），Failed 表示启动失败，Disconnected 表示连接失效或已关闭，Closing 正在释放。HTTP Ready 只反映最近一次成功发现和已知故障，不承诺持续物理连接。可选服务失败仅隔离该服务。必需服务失败、跨服务或与本地注册名称冲突时终止启动并释放已连接客户端。缺少 SDK 时，已启用服务提示安装，其他功能可独立使用。

使用 `Client(mode="auto", cache=None)` 和 SDK 的 stdio_client 或 streamable_http_client。新版走 2026-07-28，SDK 自动协商旧版握手，实测可与 1.30.0 服务协商 2025-11-25。启动时只发现工具，记录 tools、resources、prompts、completions 能力及可选身份。每个服务最多 32 页、256 个工具、单项 64 KiB、目录 1 MiB，按 SDK 已解析对象重新编码计数。重复游标、重复名字、超限和不支持的 Schema 都使该服务整批失败。SDK 自身可能按协议先过滤无效的 x-mcp-header 声明。

目录保留原始名称、来源、适配结果、输出约束和 annotations。注册成功后按原始名称先应用白名单再减黑名单，省略白名单代表全部，空列表代表全部关闭。模型名通常为 `mcp__服务__工具`，字符替换、过长或服务分隔符有歧义时截取安全前缀并追加原始二元组的 SHA-256 前 16 个十六进制字符。Handler 直接绑定连接和原名。ActiveToolSet 保持批次快照，下次模型请求按可用性投影，已断开的调用在发送前拒绝。

## 调用、结果与恢复

Tool.from_schema 保留原始描述与对象参数，按已有单文档 Draft 2020-12 校验。拒绝外部引用与不支持的方言。SDK 使用不带远程检索的注册表校验输出。两个 OpenAI 适配器转发同一工具定义，Responses 使用 strict=false。不同服务商仍可能施加额外 Schema 限制。工具定义、消息及结果进入现有上下文估算与压缩流程。仅工具定义就超出硬预算时直接 context_error。未启用目录及服务指令不会拼入系统提示。

调用沿用 ToolExecutor、before_tool_call、PermissionPolicy 和 ApprovalBroker。审批包含来源、原名、参数和强制审批理由。通过后先可靠写入 tool_start，再进入 Handler。SDK 2.3.0 的高级 Client.call_tool 会在 HEADER_MISMATCH 后重新发现并重发。这里用同一个高级 Client 的公开 `client.session.call_tool(..., allow_input_required=True)` 单次执行，不驱动多轮授权。input-required 返回不支持错误。HTTP 不重发工具 POST，SDK 的 SSE 读取恢复不等于重新执行。不会提供采样、Roots、用户输入或外部授权。

| 情况 | 处理 |
| --- | --- |
| 参数错误、Hook 阻止、权限拒绝、发送前已断开 | 普通错误结果，未向服务发送执行请求。审批等待被取消时恢复为 not_executed。 |
| 返回成功或 isError | 使用 ToolResult、ToolResultMessage 和正式历史。业务错误不意味着回滚。 |
| 超时、取消、发送后断线、协议或输出校验失败 | Run 分别以 tool_timeout、cancelled 或 execution_unknown 中断。已开始而无可靠结果的调用均标记 execution_unknown。客户端取消不能保证服务立即停止。 |
| 结果可靠提交失败 | 走原有存储故障流程，重开日志按已提交的开始与结果判断。 |

先核实外部状态，必要时执行 `/recover --acknowledge-uncertain-execution`。只补齐缺少的配对结果，保留已完成项，后续未启动项记为 not_executed。不会从 JSONL 恢复 Client、重发请求或重新授予服务权限。

按顺序保留文本。等价文本和结构化 JSON 只保留一份 JSON，互补内容同时保留。资源链接只显示说明与 URI，内嵌资源只读取随结果送达的文本。图像、音频及二进制显示省略说明。工具结果文本限制 32768 个字符，超过 256 个内容块时也截断，提示计入字符预算。只保留必要状态，无原始协议对象副本。这是解析后的输出限制。SDK 的 HTTP SSE 单事件默认限额为 1 MiB，普通 HTTP JSON 和 stdio 没有统一的解析前内存上限。仍需选择可信服务。

## Python SDK

以下代码从仓库根目录运行，使用真实 stdio 服务。演示只启用乘法，没有给模型开放通用 RPC 入口。也可先由 ExtensionManager.combine 组装扩展，再把该快照交给 manager.combine。将扩展全部注册名传给 reserved，可检查尚未启用的同名工具。

```python
import asyncio
from pathlib import Path

from agent_harness.mcp import MCPManager, ServerConfig
from agent_harness.tools import ToolContext, ToolExecutor, ActiveToolSet
from agent_harness.tools.builtins import Builtins
from agent_harness.core.messages import ToolCallBlock


async def main():
    cfg = ServerConfig(
        transport="stdio",
        command="python",
        args=["stdio_server.py"],
        enabled=True,
        required=True,
        enabled_tools=["multiply"],
    )
    async with MCPManager({"calc": cfg}, base_dir="examples/mcp_demo") as manager:
        print(manager.status())
        active = manager.combine(ActiveToolSet([]))
        call = ToolCallBlock(
            id="one", name="mcp__calc__multiply", arguments={"a": 123, "b": 456}
        )
        policy = Builtins(Path.cwd(), mode="auto-approve")
        result = await ToolExecutor(policy).execute(
            call, active, ToolContext(Path.cwd())
        )
        print(result.content[0].text)


asyncio.run(main())
```

可手动 await start()，用 try/finally 保证 await close()。get_tools() 返回已筛选且可用的 Tool 列表，combine(base) 生成新 ActiveToolSet，status() 返回结构化快照，describe() 和 describe("calc") 返回展示文本。Agent 空闲时调用 agent.set_active_tools(active)。完整 Agent 示例见 [run_demo.py](../examples/mcp_demo/run_demo.py)。

## 验证与范围

```powershell
python -m pytest
python -m pytest examples/tui_preview
python -m ruff check .
python -m ruff format --check .
```

可选旧协议测试需要独立解释器，避免用旧版覆盖主环境。

```powershell
$legacy = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
python -m venv $legacy
$env:LEGACY_MCP_PYTHON = Join-Path $legacy 'Scripts\python.exe'
& $env:LEGACY_MCP_PYTHON -m pip install 'mcp==1.30.0'
python -m pytest tests/test_mcp_manager.py -k legacy
```

真实 API 验收另行运行 `python -X utf8 -m examples.mcp_demo.verify_live`，会产生费用。参见[示例说明](../examples/mcp_demo/README.md)。测试目录、审批决定和示例数据均隔离。

## Phase 13.3 · MCP 工具按需暴露

在可信 Server 表中增加 `exposure = "deferred"`，即可让已启用的普通工具通过通用 search_tools 发现。省略时为 direct。hidden 会对模型隐藏该服务的普通工具。三种模式都不改变连接、审批、禁用或刷新后待启用规则。搜索只查询已有的有效元数据，不连接新服务。三个通用资源工具的配置沿用 resources_enabled，Prompt 继续由用户显式选择。详见[策略与请求快照](tool-discovery.md)。

## Phase 13.2 · 管理和外部内容

在**已经信任**的服务配置段内按需打开以下选项。更新 TOML 后重启应用。重连读取该实例验证过的配置，重新解析程序和允许的环境变量，不从项目或历史发现新配置。

```toml
resources_enabled = true
prompts_enabled = true
watch_changes = false
```

三项默认均为 false。前两项独立，资源开关覆盖 URI 模板。最后一项允许在连接上接收目录变更。保持 `enabled = true` 和合适的 `enabled_tools` 白名单。支持资源的服务会额外公开三个通用工具，白名单和黑名单按服务端普通工具原名过滤。全局只读模式拒绝外部访问，`--no-tools` 和 `--demo-tools` 不启动这套服务。运行时操作不写回 TOML。

### 从空白会话开始

在仓库根目录执行 `python -X utf8 -m examples.mcp_demo.capabilities` 即可离线运行双传输示例。要在 chat 中自己操作，可使用上文 calculator 示例并打开两个能力开关。以下每条命令独立输入。先列目录，按提示审批，再选择键。星号表示必填参数。

```text
/mcp
/mcp calculator
/mcp tools calculator
/mcp disable calculator multiply
/mcp enable calculator multiply
/resources calculator
/resources calculator project://architecture
/templates calculator
/templates calculator database://schema/{table} {"table":"users"}
/prompts calculator
/prompts calculator code_review {"language":"Python","focus":"security"}
/mcp refresh calculator
/mcp disconnect calculator
/mcp connect calculator
/mcp reconnect calculator
```

- CLI 的 `/resources`、`/templates`、`/prompts` 先列服务。指定服务列元数据，再加精确键和可选字符串 JSON 映射获取预览。包含空格的 Prompt 名建议用 TUI 或 SDK。使用 `/mcp edit 新正文` 替换预览正文，`/mcp discard` 放弃，`/mcp use 补充任务` 确认并发送。切换会话清除预览。
- TUI 的 `/mcp` 打开列表，`Ctrl+G` 可以带着草稿打开。方向键或输入筛选，Enter 选择，PageUp / PageDown 翻页，Esc 返回输入。三个浏览命令也可直接打开选择器。填写 JSON 后先预览，在「插入草稿」后编辑，另按 Enter 提交。取消或返回选择器不提交。运行中只提供状态查询。
- Ask 复用 ApprovalBroker，CLI 用 `/approve ID` 或 `/deny ID`，TUI 审批区默认拒绝。用户的列表、读取、获取、补全及刷新已加载外部目录均在实际访问前审批。自动允许只适合可信目标。即使名为 read 或 list，服务端仍可能产生副作用。请勿在参数里填凭据。外部文本可能包含不可信指令，发送前检查内容。

### SDK

```python
# suite 是现有 Builtins，agent 的初始工具已通过 manager.combine(local) 装入。
manager.bind(agent, suite)
rows = await manager.list_resource_templates("calculator", notify=notify)
uri = manager.expand_template("calculator", rows[0].key, {"table": "users"})
data = await manager.read_resource("calculator", uri, notify=notify)
await manager.list_prompts("calculator", notify=notify)
preview = await manager.get_prompt(
    "calculator", "code_review", {"language": "Python"}, notify=notify
)
await manager.set_tool("calculator", "multiply", False)
await manager.refresh("calculator", notify=notify)
```

独立使用时构造 `MCPManager(..., policy=suite)`。缺少策略默认拒绝用户访问。Ask 的 `notify(request, status)` 同步接收审批通知，在 requested 时展示，再从 UI 调用 `suite.broker.resolve(request.id, allowed)`。不伪造 Run 或工具事件。使用 Agent 动态管理时务必先 bind 单一所有者，CLI/TUI 已自动绑定。单独取出的 ActiveToolSet 是快照，独立 SDK 调用者在变更后需重新获取。其他接口有 `list_resources`、`connect`、`disconnect`、`reconnect` 及 `status`。菜单操作携带 status 返回的 revision。补全只提供显式 SDK 方法 `await manager.complete("calculator", "prompts", "code_review", "language", "Py", notify=notify)`，也支持 templates。仅发送所选参数，最多 20 条，每条 256 字符，无键入监听或自动提交。

### 内容与限制

- 只在连接时发现 Tools。其他目录按服务及 URI、模板或 Prompt 名保存。status 分开给出 declared、allowed、state、count 和 failed。每类独立限制为 32 页、256 项、单项 64 KiB、总量 1 MiB，拒绝重复键和重复游标。目录不会整体写入系统提示。
- 模型入口为 `list_mcp_resources(server_name, offset=0)`、`list_mcp_resource_templates(server_name, offset=0)` 和 `read_mcp_resource(server_name, uri)`。每次列表重新发现，返回最多 10 条及 next_offset。三者共用 ToolExecutor 的校验、Hook、权限和历史提交。具体 URI 必须属于该服务当前有效目录，或经 SDK UriTemplate 匹配并重新展开一致。支持字符串变量及可选查询变量，拒绝星号展开、无变量模板和路径点段。只给原 Server 发送请求，不在本地解释 URI 或跟随链接。
- 请求沿用 tool_timeout_sec，不驱动 input-required，不做自动重试。参数映射限 4096 UTF-8 字节，URI 限 2048 字符。SDK 接收并解析后对资源和 Prompt 响应重新编码检查 1 MiB，**这不是传输层内存上限**。文本快照最多 32768 字符或 256 片段，截断有标记。Blob、图片、外部嵌入内容显示省略说明。资源保留来源、URI、MIME 和文本字节数。Prompt 保留服务、名称、参数及消息顺序，角色仅为正文标签。
- 模型结果作为 ToolResultMessage 进入上下文。用户确认后的外部文本是 UserMessage 的一部分，遵循现有预算、压缩和会话恢复规则。未发送预览、连接及开关不写入会话。历史恢复、Tree 和 Fork 无须重新访问外部数据。

### 空闲边界与同步

管理操作使用 Agent 维护互斥。刷新在同一 Client 重新发现工具和已经加载的其他目录，构建临时映射并检查冲突及预算，成功才同步发布。新增、身份或定义变化的工具需手动启用，删除立即失效，不变项保留本实例开关。失败暂停旧目录，检查错误后显式刷新或重连。重复连接或断开报错，required 服务禁止普通断开。重连替换连接所有者，不重放不确定调用。

打开 watch_changes 后，现代协议使用 SDK listen 的真实确认范围，旧协议接收服务端主动通知。变更只标记 stale，重新打开 /mcp 可检查状态，用户决定何时刷新。监听丢失标为 lost，不自动重新订阅，部分 HTTP 服务不提供事件流。客户端无法保证远端实现不在运行中改变。

## Phase 13.4 · 选择范围与故障恢复

- 绑定后，完整选择的 Agent 继续跟随 Manager 的工具开关。若 SDK 只传入可选工具的一部分，维护时保留这个子集，三个通用资源入口也遵循同一规则。对同一绑定调用 `with_exposure` 的结果可以随刷新和重连延续。发布始终采用新目录的处理函数，配置禁止、待启用和失效工具不因旧选择而重新获得资格。
- `manager.get_tools()` 返回 Manager 当前可提供的工具，`agent.tool_catalog()` 表示 Agent 选定的范围。SDK 如需扩大子集，可在空闲时通过 `agent.set_active_tools(...)` 显式提供新的完整选择。只向 Agent 交付的工具名单与 Manager 侧可用项相同，系统按完整选择处理。
- 维护允许暂时缺少强制指定函数。重连成功后仍按原 tool_choice 校验。断开时强制调用不会降级为普通回答。
- 模型调用资源列表、模板列表或资源读取时，参数不合法、URI 未列出、明确的无效请求或方法拒绝会返回普通错误。收到无法确认结果的 MCP 内部错误、网关故障或断线时，当前批次以 execution_unknown 停止。超时和取消仍走既有中断路径。先核实外部状态，再明确确认恢复。恢复只补齐历史配对，未启动的同批次调用标为 not_executed，不重发请求。直接使用 SDK 浏览时，异常通过 MCPError 及其子类报告，不建立虚构的 Agent 调用。

尚未实现自动重连、OAuth、Sampling、Elicitation、Roots、Apps、项目级自动发现或持久化目录。另有显式收费验收命令 `python -X utf8 -m examples.mcp_demo.verify_capabilities`，仅在已获授权的官方 API 环境中运行。
