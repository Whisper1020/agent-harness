"""Presentation of calls. Only committed results can mark a call successful."""

import json
from dataclasses import dataclass

from rich.text import Text

from .adapter import LOG_LIMIT, StreamFilter
from .view import ToolRow


@dataclass
class Call:
    name: str
    target: str
    detail: str
    group: str | None
    started: float | None = None
    row: ToolRow | None = None
    live: str = ""
    filter: StreamFilter | None = None

    @classmethod
    def from_block(cls, block, group, clean):
        args = block.arguments
        raw = (
            json.dumps(args, ensure_ascii=False) if args is not None else "参数无法解析"
        )
        key = {
            "read": "path",
            "edit": "path",
            "write": "path",
            "load_skill": "name",
            "shell": "command",
            "bash": "command",
            "powershell": "command",
        }.get(block.name)
        target = str((args or {}).get(key, raw))
        return cls(
            clean(block.name),
            clean(target).replace("\n", " ")[:160],
            clean(raw)[:2048],
            group,
        )

    def describe(self):
        return f"{self.name}  {self.detail}"

    def update(self, output):
        self.live = (self.live + self.filter.feed(output))[-LOG_LIMIT:]
        self.row.replace_lines([self.describe(), self.live])

    def finish(self, message, details, elapsed, clean):
        self.live = ""
        self.filter = None
        code = details.get("error_code")
        state, summary = (
            {
                "permission_denied": ("denied", "权限拒绝"),
                "hook_blocked": ("blocked", "Hook 阻止"),
                "execution_unknown": ("error", "执行状态未知"),
                "not_executed": ("cancelled", "未执行"),
            }.get(str(code), ("error", "失败"))
            if message.is_error
            else ("done", "完成")
        )
        if type(details.get("exit_code")) is int:
            summary += f" · exit {details['exit_code']}"
        body = clean("".join(block.text for block in message.content))
        if details.get("diff") and not message.is_error:
            body += "\n实际修改\n" + clean(str(details["diff"]))
        if len(body) > LOG_LIMIT:
            body = (
                body[: LOG_LIMIT // 2] + "\n… 仅显示首尾 …\n" + body[-LOG_LIMIT // 2 :]
            )
        self.row.replace_lines([self.describe(), body])
        self.row.show_status(state, elapsed, summary)


def proposal(request, clean):
    # Keep JSON escapes for control characters, including embedded newlines.
    payload, _, diff = request.preview.partition("\nDiff: ")
    question = f"是否允许执行 {clean(request.name)}？"
    operation, _, hook = request.operation.partition(" | Hook approval required: ")
    reason = {
        "create": "创建新文件",
        "overwrite": "覆盖现有文件",
        "edit": "替换文件中的指定文本",
        "read file": "读取文件",
        "load registered skill instructions": "加载已注册技能",
        "execute shell (current user privileges)": "以当前用户权限执行命令",
        "execute trusted Python extension (current user privileges)": "以当前用户权限执行扩展",
    }.get(operation, operation)
    if hook:
        reason = "Hook 要求审批 · " + hook
    try:
        args = json.loads(payload)
        payload = json.dumps(args, ensure_ascii=False)
        action = {
            "create": "创建",
            "overwrite": "覆盖",
            "edit": "修改",
            "read file": "读取",
        }.get(operation)
        if isinstance(args, dict):
            target = next(
                (
                    args[k]
                    for k in ("path", "command", "name")
                    if isinstance(args.get(k), str)
                ),
                "",
            )
            if action and target:
                question = f"是否允许{action} {clean(target)}？"
            elif target:
                question = f"是否允许执行 {clean(request.name)} · {clean(target)}？"
        if diff:
            diff = json.loads(diff)
    except ValueError:
        pass
    # Keep the subject and reason in the controls while the user reads history.
    # Full values remain available in the scrollable request, including long commands.
    summary = (
        Text(" ".join(question.splitlines()), style="bold #edaa80"),
        Text(
            " ".join(clean(request.name + "  ·  " + reason).splitlines()),
            style="#dededb",
        ),
    )
    title = Text(clean(request.name + "  ·  " + request.operation), style="#dededb")
    title.append("\n工作目录  " + clean(request.cwd), style="not bold #999c9d")
    title.append("\n" + clean(payload), style="not bold #bcbdbb")
    if diff:
        title.append("\n拟议修改 · 尚未执行", style="not bold #e4bc72")
    for line in clean(diff).splitlines():
        color = (
            "#89d6a7"
            if line.startswith("+")
            else "#ef8e88"
            if line.startswith("-")
            else "#acb2ba"
        )
        title.append("\n" + line, style=f"not bold {color}")
    return summary, title
