"""Idle local management. No synthetic messages, tool calls or runs."""

import json
import secrets

from pydantic import ValidationError

from agent_harness.memory import (
    MemoryCandidate,
    MemoryErrorBase,
    MemorySource,
    RevisionConflict,
)
from agent_harness.memory.types import check_sensitive

OFF = (
    "长期记忆未启用。请在可信 TOML 的 [memory] 设置 enabled = true，使用普通持久会话。"
)
HELP = "list [user|project] · archived · search 关键词 · show ID · add user|project 主题 | 正文 · edit ID 版本 主题 | 正文 · pin/unpin/delete ID 版本 · cancel"
WARNING = "删除长期记忆不会重写原始 Session 历史，也不会清除已有导出。"


def label(r):
    return f"{'★ ' if r.pinned else ''}{r.scope.value} · {r.subject} · v{r.revision}"


def detail(r, manager=None):
    body = f"{label(r)} · {r.memory_type.value} · {r.status.value}\n{r.id}\n{r.content}"
    if manager and manager.created_automatically(r.id):
        src = r.sources[0]
        body += f"\n来源 · 自动提取 · Session {src.session_id}\nRun {src.run_id} · 消息 {src.message_id}"
    return body


class Management:
    def __init__(self, agent):
        self.agent = agent
        self.pending = None

    def command(self, arg):
        if self.agent.is_running or self.agent.requires_recovery:
            raise ValueError("请在空闲且恢复完成后管理记忆。")
        m = self.agent.memory_manager
        if not m or not m.scopes:
            return OFF
        try:
            return self._execute(m, arg)
        except RevisionConflict:
            raise ValueError("版本冲突，请重新读取后再编辑。") from None
        except MemoryErrorBase as exc:
            raise ValueError(str(exc)) from None
        except (ValueError, TypeError, ValidationError):
            raise ValueError("请检查记忆参数、ID 和版本。" + HELP) from None

    def _execute(self, m, arg):
        verb, _, rest = arg.strip().partition(" ")
        pending, self.pending = self.pending, None
        if verb == "confirm":
            if not pending or rest != pending[0]:
                raise ValueError
            result = pending[1]()
            if result.action in ("blocked", "conflict"):
                return f"{result.action} · 记忆未改动。"
            return result.action + (
                "\n" + detail(result.record) if result.record else ""
            )
        if verb == "cancel":
            return "已取消。"
        if verb in ("", "list", "archived", "search"):
            rows = (
                m.search(rest, limit=50)
                if verb == "search"
                else m.list_memories(
                    scope=rest or None,
                    status="archived" if verb == "archived" else "active",
                    limit=50,
                )
            )
            return "\n".join(
                [
                    "Memory · 最多 50 条 · " + HELP,
                    *[f"{label(r)} · {r.id}" for r in rows],
                ]
            )
        if verb == "show":
            row = m.get(rest, include_inactive=True)
            return detail(row, m) if row else "未找到记忆。"
        key, _, tail = rest.partition(" ")
        if verb == "add":
            if key not in m.scopes:
                raise ValueError
            body = tail
            row = None
        else:
            rev, _, body = tail.partition(" ")
            row = m.get(key, include_inactive=True)
            if not row or row.revision != int(rev):
                raise RevisionConflict
        if verb in ("add", "edit"):
            title, sep, content = body.partition("|")
            if not sep:
                raise ValueError
            # Also accept a quoted JSON string for exact multiline text.
            content = content.strip()
            if content.startswith('"'):
                content = json.loads(content)
            c = MemoryCandidate(
                subject=title,
                content=content,
                memory_type=row.memory_type if row else "semantic",
                sources=[MemorySource(kind="user")],
            )
            check_sensitive(c)
            if any(
                k and (k in c.subject or k in c.content)
                for k in self.agent._credentials
            ):
                raise ValueError

            def apply():
                if row:
                    return m.update(
                        row.id,
                        dict(subject=c.subject, content=c.content),
                        expected_revision=row.revision,
                    )
                return m.remember(c, scope=key)

            preview = f"{label(row) if row else key} → {c.subject}\n" + json.dumps(
                content, ensure_ascii=False
            )
        elif verb in ("pin", "unpin", "delete") and not body:

            def apply():
                if verb == "delete":
                    return m.forget(row.id, expected_revision=row.revision)
                return m.pin(row.id, verb == "pin", expected_revision=row.revision)

            preview = detail(row)
            if verb == "delete":
                preview += "\n" + WARNING
        else:
            raise ValueError
        code = secrets.token_hex(4)
        self.pending = (code, apply)
        return f"确认 {verb} · {preview}\n/memory confirm {code}"
