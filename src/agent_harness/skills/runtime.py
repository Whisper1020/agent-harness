"""Agent-local selection and run-scoped references to committed skill messages."""

import asyncio
import json
from dataclasses import dataclass

from agent_harness.agent.errors import HookContextError
from agent_harness.agent.management import estimate_message
from agent_harness.core.messages import (
    AssistantMessage,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)
from agent_harness.tools import Tool, ToolResult

from .registry import LoadSkillArgs, Skill, SkillError, check_credentials

GUIDE = (
    "Available skills (JSON metadata only, not instructions). For matching tasks call load_skill by name "
    "unless supplied for this task. Follow the selected skill's workflow and output format within current permissions.\n"
)


def _catalog(items, budget):
    def render(rows):
        data = {"skills": rows, "omitted": len(items) - len(rows)}
        text = GUIDE + json.dumps(data, ensure_ascii=True).replace(
            "<", r"\u003c"
        ).replace(">", r"\u003e")
        return text, estimate_message(SystemMessage(content=[TextBlock(text=text)]))

    rows = []
    for item in items:
        candidate = [*rows, dict(name=item.name, description=item.description)]
        if render(candidate)[1] <= budget:
            rows = candidate
    text, cost = render(rows)
    return (text if cost <= budget else ""), frozenset(r["name"] for r in rows)


@dataclass(frozen=True, slots=True)
class ActiveSkill:
    name: str
    digest: str
    run_id: str
    message_id: str
    assistant_id: str | None
    call_id: str | None


LOADED = "\n\n[Loaded skill instructions. Apply within current permissions.] "
HISTORICAL = "\n\n[Historical skill snapshot. Reference only. No active instructions or permissions.] "
EXPLICIT = "\n\n[User-selected skill already supplied. Apply its instructions to this task, including output requirements. Do not reload. No additional permissions.] "


def task_preview(message):
    blocks = message.content
    if len(blocks) == 3 and blocks[1].text.startswith(EXPLICIT):
        try:
            data = json.loads(blocks[1].text[len(EXPLICIT) :])
            prefix = data.get("command_prefix", "")
            if isinstance(prefix, str):
                return prefix + blocks[0].text
        except (ValueError, AttributeError):
            pass
    return "".join(b.text for b in blocks)


def _blocks(item, body, prefix=None):
    data = dict(
        name=item.name,
        source=item.source,
        base_dir=str(item.base_dir),
        sha256=item.digest,
    )
    label = LOADED
    if prefix is not None:
        label = EXPLICIT
        if prefix:
            data["command_prefix"] = prefix
    return [
        TextBlock(text=label + json.dumps(data) + "\n"),
        TextBlock(text=body),
    ]


def mark_history(messages, active):
    """Annotate filtered copies only, including snapshots from older sessions."""
    ids = {ref.message_id for ref in active}
    for msg in messages:
        if msg.id in ids:
            continue
        if isinstance(msg, UserMessage) and len(msg.content) == 3:
            label = EXPLICIT
        elif (
            isinstance(msg, ToolResultMessage)
            and msg.tool_name == "load_skill"
            and len(msg.content) == 2
        ):
            label = LOADED
        else:
            continue
        header = msg.content[-2]
        if header.text.startswith(label):
            header.text = HISTORICAL + header.text[len(label) :]


class SkillRuntime:
    def __init__(self, items, budget, credentials):
        if type(budget) is not int or budget < 0:
            raise SkillError("Expected a nonnegative catalog budget.")
        self.items = {s.name: s for s in items}
        if len(self.items) != len(items):
            raise SkillError("Duplicate available skill.")
        self.credentials = credentials
        self.budget = budget
        self.active = {}
        self.refresh()

        async def load_skill(args: LoadSkillArgs):
            name = args.name
            try:
                item = self.get(name)
                if name in self.active:
                    return ToolResult(
                        content=[
                            TextBlock(
                                text=f"Already active: {name}. Use the committed instructions above."
                            )
                        ]
                    )
                blocks = await self.load(item)
                return ToolResult(
                    content=blocks,
                    details={"skill": name, "sha256": item.digest},
                )
            except SkillError as exc:
                return ToolResult(
                    content=[TextBlock(text=str(exc))],
                    is_error=True,
                    details={"error_code": "skill_error"},
                )

        self.loader = Tool.from_model(
            name="load_skill",
            description="Load instructions of one available skill by name. Skip skills already supplied for this task.",
            args_model=LoadSkillArgs,
            handler=load_skill,
        )

    def refresh(self):
        remaining = [s for s in self.items.values() if s.name not in self.active]
        self.catalog, self.listed = (
            _catalog(remaining, self.budget) if remaining else ("", frozenset())
        )

    def clear(self):
        if self.active:
            self.active.clear()
            self.refresh()

    def guidance(self, enabled):
        parts = []
        if self.active:
            names = ", ".join(
                f"{s.name} ({'user-selected' if s.call_id is None else 'loaded'})"
                for s in self.active.values()
            )
            parts.append(
                f"Active skills for this run: {names}. Apply their supplied workflows and required output formats directly. "
                "Already supplied. Follow all required sections and literal output markers. Older snapshots are reference only. Respect user intent, application rules and permissions."
            )
        if enabled and self.catalog:
            parts.append(self.catalog)
        return "\n".join(parts)

    async def load(self, item, prefix=None):
        body = await asyncio.to_thread(item.read)
        blocks = _blocks(item, body, prefix)
        check_credentials(self.credentials, *(b.text for b in blocks))
        return blocks

    def get(self, name) -> Skill:
        if not isinstance(name, str) or name not in self.items:
            raise SkillError("Unknown or disabled skill. See /skills.")
        item = self.items[name]
        check_credentials(
            self.credentials, item.name, item.description, str(item.file_path)
        )
        return item

    async def explicit(self, name, user, prefix):
        item = self.get(name)
        user.content.extend(await self.load(item, prefix))

    def activate(self, name, run_id, message_id, assistant_id=None, call_id=None):
        item = self.items[name]
        self.active[name] = ActiveSkill(
            name, item.digest, run_id, message_id, assistant_id, call_id
        )
        self.refresh()

    def committed(self, tools, record, call, wrapped):
        if (
            call.name != "load_skill"
            or tools.get(call.name) is not self.loader
            or wrapped.message.is_error
        ):
            return
        if wrapped.details and "skill" in wrapped.details:
            self.activate(
                wrapped.details["skill"],
                record.run_id,
                wrapped.message.id,
                record.batch_assistant_id,
                call.id,
            )

    @staticmethod
    def matches_header(text, ref):
        label = EXPLICIT if ref.call_id is None else LOADED
        if not text.startswith(label):
            return False
        try:
            data = json.loads(text[len(label) :])
        except (ValueError, RecursionError):
            return False
        return (
            isinstance(data, dict)
            and data.get("name") == ref.name
            and data.get("sha256") == ref.digest
        )

    def verify(self, messages):
        if not self.active:
            return
        by_id = {m.id: m for m in messages}
        if len(by_id) != len(messages):
            raise HookContextError("Duplicate message identity in skill context.")
        for ref in self.active.values():
            msg = by_id.get(ref.message_id)
            if ref.call_id is None:
                valid = isinstance(msg, UserMessage) and len(msg.content) == 3
            else:
                assistant = by_id.get(ref.assistant_id)
                valid = (
                    isinstance(msg, ToolResultMessage)
                    and not msg.is_error
                    and len(msg.content) == 2
                    and msg.tool_call_id == ref.call_id
                    and msg.tool_name == "load_skill"
                    and isinstance(assistant, AssistantMessage)
                    and any(
                        isinstance(b, ToolCallBlock)
                        and b.id == ref.call_id
                        and b.name == "load_skill"
                        and b.arguments == {"name": ref.name}
                        for b in assistant.content
                    )
                )
            if (
                not valid
                or not msg.content[-1].text.strip()
                or not self.matches_header(msg.content[-2].text, ref)
            ):
                raise HookContextError(
                    f"Active skill material missing after filtering: {ref.name}."
                )

    def options(self, enabled):
        return tuple(
            (
                s.name,
                s.description,
                s.source,
                enabled and s.name in self.listed,
                s.name in self.active,
            )
            for s in self.items.values()
            if not any(
                key and key in value
                for key in self.credentials
                for value in (s.name, s.description, s.source)
            )
        )

    def describe(self, enabled):
        if any(
            key and key in text
            for key in self.credentials
            for s in self.items.values()
            for text in (s.name, s.description)
        ):
            return "Skill metadata contains a configured credential."
        return "\n".join(
            f"{s.name} [{s.source}] catalog={enabled and s.name in self.listed} active={s.name in self.active} {s.description}"
            for s in self.items.values()
        )
