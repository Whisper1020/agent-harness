"""Last 64 runs per session. No prompts, answers, tool arguments or raw exceptions."""

import json
import os
from datetime import UTC, datetime
from tempfile import NamedTemporaryFile

LIMIT = 64
MAX_BYTES = 4 * 1024 * 1024


def read_history(path):
    if path.is_symlink() or path.is_junction():
        raise OSError("Unsafe task journal.")
    if not path.exists():
        return []
    if path.stat().st_size > MAX_BYTES:
        raise OSError("Oversized task journal.")
    try:
        runs = json.loads(path.read_bytes())
        if not isinstance(runs, list) or len(runs) > LIMIT:
            raise ValueError
        for run in runs:
            if not isinstance(run, dict) or not isinstance(run["children"], list):
                raise ValueError
            for item in run["children"]:
                if item["status"] in ("pending", "running"):
                    item["status"] = "interrupted"
        return runs
    except (KeyError, ValueError, TypeError, RecursionError):
        raise OSError("Invalid task journal.") from None


def _row(v):
    return dict(
        agent_id=v.agent_id,
        child_run_id=v.child_run_id,
        role=v.role,
        status=v.status.value,
        reason=v.reason,
        created=v.created,
        started=v.started,
        ended=v.ended,
        queue_seconds=v.queue_seconds,
        execution_seconds=v.execution_seconds,
        calls=v.cost.calls,
        http=v.cost.http,
        summary_calls=v.cost.summary_calls,
        missing=v.cost.missing,
        main=v.cost.main.model_dump() if v.cost.main else None,
        summary=v.cost.summary.model_dump() if v.cost.summary else None,
    )


def save(path, run_id, views):
    runs = [r for r in read_history(path) if r.get("parent_run_id") != run_id]
    runs.append(
        dict(
            parent_run_id=run_id,
            updated_at=datetime.now(UTC).isoformat(),
            children=[_row(v) for v in views],
        )
    )
    body = json.dumps(runs[-LIMIT:], separators=(",", ":")).encode()
    if len(body) > MAX_BYTES:
        raise OSError("Task journal exceeds capacity.")
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as f:
        f.write(body)
        f.close()
        os.replace(f.name, path)
