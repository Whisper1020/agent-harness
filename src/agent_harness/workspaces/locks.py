"""In-process path coordination, shared by managed children and ordinary Builtins."""

import os
import unicodedata
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from threading import RLock
from weakref import WeakValueDictionary

_gate = RLock()
_locks = WeakValueDictionary()
_leases = {}
_writing = set()
_sources = {}


def protect(owner, root):
    """Share a read barrier on the original tree while using a worktree."""
    paths = ((key(root), True),)
    with _gate:
        if any(overlap(paths, active) for active in _leases.values()) or any(
            covers(paths, t) for t in _writing
        ):
            raise ValueError("write_scope_conflict")
        _sources[owner] = paths


def key(path):
    return tuple(unicodedata.normalize("NFC", p).casefold() for p in path.parts)


def relative(value):
    raw = PureWindowsPath(value)
    if (
        (os.name != "nt" and "\\" in value)
        or raw.anchor
        or not raw.parts
        or any(
            p in ("..", ".")
            or ":" in p
            or p.endswith((".", " "))
            or PureWindowsPath(p).is_reserved()
            or p.casefold()
            in {
                ".git",
                ".gitmodules",
                ".gitattributes",
                ".gitconfig",
                ".env",
                "config.toml",
                "secrets.json",
                ".agent-harness",
                ".ssh",
                ".aws",
                ".github",
                ".codex",
                ".vscode",
                ".idea",
                ".npmrc",
                ".pypirc",
                ".netrc",
                "credentials.json",
            }
            or p.casefold().startswith(".env.")
            or p.casefold().endswith((".key", ".pem", ".pfx", ".p12", ".keyring"))
            or "~" in p
            and os.name == "nt"
            or any(ord(c) < 32 for c in p)
            for p in raw.parts
        )
    ):
        raise ValueError("unsafe_path")
    return Path(*raw.parts)


def scopes(workspace, spec):
    paths = []
    for directory, entries in [(False, spec.files), (True, spec.directories)]:
        for value in entries:
            target = workspace.path(str(relative(value)), directory=directory)
            paths.append((key(target), directory))
    return tuple(paths)


def covers(paths, target):
    return any(target == p or (folder and target[: len(p)] == p) for p, folder in paths)


def overlap(a, b):
    return any(covers(a, p) for p, _ in b) or any(covers(b, p) for p, _ in a)


def reserve(entries):
    with _gate:
        pending = {}
        for owner, paths in entries:
            if any(
                overlap(paths, p)
                for p in (*_leases.values(), *_sources.values(), *pending.values())
            ) or any(covers(paths, t) for t in _writing):
                raise ValueError("write_scope_conflict")
            pending[owner] = paths
        _leases.update(pending)


def release(owner):
    with _gate:
        _leases.pop(owner, None)
        _sources.pop(owner, None)


@contextmanager
def access(path, *, write=False, owner=None):
    target = key(path)
    with _gate:
        lock = _locks.setdefault(target, RLock())
    with lock:
        if not write:
            yield
            return
        with _gate:
            if owner is not None and not covers(_leases.get(owner, ()), target):
                raise ValueError("outside_write_scope")
            if any(
                k != owner and covers(paths, target)
                for k, paths in (*_leases.items(), *_sources.items())
            ):
                raise ValueError("write_scope_conflict")
            _writing.add(target)
        try:
            yield
        finally:
            with _gate:
                _writing.discard(target)
