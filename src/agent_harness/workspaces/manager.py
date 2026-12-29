"""A host-owned pool. Only live in-memory leases confer authority."""

import asyncio
import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from threading import RLock
from time import perf_counter, time
from uuid import uuid4

from agent_harness.tools.builtins import Builtins
from agent_harness.tools.builtins.files import Workspace
from agent_harness.tools.builtins.shell import execute
from agent_harness.tools.errors import ToolTimeoutError

from . import git
from .locks import protect, relative, release, reserve, scopes
from .types import (
    FileChangeRecord,
    TestReport,
    WorkspaceHandle,
    WorkspacePolicy,
    WorkspaceStatus,
)


async def blocking(fn, *args):
    """Cancellation never detaches a running file/git worker."""
    worker = asyncio.create_task(asyncio.to_thread(fn, *args))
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


class Lease:
    def __init__(self, pool, handle):
        self.pool = pool
        self.id = handle.workspace_id
        self.view = handle
        self.paths = ()
        self.origin = None
        self.head = None
        self.failed_save = False

    def update(self, **kw):
        self.view = replace(self.view, **kw)

    def authorize(self, value):
        if self.view.status != "running":
            raise ValueError("workspace_closed")
        # Folded keys conservatively detect conflicts but can alias distinct
        # files. An authorization must match the grant's actual spelling.
        parts = relative(value).parts
        spec = self.view.spec
        if not any(parts == relative(f).parts for f in spec.files) and not any(
            parts[: len(prefix)] == prefix
            for prefix in (relative(d).parts for d in spec.directories)
        ):
            raise ValueError("outside_write_scope")

    def record(self, path, operation, before, after, outcome, reason, started):
        h = self.view
        row = FileChangeRecord(
            self.id,
            h.agent_id,
            h.child_run_id,
            h.workflow_id,
            path,
            operation,
            before[-1].hex() if before else None,
            after[-1].hex() if after else None,
            outcome,
            reason,
            perf_counter() - started,
        )
        self.update(changes=(*h.changes, row))
        self.pool.event(self, "file_" + outcome)
        try:
            self.pool.save(self)
        except OSError:
            self.failed_save = True

    def failure(self, path, operation, error, started, plan=None):
        try:
            path = relative(path).as_posix()
        except ValueError:
            path = "[refused]"
        code = str(error)
        if code.startswith("Expected exactly one old_text match"):
            code = "text_mismatch"
        if code not in (
            "version_conflict",
            "text_mismatch",
            "outside_write_scope",
            "unsafe_path",
            "write_scope_conflict",
            "post_write_uncertain",
        ):
            code = "file_error"
        self.record(
            path,
            operation,
            plan.stamp if plan else None,
            None,
            "unknown" if plan else "failed",
            code,
            started,
        )

    def bind(self, parent, role):
        h = self.view
        source = parent._executor.permission_policy
        self.pool.check_parent(parent, h.spec)
        protected = [
            h.root / p.relative_to(self.pool.root)
            for p in source.workspace.protected
            if p.is_relative_to(self.pool.root)
        ]
        suite = Builtins(
            h.root,
            mode="read-only" if h.spec.mode == "readonly" else "auto-approve",
            protected=protected,
            lease=self,
            file_search=source.file_search,
        )
        suite.secrets.update(k for k in (*source.secrets, *parent._credentials) if k)
        names = ["read", "find_files"]
        if h.spec.mode != "readonly":
            names += ["write", "edit"]
        return suite, [
            suite.registry.get(n)
            for n in names
            if n in role.tools and self.pool.permitted(parent, n)
        ]

    def started(self, run_id):
        self.update(status=WorkspaceStatus.RUNNING, child_run_id=run_id)
        self.pool.event(self, "started")

    def end(self, status):
        if self.view.ended_at is not None:
            return self.view
        with self.pool.lock:
            try:
                self.update(
                    status=WorkspaceStatus(status),
                    ended_at=time(),
                    resource="retained" if self.view.branch else "released",
                )
                if self.failed_save:
                    raise OSError
                self.pool.save(self)
            except OSError:
                self.update(status=WorkspaceStatus.FAILED, error="manifest_error")
            finally:
                release(self.id)
                self.pool.active.discard(self.id)
        self.pool.event(self, "ended")
        return self.view


class WorkspaceManager:
    def __init__(self, root, policy: WorkspacePolicy, *, storage, on_event=None):
        self.policy = WorkspacePolicy.model_validate(policy.model_dump())
        self.root = Path(root).resolve(strict=True)
        self.storage = Path(storage).resolve()
        if (
            not self.policy.enabled
            or not self.root.is_dir()
            or self.storage.is_relative_to(self.root)
            or self.root.is_relative_to(self.storage)
        ):
            raise ValueError("disabled_or_unsafe_storage")
        self.storage.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = RLock()
        self.active = set()
        self.leases = {}
        self.bases = {}
        self.integration_claims = set()
        self.events = []
        self.on_event = on_event
        self.loop = None
        self.grants = {s.name: s for s in self.policy.grants}

    def event(self, lease, kind):
        from agent_harness.agent.progress import notify

        h = lease.view
        item = dict(
            workspace_id=h.workspace_id,
            kind=kind,
            agent_id=h.agent_id,
            workflow_id=h.workflow_id,
            child_run_id=h.child_run_id,
            status=h.status,
            parent_run_id=h.parent_run_id,
            created_at=time(),
        )
        self.events.append(item)
        if self.on_event and self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(notify, self.on_event, item)

    def save(self, lease):
        h = lease.view
        row = dict(
            id=h.workspace_id,
            parent=h.parent_run_id,
            workflow=h.workflow_id,
            agent=h.agent_id,
            run=h.child_run_id,
            changeset=h.changeset.changeset_id if h.changeset else None,
            grant=h.spec.name,
            mode=h.spec.mode,
            branch=h.branch,
            base=h.base_commit,
            status=h.status,
            resource=h.resource,
            commit=lease.head,
            created=h.created_at,
            ended=h.ended_at,
            changes=[asdict(v) for v in h.changes],
            error=h.error,
        )
        tmp = self.storage / (lease.id + "." + uuid4().hex + ".tmp")
        try:
            with tmp.open("x", encoding="utf8") as f:
                json.dump(row, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.storage / (lease.id + ".json"))
        finally:
            tmp.unlink(missing_ok=True)

    def leftovers(self):
        """Diagnostics only. Foreign manifests can never authorize cleanup."""
        pending = []
        for f in self.storage.glob("*.json"):
            if f.stem in self.leases or f.is_symlink() or f.stat().st_size > 2**20:
                continue
            try:
                row = json.loads(f.read_text("utf8"))
                if row["resource"] not in ("released", "cleaned"):
                    pending.append(row)
            except (ValueError, KeyError, TypeError):
                pending.append({"id": f.stem, "resource": "invalid"})
        return pending

    def get(self, workspace_id):
        if workspace_id not in self.leases:
            raise ValueError("unknown_workspace")
        return self.leases[workspace_id].view

    @staticmethod
    def permitted(parent, name):
        from agent_harness.tools.exposure import available

        source = parent._executor.permission_policy
        if not parent._tools.contains(name) or not source.registry.contains(name):
            return False
        bound = source.registry.get(name)
        return (
            parent._tools.get(name) is bound
            and bound is source.original.get(name)
            and bound.exposure != "hidden"
            and available(bound)
            and not bound.external_source
            and name not in source.extension_tools
        )

    def check_parent(self, parent, spec):
        from agent_harness.tools import ToolExecutor

        source = parent._executor.permission_policy
        if (
            type(parent._executor) is not ToolExecutor
            or type(source) is not Builtins
            or source.workspace.root != self.root
            or parent._tool_context.cwd.resolve() != self.root
            or parent._history_plan is not None
            or parent._tool_context.required_approval
        ):
            raise ValueError("invalid_workspace_parent")
        role = next((r for r in parent._policy.roles if r.name == spec.role), None)
        if (
            role is None
            or not self.permitted(parent, "read")
            or "read" not in role.tools
        ):
            raise ValueError("read_not_authorized")
        if spec.mode != "readonly" and (
            source.mode != "auto-approve"
            or not any(
                n in role.tools and self.permitted(parent, n) for n in ("write", "edit")
            )
        ):
            raise ValueError("write_not_authorized")

    def check(self, parent, role, name):
        if not name or name not in self.grants or self.grants[name].role != role:
            raise ValueError("unauthorized_grant")
        spec = self.grants[name]
        self.check_parent(parent, spec)
        if spec.run_tests and (not self.policy.test_command or spec.mode == "readonly"):
            raise ValueError("test_not_authorized")
        scopes(parent._executor.permission_policy.workspace, spec)
        return spec

    def new(self, spec, parent_id, workflow_id, agent_id, base=None):
        wid = uuid4().hex
        branch = "harness/" + wid if base else None
        root = self.storage / ("wt-" + wid) if base else self.root
        h = WorkspaceHandle(
            wid,
            parent_id,
            workflow_id,
            agent_id,
            spec,
            root,
            base_commit=base,
            branch=branch,
        )
        lease = Lease(self, h)
        with self.lock:
            if len(self.active) >= self.policy.max_workspaces:
                raise ValueError("workspace_limit")
            self.leases[wid] = lease
            self.active.add(wid)
        try:
            self.save(lease)
            self.event(lease, "created")
            if base:
                started = perf_counter()
                protect(wid, self.root)
                current = git.clean_base(self.root)
                if spec.mode == "worktree" and current != self.bases[parent_id]:
                    raise ValueError("source_head_changed")
                git.create(self.root, h)
                lease.origin = root.stat().st_dev, root.stat().st_ino
                lease.head = base
                lease.update(git_seconds=perf_counter() - started)
            lease.paths = scopes(Workspace(root), spec)
            return lease
        except BaseException:
            lease.update(error="setup_failed", branch=branch if root.exists() else None)
            lease.end("failed")
            raise

    async def allocate(self, parent, parent_id, workflow_id, requests, base=None):
        self.loop = asyncio.get_running_loop()
        allocated = {}

        def setup():
            specs = [
                (aid, self.check(parent, role, name)) for aid, role, name in requests
            ]
            if len(specs) > self.policy.max_workspaces:
                raise ValueError("workspace_limit")
            if any(s.mode == "worktree" for _, s in specs):
                current = git.clean_base(self.root)
                with self.lock:
                    pinned = self.bases.setdefault(parent_id, current)
                    if current != pinned:
                        raise ValueError("source_head_changed")
            for aid, spec in specs:
                child_base = (base or pinned) if spec.mode == "worktree" else None
                lease = self.new(spec, parent_id, workflow_id, aid, child_base)
                allocated[aid] = lease
            reserve([(lease.id, lease.paths) for lease in allocated.values()])
            for lease in allocated.values():
                lease.update(status=WorkspaceStatus.ASSIGNED)
                self.save(lease)
                self.event(lease, "assigned")

        try:
            await blocking(setup)
            return allocated
        except BaseException:
            for lease in allocated.values():
                lease.end("failed")
            raise

    async def test(self, lease):
        if not self.policy.test_command:
            raise ValueError("test_not_configured")
        started = perf_counter()
        try:
            response = await execute(
                self.policy.test_command,
                self.policy.test_timeout,
                lease.view.root,
                None,
                (),
                (),
            )
            report = TestReport(
                "failed" if response.is_error else "passed",
                (response.details or {}).get("exit_code"),
                perf_counter() - started,
                response.content[0].text[-4096:],
            )
        except ToolTimeoutError:
            report = TestReport("timeout", None, perf_counter() - started)
        lease.update(test=report)
        self.event(lease, "test_" + report.status)
        return report

    async def finalize(self, lease):
        if lease.failed_save:
            raise ValueError("manifest_error")
        if lease.view.spec.run_tests:
            report = await self.test(lease)
            if report.status != "passed":
                raise ValueError("test_failed")
        if lease.view.branch:
            started = perf_counter()

            def commit():
                # A drained commit may have succeeded even if its waiter was
                # cancelled. Keep the observed HEAD for diagnostics and cleanup.
                c = git.finish(self.root, lease.view)
                lease.head = c.result_commit or c.base_commit
                lease.update(
                    changeset=c,
                    git_seconds=lease.view.git_seconds + perf_counter() - started,
                )
                self.event(lease, "changeset")

            await blocking(commit)

    async def cleanup(self, workspace_id):
        view = self.get(workspace_id)
        lease = self.leases[workspace_id]

        def remove():
            with self.lock:
                if (
                    workspace_id in self.active
                    or not view.branch
                    or not lease.head
                    or lease.view.resource != "retained"
                ):
                    raise ValueError("not_releasable")
                st = view.root.stat()
                if (
                    st.st_dev,
                    st.st_ino,
                ) != lease.origin or view.root.parent != self.storage:
                    raise ValueError("workspace_identity")
                git.remove(self.root, view, lease.head)
                lease.update(resource="cleaned")
                self.save(lease)
                self.event(lease, "cleaned")

        await blocking(remove)
        return lease.view
