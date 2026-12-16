"""Front-end independent slash command names and argument conventions."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    arguments: str = ""
    during_run: bool = False
    source: str = "builtin"


BUILTINS = (
    Command("/help", "命令与快捷键", during_run=True),
    Command("/model", "选择模型", "[ALIAS]"),
    Command("/status", "运行状态和队列", during_run=True),
    Command("/context", "查看上下文用量"),
    Command("/compact", "压缩当前上下文", "[说明]"),
    Command("/session", "当前会话"),
    Command("/new", "新建会话"),
    Command("/resume", "搜索并恢复会话", "[ID]"),
    Command("/name", "命名当前会话", "NAME"),
    Command("/tree", "切换当前会话的分支", "[ID|root]"),
    Command("/fork", "从节点创建独立会话", "[ID|root]"),
    Command("/permission", "查看或切换权限", "[MODE]"),
    Command("/memory", "查看或管理长期记忆", "[操作]"),
    Command("/skills", "查看技能与目录状态", during_run=True),
    Command("/skill:", "选择技能并填写任务", "NAME TASK"),
    Command(
        "/mcp", "管理 MCP 服务器和工具", "[ACTION] [SERVER] [TOOL]", during_run=True
    ),
    Command("/resources", "浏览或预览外部资源", "[SERVER [URI]]"),
    Command("/templates", "浏览资源模板", "[SERVER [TEMPLATE JSON]]"),
    Command("/prompts", "浏览或预览外部提示", "[SERVER [NAME JSON]]"),
    Command("/extensions", "查看扩展、工具与 Hook", during_run=True),
    Command("/follow", "排队后续任务", "TEXT", True),
    Command("/cancel", "取消当前操作", during_run=True),
    Command("/recover", "检查或补齐中断的工具批次", "[确认参数]"),
    Command("/reset", "重置对话"),
    Command("/exit", "退出", during_run=True),
    Command("/approve", "允许单次操作", "REQUEST_ID", True),
    Command("/deny", "拒绝操作", "REQUEST_ID", True),
)
RESERVED = frozenset(c.name[1:] for c in BUILTINS if ":" not in c.name)
SESSION_COMMANDS = {"/new", "/name", "/resume", "/tree", "/fork", "/session"}
ACK = "--acknowledge-uncertain-execution"


def catalog(extensions):
    commands = {c.name: c for c in BUILTINS}
    if extensions:
        for name, description in extensions.commands.items():
            key = "/" + name
            commands[key] = Command(
                key, description or "扩展命令", "[参数]", source="extension"
            )
    return commands


def parse_command(text):
    parts = text.strip().split(maxsplit=1)
    name = parts[0]
    arg = parts[1] if len(parts) > 1 else ""
    return name, arg, text.strip()[: -len(arg)] if arg else name + " "
