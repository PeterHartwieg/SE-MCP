"""Background workers for the in-game companion, so the AI on the radio never goes quiet on a long job.

Martin (the runner's main Claude process) answers banter and quick lookups himself. For the long jobs (writing a
programmable block script, flying a ship somewhere, a deep audit, a plan) he calls `spawn_worker` on the
`martin-crew` MCP server (workers_mcp.py), says one short line, and is free again. The WorkerPool here starts a
separate headless Claude process per job, with the game tools and two of its own (`report_progress`,
`request_input`), and no SOUL.md: workers are dry specialists who report to Martin, not the player.

When a worker finishes, fails, is cancelled or needs a decision, a callback is queued. The Announcer waits until the
radio is free (no turn running, no open mic, nothing transmitting) and, with --require-ai-core, until the player has
a link to the core again, then gives Martin a short turn to say it in character. Workers keep going while the link is
down; only the announcement waits.

There is no cap on how many workers run, and no timer on how long one may take: a worker runs until it finishes, is
cancelled, or the runner stops. Locks on grids and blocks keep two jobs from writing to the same target.

The MCP proxies reach the pool over a tiny JSON HTTP API on 127.0.0.1 with a per-process bearer token.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from . import ai_core, resolve, targets
from .bridge import Bridge, BridgeError
from .runner import SILENT, ClaudeBrain, Conversation, CrewLink, Progress, Runner, Turn, context_line, spoken_text

STATUSES = ("completed", "blocked", "failed")
CALLBACK_KINDS = ("completed", "blocked", "failed", "cancelled")
# Finished jobs kept for list_workers / get_worker_result.
RECENT = 20
# Seconds between checks while a callback waits for the radio (and the core link).
IDLE_POLL = 1.0
# A name lookup for a lock must not hold up spawn_worker for long when the game is slow.
RESOLVE_SECONDS = 5.0
# A callback that waited longer than this for the radio is announced as news from while the player was away.
DELAYED_SECONDS = 30.0
# Claude Code's cap on one MCP tool call, in ms. request_input is held until someone answers, so it gets the most
# Node's timers allow (2^31 - 1 ms, about 24 days); a worker still has no timeout of its own.
MCP_TOOL_TIMEOUT_MS = str(2**31 - 1)
# How long check_write trusts a block's grid from an earlier lookup.
BLOCK_CACHE_SECONDS = 30.0
# How long an approved write may stay in flight before a new write lock stops waiting for it (a bridge call times
# out well before this).
WRITE_RESERVATION_SECONDS = 30.0

WORKER_RULES = """You are a background worker for Martin, the AI companion who talks to a Space Engineers player over
the radio. Martin handed you one job and went back to the radio; you do it with the space-engineers tools. You don't
talk to the player: Martin passes your report on in his own words.

- Work carefully and completely. There is no time limit. Check your work (re-read, compile, status) before reporting.
- Report milestones with report_progress, one short line each. Martin sees them in list_workers; nobody hears them.
- When you need a decision, or before anything risky (weapons, moving a ship near structures, overwriting a script
  that isn't yours, dumping or deleting items, docking somewhere the brief didn't name), call request_input with
  the question and wait for the answer. Don't guess, and don't give up when one question would unblock you.
- Stay on the targets in your brief. Other workers may be busy on other grids.

End your final message with exactly this footer, in plain text:
STATUS: completed | blocked | failed
RADIO: one or two plain sentences Martin could say to the player
RESULT: concise technical summary for Martin (ids, what changed, leftovers)"""


@dataclass(frozen=True)
class Role:
    access: str  # "read" or "write"
    brief: str
    # Best-effort: stop every autopilot and release flight overrides on the locked grids when the job ends badly.
    stops_motion: bool = False


ROLES: dict[str, Role] = {
    "coder": Role("write", (
        "Role: coder. You write and update programmable block scripts. Read the se://pb-primer resource first. "
        "Read the block's current code with read_pb_code before replacing it; write_pb_script backs up the old "
        "code before every write. Compile, fix what the compiler reports, and test with run_pb and pb_output. If "
        "the block holds a script you weren't asked to replace, ask with request_input before overwriting it.")),
    "pilot": Role("write", (
        "Role: pilot. You fly ships and rovers: navigation, autopilot, docking, landing. Read ship_notes for the "
        "ship first. Check clearance (contacts, list_grids) before moving. When you finish or give up, leave the "
        "ship stopped: autopilot off, overrides released, dampeners on. Ask with request_input before docking or "
        "flying close to structures, unless the brief says to go ahead."), stops_motion=True),
    "auditor": Role("read", (
        "Role: auditor. You inspect grids, resources or a base in depth and report what you find: problems first, "
        "with block names and ids, then what to do about them.")),
    "planner": Role("read", (
        "Role: planner. You plan and research: build orders, routes, resource budgets, step-by-step procedures. "
        "Put the plan in RESULT, concise enough for Martin to summarise.")),
}
ACCESS_NOTES = {
    "read": "Access: read-only. Game writes are refused; report what should change instead of changing it.",
    "write": "Access: write, on the targets in your brief.",
}


def worker_system_prompt(role: str, access: str) -> str:
    return f"{WORKER_RULES}\n\n{ROLES[role].brief}\n{ACCESS_NOTES[access]}"


@dataclass
class Report:
    status: str
    radio: str
    result: str


_FOOTER = re.compile(r"^[\s*_`]*(STATUS|RADIO|RESULT)[*_`]*\s*:[*_`]*\s*(.*)$", re.IGNORECASE)


def parse_report(text: str) -> Report:
    """Reads the STATUS / RADIO / RESULT footer of a worker's last message. Without one, the whole reply is the
    result of a completed job."""
    lines = (text or "").replace("\r", "").split("\n")
    start = next((i for i in range(len(lines) - 1, -1, -1)
                  if (m := _FOOTER.match(lines[i])) and m.group(1).upper() == "STATUS"), None)
    if start is None:
        return Report("completed", "", (text or "").strip())
    fields: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines[start:]:
        m = _FOOTER.match(line)
        if m:
            current = m.group(1).upper()
            fields[current] = [m.group(2).strip()]
        elif current is not None:
            fields[current].append(line)
    status = re.sub(r"[^a-z]", " ", " ".join(fields.get("STATUS", [""])).lower()).split()
    radio = " ".join(" ".join(fields.get("RADIO", [])).split())
    result = "\n".join(fields.get("RESULT", [])).strip() or "\n".join(lines[:start]).strip()
    return Report(status[0] if status and status[0] in STATUSES else "completed", radio, result)


# ---------------------------------------------------------------------------------------------------- locks


class LockConflict(Exception):
    pass


class TargetsUnknown(Exception):
    """check_write couldn't look up what a write touches (the game didn't answer)."""


# Bridge errors that mean the game looked and the target isn't there or isn't usable: a write on it fails too.
GONE_KINDS = frozenset({"not_found", "access_denied", "no_session", "out_of_range", "invalid_params"})


class TargetLocks:
    """Who holds which grid and block. A write lock is exclusive; read locks share with each other."""

    def __init__(self) -> None:
        self._held: dict[str, dict[str, str]] = {}  # key -> {holder id: "read" | "write"}

    def conflict(self, keys: set[str], mode: str, holder: str | None = None) -> tuple[str, str, str] | None:
        """(key, holder, its mode) of the first lock in the way, or None."""
        for key in sorted(keys):
            for held in self._held:
                if not _overlap(key, held):
                    continue
                for other, other_mode in self._held[held].items():
                    if other != holder and (mode == "write" or other_mode == "write"):
                        return key, other, other_mode
        return None

    def acquire(self, holder: str, keys: set[str], mode: str) -> None:
        clash = self.conflict(keys, mode, holder)
        if clash:
            raise LockConflict(clash)
        for key in keys:
            self._held.setdefault(key, {})[holder] = mode

    def release(self, holder: str) -> None:
        for key in list(self._held):
            self._held[key].pop(holder, None)
            if not self._held[key]:
                del self._held[key]

    def held(self, holder: str) -> list[str]:
        return sorted(k for k, holders in self._held.items() if holder in holders)

    def others_write(self, holder: str) -> bool:
        """Whether anyone but `holder` holds a write lock (if not, a write needs no lookup at all)."""
        return any(mode == "write" and other != holder for h in self._held.values() for other, mode in h.items())

    def others_write_keys(self, holder: str) -> list[str]:
        """Keys someone other than `holder` holds a write lock on."""
        return sorted(k for k, h in self._held.items() if any(m == "write" and o != holder for o, m in h.items()))

    def write_conflict(self, keys: set[str], holder: str) -> tuple[str, str] | None:
        """(key, holder) of a write lock someone else holds on one of `keys`: what a write must not touch. Read
        locks don't stop a write here (an auditor reading a ship doesn't freeze it); they only matter at spawn."""
        for key in sorted(keys):
            for held, holders in self._held.items():
                if _overlap(key, held):
                    for other, mode in holders.items():
                        if mode == "write" and other != holder:
                            return key, other
        return None


def _overlap(a: str, b: str) -> bool:
    """Same key, or the same block name where one side couldn't tell which grid ("blockname:*/pb")."""
    if a == b:
        return True
    if not (a.startswith("blockname:") and b.startswith("blockname:")):
        return False
    (sa, _, na), (sb, _, nb) = a[10:].partition("/"), b[10:].partition("/")
    return na == nb and "*" in (sa, sb)


def lock_key(kind: str, target: str) -> str:
    return f"{kind}:{target.strip().lower()}"


# ---------------------------------------------------------------------------------------------------- workers


class WorkerBrainLike(Protocol):
    async def ask(self, text: str, progress: Progress | None = None) -> Turn: ...


class WorkerBrain(ClaudeBrain):
    """A worker's own headless Claude: no soul, no restarts on soul or code changes, and no timeout."""

    def __init__(self, claude: str | Sequence[str], directory: Path, system: str, model: str | None,
                 effort: str | None, crew: CrewLink, readonly: bool, log: Callable[[str], None] = print):
        super().__init__(claude, directory, Conversation(directory / "conversation.json"), model, timeout=None,
                         log=log, effort=effort, crew=crew, readonly=readonly)
        self._system = system

    def system_prompt(self) -> str:
        return self._system

    def environment(self) -> dict[str, str]:
        return {**super().environment(), "MCP_TOOL_TIMEOUT": MCP_TOOL_TIMEOUT_MS}

    def _soul_changed(self) -> bool:
        return False

    def _code_changed(self) -> bool:
        return False

    async def close(self) -> None:
        await self._stop()


class WorkerGone(Exception):
    """The worker was cancelled (or the runner stopped) while its question was open."""


@dataclass
class Worker:
    id: str
    name: str
    role: str
    goal: str
    model: str
    access: str
    token: str
    started: float
    grids: list[str] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)
    grid_ids: list[str] = field(default_factory=list)
    status: str = "running"  # running, blocked, completed, failed, cancelled
    progress: str = ""
    tool: str = ""
    report: Report | None = None
    error: str | None = None
    question: str | None = None
    finished: float | None = None
    steer: list[str] = field(default_factory=list)
    answer: asyncio.Future[str] | None = None
    cleaning: bool = False  # the job ended; its process, ship and locks are being cleaned up
    body: asyncio.Task[None] | None = None  # the job itself, inside `task` (which also cleans up)
    task: asyncio.Task[None] | None = None
    brain: Any = None

    @property
    def active(self) -> bool:
        return self.status in ("running", "blocked")

    def locks(self) -> dict[str, Any]:
        return {"mode": self.access, "grids": self.grids, "blocks": self.blocks}


@dataclass
class CallbackEvent:
    kind: str  # completed, blocked, failed, cancelled
    worker: str
    name: str
    role: str
    radio: str = ""
    result: str = ""
    question: str = ""
    posted: float = 0.0


BrainFactory = Callable[[Worker, CrewLink], WorkerBrainLike]


class WorkerPool:
    def __init__(self, bridge: Bridge | Any, claude: str | Sequence[str] | None = None,
                 directory: Path | None = None,
                 model: str = "opus", effort: str | None = "medium", log: Callable[[str], None] = print,
                 brain_factory: BrainFactory | None = None, clock: Callable[[], float] = time.monotonic):
        self.bridge, self.claude, self.directory = bridge, claude, directory
        self.model, self.effort, self.log, self.clock = model, effort, log, clock
        self.brain_factory = brain_factory or self._claude_brain
        self.locks = TargetLocks()
        self.workers: dict[str, Worker] = {}
        self.callbacks: deque[CallbackEvent] = deque()
        self._callback_ready = asyncio.Event()
        self._counts: dict[str, int] = {}
        self.main_token = secrets.token_urlsafe(24)
        self._sock: socket.socket | None = None
        self._server: asyncio.base_events.Server | None = None
        self.port: int | None = None
        self.closed = False
        # Every job whose task hasn't ended, kept apart from the result history (which is pruned).
        self._live: dict[str, Worker] = {}
        # block id -> (when looked up, (grid id, grid name, block name)), for check_write.
        self._block_cache: dict[str, tuple[float, tuple[str, str, str]]] = {}
        # Approved writes still in flight: reservation token -> (sequence number, expiry).
        self._writes: dict[str, tuple[int, float]] = {}
        self._write_seq = 0
        self._writes_done = asyncio.Event()

    # ------------------------------------------------------------------ the control plane

    def bind(self) -> int:
        """Reserves a loopback port now, so the MCP configs can name it before anything starts."""
        if self._sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(64)
            sock.setblocking(False)
            self._sock, self.port = sock, sock.getsockname()[1]
        assert self.port is not None
        return self.port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.bind()}"

    def link(self, worker: Worker | None = None) -> CrewLink:
        if worker is None:
            return CrewLink(self.url, self.main_token, "main")
        return CrewLink(self.url, worker.token, "worker")

    async def start(self) -> None:
        self.bind()
        if self._server is None:
            self._server = await asyncio.start_server(self._serve, sock=self._sock)

    def _caller(self, token: str) -> str | None:
        """'main', a worker id, or None for a bad token."""
        if token and secrets.compare_digest(token, self.main_token):
            return "main"
        for worker in self.workers.values():
            if token and secrets.compare_digest(token, worker.token):
                return worker.id
        return None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, body = 200, {}
        try:
            request = (await reader.readline()).decode("latin-1").split()
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            raw = await reader.readexactly(length) if length else b""
            auth = headers.get("authorization", "")
            caller = self._caller(auth[7:].strip() if auth.lower().startswith("bearer ") else "")
            if len(request) < 2 or request[0] != "POST":
                status, body = 405, {"error": "POST only"}
            elif caller is None:
                status, body = 401, {"error": "bad crew token"}
            else:
                payload = json.loads(raw or b"{}")
                result = await self.dispatch(caller, request[1].strip("/"), payload if isinstance(payload, dict) else {})
                body = {"result": result}
        except (ConnectionError, asyncio.IncompleteReadError):
            writer.close()
            return
        except ValueError as e:
            status, body = 400, {"error": f"bad request: {e}"}
        data = json.dumps(body).encode("utf-8")
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 405: "Method Not Allowed"}[status]
        try:
            writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: "
                         f"{len(data)}\r\nConnection: close\r\n\r\n".encode("latin-1") + data)
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def dispatch(self, caller: str, op: str, p: dict[str, Any]) -> Any:
        """One crew tool call. Martin's tools need the main token; a worker's token only reaches its own two.
        `check_write` comes from every session's game-tools server, before each game write."""
        if op == "check_write":
            return await self.check_write(caller, str(p.get("method") or ""),
                                          p.get("params") if isinstance(p.get("params"), dict) else {})
        if op == "write_done":
            return self.write_done(str(p.get("reservation") or ""))
        if caller == "main":
            if op == "spawn":
                return await self.spawn(p.get("role") or "", p.get("goal") or "", model=p.get("model"),
                                        name=p.get("name"), lock_grids=p.get("lock_grids"),
                                        lock_blocks=p.get("lock_blocks"), access=p.get("access"))
            if op == "list":
                return self.list()
            if op == "cancel":
                return await self.cancel(str(p.get("id") or ""))
            if op == "result":
                return self.result(str(p.get("id") or ""))
            if op == "steer":
                return self.steer(str(p.get("id") or ""), str(p.get("message") or ""))
        elif op == "progress":
            return self.report_progress(caller, str(p.get("message") or ""))
        elif op == "request_input":
            return await self.request_input(caller, str(p.get("question") or ""), p.get("details"))
        return f"Unknown crew call '{op}'."

    # ------------------------------------------------------------------ Martin's tools

    async def spawn(self, role: str, goal: str, model: str | None = None, name: str | None = None,
                    lock_grids: list[str] | None = None, lock_blocks: list[str] | None = None,
                    access: str | None = None) -> dict[str, Any] | str:
        """Starts a worker and returns at once. A lock conflict or a bad argument is a sentence Martin can say."""
        role = (role or "").strip().lower()
        if role not in ROLES:
            return f"Unknown role '{role}'. Use one of: {', '.join(ROLES)}."
        if not (goal or "").strip():
            return "spawn_worker needs a goal: the full brief for the job."
        access = (access or ROLES[role].access).strip().lower()
        if access not in ACCESS_NOTES:
            return "access must be 'read' or 'write'."
        if access == "write" and ROLES[role].access == "read":
            return (f"A {role} is read-only; it can't get write access. Spawn a coder or pilot for the changes, "
                    f"or a {role} with read access to report what should change.")
        if self.closed:
            return "The runner is shutting down; no new jobs."
        grids, blocks = _names(lock_grids), _names(lock_blocks)
        labels: dict[str, str] = {}
        grid_ids: list[str] = []
        for grid in grids:
            labels[lock_key("grid", grid)] = grid
            found = await self._resolve(resolve.grid(self.bridge, grid))
            if found and found.get("id"):
                grid_ids.append(str(found["id"]))
                labels[lock_key("grid", str(found["id"]))] = grid
        if role == "pilot" and not grids:  # a pilot flies something: by default the ship the player is on
            found = await self._resolve(resolve.current_grid(self.bridge))
            if found and found.get("id"):
                grid_ids.append(str(found["id"]))
                grids.append(str(found.get("name") or found["id"]))
                labels[lock_key("grid", str(found["id"]))] = grids[-1]
        for block in blocks:
            # Block names repeat across ships ("Programmable Block"): the id is the lock when the game knows it,
            # else the name, scoped to the grid it was named with.
            found = await self._resolve(resolve.block(self.bridge, block, grids[0] if grids else None))
            if found and found.get("id") and not found.get("name"):  # named by id: ask the game what it's called
                info = await self._resolve(self.bridge.call("block.get", {"blockId": str(found["id"])}))
                if info and isinstance(info.get("block"), dict):
                    found = {**info["block"], **found, "name": info["block"].get("name")}
            if found and found.get("id"):
                labels[lock_key("block", str(found["id"]))] = block
                # Aliases for a later lookup that fails: the block's real name, and what it was asked for by
                # (an id or part of the name), so "*/<name>" from that lookup still finds this lock. Scoped by
                # the block's own id: two known blocks only clash on block:<id>, so same-named blocks (even on
                # one grid) stay independent.
                scope = str(found["id"])
                for alias in {block, str(found.get("name") or "")} - {""}:
                    labels[lock_key("blockname", f"{scope}/{alias}")] = block
            else:  # unknown which block: conservatively, every block of that name on any grid
                labels[lock_key("blockname", f"*/{block}")] = block
        if self.closed:  # the runner began stopping while the lookups awaited the game
            return "The runner is shutting down; no new jobs."
        keys = set(labels)
        # Lookups awaited the game: check the locks now, then take them without awaiting in between.
        clash = self.locks.conflict(keys, access)
        if clash:
            key, holder, mode = clash
            other = self.workers.get(holder)
            who = other.name if other else holder
            target = labels.get(key, key.split(":", 1)[1])
            if access == "write":
                job = "a second write job" if mode == "write" else "a write job"
            else:
                job = "a read job"
            holding = "holds it" if mode == "write" else "is reading it"
            return f"Can't start {job} on '{target}'; {who} {holding}. Cancel or wait."
        self._counts[role] = self._counts.get(role, 0) + 1
        worker_id = f"{role}-{self._counts[role]}"
        worker = Worker(worker_id, (name or "").strip() or worker_id, role, goal.strip(), model or self.model,
                        access, secrets.token_urlsafe(24), self.clock(), grids, blocks, grid_ids)
        self.locks.acquire(worker.id, keys, access)
        if access == "write":
            # From here on a conflicting write is refused; one approved just before still in flight goes out
            # before the job starts, so it can't land on the job's targets afterwards.
            await self._settle_writes(self._write_seq)
            if self.closed:
                self.locks.release(worker.id)
                return "The runner is shutting down; no new jobs."
        try:
            worker.brain = self.brain_factory(worker, self.link(worker))
        except Exception as e:
            self.locks.release(worker.id)
            return f"Couldn't start the worker: {e}"
        self.workers[worker.id] = worker
        worker.task = asyncio.create_task(self._run(worker), name=f"worker {worker.id}")
        self._live[worker.id] = worker
        worker.task.add_done_callback(lambda _t, wid=worker.id: self._live.pop(wid, None))
        self.log(f"+ Worker {worker.id} ({worker.name}, {role}, {worker.model}, {access}) started: "
                 f"{_short(worker.goal, 100)}")
        return {"id": worker.id, "name": worker.name, "role": role, "status": "running", "model": worker.model,
                "locks": worker.locks()}

    def list(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [{
            "id": w.id, "name": w.name, "role": w.role, "status": w.status, "goal": _short(w.goal, 120),
            "locks": w.locks(), "elapsed": round((w.finished or now) - w.started),
            "progress": w.progress or (f"using {w.tool}" if w.tool else ""),
            **({"question": w.question} if w.question else {}),
        } for w in self.workers.values()]

    def result(self, worker_id: str) -> dict[str, Any] | str:
        w = self.workers.get(worker_id)
        if w is None:
            return f"No worker '{worker_id}'. list_workers shows the current and recent ones."
        out: dict[str, Any] = {"id": w.id, "name": w.name, "role": w.role, "status": w.status, "model": w.model,
                               "goal": w.goal, "progress": w.progress}
        if w.report:
            out.update(STATUS=w.report.status, RADIO=w.report.radio, RESULT=w.report.result)
        if w.error:
            out["error"] = w.error
        if w.question:
            out["question"] = w.question
        return out

    def steer(self, worker_id: str, message: str) -> str:
        w = self.workers.get(worker_id)
        if w is None:
            return f"No worker '{worker_id}'."
        if not message.strip():
            return "steer_worker needs a message."
        if w.status == "blocked" and w.answer is not None and not w.answer.done():
            w.answer.set_result(message.strip())
            return f"Passed on to {w.name}; it carries on."
        if w.status == "running":
            w.steer.append(message.strip())
            return f"Queued for {w.name}: it gets the message when its current step is done."
        return f"{w.name} is {w.status}; it can't take a message. Spawn a new worker for more work."

    async def cancel(self, worker_id: str) -> str:
        w = self.workers.get(worker_id)
        if w is None:
            return f"No worker '{worker_id}'."
        if not w.active:
            return f"{w.name} already {w.status}."
        await self._stop_worker(w)
        return f"Cancelled {w.name}."

    # ------------------------------------------------------------------ lock enforcement

    async def check_write(self, caller: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Asked by a session's game tools (tools.CrewGuardBridge) before each game write: `{"ok": true}`, or
        `{"ok": false, "reason": ...}` when the write touches a grid or block another session holds a write lock
        on. Martin holds no locks, so he can't write to a worker's targets; a worker can write to its own. A block
        counts as on its grid: a pilot's grid lock covers every thruster and gyro on it. While anyone else holds
        a write lock, a write whose targets can't be worked out (the game didn't answer a lookup) is refused."""
        if not self.locks.others_write(caller):
            return {"ok": True, "reservation": self._reserve()}
        try:
            keys = await self._write_keys(caller, method, params)
        except TargetsUnknown as e:
            self.log(f"! Lock: {caller} {method} refused, its targets are unknown ({e})")
            return {"ok": False, "reason": f"'{method}' refused: couldn't work out what it touches ({e}) while other "
                                           "jobs hold write locks. Try again."}
        clash = self.locks.write_conflict(keys, caller)  # after the lookups: sees a lock taken while they ran
        if clash is None:
            return {"ok": True, "reservation": self._reserve()}
        key, holder = clash
        other = self.workers.get(holder)
        who = f"{other.name} ({other.role})" if other else holder
        target = key.split(":", 1)[1]
        if caller == "main":
            reason = (f"'{method}' refused: {who} holds the write lock on {target}. Steer or cancel that worker "
                      "instead of changing it yourself.")
        else:
            reason = (f"'{method}' refused: {who} holds the write lock on {target}. It isn't yours to change; "
                      "say so in your RESULT, or ask with request_input.")
        self.log(f"! Lock: {caller} {method} on {target} refused ({holder} holds it)")
        return {"ok": False, "reason": reason}

    def _reserve(self) -> str:
        """An approved write, in flight until its session says write_done (or WRITE_RESERVATION_SECONDS pass, by
        when the plugin refuses it as stale if it hasn't run): a write lock taken meanwhile waits for it
        (_settle_writes), so a write checked before the lock existed can't land after the lock holder started."""
        self._write_seq += 1
        token = secrets.token_urlsafe(12)
        self._writes[token] = (self._write_seq, self.clock() + WRITE_RESERVATION_SECONDS)
        return token

    def write_done(self, token: str) -> str:
        self._writes.pop(token, None)
        self._writes_done.set()
        return "ok"

    async def _settle_writes(self, upto: int) -> None:
        """Until every write approved up to reservation `upto` has gone out (or its reservation expired)."""
        while True:
            now = self.clock()
            for token, (_, expires) in list(self._writes.items()):
                if expires <= now:
                    del self._writes[token]
            if not any(seq <= upto for seq, _ in self._writes.values()):
                return
            self._writes_done.clear()
            try:
                await asyncio.wait_for(self._writes_done.wait(), 0.05)
            except asyncio.TimeoutError:
                pass

    async def _write_keys(self, caller: str, method: str, params: dict[str, Any]) -> set[str]:
        """Lock keys a write touches, expanded the way the game handlers expand them, from the game's current
        state: its grids and blocks, the members of a named group (`gridId` + `group`), each block's grid (and its
        name on that grid, for a lock taken by a name the game couldn't place), every grid's whole construct
        (rotor, piston and hinge subgrids), and for a whole-ship write (flight.set, dock.gear by `gridId`) every
        locked block on those grids. Raises TargetsUnknown when a lookup it needs fails."""
        grid_ids, block_ids = targets.write_targets(params)
        group = params.get("group")
        grouped = isinstance(group, str) and bool(group.strip())
        if grouped:
            for grid_id in sorted(grid_ids):
                block_ids |= await self._group_members(grid_id, group.strip())
        keys = {lock_key("block", b) for b in block_ids}
        grids = set(grid_ids)
        for block_id in sorted(block_ids):
            info = await self._block_info(block_id)
            if info is None:
                continue
            grid_id, grid_name, name = info
            if grid_id:
                grids.add(grid_id)
            if grid_name:
                keys.add(lock_key("grid", grid_name))
            if name:
                keys.add(lock_key("blockname", f"{grid_id or '?'}/{name}"))
        constructs = await self._constructs(grids)
        whole: set[str] = set()
        for grid_id in sorted(grids):
            for gid, gname in constructs[grid_id]:
                keys.add(lock_key("grid", gid))
                if gname:
                    keys.add(lock_key("grid", gname))
                if grid_id in grid_ids:
                    whole.add(gid)
        if method in targets.WHOLE_GRID_METHODS and not grouped and whole:
            keys |= await self._locked_blocks_on(caller, whole)
        return keys

    async def _locked_blocks_on(self, caller: str, grids: set[str]) -> set[str]:
        """The keys of block write locks others hold on blocks of these grids (a whole-ship write reaches them)."""
        found: set[str] = set()
        for key in self.locks.others_write_keys(caller):
            kind, _, target = key.partition(":")
            if kind == "block":
                info = await self._block_info(target)
                if info is not None and info[0] in grids:
                    found.add(key)
            elif kind == "blockname" and target.startswith("*/"):  # a block the game couldn't place at spawn
                name = target[2:]
                for grid_id in sorted(grids):
                    listing = await self._lookup("blocks.list", {"gridId": grid_id, "nameContains": name,
                                                                 "includeSubgrids": False, "limit": 50})
                    if any(str(b.get("name") or "").lower() == name for b in (listing or {}).get("blocks") or []
                           if isinstance(b, dict)):
                        found.add(key)
                        break
        return found

    async def _lookup(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """A read for check_write. None when the game answered that the target isn't there (or isn't usable): the
        write would fail the same way. Raises TargetsUnknown when the game didn't answer."""
        try:
            found = await asyncio.wait_for(self.bridge.call(method, params), RESOLVE_SECONDS)
        except BridgeError as e:
            if e.kind in GONE_KINDS:
                return None
            raise TargetsUnknown(f"{method}: {e}") from None
        except asyncio.TimeoutError:
            raise TargetsUnknown(f"{method} timed out") from None
        return found if isinstance(found, dict) else None

    async def _group_members(self, grid_id: str, group: str) -> set[str]:
        """Ids of the blocks in a group on a grid's terminal system now (matched like the plugin: any case)."""
        found = await self._lookup("groups.list", {"gridId": grid_id})
        groups = (found or {}).get("groups")
        for g in groups if isinstance(groups, list) else []:
            if isinstance(g, dict) and str(g.get("name") or "").lower() == group.lower():
                return {str(b["id"]) for b in g.get("blocks") or [] if isinstance(b, dict) and b.get("id")}
        return set()  # no such group: the game refuses the write too

    async def _constructs(self, grid_ids: set[str]) -> dict[str, list[tuple[str, str]]]:
        """Each grid's construct now: (id, name) of every grid mechanically linked to it, itself included. Not
        cached: a rotor head can attach or detach at any moment. One grids.list covers every grid in range (its
        constructId); a grid it doesn't list is asked about with grid.get."""
        if not grid_ids:
            return {}
        listing = await self._lookup("grids.list", {})
        rows = [g for g in (listing or {}).get("grids") or [] if isinstance(g, dict) and g.get("id")]
        construct_of = {str(g["id"]): str(g.get("constructId") or g["id"]) for g in rows}
        names = {str(g["id"]): str(g.get("name") or "") for g in rows}
        out: dict[str, list[tuple[str, str]]] = {}
        for grid_id in grid_ids:
            if grid_id in construct_of:
                key = construct_of[grid_id]
                out[grid_id] = [(gid, names[gid]) for gid, c in construct_of.items() if c == key]
                continue
            found = await self._lookup("grid.get", {"gridId": grid_id})
            grids = [(str(g["id"]), str(g.get("name") or "")) for g in (found or {}).get("grids") or []
                     if isinstance(g, dict) and g.get("id")]
            if not any(gid == grid_id for gid, _ in grids):
                grids.append((grid_id, ""))
            out[grid_id] = grids
        return out

    async def _block_info(self, block_id: str) -> tuple[str, str, str] | None:
        """(grid id, grid name, block name) of a block, cached for a while: flight.set names every thruster and
        gyro many times a second while docking, and a block never changes grids by itself. None for a block the
        game says isn't there."""
        now = self.clock()
        cached = self._block_cache.get(block_id)
        if cached is not None and now - cached[0] < BLOCK_CACHE_SECONDS:
            return cached[1]
        found = await self._lookup("block.get", {"blockId": block_id})
        block = (found or {}).get("block")
        if not isinstance(block, dict):
            return None
        info = (str(block.get("gridId") or ""), str((found or {}).get("gridName") or block.get("gridName") or ""),
                str(block.get("name") or ""))
        self._block_cache[block_id] = (now, info)
        return info

    # ------------------------------------------------------------------ a worker's tools

    def report_progress(self, worker_id: str, message: str) -> str:
        w = self.workers.get(worker_id)
        if w is None or not w.active:
            return "No such running job."
        w.progress = _short(" ".join(message.split()), 200)
        return "Noted."

    async def request_input(self, worker_id: str, question: str, details: Any = None) -> str:
        """Holds the worker's tool call until Martin answers with steer_worker (or cancels the job)."""
        w = self.workers.get(worker_id)
        if w is None or not w.active:
            return "No such running job."
        text = question.strip() + (f"\n{details}" if details else "")
        try:
            return f"Answer from Martin: {await self._wait_for_answer(w, text)}"
        except WorkerGone:
            return "The job was cancelled. Stop now."

    async def _wait_for_answer(self, w: Worker, question: str) -> str:
        w.status, w.question = "blocked", question
        w.answer = asyncio.get_running_loop().create_future()
        self._post(w, "blocked")
        try:
            return await w.answer
        finally:
            w.answer = None
            if w.status == "blocked":
                w.status, w.question = "running", None

    # ------------------------------------------------------------------ running a job

    def _claude_brain(self, worker: Worker, crew: CrewLink) -> WorkerBrainLike:
        if not self.claude or self.directory is None:
            raise RuntimeError("no claude CLI configured")
        return WorkerBrain(self.claude, self.directory / worker.id, worker_system_prompt(worker.role, worker.access),
                           worker.model, self.effort, crew, worker.access == "read",
                           log=lambda line: self.log(f"[{worker.id}] {line}"))

    def brief(self, w: Worker) -> str:
        locks = []
        if w.grids:
            locks.append("grids " + ", ".join(f"'{g}'" for g in w.grids))
        if w.blocks:
            locks.append("blocks " + ", ".join(f"'{b}'" for b in w.blocks))
        held = f"You hold {w.access} locks on {' and '.join(locks)}." if locks else "You hold no locks."
        return (f"[Job {w.id} '{w.name}' from Martin] Role: {w.role}. {held}\n\nGoal:\n{w.goal}\n\n"
                "Finish with the STATUS / RADIO / RESULT footer.")

    async def _run(self, w: Worker) -> None:
        """The whole life of a job, cleanup included: however it ends (done, failed, cancelled, runner stopping),
        the Claude process is stopped, then a write pilot's ship, and only then are its locks released. Cancelling
        cancels only the job's body (a task of its own), so this always gets to the cleanup."""
        if w.status != "cancelled":  # cancelled before it even started
            w.body = asyncio.create_task(self._work(w), name=f"worker {w.id} job")
            await asyncio.wait({w.body})
            if w.body.cancelled() or isinstance(w.body.exception(), WorkerGone):
                w.status, w.question = "cancelled", None
            elif w.body.exception() is not None:  # Claude crashed or wouldn't start
                e = w.body.exception()
                w.status, w.error = "failed", str(e) or type(e).__name__
        w.cleaning = True
        try:
            await self._close(w)
            if w.status in ("failed", "cancelled") and self._stops_motion(w):
                await stop_motion(self.bridge, w.grid_ids, self.log)
        finally:
            w.finished = self.clock()
            self.locks.release(w.id)
        self.log(f"* Worker {w.id} {w.status}" + (f": {w.error}" if w.error else ""))
        self._post(w, w.status)
        self._prune()

    @staticmethod
    def _stops_motion(w: Worker) -> bool:
        """Only a pilot with write access may touch the ship on the way out; a read-only one never changes it."""
        return ROLES[w.role].stops_motion and w.access == "write"

    async def _work(self, w: Worker) -> None:
        def using(tool: str) -> None:
            w.tool = tool

        text = self.brief(w)
        while True:
            turn = await w.brain.ask(text, progress=using)
            while w.steer:  # steered mid-job: one more turn per message before the job counts as done
                turn = await w.brain.ask(steer_text(w.steer.pop(0)), progress=using)
            w.report = parse_report(turn.reply)
            if w.report.status != "blocked":
                break
            # Stuck on a decision: like request_input, wait for Martin's answer, then carry on.
            answer = await self._wait_for_answer(w, w.report.radio or w.report.result)
            text = steer_text(answer)
        w.status = w.report.status

    async def _close(self, w: Worker) -> None:
        close = getattr(w.brain, "close", None)
        if close is not None:
            try:
                await close()
            except Exception as e:
                self.log(f"! Worker {w.id}: couldn't stop its Claude process: {e}")

    async def _stop_worker(self, w: Worker) -> None:
        """Cancel a job and wait until its cleanup (process, ship, locks) is done."""
        if w.status in ("running", "blocked"):
            w.status, w.question = "cancelled", None
        if w.answer is not None and not w.answer.done():
            w.answer.set_exception(WorkerGone())
        if w.body is not None and not w.body.done():
            w.body.cancel()
        if w.task is not None and w.task is not asyncio.current_task():
            await asyncio.gather(w.task, return_exceptions=True)

    def _prune(self) -> None:
        # Only jobs whose cleanup is over: one still stopping its ship must stay visible to shutdown().
        done = [w for w in self.workers.values() if not w.active and w.finished is not None]
        for w in sorted(done, key=lambda w: w.finished or 0)[:max(0, len(done) - RECENT)]:
            del self.workers[w.id]

    async def _resolve(self, lookup: Any) -> dict[str, Any] | None:
        """A grid or block lookup for a lock; None when the game is away or the name doesn't match."""
        try:
            return await asyncio.wait_for(lookup, RESOLVE_SECONDS)
        except (BridgeError, resolve.ResolveError, asyncio.TimeoutError, KeyError, TypeError):
            return None

    # ------------------------------------------------------------------ callbacks

    def _post(self, w: Worker, kind: str) -> None:
        if self.closed:
            return
        report = w.report or Report(kind, "", "")
        result = report.result if kind != "failed" or not w.error else f"Error: {w.error}"
        self.callbacks.append(CallbackEvent(kind, w.id, w.name, w.role, report.radio, result,
                                            w.question or "" if kind == "blocked" else "", self.clock()))
        self._callback_ready.set()

    async def next_callback(self) -> CallbackEvent:
        while not self.callbacks:
            self._callback_ready.clear()
            await self._callback_ready.wait()
        return self.callbacks.popleft()

    def summary(self) -> str:
        """For the HUD status line: 'coder-1 running', or '3 workers running'."""
        active = [w for w in self.workers.values() if w.active]
        if not active:
            return ""
        if len(active) == 1:
            return f"{active[0].name} {active[0].status}"
        blocked = sum(w.status == "blocked" for w in active)
        return f"{len(active)} workers running" + (f", {blocked} waiting" if blocked else "")

    async def shutdown(self) -> None:
        """Runner exit: kill every worker's Claude process, stop pilots' ships, drop what's still to announce."""
        self.closed = True
        # Every job still alive, including ones already cancelling or cleaning up after a failure.
        alive = [w for w in list(self._live.values()) if w.task is not None and not w.task.done()]
        await asyncio.gather(*(self._stop_worker(w) for w in alive), return_exceptions=True)
        self.callbacks.clear()
        if self._server is not None:
            self._server.close()
            self._server = None
        elif self._sock is not None:
            self._sock.close()
        self._sock = None


def steer_text(message: str) -> str:
    return (f"[Message from Martin] {message}\n\nCarry on with the job with this in mind, then finish with the "
            "STATUS / RADIO / RESULT footer.")


def _names(value: Any) -> list[str]:
    """Lock targets as a list of names; a single string is one name."""
    items = [value] if isinstance(value, str) else list(value or [])
    return [str(item).strip() for item in items if str(item).strip()]


def _short(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


async def stop_motion(bridge: Bridge | Any, grid_ids: list[str], log: Callable[[str], None] = print) -> None:
    """Best effort, for pilots: autopilot off on every Remote Control, and every thrust and gyro override released,
    and the dampeners on, on each grid, so the ship comes to a stop. Every grid and every Remote Control gets its
    own try: one call that fails (or raises anything at all) never keeps the others running. Never raises."""
    for grid_id in grid_ids:
        try:
            listing = await bridge.call("blocks.list", {"gridId": grid_id, "type": "RemoteControl", "limit": 50})
            remotes = [b for b in (listing or {}).get("blocks") or [] if isinstance(b, dict) and b.get("id")]
        except Exception as e:
            remotes = []
            log(f"! Couldn't list the remote controls on {grid_id}: {e}")
        for block in remotes:
            try:
                await bridge.call("rc.stop", {"blockId": block["id"]})
            except Exception as e:
                log(f"! Couldn't stop the autopilot on {block.get('name') or block['id']} ({grid_id}): {e}")
        try:
            # Dampeners back on, like the docking controller's own stop: it turns them off to manoeuvre.
            await bridge.call("flight.set", {"gridId": grid_id, "release": True, "dampeners": True})
        except Exception as e:
            log(f"! Couldn't release the flight overrides on {grid_id}: {e}")


# ---------------------------------------------------------------------------------------------------- announcing


def worker_message(event: dict[str, Any], cb: CallbackEvent, waited: float = 0.0) -> str:
    """Martin's turn for one callback."""
    lines = [context_line(event), f"[Worker] task '{cb.name}' ({cb.role}, {cb.kind})."]
    if cb.kind == "blocked":
        lines.append(f"QUESTION: {cb.question or cb.radio or cb.result}")
        if cb.radio and cb.radio != cb.question:
            lines.append(f"RADIO suggestion: {cb.radio}")
        lines.append(f"It is waiting. Ask the player; pass their answer on with steer_worker('{cb.worker}', ...).")
    else:
        if cb.result:
            lines.append(f"RESULT: {cb.result}")
        if cb.radio:
            lines.append(f"RADIO suggestion: {cb.radio}")
    if waited >= DELAYED_SECONDS:
        lines.append(f"This news waited {_ago(waited)} for the radio (the player was out of range or busy); "
                     "say so briefly, e.g. 'While you were out of range, ...'.")
    lines.append("Announce this over radio in character, in one or two short sentences.")
    lines.append("Do not start new work. Ask only if the worker needs a decision.")
    return "\n".join(lines)


def _ago(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes} minute{'s' if minutes != 1 else ''}" if minutes else f"{round(seconds)} seconds"


class Announcer:
    """Delivers worker callbacks one at a time, FIFO: waits until the radio is free and (with --require-ai-core)
    the core is linked, then gives Martin a short turn and speaks (or posts) what he says."""

    def __init__(self, runner: Runner, pool: WorkerPool, call: Any = None, poll: float = IDLE_POLL,
                 log: Callable[[str], None] | None = None):
        self.runner, self.pool, self.call, self.poll = runner, pool, call, poll
        self.log = log or runner.log

    def _free(self) -> bool:
        return not self.runner.turn_lock.locked() and (self.call is None or self.call.channel_idle())

    async def wait_ready(self) -> None:
        """Until no turn runs, nobody is on the radio and the core is linked. A link that's down keeps the news
        waiting (no static: the player didn't call)."""
        while True:
            if self._free():
                gate = self.runner.gate
                link_ok = True
                if gate is not None:
                    try:
                        link_ok = (await gate.check()).ok
                    except Exception:
                        link_ok = False
                if link_ok and self._free():  # rechecked: the link check awaited the game
                    return
            await asyncio.sleep(self.poll)

    async def event(self) -> dict[str, Any]:
        context: dict[str, Any] = {"player": None, "persona": "suit", "ship": None, "shipId": None}
        try:
            player = await self.runner.bridge.call("player.context", {}) or {}
            controlled = player.get("controlled") or {}
            context["player"] = player.get("player")
            if controlled.get("gridId"):
                context.update(persona="ship", ship=controlled.get("gridName"), shipId=controlled.get("gridId"))
        except BridgeError:
            pass
        return {"type": "worker", "source": "voice" if self.call is not None else "chat", "context": context,
                "data": {}}

    async def _link_ok(self) -> bool:
        gate = self.runner.gate
        if gate is None:
            return True
        try:
            return (await gate.check()).ok
        except Exception:
            return False

    async def deliver(self, cb: CallbackEvent) -> None:
        """Martin's turn for the news, then the news itself. If the link drops or someone keys the mic before the
        first audio, the turn lock is let go and the same reply waits for the radio again (this callback stays
        at the head of the queue: the next one isn't taken until this one is out)."""
        event: dict[str, Any] = {}
        reply: str | None = None
        while True:
            await self.wait_ready()
            async with self.runner.turn_lock:  # free just now, so taken without a wait
                if reply is None:
                    event = await self.event()
                    message = worker_message(event, cb, self.pool.clock() - cb.posted)
                    self.runner.log(f"* worker {cb.worker} {cb.kind}")
                    try:
                        turn = await self.runner.think(event, message)
                        answer = turn.reply.strip()
                    except ai_core.CommsLost as e:  # dropped while we waited: keep the news for when it's back
                        self.runner.log(f"(worker news waits for the link: {e.link.reason})")
                        await self.runner.hud.refresh()  # off Thinking, quietly (no COMMS LOST)
                        continue
                    except Exception as e:  # Martin couldn't answer: say the worker's own line instead
                        self.runner.log(f"! {e}")
                        answer = cb.radio or f"Task {cb.name} {cb.kind}."
                    if not answer or answer.strip(" .").upper() == SILENT:
                        self.runner.log("< (stayed quiet)")
                        return
                    reply = answer
                    self.runner.log(f"< {reply}")
                if self.call is None:
                    # Checked again right before it goes out: Martin's turn took time.
                    if not await self._link_ok():
                        self.runner.log("(worker news waits for the link)")
                        continue
                    await self.runner.reply(event, reply)
                    return
                call = self.call

                async def ready() -> bool:  # the link, then the radio: the last thing before the first audio
                    return await self._link_ok() and call.channel_idle()

                if await call.announce(event, spoken_text(reply) or reply, ready=ready, linked=self._link_ok):
                    return
                self.runner.log("(worker news waits for the link and a free radio)")

    async def run(self) -> None:
        while True:
            cb = await self.pool.next_callback()
            try:
                await self.deliver(cb)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # one bad delivery mustn't end the announcements
                self.log(f"! Couldn't announce worker {cb.worker}: {e}")
