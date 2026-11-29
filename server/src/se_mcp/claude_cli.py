"""Finding and stopping the `claude` CLI that the runner and its workers start.

On Windows, npm installs `claude` as a `claude.cmd` shim (plus `claude.ps1` and a POSIX `claude` script). Starting
the shim makes the child `cmd.exe`, which cuts every argument at its first newline (the multi-line system prompt,
and every flag after it: --model, --effort, --resume) and, when killed, leaves the real `claude.exe` running.
So on Windows the shim is resolved to what it runs, normally the native
`<npm>\\node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe` (older installs: `node.exe` + `cli.js`), and that
is started directly. Elsewhere `claude` on PATH is started as is.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

# Where an npm shim's package keeps the CLI, relative to the shim's folder.
PACKAGE = Path("node_modules") / "@anthropic-ai" / "claude-code"
NATIVE = PACKAGE / "bin" / "claude.exe"
CLI_JS = PACKAGE / "cli.js"
SHIM_SUFFIXES = (".cmd", ".bat", ".ps1")
# Paths inside an npm shim: "%dp0%\...", "%~dp0\...", "$basedir/...", up to the closing quote.
_SHIM_PATH = re.compile(r"""["']?(?:%~?dp0%?|\$basedir)[\\/]*([^"'\r\n]+?\.(?:exe|js|cjs|mjs))["']?""", re.IGNORECASE)


class ClaudeLaunchError(Exception):
    """The claude CLI can't be started safely (an npm shim that couldn't be resolved, on Windows)."""


def _is_windows(platform: str | None) -> bool:
    return (platform or sys.platform) == "win32"


def _shim_targets(shim: Path) -> list[Path]:
    """The .exe / .js paths an npm shim runs, in the order it names them, resolved against its folder."""
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found: list[Path] = []
    for match in _SHIM_PATH.finditer(text):
        target = shim.parent / match.group(1).replace("\\", "/").lstrip("/")
        if target not in found:
            found.append(target)
    return found


def _node(shim_dir: Path) -> str | None:
    local = shim_dir / "node.exe"
    return str(local) if local.is_file() else shutil.which("node")


def resolve_claude(path: str | os.PathLike[str] | None, platform: str | None = None) -> list[str]:
    """The command (program and any leading args) that runs the claude CLI without a shell in between.

    On Windows an npm shim (`claude.cmd`, `claude.ps1`, or the extensionless script next to them) becomes the
    native `claude.exe` it points at, or `node.exe cli.js` for an older package; a shim that can't be resolved is
    refused rather than started through cmd.exe. Everywhere else, and for a real executable, the path is used
    as given."""
    if not path:
        raise ClaudeLaunchError("Couldn't find the claude CLI on PATH; pass --claude <path>.")
    text = str(path)
    if not _is_windows(platform):
        return [text]
    given = Path(text)
    suffix = given.suffix.lower()
    if suffix == ".exe":
        return [text]
    shims: list[Path] = []
    if suffix in SHIM_SUFFIXES:
        shims.append(given)
    elif suffix == "":
        if not given.is_file() and not given.parent.joinpath(given.name + ".cmd").is_file():
            return [text]  # a bare name: CreateProcess only finds a real claude.exe for it
    else:
        return [text]
    folder = given.parent
    stem = given.stem if suffix else given.name
    for ext in SHIM_SUFFIXES:
        sibling = folder / f"{stem}{ext}"
        if sibling not in shims and sibling.is_file():
            shims.append(sibling)
    # The usual npm layout first, then whatever the shims themselves say.
    native = folder / NATIVE
    if native.is_file():
        return [str(native)]
    targets = [t for shim in shims for t in _shim_targets(shim)]
    for target in targets:
        if target.suffix.lower() == ".exe" and target.name.lower() != "node.exe" and target.is_file():
            return [str(target)]
    scripts = [t for t in targets if t.suffix.lower() in (".js", ".cjs", ".mjs") and t.is_file()]
    if not scripts and (folder / CLI_JS).is_file():
        scripts = [folder / CLI_JS]
    if scripts:
        node = _node(folder)
        if node:
            return [node, str(scripts[0])]
    raise ClaudeLaunchError(
        f"'{text}' is an npm shim, and starting it would go through cmd.exe (which cuts the system prompt, "
        f"--model and --resume at the first newline). Couldn't find the claude.exe or cli.js it runs; pass "
        f"--claude <path to claude.exe>.")


def default_claude() -> str | None:
    """`claude` on PATH (on Windows usually the npm shim, which resolve_claude turns into claude.exe)."""
    return shutil.which("claude")


def is_shell_shim(program: str, platform: str | None = None) -> bool:
    """A program that Windows would start through cmd.exe or PowerShell."""
    return _is_windows(platform) and Path(program).suffix.lower() in SHIM_SUFFIXES


# ---------------------------------------------------------------------------------------------------- stopping

Run = Callable[[list[str]], None]


def _taskkill(args: list[str]) -> None:
    subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


async def kill_tree(process: asyncio.subprocess.Process, platform: str | None = None,
                    run: Run | None = None) -> None:
    """Kills a started claude process and everything it started (its MCP servers, and anything a shim put in
    between), so a stop or restart leaves no claude.exe / node.exe behind. Windows: `taskkill /T /F` on the tree,
    then a plain kill in case taskkill couldn't; elsewhere a plain kill."""
    if process.returncode is not None:
        return
    if _is_windows(platform):
        try:
            await asyncio.to_thread(run or _taskkill, ["taskkill", "/PID", str(process.pid), "/T", "/F"])
        except Exception:
            pass  # no taskkill, or it timed out: the kill below still ends claude itself
    try:
        process.kill()
    except (ProcessLookupError, OSError):
        pass


class ProcessJob:
    """A Windows Job Object that owns a started claude process and everything it starts (MCP servers and their
    children), set to kill them all when the job closes. Unlike `taskkill /T`, which needs the root process alive
    to find its descendants, terminating the job ends every process in it even after claude itself has exited,
    and closing the runner (even a crash) closes the handle, so nothing outlives it."""

    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    PROCESS_TERMINATE = 0x0001
    PROCESS_SET_QUOTA = 0x0100

    def __init__(self, kernel32: Any, handle: int):
        self._kernel32, self.handle = kernel32, handle

    @classmethod
    def create(cls, platform: str | None = None) -> ProcessJob | None:
        """A new kill-on-close job, or None off Windows or when the system refuses one (the caller then falls
        back to kill_tree)."""
        if not _is_windows(platform):
            return None
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
            kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                         wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
            kernel32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
            kernel32.Thread32Next.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
            kernel32.OpenThread.restype = wintypes.HANDLE
            kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.ResumeThread.restype = wintypes.DWORD
            kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)

            class Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class Extended(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return None
            info = Extended()
            info.BasicLimitInformation.LimitFlags = cls.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(handle, cls.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                    ctypes.byref(info), ctypes.sizeof(info)):
                kernel32.CloseHandle(handle)
                return None
            return cls(kernel32, handle)
        except (OSError, AttributeError, ImportError):
            return None

    def assign(self, pid: int) -> bool:
        """Puts the process in the job (its later children join it on their own)."""
        process = self._kernel32.OpenProcess(self.PROCESS_TERMINATE | self.PROCESS_SET_QUOTA, False, pid)
        if not process:
            return False
        try:
            return bool(self._kernel32.AssignProcessToJobObject(self.handle, process))
        finally:
            self._kernel32.CloseHandle(process)

    def resume(self, pid: int) -> bool | None:
        """Resumes a process started suspended (CREATE_SUSPENDED): True when its threads run, None when there's
        no such process (nothing to resume), False when it exists but couldn't be resumed."""
        import ctypes
        from ctypes import wintypes

        k = self._kernel32
        probe = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not probe:
            return None
        k.CloseHandle(probe)

        class ThreadEntry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
                        ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG),
                        ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]

        snapshot = k.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
        if not snapshot or snapshot == wintypes.HANDLE(-1).value:
            return False
        resumed = 0
        try:
            entry = ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            ok = k.Thread32First(snapshot, ctypes.byref(entry))
            while ok:
                if entry.th32OwnerProcessID == pid:
                    thread = k.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                    if thread:
                        try:
                            if k.ResumeThread(thread) != 0xFFFFFFFF:
                                resumed += 1
                        finally:
                            k.CloseHandle(thread)
                ok = k.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            k.CloseHandle(snapshot)
        return resumed > 0

    def close(self) -> None:
        """Ends every process still in the job, then closes it."""
        if self.handle:
            handle, self.handle = self.handle, 0
            self._kernel32.TerminateJobObject(handle, 1)
            self._kernel32.CloseHandle(handle)


CREATE_SUSPENDED = 0x00000004


async def start_process(*args: str, **kwargs: Any) -> tuple[asyncio.subprocess.Process, ProcessJob | None]:
    """Starts claude (asyncio.create_subprocess_exec arguments) owned by a kill-on-close job from its first
    instruction on Windows: created suspended, put in the job, then resumed, so nothing it starts can escape the
    job. Elsewhere, or if Windows gives no job, a plain start and no job (the caller falls back to kill_tree)."""
    job = ProcessJob.create()
    if job is None:
        return await asyncio.create_subprocess_exec(*args, **kwargs), None
    try:
        flags = kwargs.pop("creationflags", 0) | CREATE_SUSPENDED
        process = await asyncio.create_subprocess_exec(*args, creationflags=flags, **kwargs)
    except BaseException:
        job.close()
        raise
    assigned = job.assign(process.pid)
    resumed = job.resume(process.pid)
    if resumed is False:  # it would hang suspended forever: end it rather than wait on it
        job.close()
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()
        raise RuntimeError("couldn't resume the claude process after putting it in its job")
    if not assigned:
        job.close()
        job = None
    return process, job


# ---------------------------------------------------------------------------------------------------- checks

_ALIASES = ("opus", "sonnet", "haiku", "fable")


def model_matches(requested: str | None, actual: str | None) -> bool:
    """Whether the model Claude reports (its stream-json init event) is the one --model asked for. An alias
    (`opus`) matches any model of that family; a full id matches itself, with or without a date suffix or
    `[1m]`."""
    if not requested or not actual:
        return True  # nothing asked for, or nothing reported: nothing to compare
    want = requested.strip().lower().removesuffix("[1m]")
    got = actual.strip().lower().removesuffix("[1m]")
    if want in ("default", "best", "opusplan"):
        return True
    if want in _ALIASES:
        return want in got
    return got == want or re.fullmatch(re.escape(want) + r"-\d{8}", got) is not None


def rejected_prompt_file(stderr: str) -> bool:
    """An older Claude CLI that doesn't know --append-system-prompt-file says so on stderr and exits."""
    text = stderr.lower()
    return "append-system-prompt-file" in text and ("unknown option" in text or "unknown argument" in text
                                                     or "unrecognized" in text)
