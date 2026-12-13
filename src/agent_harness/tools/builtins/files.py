import asyncio
import codecs
import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path

from agent_harness.core.messages import TextBlock
from agent_harness.tools.result import ToolResult

MAX_LINES = 2000
MAX_BYTES = 51200
MAX_FILE = 1024 * 1024
PROTECTED = {
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".agent-harness",
    ".netrc",
    "_netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "credentials",
    "id_rsa",
    "id_ed25519",
}


def result(text, *, error=False, **details):
    return ToolResult(content=[TextBlock(text=text)], details=details, is_error=error)


class Workspace:
    def __init__(self, root, protected=()):
        self.root = Path(root).resolve(strict=True)
        self.protected = tuple(
            Path(p).resolve() for p in (*protected, Path.home() / ".agent-harness")
        )

    def path(self, value, *, directory=False):
        raw = Path(value)
        if (
            not value
            or ".." in raw.parts
            or (
                os.name == "nt"
                and (
                    value.startswith(("\\\\", "//"))
                    or raw.drive
                    and not raw.is_absolute()
                )
            )
        ):
            raise ValueError("Invalid workspace path.")
        target = self.root / raw
        relative = (
            target.relative_to(self.root, walk_up=False)
            if target.is_relative_to(self.root)
            else None
        )
        if relative is None or (not relative.parts and not directory):
            raise ValueError("Expected a file inside the workspace.")
        for part in target.parts:
            name = part.casefold()
            if (
                name in PROTECTED
                or name == ".env"
                or name.startswith(".env.")
                or name.endswith((".key", ".pem", ".pfx", ".p12"))
            ):
                raise ValueError("Protected or special path.")
        current = self.root
        for part in relative.parts:
            if os.name == "nt" and (
                ":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
            ):
                raise ValueError("Protected or special path.")
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("Links and reparse points are not supported.")
        resolved = target.resolve()
        if resolved != target:
            raise ValueError("Aliased paths are not supported.")
        if not resolved.is_relative_to(self.root) or any(
            resolved.is_relative_to(p) for p in self.protected
        ):
            raise ValueError("Protected or external path.")
        if directory:
            if not resolved.is_dir():
                raise ValueError("Expected a workspace directory.")
            return resolved
        if not resolved.parent.is_dir():
            raise ValueError("Parent directory does not exist.")
        if resolved.exists():
            info = resolved.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Expected an ordinary, singly linked file.")
        return resolved


def decode(data):
    text = data.decode("utf-8", errors="strict")
    if any(ord(ch) < 32 and ch not in "\t\r\n" for ch in text):
        raise ValueError("Binary or unsupported text.")
    return text


def read_file(workspace, path, offset, limit):
    target = workspace.path(path)
    rows = []
    used = 0
    with target.open("rb") as source:
        if source.read(3) != codecs.BOM_UTF8:
            source.seek(0)
        for _ in range(offset - 1):
            # Skip long physical lines without allocating them.
            while True:
                chunk = source.readline(MAX_BYTES)
                if not chunk:
                    return result("Offset beyond end of file.")
                if chunk.endswith(b"\n"):
                    break
        for number in range(offset, offset + min(limit, MAX_LINES - 1)):
            data = source.readline(MAX_BYTES + 1)
            if not data:
                break
            if (
                len(data) > MAX_BYTES
                or len(data) + len(str(number)) + 3 > MAX_BYTES - 128
            ):
                rows.append(f"[Line {number} exceeds output limit; not returned.]")
                return result("\n".join(rows), truncated=True)
            line = f"{number}: {decode(data).rstrip(chr(10)).removesuffix(chr(13))}"
            size = len(line.encode()) + 1
            if used + size > MAX_BYTES - 128:
                break
            rows.append(line)
            used += size
        else:
            data = source.read(1)
        more = bool(data)
    if more:
        rows.append(f"[Continue at line {offset + len(rows)}]")
    return result("\n".join(rows) or "[Empty range]", truncated=more)


@dataclass(frozen=True)
class Change:
    path: Path
    before: bytes | None
    after: bytes
    stamp: tuple | None
    operation: str
    diff: str


def snapshot(path):
    if not path.exists():
        return None, None
    with path.open("rb") as source:
        s = os.fstat(source.fileno())
        data = source.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("File exceeds 1 MiB modification limit.")
    return data, (
        s.st_dev,
        s.st_ino,
        s.st_mtime_ns,
        s.st_mode,
        hashlib.sha256(data).digest(),
    )


def prepare(workspace, name, args):
    path = workspace.path(args["path"])
    before, stamp = snapshot(path)
    original = before or b""
    bom = original.startswith(codecs.BOM_UTF8)
    text = decode(original.removeprefix(codecs.BOM_UTF8))
    crlf = "\r\n" in text
    plain = text.replace("\r\n", "\n")
    if "\r" in plain or crlf and "\n" in text.replace("\r\n", ""):
        raise ValueError("Mixed or unsupported line endings.")
    for field in ("old_text", "new_text", "content"):
        value = args.get(field, "")
        rest = value.replace("\r\n", "")
        if "\r" in rest or ("\r\n" in value and "\n" in rest):
            raise ValueError("Mixed or unsupported line endings.")
    if name == "edit":
        old = args["old_text"].replace("\r\n", "\n")
        if (
            before is None
            or not old
            or plain.find(old) < 0
            or plain.find(old, plain.find(old) + 1) >= 0
        ):
            raise ValueError(
                "Expected exactly one old_text match; read the file again."
            )
        updated = plain.replace(old, args["new_text"].replace("\r\n", "\n"), 1)
        operation = "edit"
    else:
        updated = args["content"].replace("\r\n", "\n")
        operation = "create" if before is None else "overwrite"
        if before is None:
            crlf = "\r\n" in args["content"]
    body = (updated.replace("\n", "\r\n") if crlf else updated).encode()
    decode(body)
    after = (codecs.BOM_UTF8 if bom else b"") + body
    if len(after) > MAX_FILE:
        raise ValueError("Write exceeds 1 MiB limit.")
    # Bound diff computation as well as the retained preview.
    diff = "[Large change; inspect the operation arguments.]"
    if len(original) + len(after) <= 32768:
        diff = "\n".join(
            unified_diff(
                plain.splitlines(),
                updated.splitlines(),
                fromfile="before",
                tofile="after",
                lineterm="",
            )
        )
    return Change(path, before, after, stamp, operation, diff)


def apply_change(workspace, plan, begin_commit):
    target = workspace.path(str(plan.path))
    fd, name = tempfile.mkstemp(dir=target.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(plan.after)
        if plan.stamp:
            os.chmod(temp, stat.S_IMODE(plan.stamp[3]))
        target = workspace.path(str(plan.path))
        if snapshot(target)[1] != plan.stamp:
            raise ValueError("File changed since review; read it again.")
        if not begin_commit():
            raise asyncio.CancelledError
        if plan.before is None:
            os.link(temp, target)
        else:
            os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return result(
        f"{plan.operation}: {target.name} ({len(plan.after)} bytes)", diff=plan.diff
    )
