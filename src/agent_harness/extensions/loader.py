import importlib.util
import os
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


class ExtensionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Candidate:
    path: Path
    source: str


def _check(path, *, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not valid(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (not directory and (info.st_nlink != 1 or path.suffix != ".py"))
    ):
        raise ExtensionError(f"Invalid extension path or link: {path}")
    return info


def discover(root: Path, *, source: str) -> list[Candidate]:
    """Inspect only direct children. A discovery result grants no permission."""
    if source not in ("global", "project"):
        raise ExtensionError("Expected global or project discovery.")
    root = root.resolve(strict=True)
    directory = root / ".agent-harness" / "extensions"
    for parent in (directory.parent, directory):
        try:
            _check(parent, directory=True)
        except FileNotFoundError:
            return []
    if directory.resolve(strict=True) != directory:
        raise ExtensionError(f"Extension directory escaped its root: {directory}")
    candidates = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        if path.suffix == ".py":
            _check(path)
            candidates.append(Candidate(path, source))
    return candidates


@contextmanager
def module_setup(path):
    # Read checked source directly: never execute an unrelated cached .pyc.
    info = _check(path)
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ExtensionError(f"Extension changed while opening: {path}")
        code = stream.read()
    name = "_agent_harness_ext_" + uuid4().hex
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        try:
            exec(compile(code, str(path), "exec"), module.__dict__)
        except Exception as exc:
            raise ExtensionError(
                f"Import failed: {path} ({type(exc).__name__})"
            ) from None
        if not callable(getattr(module, "setup", None)):
            raise ExtensionError(f"Missing setup(api): {path}")
        yield module.setup
    finally:
        sys.modules.pop(name, None)
