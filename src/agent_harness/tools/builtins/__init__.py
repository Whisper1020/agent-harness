import asyncio
import json
from concurrent.futures import Future
from dataclasses import replace
from time import perf_counter
from typing import Annotated, Literal

from pydantic import Field

from agent_harness.skills.registry import LoadSkillArgs
from agent_harness.tools import PermissionDecision, ToolContext, ToolRegistry, tool
from agent_harness.tools.validation import argument_snapshot
from agent_harness.workspaces.locks import access, relative

from .files import (
    MAX_BYTES,
    MAX_FILE,
    Workspace,
    apply_change,
    prepare,
    read_file,
    result,
    snapshot,
)
from .shell import SHELL, executable, execute

PermissionMode = Literal["read-only", "ask", "auto-approve"]
PathArg = Annotated[str, Field(min_length=1, max_length=4096)]
FileText = Annotated[str, Field(max_length=MAX_FILE)]
Command = Annotated[str, Field(min_length=1, max_length=16384)]
Timeout = Annotated[float, Field(gt=0, le=120, allow_inf_nan=False)]


class Builtins:
    def __init__(
        self,
        root,
        *,
        protected=(),
        mode="ask",
        broker=None,
        excluded_env=(),
        file_search=False,
        lease=None,
    ):
        self.workspace = Workspace(root, protected)
        self.file_search = file_search
        self.lease = lease
        self.versions = {}
        self.managed = lease is not None
        self.mode = mode
        self.broker = broker
        self.secrets = set()
        self.excluded_env = {k.upper() for k in excluded_env}
        self.registry = ToolRegistry()
        self.extension_tools = frozenset()
        self.mcp = None

        @tool
        def read(
            path: PathArg,
            offset: Annotated[int, Field(ge=1)] = 1,
            limit: Annotated[int, Field(ge=1)] = 2000,
        ):
            """Read actual UTF-8 workspace file contents with 1-based line numbers; paginate with offset."""
            try:
                if self.lease:
                    path = str(relative(path))
                target = self.workspace.path(path)
                with access(target):
                    if self.managed:
                        try:
                            stamp = snapshot(target)[1]
                        except ValueError:
                            stamp = None
                    response = read_file(self.workspace, path, offset, limit)
                    if self.managed and stamp is not None:
                        if snapshot(target)[1] != stamp:
                            return result("version_conflict", error=True)
                        self.versions[target.parts] = stamp
                response.content[0].text = self.redact(response.content[0].text)
                if len(response.content[0].text.encode()) > MAX_BYTES:
                    return result(
                        "Redacted output exceeds limit; request fewer lines.",
                        truncated=True,
                    )
                return response
            except (ValueError, OSError) as exc:
                return self.failure(exc)

        def change(name, args, context, begin_commit):
            started = perf_counter()
            plan = None
            try:
                target = self.workspace.path(args["path"])
                with access(
                    target, write=True, owner=self.lease.id if self.lease else None
                ):
                    _, stamp = snapshot(target)
                    if self.managed and self.versions.get(target.parts) != stamp:
                        raise ValueError("version_conflict")
                    plan = prepare(self.workspace, name, args)
                    if (
                        context.approved_state != (plan.path, plan.stamp)
                        or plan.stamp != stamp
                    ):
                        raise ValueError(
                            "Approval absent or file changed since review."
                        )
                    response = apply_change(self.workspace, plan, begin_commit)
                    if self.managed:
                        after, new = snapshot(target)
                        if after != plan.after or not new:
                            raise ValueError("post_write_uncertain")
                        self.versions[target.parts] = new
                        if self.lease:
                            self.lease.record(
                                relative(args["path"]).as_posix(),
                                plan.operation,
                                stamp,
                                new,
                                "written",
                                None,
                                started,
                            )
                    response.details["diff"] = self.redact(plan.diff)
                    return response
            except (ValueError, OSError, asyncio.CancelledError) as exc:
                if self.lease:
                    self.lease.failure(args["path"], name, exc, started, plan)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return self.failure(exc)

        async def run_change(name, args, context):
            loop = asyncio.get_running_loop()
            owner = asyncio.current_task()

            def begin_commit():
                # Serialize the decision with cancel() on the owning event loop.
                decision = Future()

                def decide():
                    decision.set_result(not owner.cancelling())

                loop.call_soon_threadsafe(decide)
                return decision.result()

            worker = asyncio.create_task(
                asyncio.to_thread(change, name, args, context, begin_commit)
            )
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                while not worker.done():
                    try:
                        await asyncio.wait({worker})
                    except asyncio.CancelledError:
                        continue
                if not worker.cancelled():
                    worker.exception()
                raise

        @tool
        async def write(path: PathArg, content: FileText, context: ToolContext):
            """Create or explicitly overwrite a complete UTF-8 file; use edit for local changes."""
            return await run_change("write", dict(path=path, content=content), context)

        @tool
        async def edit(
            path: PathArg, old_text: FileText, new_text: FileText, context: ToolContext
        ):
            """Replace one unique exact text match in an existing workspace file. Read it first."""
            return await run_change(
                "edit", dict(path=path, old_text=old_text, new_text=new_text), context
            )

        @tool(
            name=SHELL,
            description=f"Execute a non-interactive {SHELL} command in the working directory. No OS sandbox. Interpreter: {executable(self.workspace.root) or 'unavailable'}.",
        )
        async def shell(command: Command, context: ToolContext, timeout: Timeout = 60):
            if context.approved_state != (SHELL, command):
                return result("Shell approval missing.", error=True)
            return await execute(
                command,
                timeout,
                self.workspace.root,
                context.on_output,
                self.secrets,
                self.excluded_env,
            )

        @tool
        def find_files(query: PathArg):
            """Find up to 100 allowed workspace files by a literal filename substring."""
            import os
            from pathlib import Path

            matches = []
            for base, dirs, names in os.walk(self.workspace.root):
                for name in sorted(dirs + names):
                    try:
                        value = str(
                            (Path(os.path.relpath(base, self.workspace.root))) / name
                        )
                        self.workspace.path(
                            str(relative(value)), directory=name in dirs
                        )
                    except (OSError, ValueError):
                        if name in dirs:
                            dirs.remove(name)
                        continue
                    if name in names and query.casefold() in name.casefold():
                        matches.append(self.redact(value))
                        if len(matches) >= 100:
                            return result("\n".join(matches)[:8192], truncated=True)
            return result("\n".join(matches)[:8192] or "No matches.")

        if file_search:
            self.registry.register(replace(find_files, source="builtin"))
        for item in (read, write, edit, shell):
            self.registry.register(replace(item, source="builtin"))

        self.original = {n: self.registry.get(n) for n in self.registry.list_names()}

    def active(self):
        names = ["read"] if self.mode == "read-only" else self.registry.list_names()
        if self.mode == "read-only" and self.file_search:
            names.append("find_files")
        if self.mode == "read-only" and self.registry.contains("search_memory"):
            from agent_harness.memory.tools import SearchMemory

            if type(self.registry.get("search_memory")) is SearchMemory:
                names.append("search_memory")
        if self.mode == "read-only" and self.registry.contains("load_skill"):
            names.append("load_skill")
        if self.mcp and self.mode != "read-only":
            return self.mcp.combine(self.registry.select(names))
        return self.registry.select(names)

    def description(self):
        text = f"Permission: {self.mode} | cwd: {self.workspace.root} | tools: {', '.join(self.active().list_names())}"
        if self.mode == "auto-approve":
            text += "\nTrusted workspaces only: changes and shell commands run without confirmation. Shell has current-user access outside the workspace; no OS sandbox."
        if self.extension_tools and self.mode != "read-only":
            text += "\nExtension tools: " + ", ".join(sorted(self.extension_tools))
        return text

    def redact(self, text):
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return text

    def failure(self, exc):
        message = exc.strerror if isinstance(exc, OSError) else str(exc)
        return result(self.redact(message or "File operation failed."), error=True)

    async def authorize_external(self, name, operation, preview, notify):
        """User-initiated access. No synthetic model call or history entry."""
        if self.mode == "auto-approve":
            return True
        if self.mode != "ask" or self.broker is None or notify is None:
            return False
        return (
            await self.broker.request(
                "", name, self.workspace.root, operation, self.redact(preview), notify
            )
            is True
        )

    async def check(self, call, validated_args, context):
        name = call.name
        if context.cwd.resolve() != self.workspace.root:
            return PermissionDecision(False)
        if name == "load_skill" and (
            name in self.extension_tools or type(validated_args) is not LoadSkillArgs
        ):
            return PermissionDecision(False)
        extension = name in self.extension_tools
        external = context.external_source
        search = context.internal_search
        if (
            not search
            and not context.delegation
            and not context.memory_review
            and not context.memory_search
            and not external
            and not extension
            and not self.registry.contains(name)
        ):
            return PermissionDecision(False)
        forced = context.required_approval
        readonly = (
            context.delegation
            or search
            or context.memory_search
            or name in ("read", "load_skill")
            or (
                self.file_search
                and name == "find_files"
                and not extension
                and not external
            )
        )
        if readonly and not forced:
            return PermissionDecision(True)
        if not readonly and self.mode not in ("ask", "auto-approve"):
            return PermissionDecision(False)
        ask = self.mode == "ask" or bool(forced)
        args = (
            call.arguments
            if extension or external or search
            else validated_args.model_dump()
        )
        if context.memory_review or context.memory_search:
            operation = context.memory_review or "search long-term memory"
            state = None
            preview = json.dumps(args, ensure_ascii=False)
        elif context.delegation:
            operation = "manage subagent"
            state = None
            preview = json.dumps(args, ensure_ascii=True)
        elif search:
            operation = "search local tool metadata"
            state = None
            preview = json.dumps(args, ensure_ascii=True)
        elif name == "load_skill":
            operation = "load registered skill instructions"
            state = None
            preview = json.dumps(args, ensure_ascii=True)
        elif (
            self.file_search and name == "find_files" and not extension and not external
        ):
            operation = "find files"
            state = None
            preview = json.dumps(args)
        elif name == "read":
            try:
                self.workspace.path(args["path"])
            except (ValueError, OSError) as exc:
                return PermissionDecision(
                    False, public_reason=self.failure(exc).content[0].text
                )
            operation = "read file"
            state = None
            preview = json.dumps(args, ensure_ascii=True)
        elif extension or external:
            operation = (
                external or "execute trusted Python extension (current user privileges)"
            )
            if forced:
                args = argument_snapshot(validated_args)
            try:
                preview = json.dumps(args, ensure_ascii=True, allow_nan=False)
            except (TypeError, ValueError):
                return PermissionDecision(
                    False, public_reason="Cannot preview validated arguments safely."
                )
            if any(key in json.dumps(args, ensure_ascii=False) for key in self.secrets):
                return PermissionDecision(False)
            state = None
        elif name == SHELL:
            operation = "execute shell (current user privileges)"
            preview = json.dumps(args, ensure_ascii=True)
            state = (SHELL, args["command"])
        else:
            try:
                started = perf_counter()
                if self.lease:
                    self.lease.authorize(args["path"])

                def review():
                    target = self.workspace.path(args["path"])
                    with access(
                        target, write=True, owner=self.lease.id if self.lease else None
                    ):
                        if (
                            self.managed
                            and self.versions.get(target.parts) != snapshot(target)[1]
                        ):
                            raise ValueError("version_conflict")
                        return prepare(self.workspace, name, args)

                plan = await asyncio.to_thread(review)
                if self.managed and self.versions.get(plan.path.parts) != plan.stamp:
                    raise ValueError("version_conflict")
            except (ValueError, OSError) as exc:
                if self.lease:
                    self.lease.failure(args["path"], name, exc, started)
                return PermissionDecision(
                    False, public_reason=self.failure(exc).content[0].text
                )
            operation = plan.operation
            preview = json.dumps({"target": str(plan.path), **args}, ensure_ascii=True)
            state = (plan.path, plan.stamp)
            if ask:
                preview += "\nDiff: " + json.dumps(
                    self.redact(plan.diff), ensure_ascii=True
                )
        if any(
            key in value
            for value in args.values()
            if isinstance(value, str)
            for key in self.secrets
        ):
            return PermissionDecision(
                False, "Operation includes a configured credential."
            )
        if ask:
            if forced and not (
                context.memory_review and forced == "Confirm long-term memory write"
            ):
                operation += " | Hook approval required: " + self.redact(forced)
            if not self.broker or not context.on_approval:
                return PermissionDecision(
                    False,
                    public_reason="Memory write requires interactive confirmation."
                    if context.memory_review
                    else "Hook requires interactive approval."
                    if forced
                    else "Interactive approval required.",
                )
            if len(preview.encode()) > MAX_BYTES:
                return PermissionDecision(
                    False,
                    public_reason="Change too large to review; request a smaller edit.",
                )
            allowed = await self.broker.request(
                call.id,
                name,
                self.workspace.root,
                operation,
                self.redact(preview),
                context.on_approval,
            )
            if allowed is not True:
                return PermissionDecision(False)
        return PermissionDecision(True, approved_state=state, user_approved=ask)
