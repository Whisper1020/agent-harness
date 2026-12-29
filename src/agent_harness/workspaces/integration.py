"""Apply only host-verified commits, in caller order, off the source branch."""

import asyncio
from time import perf_counter
from uuid import uuid4

from . import git
from .manager import blocking
from .types import ConflictReport, IntegrationResult, WorkspaceSpec


def apply(pool, lease, c, applied):
    h = lease.view
    with git.metadata_lock:
        git.verify(pool.root, h, lease.head)
        git.validate(pool.root, pool.get(c.workspace_id), c)
        if git.git(h.root, "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("integration_dirty")
        try:
            git.git(h.root, "cherry-pick", "-x", c.result_commit)
        except ValueError:
            conflicts = git.files(h.root, "diff", "--name-only", "--diff-filter=U")
            if conflicts:
                git.git(h.root, "cherry-pick", "--abort")
                git.verify(pool.root, h, lease.head)
                return conflicts
            raise
        lease.head = git.git(h.root, "rev-parse", "HEAD")
        # Record the observed commit even if the awaiter is cancelled while
        # Git is finishing, or persisting the diagnostic manifest fails.
        applied.append(c.changeset_id)
        pool.save(lease)
        return ()


class IntegrationManager:
    def __init__(self, pool):
        self.pool = pool
        self.results = []

    async def integrate(
        self, changes, *, parent_run_id, workflow_id=None, continuation=None
    ):
        pool = self.pool
        changes = tuple(changes)
        if (
            not pool.policy.allow_integration
            or not changes
            or len({c.changeset_id for c in changes}) != len(changes)
        ):
            raise ValueError("integration_not_authorized")
        if continuation is not None:
            if not any(
                r is continuation for r in self.results
            ) or continuation.status not in ("conflict", "test_failed"):
                raise ValueError("invalid_continuation")
            old = pool.get(continuation.workspace_id)
            if (old.workflow_id, old.parent_run_id) != (workflow_id, parent_run_id):
                raise ValueError("foreign_integration")
        base = continuation.commit if continuation else pool.bases.get(parent_run_id)
        for i, c in enumerate(changes):
            expected = pool.bases.get(parent_run_id) if continuation and i else base
            if not base or (c.workflow_id, c.parent_run_id, c.base_commit) != (
                workflow_id,
                parent_run_id,
                expected,
            ):
                raise ValueError("foreign_changeset")
            await blocking(git.validate, pool.root, pool.get(c.workspace_id), c)
        source = await blocking(git.clean_base, pool.root)
        spec = WorkspaceSpec(name="integration", role="host")
        marker = "integration-" + uuid4().hex
        holder = []

        def setup():
            holder.append(pool.new(spec, parent_run_id, workflow_id, marker, base))

        applied = []
        conflict = test = error = None
        status = "failed"
        start = perf_counter()
        # Claim the entire batch atomically across SDK and workflow callers.
        # Never replay an attempted pick, including a conflicted or unknown one.
        pending = {c.changeset_id for c in changes}
        with pool.lock:
            if pending & pool.integration_claims:
                raise ValueError("duplicate_changeset")
            pool.integration_claims.update(pending)
        try:
            await blocking(setup)
            lease = holder[0]
            lease.update(status="running")
            pool.event(lease, "integration_started")
            for c in changes:
                pending.remove(c.changeset_id)
                paths = await blocking(apply, pool, lease, c, applied)
                if paths:
                    status = "conflict"
                    conflict = ConflictReport(
                        c.changeset_id, c.result_commit, paths, tuple(applied)
                    )
                    pool.event(lease, "conflict")
                    break
            else:
                test = await pool.test(lease)
                if test.status != "passed":
                    status = "test_failed"
                    c = changes[-1]
                    conflict = ConflictReport(
                        c.changeset_id,
                        c.result_commit,
                        c.changed_files,
                        tuple(applied),
                        "test",
                    )
                else:
                    await blocking(git.verify, pool.root, lease.view, lease.head)
                    if await blocking(
                        git.git, lease.view.root, "status", "--porcelain"
                    ):
                        raise ValueError("test_dirty")
                    status = "completed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except (OSError, ValueError):
            if not holder:
                raise ValueError("integration_setup_failed") from None
            error = "git_error"
        finally:
            with pool.lock:
                pool.integration_claims.difference_update(pending)
            if holder:
                lease = holder[0]
                seconds = perf_counter() - start - (test.seconds if test else 0)
                lease.update(git_seconds=seconds)
                h = lease.end(
                    status if status in ("completed", "cancelled") else "failed"
                )
                if h.error:
                    status, error = "failed", h.error
                result = IntegrationResult(
                    h.workspace_id,
                    status,
                    base,
                    h.branch,
                    lease.head,
                    tuple(applied),
                    conflict,
                    test,
                    error,
                    source,
                    seconds,
                )
                self.results.append(result)
        if status == "completed" and pool.policy.cleanup_success:
            try:
                await pool.cleanup(h.workspace_id)
            except (ValueError, OSError):
                pool.event(lease, "cleanup_pending")
        return result
