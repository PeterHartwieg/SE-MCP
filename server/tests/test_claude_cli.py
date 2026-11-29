"""Starting and stopping the claude CLI: Windows npm shims, the system prompt file, the init-model check."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from se_mcp import claude_cli
from se_mcp import runner as runner_mod
from se_mcp.claude_cli import ClaudeLaunchError, model_matches, resolve_claude
from se_mcp.runner import PROMPT_FILE, ClaudeBrain, Conversation

# What npm writes for @anthropic-ai/claude-code 2.x (the native binary).
NATIVE_CMD = """@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0
"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe"   %*
"""
NATIVE_PS1 = """#!/usr/bin/env pwsh
$basedir=Split-Path $MyInvocation.MyCommand.Definition -Parent
& "$basedir/node_modules/@anthropic-ai/claude-code/bin/claude.exe" $args
exit $LASTEXITCODE
"""
# An older shim: node.exe + cli.js.
NODE_CMD = """@ECHO off
SETLOCAL
CALL :find_dp0
IF EXIST "%dp0%\\node.exe" (
  SET "_prog=%dp0%\\node.exe"
) ELSE (
  SET "_prog=node"
)
endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*
"""


def npm_dir(tmp_path: Path, cmd: str = NATIVE_CMD, native: bool = True, cli_js: bool = False) -> Path:
    npm = tmp_path / "npm"
    package = npm / "node_modules" / "@anthropic-ai" / "claude-code"
    (package / "bin").mkdir(parents=True)
    if native:
        (package / "bin" / "claude.exe").write_bytes(b"MZ")
    if cli_js:
        (package / "cli.js").write_text("// cli", encoding="utf-8")
    (npm / "claude.cmd").write_text(cmd, encoding="utf-8")
    (npm / "claude.ps1").write_text(NATIVE_PS1, encoding="utf-8")
    (npm / "claude").write_text("#!/bin/sh\nexec node ...\n", encoding="utf-8")
    return npm


# ---------------------------------------------------------------------------------------------------- resolving


def test_windows_npm_cmd_shim_resolves_to_the_native_exe(tmp_path):
    npm = npm_dir(tmp_path)
    exe = str(npm / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe")
    # What shutil.which("claude") returns on Windows Python: the .CMD shim (any case).
    assert resolve_claude(str(npm / "claude.CMD"), platform="win32") == [exe]
    assert resolve_claude(npm / "claude.ps1", platform="win32") == [exe]
    assert resolve_claude(str(npm / "claude"), platform="win32") == [exe]  # the extensionless sh script


def test_windows_shim_body_is_parsed_when_the_layout_is_unusual(tmp_path):
    npm = tmp_path / "npm"
    npm.mkdir()
    exe = tmp_path / "elsewhere" / "claude.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    (npm / "claude.cmd").write_text('@ECHO off\r\n"%~dp0\\..\\elsewhere\\claude.exe" %*\r\n', encoding="utf-8")
    [found] = resolve_claude(str(npm / "claude.cmd"), platform="win32")
    assert Path(found).resolve() == exe.resolve()


def test_windows_old_node_shim_falls_back_to_node_and_cli_js(tmp_path, monkeypatch):
    npm = npm_dir(tmp_path, NODE_CMD, native=False, cli_js=True)
    monkeypatch.setattr(claude_cli.shutil, "which", lambda name: r"C:\Program Files\nodejs\node.exe")
    node, script = resolve_claude(str(npm / "claude.cmd"), platform="win32")
    assert node == r"C:\Program Files\nodejs\node.exe"
    assert Path(script) == npm / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    (npm / "node.exe").write_bytes(b"MZ")  # a node.exe next to the shim wins
    assert resolve_claude(str(npm / "claude.cmd"), platform="win32")[0] == str(npm / "node.exe")


def test_windows_shim_that_cannot_be_resolved_is_refused_not_run_through_cmd(tmp_path):
    npm = tmp_path / "npm"
    npm.mkdir()
    (npm / "claude.cmd").write_text("@ECHO off\r\nsomething-else %*\r\n", encoding="utf-8")
    with pytest.raises(ClaudeLaunchError, match="cmd.exe"):
        resolve_claude(str(npm / "claude.cmd"), platform="win32")
    with pytest.raises(ClaudeLaunchError):
        resolve_claude(None, platform="win32")


def test_exe_and_posix_paths_are_used_as_given(tmp_path):
    assert resolve_claude(r"C:\tools\claude.exe", platform="win32") == [r"C:\tools\claude.exe"]
    assert resolve_claude("claude", platform="win32") == ["claude"]  # CreateProcess finds only a real claude.exe
    assert resolve_claude("/usr/local/bin/claude", platform="linux") == ["/usr/local/bin/claude"]
    npm = npm_dir(tmp_path)
    assert resolve_claude(str(npm / "claude"), platform="darwin") == [str(npm / "claude")]


def test_a_shell_shim_is_never_started(tmp_path):
    assert claude_cli.is_shell_shim(r"C:\npm\claude.CMD", platform="win32")
    assert not claude_cli.is_shell_shim(r"C:\npm\claude.exe", platform="win32")
    assert not claude_cli.is_shell_shim("/usr/bin/claude.cmd", platform="linux")


# ---------------------------------------------------------------------------------------------------- launch argv


def brain(tmp_path: Path, command=("C:/npm/claude.exe",), **kw) -> ClaudeBrain:
    return ClaudeBrain(list(command), tmp_path / "brain", Conversation(tmp_path / "c.json"), model="opus",
                       effort="medium", log=kw.pop("log", lambda _: None), **kw)


def test_the_system_prompt_goes_in_a_file_and_every_flag_is_its_own_argument(tmp_path):
    b = brain(tmp_path, command=("node.exe", "cli.js"))
    args = b.cli_args("abc", prompt_file=tmp_path / "prompt.md")
    assert args[:2] == ["node.exe", "cli.js"]
    assert args[args.index("--append-system-prompt-file") + 1] == str(tmp_path / "prompt.md")
    assert "--append-system-prompt" not in args
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "medium"
    assert args[args.index("--resume") + 1] == "abc"
    assert not any("\n" in a for a in args)  # nothing for cmd.exe (or anyone) to cut at a newline


class Started(Exception):
    pass


async def test_start_writes_the_prompt_file_and_stop_removes_it(tmp_path, monkeypatch):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    b = brain(tmp_path)
    seen: dict = {}

    async def fake_exec(*args, **kwargs):
        seen["args"] = list(args)
        raise Started

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(Started):
        await b._start()
    path = Path(seen["args"][seen["args"].index("--append-system-prompt-file") + 1])
    assert path == b.directory / PROMPT_FILE
    assert "# Your soul (SOUL.md)" in path.read_text(encoding="utf-8")  # multi-line, in a file
    assert seen["args"][0] == "C:/npm/claude.exe"
    await b.close()
    assert not path.exists()


async def test_a_cmd_shim_is_refused_at_start(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_cli.sys, "platform", "win32")
    b = brain(tmp_path, command=(r"C:\npm\claude.CMD",))

    async def fake_exec(*args, **kwargs):
        raise AssertionError("started through cmd.exe")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError, match="cmd.exe"):
        await b._start()


# ---------------------------------------------------------------------------------------------------- a fake claude


class FakeStdin:
    def __init__(self):
        self.lines: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.lines.append(data)

    async def drain(self) -> None:
        pass


class FakeStdout:
    def __init__(self, process: "FakeProcess", lines: list[dict]):
        self.process = process
        self.lines = [(json.dumps(m) + "\n").encode() for m in lines]

    async def readline(self) -> bytes:
        if self.lines:
            return self.lines.pop(0)
        self.process.returncode = 1  # exited
        return b""


class FakeProcess:
    pid = 999999999

    def __init__(self, lines: list[dict]):
        self.returncode: int | None = None
        self.stdin = FakeStdin()
        self.stdout = FakeStdout(self, lines)
        self.killed = False

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode or 0


def init(model: str) -> dict:
    return {"type": "system", "subtype": "init", "model": model, "session_id": "s1"}


RESULT = {"type": "result", "result": "Hello.", "session_id": "s1"}


@pytest.fixture
def no_taskkill(monkeypatch):
    """No real taskkill in tests: record what would be killed instead."""
    killed: list[list[str]] = []
    monkeypatch.setattr(claude_cli, "_taskkill", lambda args: killed.append(args))
    return killed


async def test_init_model_mismatch_is_logged(tmp_path, monkeypatch, no_taskkill):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    logs: list[str] = []
    b = brain(tmp_path, log=logs.append)
    processes = [FakeProcess([init("claude-sonnet-5-5"), RESULT])]

    async def fake_exec(*args, **kwargs):
        return processes.pop(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    turn = await b.ask("hi")
    assert turn.reply == "Hello." and b.started_model == "claude-sonnet-5-5"
    assert any("not the requested 'opus'" in line for line in logs)
    await b.close()


async def test_init_model_match_logs_nothing(tmp_path, monkeypatch, no_taskkill):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    logs: list[str] = []
    b = brain(tmp_path, log=logs.append)

    async def fake_exec(*args, **kwargs):
        return FakeProcess([init("claude-opus-5-5"), RESULT])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await b.ask("hi")
    assert not any(line.startswith("!") for line in logs)
    await b.close()


def test_model_matches_aliases_and_full_ids():
    assert model_matches("opus", "claude-opus-5-5")
    assert model_matches("opus", "claude-opus-5-5[1m]")
    assert not model_matches("opus", "claude-sonnet-5-5")
    assert model_matches("claude-opus-5-5", "claude-opus-5-5")
    assert not model_matches("claude-opus-5-5", "claude-opus-5")  # the older model isn't the one asked for
    assert model_matches(None, "anything") and model_matches("opus", None)


async def test_an_older_cli_without_the_prompt_file_flag_gets_it_inline(tmp_path, monkeypatch, no_taskkill):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    logs: list[str] = []
    b = brain(tmp_path, log=logs.append)
    starts: list[list[str]] = []

    async def fake_exec(*args, **kwargs):
        starts.append(list(args))
        if len(starts) == 1:  # the old CLI: complains on stderr and exits
            kwargs["stderr"].write(b"error: unknown option '--append-system-prompt-file'\n")
            kwargs["stderr"].flush()
            return FakeProcess([])
        return FakeProcess([init("claude-opus-5-5"), RESULT])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    turn = await b.ask("hi")
    assert turn.reply == "Hello." and len(starts) == 2
    assert "--append-system-prompt-file" in starts[0]
    second = starts[1]
    assert "--append-system-prompt-file" not in second
    assert "# Your soul (SOUL.md)" in second[second.index("--append-system-prompt") + 1]
    assert b.prompt_file is False and any("inline" in line for line in logs)
    await b.close()


# ---------------------------------------------------------------------------------------------------- stopping


async def test_kill_tree_uses_taskkill_on_windows_then_kills():
    process = FakeProcess([])
    ran: list[list[str]] = []
    await claude_cli.kill_tree(process, platform="win32", run=ran.append)
    assert ran == [["taskkill", "/PID", str(FakeProcess.pid), "/T", "/F"]]
    assert process.killed


async def test_kill_tree_elsewhere_is_a_plain_kill_and_skips_exited_processes():
    process = FakeProcess([])
    ran: list[list[str]] = []
    await claude_cli.kill_tree(process, platform="linux", run=ran.append)
    assert ran == [] and process.killed
    done = FakeProcess([])
    done.returncode = 0
    await claude_cli.kill_tree(done, platform="win32", run=ran.append)
    assert ran == [] and not done.killed


async def test_kill_tree_still_kills_when_taskkill_fails():
    process = FakeProcess([])

    def broken(args):
        raise FileNotFoundError("taskkill")

    await claude_cli.kill_tree(process, platform="win32", run=broken)
    assert process.killed


async def test_stopping_a_brain_kills_its_whole_tree_on_windows(tmp_path, monkeypatch, no_taskkill):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    monkeypatch.setattr(claude_cli.sys, "platform", "win32")
    b = brain(tmp_path)
    process = FakeProcess([init("claude-opus-5-5"), RESULT])

    async def fake_exec(*args, **kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await b.ask("hi")
    await b.reset()
    assert no_taskkill == [["taskkill", "/PID", str(FakeProcess.pid), "/T", "/F"]] and process.killed


# ---------------------------------------------------------------------------------------------------- the process job


class FakeJob:
    def __init__(self):
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def test_stop_ends_the_job_even_when_claude_already_exited(tmp_path, no_taskkill):
    """A crashed claude leaves its MCP servers running: the job still ends them, on stop and on restart."""
    b = brain(tmp_path)
    process = FakeProcess([])
    process.returncode = 1  # claude itself is gone
    job = FakeJob()
    b.process, b.job = process, job
    await b._stop()
    assert job.closed and b.job is None
    assert no_taskkill == [] and not process.killed  # nothing left to kill at the root


async def test_a_restart_after_a_crash_ends_the_old_tree(tmp_path, monkeypatch, no_taskkill):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    b = brain(tmp_path)
    old_job = FakeJob()
    crashed = FakeProcess([])
    crashed.returncode = 1
    b.process, b.job = crashed, old_job
    b.code_stamp = runner_mod.code_stamp()
    b.soul_stamp = None
    monkeypatch.setattr(b, "_soul_changed", lambda: False)
    monkeypatch.setattr(claude_cli.ProcessJob, "create", classmethod(lambda cls, platform=None: None))

    async def fake_exec(*args, **kwargs):
        return FakeProcess([init("claude-opus-5-5"), RESULT])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await b.ask("hi")
    assert old_job.closed  # the crashed process's descendants were ended before the new one started
    await b.close()


def _alive(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32")
    handle = kernel32.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
async def test_the_job_kills_a_descendant_that_outlived_its_parent():
    """The launch path claude takes: started suspended inside the job, then resumed. The parent starts a child
    as its very first act and exits; closing the job still ends the child."""
    parent, job = await claude_cli.start_process(
        sys.executable, "-c",
        # The child mustn't hold the parent's stdout open, or the parent never counts as finished.
        "import subprocess, sys; d = subprocess.DEVNULL; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=d, stdout=d, stderr=d); "
        "print(p.pid, flush=True)",
        stdout=asyncio.subprocess.PIPE)
    assert job is not None
    child = 0
    try:
        child = int((await asyncio.wait_for(parent.stdout.readline(), 20)).strip())
        await asyncio.wait_for(parent.wait(), 20)  # the parent exits; its child keeps running
        assert _alive(child)
        job.close()
        for _ in range(100):
            if not _alive(child):
                break
            await asyncio.sleep(0.05)
        assert not _alive(child)
    finally:
        job.close()
        if child and _alive(child):
            subprocess.run(["taskkill", "/PID", str(child), "/F"], capture_output=True)


async def test_start_process_assigns_the_job_before_the_process_runs(monkeypatch):
    steps: list[str] = []

    class RecordingJob:
        def assign(self, pid):
            steps.append("assign")
            return True

        def resume(self, pid):
            steps.append("resume")
            return True

        def close(self):
            steps.append("close")

    async def fake_exec(*args, **kwargs):
        steps.append(f"start suspended={bool(kwargs.get('creationflags', 0) & claude_cli.CREATE_SUSPENDED)}")
        return FakeProcess([])

    monkeypatch.setattr(claude_cli.ProcessJob, "create", classmethod(lambda cls, platform=None: RecordingJob()))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    process, job = await claude_cli.start_process("claude.exe")
    assert steps == ["start suspended=True", "assign", "resume"] and job is not None

    steps.clear()
    RecordingJob.resume = lambda self, pid: (steps.append("resume"), False)[1]  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="resume"):
        await claude_cli.start_process("claude.exe")
    assert steps[-1] == "close"  # a process stuck suspended is ended, not left hanging
