import asyncio
import base64
import codecs
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from agent_harness.tools.errors import ToolTimeoutError

from .files import MAX_BYTES, MAX_LINES, result

SHELL = "powershell" if os.name == "nt" else "bash"
ALLOW_ENV = {
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "VIRTUAL_ENV",
}


class WindowsJob:
    """Attach a gated PowerShell process before it can start user commands."""

    def __init__(self, pid):
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)

        def function(name, args, restype):
            fn = getattr(k, name)
            fn.argtypes = args
            fn.restype = restype
            return fn

        h, num, flag = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        create = function("CreateJobObjectW", [h, wintypes.LPCWSTR], h)
        open_process = function("OpenProcess", [num, flag, num], h)
        assign = function("AssignProcessToJobObject", [h, h], flag)
        self.close_handle = function("CloseHandle", [h], flag)
        self.terminate = function("TerminateJobObject", [h, num], flag)
        self.handle = create(None, None)
        process = open_process(0x0101, False, pid)
        try:
            if not self.handle or not process or not assign(self.handle, process):
                if self.handle:
                    self.close_handle(self.handle)
                raise OSError("Cannot isolate the shell process tree for cleanup.")
        finally:
            if process:
                self.close_handle(process)

    def close(self):
        try:
            if not self.terminate(self.handle, 1):
                raise OSError("Cannot confirm process tree termination.")
        finally:
            self.close_handle(self.handle)


def executable(cwd=None):
    names = ("pwsh.exe", "powershell.exe") if os.name == "nt" else ("bash",)
    for name in names:
        for entry in os.get_exec_path():
            directory = Path(entry)
            if not directory.is_absolute():
                continue
            directory = directory.resolve()
            if any(
                directory.is_relative_to(root) for root in (Path.cwd(), cwd) if root
            ):
                continue
            found = shutil.which(str(directory / name))
            if found:
                return found
    return None


async def execute(command, timeout, cwd, update, secrets, excluded):
    program = executable(cwd)
    if not program:
        return result(f"{SHELL} executable unavailable.", error=True)
    windows = os.name == "nt"
    if windows:
        script = (
            "if ([Console]::ReadLine() -ne 'start') {exit 125};"
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
            "$ErrorActionPreference='Stop'; & {\n"
            + command
            + "\n}; if ($null -ne $LASTEXITCODE){exit $LASTEXITCODE}"
        )
        argv = [
            program,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16-le")).decode(),
        ]
    else:
        argv = [program, "--noprofile", "--norc", "-c", command]
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in ALLOW_ENV and k.upper() not in excluded
    }
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if windows else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **(
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if windows
            else {"start_new_session": True}
        ),
    )
    job = None
    tail = b""
    truncated = False
    started = time.monotonic()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    held = ""
    live = ""
    last = started - 1

    def consume(text, final=False):
        nonlocal held, tail, truncated, live, last
        held += text
        for key in secrets:
            held = held.replace(key, "[REDACTED]")
        # Keep any suffix that could become a credential in the next chunk.
        retain = 0
        if not final:
            for key in secrets:
                for size in range(min(len(held), len(key) - 1), retain, -1):
                    if held.endswith(key[:size]):
                        retain = size
                        break
        split = len(held) - retain
        text, held = held[:split], held[split:]
        tail += text.encode()
        if len(tail) > MAX_BYTES - 128:
            truncated = True
            tail = tail[-(MAX_BYTES - 128) :]
        live += text
        if len(live) > 2048:
            live = "[…]" + live[-2048:]
        if update and live and (final or time.monotonic() - last >= 0.1):
            update(live)
            live = ""
            last = time.monotonic()

    try:
        if windows:
            job = WindowsJob(proc.pid)
            proc.stdin.write(b"start\n")
            await proc.stdin.drain()
            proc.stdin.close()
        try:
            async with asyncio.timeout(timeout):
                while data := await proc.stdout.read(8192):
                    consume(decoder.decode(data))
                consume(decoder.decode(b"", final=True), True)
                code = await proc.wait()
        except TimeoutError:
            raise ToolTimeoutError("Shell deadline expired.") from None
    finally:
        interrupted = isinstance(
            sys.exception(), (asyncio.CancelledError, ToolTimeoutError)
        )
        try:
            try:
                if job:
                    job.close()
                elif windows:
                    if proc.returncode is None:
                        proc.kill()
                else:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                async with asyncio.timeout(5):
                    while await proc.stdout.read(8192):
                        pass
                    await proc.wait()
        except (OSError, TimeoutError):
            if not interrupted:
                raise ToolTimeoutError(
                    "Could not confirm shell process cleanup."
                ) from None
    lines = tail.decode("utf-8", "ignore").splitlines()
    truncated |= len(lines) > MAX_LINES - 2
    output = "\n".join(lines[-(MAX_LINES - 2) :])
    prefix = "[Earlier output omitted]\n" if truncated else ""
    return result(
        f"{prefix}{output}\nExit code: {code}",
        error=code != 0,
        exit_code=code,
        elapsed_seconds=time.monotonic() - started,
        truncated=truncated,
    )
