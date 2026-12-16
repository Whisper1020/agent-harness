"""Workspace-scoped append-only logs. The OS releases the writer lock on exit."""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from agent_harness.agent.errors import PersistenceError
from agent_harness.core.workspace import workspace_id


class SessionError(PersistenceError):
    pass


class SessionLocked(SessionError):
    """A live writer can release this lock later."""


def workspace_dir(home, cwd):
    return Path(home) / "sessions" / workspace_id(cwd)


def session_path(directory, session_id):
    try:
        if str(UUID(session_id)) != session_id:
            raise ValueError
    except ValueError:
        raise SessionError("Expected a complete session UUID.") from None
    return directory / (session_id + ".jsonl")


@dataclass(frozen=True, slots=True)
class Location:
    offset: int
    length: int
    digest: bytes

    @classmethod
    def of(cls, offset, data):
        return cls(offset, len(data), hashlib.sha256(data).digest())


class Log:
    def __init__(self, path, *, create, deferred=False):
        self.path = path
        self.frozen = False
        self.file = None
        self.lock = None
        self.deferred = deferred
        self.initial = []
        self.closed = False
        self.last_write = None
        self.committed_size = 0
        if not deferred:
            self._open(create)

    def _open(self, create):
        path = self.path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for part in (path.parent.parent, path.parent, path, path.with_suffix(".lock")):
            try:
                info = part.lstat()
            except FileNotFoundError:
                continue
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise SessionError("Session storage links are unsupported.")
            if part in (path, path.with_suffix(".lock")) and (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            ):
                raise SessionError("Expected ordinary session storage files.")
        if not create and not path.is_file():
            raise SessionError("Session does not exist in this workspace.")
        self.lock = open(path.with_suffix(".lock"), "a+b")
        try:
            self.lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise SessionLocked("Session is locked by another writer.") from None
        try:
            flags = os.O_RDWR | os.O_APPEND | (os.O_CREAT | os.O_EXCL if create else 0)
            flags |= getattr(os, "O_BINARY", 0)
            self.file = os.fdopen(os.open(path, flags, 0o600), "r+b", buffering=0)
        except BaseException:
            self.lock.close()
            raise

    def ensure_writable(self):
        if self.frozen or self.closed:
            raise SessionError("Session unavailable for writes; close and reopen it.")
        if self.deferred:
            return
        try:
            length = os.fstat(self.file.fileno()).st_size
        except (OSError, ValueError) as exc:
            self.frozen = True
            raise SessionError(
                "Session unavailable. Reopen and inspect the log."
            ) from exc
        if length != self.committed_size:
            self.frozen = True
            raise SessionError(
                "Session file length changed. Close and inspect the log."
            )

    def append(self, record):
        self.ensure_writable()
        data = (record.model_dump_json() + "\n").encode()
        if self.deferred and (
            not self.initial or (len(self.initial) == 1 and record.type == "model")
        ):
            self.last_write = Location.of(sum(map(len, self.initial)), data)
            self.initial.append(data)
            return
        try:
            line = data
            if self.deferred:
                self._open(True)
                data = b"".join(self.initial) + data
                self.initial.clear()
                self.deferred = False
            if self.file.seek(0, os.SEEK_END) != self.committed_size:
                raise SessionError(
                    "Session file length changed. Close and inspect the log."
                )
            offset = self.committed_size + len(data) - len(line)
            if self.file.write(data) != len(data):
                raise OSError("Short write")
            self.file.flush()
            os.fsync(self.file.fileno())
            self.committed_size += len(data)
            self.last_write = Location.of(offset, line)
        except BaseException as exc:
            self.frozen = True
            if isinstance(exc, SessionError):
                raise
            raise SessionError(
                "Session write uncertain; close and inspect the log."
            ) from exc

    def lines(self):
        # Buffered scan, independent of the unbuffered append cursor.
        offset = 0
        with self.path.open("rb") as stream:
            for line in stream:
                yield line, Location.of(offset, line)
                offset += len(line)
        self.committed_size = offset

    def read(self, location):
        if self.closed or self.frozen:
            raise SessionError("Session unavailable for reads.")
        try:
            if self.deferred:
                data = b"".join(self.initial)[
                    location.offset : location.offset + location.length
                ]
            else:
                self.file.seek(location.offset)
                data = self.file.read(location.length)
            if Location.of(location.offset, data) != location:
                raise ValueError
            return data
        except (OSError, ValueError) as exc:
            self.frozen = True
            raise SessionError(
                "Indexed session record changed or unreadable. Reopen the session."
            ) from exc

    def close(self):
        try:
            self.closed = True
            self.initial.clear()
            if self.file:
                self.file.close()
        finally:
            if self.lock:
                self.lock.close()
