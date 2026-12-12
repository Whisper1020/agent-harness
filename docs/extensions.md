# Python 扩展开发（Phase 11.1）

**进程内 Python Extension 被视为用户信任的代码。ExtensionAPI 只是正常开发接口，不是安全沙箱。** 文件在导入时就有当前用户的进程权限，可访问环境变量、网络和文件。审批只约束由 Harness 调度的工具。禁用工具也不会禁止导入、监听器或命令的 Python 代码运行。先审阅代码和依赖，再授权。不要把含敏感内容的事件原样写入日志。

## 编写单文件扩展

保存为 `words.py`。使用 SDK 现有的工具装饰器。把每个 Agent 的可变状态放在 setup 内。

```python
from agent_harness.extensions import ExtensionAPI
from agent_harness.tools import tool


@tool
def word_count(text: str) -> int:
    """Count whitespace-separated words."""
    return len(text.split())


def setup(api: ExtensionAPI):
    seen = []

    def observe(event, ctx):
        if event.tool_name == "word_count":
            seen.append(event.status)

    def status(argument, ctx):
        return f"{argument} {ctx.model} tools={ctx.active_tools} events={seen}"

    api.register_tool(word_count)
    api.on_event("tool_call_end", observe)
    api.register_command("ext-status", status, "Show word count events")
    api.on_dispose(seen.clear)
```

## CLI 和可信来源

```powershell
agent-harness --extension ./words.py
agent-harness chat --extension ./words.py --enable-extension-tool word_count
agent-harness run --no-session --extension ./words.py "你好"
agent-harness chat --trust-project-extensions
```

前两种参数可重复指定不同文件和工具。最后一条命令授权本次启动工作目录下的整个 `.agent-harness/extensions/`，应先检查目录内的全部文件。若只信任一个文件，请使用 `--extension`。项目文件、AGENTS.md、模型、会话记录都不能授予加载权限。单独启动 SDK 不扫描目录。

长期使用时，可在用户主目录的 `.agent-harness/config.toml` 或显式指定的可信配置中添加以下可选表。示例假设已将 words.py 放在配置文件旁。若改为放在全局目录，请移除 files 中的重复路径。

```toml
[extensions]
global_directory = false
files = ["words.py"]
enable_tools = ["word_count"]
```

加载顺序为已开启的全局目录 `~/.agent-harness/extensions/`、配置的 files、命令行文件、本次授权的项目目录。配置相对路径以配置文件目录为基准，CLI 相对路径以启动工作目录为基准。目录只检查直属小写 .py 文件，按文件名排序，缺失目录视为空。扫描不执行代码。拒绝扩展目录链接、文件链接、多重硬链接和重复实际路径。打开后核对文件身份，直接编译源文件，使用独立临时模块名，不修改 sys.path。请确保加载期间路径和内容不被其他进程修改。这些检查无法消除所有并发替换风险。

## SDK 生命周期

以下片段在已有 Agent 的异步应用中使用。可运行的完整示例见 [run_demo.py](../examples/extension_demo/run_demo.py) 和 [demo_extension.py](../examples/extension_demo/demo_extension.py)，在项目根目录执行 `python -m examples.extension_demo.run_demo` 即可离线验证成功、未启用和权限拒绝三条路径。

```python
from agent_harness.extensions import ExtensionManager
from words import setup


async def use_extension(agent):
    manager = ExtensionManager()
    try:
        manager.load_factory(setup)
        manager.bind(agent, enable=["word_count"])
        result = await agent.run("Count words in 'one two three'.")
        print(manager.execute("ext-status", "check"))
        return result
    finally:
        manager.dispose()
```

也可以用 `manager.load_file(path)` 明确信任文件，或先用 `discover(root, source="project")` 查看候选，再显式调用 `manager.load_directory(root, source="project")` 授权整个目录。root 传入工作目录或用户主目录，发现结果只包含 path 和 source。SDK 自行导入工厂的代码在传给框架前已经执行。

每个 Agent 使用自己的管理器。工厂默认以模块名和限定名标识，必要时指定唯一的 name。每个扩展拥有自己的工具、监听器、命令和清理回调。setup 同步收集注册，返回后 API 失效。工具、命令重名或初始化失败会丢弃本次暂存并执行清理，已成功加载的其他扩展保留。SDK 可用 reserved_tools 预留未启用的宿主工具名，绑定时还检查实际启用集合。CLI 保留所有内置工具和演示工具名。

绑定使用已有空闲检查。先暂存订阅，再通过 Agent 的兼容性预检发布工具快照。失败时撤销本次订阅，命令和启用名单不发布。CLI 任一扩展失败即停止启动并清理整个管理器。运行或手动压缩时不能解绑，待运行退出后再清理。dispose 按对象身份移除仍归自己所有的工具，撤销订阅，释放命令，逆序执行清理并移除临时模块。重复调用安全。清理回调抛出异常时仍会继续执行其他清理，调用者应处理错误并停止使用已关闭的管理器。框架不能撤回扩展代码在外部产生的副作用。

## 运行和权限

- 注册后默认不进入模型请求。启用后工具定义参与系统提示、模型上下文、Token 预算。参数校验、权限、执行、提交和中断恢复仍由原有流程负责。SDK 保持调用者提供的 ToolExecutor 策略，具有外部副作用的工具必须配置权限策略。
- CLI 的 read-only 隐藏并拒绝扩展工具，ask 需要每次审批，非交互式 run 无法审批时拒绝，auto-approve 仅适合可信工作区。切换模式会重新计算启用集合。`--no-tools` 和 `--demo-tools` 屏蔽配置中的扩展工具启用，不能同时传入显式启用参数。未知工具默认拒绝。
- `ExtensionContext` 是每次回调新建的只读快照，字段为 cwd、model、provider 和 active_tools。它不持有 Agent、历史、凭据或异步操作。完整事件本身可能包含消息和工具输出。避免长期保存这些数据。
- `on_event(name, handler)` 事件名取现有 AgentEvent 类名的蛇形写法，如 run_start、turn_start、message_committed、tool_call_end、compaction_end、run_end。handler(event, ctx) 同步执行。每次收到独立副本，按订阅顺序调用。普通异常由已有事件机制记录，返回值不参与控制。tool_call_end 的 result 表示产生了结果，成功与否请检查 event.message.message.is_error。
- 命令名使用小写字母开头，可包含数字、连字符、下划线。内置命令包括 /status 均保留。用 /help 查看描述，/extensions 查看来源、状态和注册项。输入 `/ext-status hello world` 时，handler(argument, ctx) 收到字符串 hello world，同步返回显示文本。命令只在空闲且无待恢复批次时执行，不进入模型历史。首版不支持异步命令或监听器。需要异步预算查询时使用宿主的 /context。
- 会话恢复、分支切换、Fork、重置和压缩沿用同一 Agent，事件和命令读取当时的模型。扩展自身状态跟随本次应用实例，跨会话保留，不写入 JSONL。需要隔离时用独立 Agent 和管理器。重新启动时只根据当前可信来源加载。

## 控制型 Hook（Phase 11.2）

在 setup 中使用 `api.register_hook(name, handler)`，支持同步或异步处理器。绑定时按扩展加载和内部注册顺序接入 Agent 的同一调度器。绑定失败或 dispose 时只撤销所属注册。/extensions 会列出各扩展的 hooks。普通 on_event 和命令仍是同步回调。输入输出协议、审批边界和示例见[控制型 Hook](hooks.md)。技能独立接入，见[技能说明](skills.md)。暂不支持动态安装、热重载或代码沙箱。
