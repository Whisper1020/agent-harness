import unicodedata
from collections.abc import Callable

from agent_harness.agent.progress import (
    CompactionEnd,
    MessageCommitted,
    ModelProgress,
    PermissionRequested,
    PermissionResolved,
    RunEnd,
    RunStart,
    ToolCallEnd,
    ToolCallStart,
    ToolExecutionUpdate,
    TurnEnd,
    TurnStart,
)
from agent_harness.core.messages import AssistantMessage, TextBlock
from agent_harness.llm.events import TextDeltaEvent


def safe(text: str) -> str:
    # Escape the introducers as well as standalone cursor/control characters.
    return "".join(
        ch if ch in "\n\t" or unicodedata.category(ch) not in {"Cc", "Cs"} else "�"
        for ch in text
    )


def continued(text):
    return "\n| ".join(text.splitlines())


def usage(u):
    if not u:
        return "unknown"
    details = [
        f"{label}={value}"
        for label, value in (
            ("cache_read", u.cached_input_tokens),
            ("cache_write", u.cache_creation_input_tokens),
            ("reasoning", u.reasoning_tokens),
        )
        if value is not None
    ]
    return " ".join([f"{u.input_tokens}/{u.output_tokens}", *details])


class Renderer:
    def __init__(self, write: Callable[[str], None], *, interactive=False, stream=None):
        self.write = write
        self.interactive = interactive
        self.stream = stream
        self.queued = {}
        self.live_calls = set()
        self.preview = ""
        self.refresh = lambda: None
        self.streamed_parts = []

    def line(self, text):
        self.write(safe(text))

    def accepted(self, kind, message_id):
        self.queued[message_id] = kind
        hint = " (after current tool batch)" if kind == "Steering" else ""
        self.line(f"[{kind} queued] {message_id}{hint}")

    def handle_event(self, event):
        from agent_harness.subagents import SubagentEvent

        if isinstance(event, SubagentEvent) and event.kind != "progress":
            self.line(event.describe())
        if isinstance(event, RunStart):
            if self.interactive:
                self.line(f"[Run started] {event.run_id}")
        elif isinstance(event, TurnStart):
            self.streamed_parts.clear()
            if self.interactive:
                self.line(f"[Turn {event.turn_index}]")
        elif isinstance(event, ModelProgress) and isinstance(
            event.event, TextDeltaEvent
        ):
            delta = safe(event.event.delta)
            if delta and self.stream is not None:
                self.stream(delta)
                self.streamed_parts.append(delta)
            if self.interactive:
                self.preview = (self.preview + delta)[-600:]
                self.refresh()
        elif isinstance(event, MessageCommitted):
            msg = event.message
            kind = self.queued.pop(msg.id, None) if hasattr(msg, "id") else None
            if kind:
                self.line(f"[{kind} committed] {msg.id}")
            if isinstance(msg, AssistantMessage):
                self.preview = ""
                self.refresh()
                text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
                if self.interactive and text:
                    self.line(f"Assistant > {continued(text)}")
                elif self.stream is not None:
                    draft = "".join(self.streamed_parts)
                    committed = safe(text)
                    if committed.startswith(draft):
                        if committed or draft or msg.stop_reason == "stop":
                            self.stream(committed[len(draft) :] + "\n")
                    else:
                        self.stream("\n")
                        self.line("Draft revised. The committed text follows.")
                        self.stream(committed + "\n")
        elif isinstance(event, CompactionEnd):
            outcome = (
                event.diagnostic or f"{event.before} -> {event.after} estimated tokens"
            )
            self.line(
                f"[Compaction {event.reason}] {outcome}; summary calls={event.model_calls} actual tokens(in/out)={usage(event.usage)}"
            )
        elif isinstance(event, PermissionRequested):
            r = event.request
            self.line(
                f"[Approval required] {r.operation} | {r.name} | cwd={continued(r.cwd)}\n{r.preview}\n/approve {r.id}   /deny {r.id}"
            )
        elif isinstance(event, PermissionResolved):
            self.line(f"[Approval {event.status}] {event.request.id}")
        elif isinstance(event, ToolExecutionUpdate):
            self.live_calls.add(event.tool_call_id)
            self.line("[Shell output] " + continued(event.output))
        elif isinstance(event, ToolCallStart):
            self.line(
                f"[Tool requested] {continued(event.tool_name)} ({continued(event.tool_call_id)})"
            )
        elif isinstance(event, ToolCallEnd):
            streamed = event.tool_call_id in self.live_calls
            self.live_calls.discard(event.tool_call_id)
            if event.message is None:
                self.line(f"[Tool {event.status}] {event.tool_name}")
            else:
                msg = event.message.message
                label = "error" if msg.is_error else "result"
                text = "".join(b.text for b in msg.content)
                details = event.message.details or {}
                summary = (
                    f"exit={details['exit_code']}"
                    if streamed and "exit_code" in details
                    else text[:500]
                )
                self.line(
                    f"[Tool {label}] {continued(event.tool_name)}: {continued(summary)}"
                )
                if details.get("diff"):
                    self.line(
                        "[Diff] " + str(details["diff"])[:2048].replace("\n", "\n| ")
                    )
        elif isinstance(event, TurnEnd):
            if self.preview:
                self.line("[Draft not committed]")
            self.preview = ""
            self.refresh()
            if self.interactive:
                self.line(f"[Turn {event.turn_index} ended] {event.reason}")
        elif isinstance(event, RunEnd):
            r = event.result
            self.line(
                f"[{r.stop_reason}] turns={r.turn_count} model_calls={r.model_call_count} model_attempts={r.model_attempt_count} tools={r.tool_call_count} tokens(in/out)={usage(r.usage)}"
            )
            if r.tree:
                self.line(r.tree.describe())
            if r.compaction_attempts:
                self.line(
                    f"Compactions={r.compaction_successes}/{r.compaction_attempts} summary_calls={r.summary_calls} summary_tokens(in/out)={usage(r.summary_usage)}"
                )
            if r.error_message:
                self.line(r.error_message)
            for kind, messages in (
                ("Steering", r.pending_steering),
                ("Follow-up", r.pending_follow_up),
            ):
                for msg in messages:
                    self.line(f"[{kind} unprocessed] {msg.id} {msg.content[0].text}")
            self.queued.clear()
            if r.interrupted_batch:
                self.line("Interrupted tool batch. Inspect with /recover.")
