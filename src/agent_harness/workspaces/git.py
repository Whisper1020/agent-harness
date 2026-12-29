"""Git plumbing for host-owned worktrees only. No shell, remote or user-branch mutation."""

import os
import re
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path
from threading import RLock
from uuid import uuid4

from agent_harness.tools.builtins.files import Workspace

from .locks import covers, key, relative, scopes
from .types import ChangeSet

metadata_lock = RLock()


def git(root, *args, raw=False):
    program = shutil.which("git")
    if (
        not program
        or not Path(program).is_absolute()
        or Path(program).resolve().is_relative_to(root)
    ):
        raise ValueError("git_unavailable")
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMPDIR",
            "TMP",
            "PATHEXT",
            "COMSPEC",
        }
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Harness",
        GIT_COMMITTER_NAME="Harness",
        GIT_AUTHOR_EMAIL="harness@example.invalid",
        GIT_COMMITTER_EMAIL="harness@example.invalid",
    )
    try:
        p = subprocess.run(
            [
                program,
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "commit.gpgSign=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.autocrlf=false",
                "--literal-pathspecs",
                *args,
            ],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("git_failed") from None
    return p.stdout if raw else p.stdout.decode("utf8").strip()


def files(root, *args):
    return tuple(
        x.decode("utf8") for x in git(root, *args, "-z", raw=True).split(b"\0") if x
    )


def clean_base(root):
    with metadata_lock:
        if (
            git(root, "rev-parse", "--is-inside-work-tree") != "true"
            or Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root
        ):
            raise ValueError("not_repository_root")
        if git(root, "status", "--porcelain=v1", "--untracked-files=all"):
            raise ValueError("dirty_repository")
        return git(root, "rev-parse", "--verify", "HEAD^{commit}")


def check_tree(repo, base):
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base):
        raise ValueError("invalid_base")
    for name in files(repo, "ls-tree", "-r", "--name-only", base):
        # Do not populate a worktree with credential paths or links.
        if any(
            p.casefold()
            in {
                ".env",
                ".ssh",
                ".aws",
                ".agent-harness",
                ".netrc",
                ".npmrc",
                ".pypirc",
                ".gitconfig",
                ".codex",
                "credentials.json",
                "secrets.json",
                "config.toml",
                "id_rsa",
                "id_ed25519",
            }
            or p.casefold().endswith((".key", ".pem", ".pfx", ".p12"))
            or (p.casefold().startswith(".env.") and not p.endswith(".example"))
            for p in Path(name).parts
        ):
            raise ValueError("protected_tracked_file")
    if any(
        entry.startswith((b"120000 ", b"160000 "))
        for entry in git(repo, "ls-tree", "-rz", base, raw=True).split(b"\0")
    ):
        raise ValueError("unsupported_link_or_submodule")


def create(repo, h):
    with metadata_lock:
        check_tree(repo, h.base_commit)
        if os.path.lexists(h.root):
            raise ValueError("workspace_exists")
        git(
            repo,
            "worktree",
            "add",
            "--no-track",
            "-b",
            h.branch,
            str(h.root),
            h.base_commit,
        )
        verify(repo, h, h.base_commit)


def verify(repo, h, head=None):
    if (
        not h.branch
        or h.root == repo
        or h.root.is_symlink()
        or h.root.is_junction()
        or h.root.resolve(strict=True) != h.root
        or Path(git(h.root, "rev-parse", "--show-toplevel")).resolve() != h.root
        or Path(
            git(h.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve()
        != Path(
            git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve()
        or git(h.root, "symbolic-ref", "HEAD") != "refs/heads/" + h.branch
        or head
        and git(h.root, "rev-parse", "HEAD") != head
    ):
        raise ValueError("workspace_identity")


def remove(repo, h, head):
    with metadata_lock:
        verify(repo, h, head)
        if git(
            h.root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored"
        ):
            raise ValueError("workspace_dirty")
        git(repo, "worktree", "remove", str(h.root))


def delta(repo, base, commit):
    names = files(repo, "diff", "--no-renames", "--name-only", base, commit)
    patch = git(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--binary",
        base,
        commit,
        raw=True,
    )
    return names, sha256(patch).hexdigest()


def finish(repo, h):
    with metadata_lock:
        verify(repo, h, h.base_commit)
        paths = scopes(Workspace(h.root), h.spec)
        actual = set(files(h.root, "diff", "--name-only", "HEAD")) | set(
            files(h.root, "ls-files", "--others", "--exclude-standard")
        )
        latest = {r.path: r.after for r in h.confirmed}
        if not actual <= latest.keys() or git(
            h.root, "diff", "--cached", "--name-only"
        ):
            raise ValueError("unverified_changes")
        for path, digest in latest.items():
            p = Workspace(h.root).path(str(relative(path)))
            if (
                not covers(paths, key(p))
                or sha256(p.read_bytes()).hexdigest() != digest
            ):
                raise ValueError("unverified_changes")
            if path not in actual and not git(h.root, "ls-files", "--", path):
                raise ValueError("ignored_change")
        commit = None
        names = ()
        fingerprint = ""
        if actual:
            git(h.root, "add", "--", *sorted(actual))
            if (
                set(files(h.root, "diff", "--cached", "--name-only", "--no-renames"))
                != actual
            ):
                raise ValueError("index_mismatch")
            for name in actual:
                if (
                    sha256(git(h.root, "show", ":" + name, raw=True)).hexdigest()
                    != latest[name]
                ):
                    raise ValueError("index_content_mismatch")
            git(h.root, "commit", "-m", "Workspace " + h.workspace_id)
            commit = git(h.root, "rev-parse", "HEAD")
            names, fingerprint = delta(repo, h.base_commit, commit)
            if set(names) != actual or git(h.root, "status", "--porcelain"):
                raise ValueError("commit_mismatch")
        return ChangeSet(
            uuid4().hex,
            h.workspace_id,
            h.agent_id,
            h.parent_run_id,
            h.workflow_id,
            sha256(os.fsencode(repo)).hexdigest(),
            h.base_commit,
            commit,
            h.branch,
            names,
            fingerprint,
            "committed" if commit else "no_change",
            h.test,
        )


def validate(repo, h, c):
    if (
        c.repository != sha256(os.fsencode(repo)).hexdigest()
        or h.changeset != c
        or h.status != "completed"
        or not c.result_commit
        or git(repo, "rev-parse", "refs/heads/" + c.branch) != c.result_commit
        or git(repo, "show", "-s", "--format=%P", c.result_commit) != c.base_commit
        or delta(repo, c.base_commit, c.result_commit)
        != (c.changed_files, c.fingerprint)
    ):
        raise ValueError("invalid_changeset")
    # The frozen, locally issued record already binds scope and all verified paths.
