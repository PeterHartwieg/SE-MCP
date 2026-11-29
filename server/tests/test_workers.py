"""The worker pool, its locks and callbacks, the crew MCP proxy, and read-only workers. No Claude, mic or network:
brains are fakes, and the game is the fake plugin."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from se_mcp import ai_core, workers, workers_mcp
from se_mcp.bridge import Bridge, BridgeError
from se_mcp.runner import (ClaudeBrain, CommsBanner, Conversation, CrewLink, Runner, Turn, build_parser,
                           companion_rules, mcp_config)
from se_mcp.tools import NOT_AFTER_PARAM, CrewGuardBridge, create_server
from se_mcp.voice import VoiceCall
from se_mcp.workers import Announcer, WorkerBrain, WorkerPool, parse_report

from .fake_bridge import SHIP_ID, STATION_ID, TOKEN, FakeGame
from .test_runner import FakeBrain, chats, handlers
from .test_tools import call_tool

DONE = "Wrote it.\nSTATUS: completed\nRADIO: The hangar script compiled.\nRESULT: PB 14 updated, backup kept."


class JobBrain:
    """A worker's brain: answers each ask with the next reply, optionally waiting on `hold` first."""

    def __init__(self, replies: list[str] | None = None, hold: asyncio.Event | None = None,
                 fail: Exception | None = None, on_ask=None):
        self.replies = list(replies or [DONE])
        self.hold, self.fail, self.on_ask = hold, fail, on_ask
        self.asked: list[str] = []
        self.closed = False

    async def ask(self, text: str, progress=None) -> Turn:
        self.asked.append(text)
        if progress:
            progress("read_pb_code")
        if self.on_ask:
            await self.on_ask(self, text)
        if self.hold:
            await self.hold.wait()
        if self.fail:
            raise self.fail
        return Turn(self.replies.pop(0) if len(self.replies) > 1 else self.replies[0])

    async def close(self) -> None:
        self.closed = True


def pool_for(bridge, make=None, **kw) -> tuple[WorkerPool, dict[str, JobBrain]]:
    brains: dict[str, JobBrain] = {}

    def factory(worker, link):
        brains[worker.id] = (make or JobBrain)()
        return brains[worker.id]

    return WorkerPool(bridge, brain_factory=factory, log=lambda _: None, **kw), brains


def game_handlers() -> dict:
    h = handlers()
    base = h["blocks.list"]

    def blocks(p):
        if (p.get("type") or "").lower() == "remotecontrol":
            return {"total": 1, "offset": 0, "blocks": [{"id": "77", "name": "Remote Control", "gridId": p["gridId"]}]}
        return base(p)

    h["blocks.list"] = blocks
    h["rc.stop"] = lambda p: {"id": p["blockId"], "autopilot": False}
    h["flight.set"] = lambda p: {"thrusters": 0, "gyros": 0}
    return h


class OfflineBridge:
    """No game running: every call fails at once, so locks fall back to the raw names."""

    async def call(self, method, params=None, **kwargs):
        raise BridgeError("connection", "Space Engineers isn't running")


def offline_bridge() -> OfflineBridge:
    return OfflineBridge()


async def finish(pool: WorkerPool, worker_id: str) -> None:
    task = pool.workers[worker_id].task
    assert task is not None
    await asyncio.wait_for(task, 5)


async def until(check, seconds: float = 3.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never came true")


# ---------------------------------------------------------------------------------------------------- the report


def test_parse_report_reads_the_footer():
    r = parse_report("Long story.\n**STATUS:** failed\nRADIO: It won't compile.\nRESULT: CS1002 at line 4.\nLine 2.")
    assert (r.status, r.radio, r.result) == ("failed", "It won't compile.", "CS1002 at line 4.\nLine 2.")


def test_parse_report_without_a_footer_is_a_completed_result():
    r = parse_report("Just did it.")
    assert (r.status, r.radio, r.result) == ("completed", "", "Just did it.")


def test_parse_report_falls_back_to_the_body_and_completed_for_odd_statuses():
    r = parse_report("Body text\nSTATUS: done-ish\nRADIO: All good.")
    assert (r.status, r.result) == ("completed", "Body text")


# ---------------------------------------------------------------------------------------------------- the pool


async def test_spawn_returns_at_once_then_lists_and_reports():
    pool, brains = pool_for(offline_bridge())
    started = await pool.spawn("coder", "Write the hangar door script on PB 'Hangar PB'.", name="hangar-script",
                               lock_blocks=["Hangar PB"])
    assert started == {"id": "coder-1", "name": "hangar-script", "role": "coder", "status": "running",
                       "model": "opus", "locks": {"mode": "write", "grids": [], "blocks": ["Hangar PB"]}}
    await finish(pool, "coder-1")
    [row] = pool.list()
    assert row["status"] == "completed" and row["name"] == "hangar-script" and row["role"] == "coder"
    assert "Write the hangar door script" in row["goal"]
    result = pool.result("coder-1")
    assert result["STATUS"] == "completed" and result["RADIO"] == "The hangar script compiled."
    assert result["RESULT"] == "PB 14 updated, backup kept."
    assert "Goal:\nWrite the hangar door script" in brains["coder-1"].asked[0]
    assert brains["coder-1"].closed
    [cb] = pool.callbacks
    assert (cb.kind, cb.worker, cb.name, cb.radio) == ("completed", "coder-1", "hangar-script",
                                                       "The hangar script compiled.")
    assert pool.locks.held("coder-1") == []  # released when done


async def test_bad_arguments_are_sentences_not_exceptions():
    pool, _ = pool_for(offline_bridge())
    assert "Unknown role" in await pool.spawn("janitor", "sweep")
    assert "needs a goal" in await pool.spawn("coder", " ")
    assert "read' or 'write" in await pool.spawn("coder", "x", access="admin")
    assert pool.workers == {}


async def test_progress_shows_in_the_list_but_makes_no_callback():
    hold = asyncio.Event()
    pool, _ = pool_for(offline_bridge(), make=lambda: JobBrain(hold=hold))
    await pool.spawn("auditor", "Audit the base.")
    assert pool.report_progress("auditor-1", "Checked power: 3 batteries low.") == "Noted."
    [row] = pool.list()
    assert row["progress"] == "Checked power: 3 batteries low." and row["status"] == "running"
    assert not pool.callbacks
    hold.set()
    await finish(pool, "auditor-1")


async def test_cancel_kills_the_worker_and_stops_a_pilots_ship():
    async with FakeGame(game_handlers()) as game:
        hold = asyncio.Event()
        pool, brains = pool_for(Bridge(port=game.port, token=TOKEN), make=lambda: JobBrain(hold=hold))
        started = await pool.spawn("pilot", "Fly the Miner to Home Base.", lock_grids=["Miner"])
        assert started["locks"]["grids"] == ["Miner"]
        assert pool.workers["pilot-1"].grid_ids == [SHIP_ID]
        assert await pool.cancel("pilot-1") == "Cancelled pilot-1."
        worker = pool.workers["pilot-1"]
        assert worker.status == "cancelled" and worker.task.done() and brains["pilot-1"].closed
        assert ("rc.stop", {"blockId": "77"}) in game.calls
        assert ("flight.set", {"gridId": SHIP_ID, "release": True, "dampeners": True}) in game.calls
        assert [c.kind for c in pool.callbacks] == ["cancelled"]
        assert pool.locks.held("pilot-1") == []
        assert "already cancelled" in await pool.cancel("pilot-1")
        assert "No worker" in await pool.cancel("pilot-9")


async def test_a_crashed_pilot_fails_and_its_ship_is_stopped():
    async with FakeGame(game_handlers()) as game:
        pool, _ = pool_for(Bridge(port=game.port, token=TOKEN), make=lambda: JobBrain(fail=RuntimeError("boom")))
        await pool.spawn("pilot", "Dock the Miner.", lock_grids=["Miner"])
        await finish(pool, "pilot-1")
        assert pool.workers["pilot-1"].status == "failed"
        assert pool.result("pilot-1")["error"] == "boom"
        assert ("flight.set", {"gridId": SHIP_ID, "release": True, "dampeners": True}) in game.calls
        [cb] = pool.callbacks
        assert cb.kind == "failed" and "boom" in cb.result


async def test_a_pilot_without_locks_locks_the_players_ship():
    async with FakeGame(game_handlers()) as game:
        hold = asyncio.Event()
        pool, _ = pool_for(Bridge(port=game.port, token=TOKEN), make=lambda: JobBrain(hold=hold))
        started = await pool.spawn("pilot", "Take us to the asteroid.")
        assert started["locks"]["grids"] == ["Miner"]
        assert "second write job on 'Miner'" in await pool.spawn("coder", "x", lock_grids=["Miner"])
        await pool.shutdown()


# ---------------------------------------------------------------------------------------------------- locks


async def test_two_write_jobs_on_one_grid_conflict_even_by_name_and_id():
    async with FakeGame(game_handlers()) as game:
        hold = asyncio.Event()
        pool, _ = pool_for(Bridge(port=game.port, token=TOKEN), make=lambda: JobBrain(hold=hold))
        await pool.spawn("coder", "Script on the Miner.", lock_grids=["Miner"])
        clash = await pool.spawn("pilot", "Fly it.", lock_grids=[SHIP_ID])
        assert clash == f"Can't start a second write job on '{SHIP_ID}'; coder-1 holds it. Cancel or wait."
        assert "pilot-1" not in pool.workers
        await pool.shutdown()


async def test_two_write_jobs_on_one_block_conflict_offline():
    hold = asyncio.Event()
    pool, _ = pool_for(offline_bridge(), make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Hangar script.", name="hangar-script", lock_blocks=["Hangar PB"])
    clash = await pool.spawn("coder", "Another script.", lock_blocks="hangar pb")  # a bare string is one name
    assert clash == "Can't start a second write job on 'hangar pb'; hangar-script holds it. Cancel or wait."
    await pool.shutdown()


async def test_read_locks_share_and_writes_wait_for_them():
    hold = asyncio.Event()
    pool, _ = pool_for(offline_bridge(), make=lambda: JobBrain(hold=hold))
    assert (await pool.spawn("auditor", "Audit.", lock_grids=["Red Ship"]))["status"] == "running"
    assert (await pool.spawn("planner", "Plan.", lock_grids=["Red Ship"]))["status"] == "running"
    clash = await pool.spawn("coder", "Write.", lock_grids=["Red Ship"])
    assert clash == "Can't start a write job on 'Red Ship'; auditor-1 is reading it. Cancel or wait."
    await pool.cancel("auditor-1")
    await pool.cancel("planner-1")
    assert (await pool.spawn("coder", "Write.", lock_grids=["Red Ship"]))["status"] == "running"
    assert "read job on 'Red Ship'; coder-1 holds it" in await pool.spawn("auditor", "Audit.", lock_grids=["Red Ship"])
    await pool.shutdown()


async def test_there_is_no_cap_on_workers():
    assert "max_workers" not in inspect.signature(WorkerPool).parameters
    async with FakeGame(game_handlers()) as game:
        hold = asyncio.Event()
        pool, _ = pool_for(Bridge(port=game.port, token=TOKEN), make=lambda: JobBrain(hold=hold))
        for grid in ("Miner", "Home Base", "Miner Drone"):  # a third write job, on a different grid
            assert (await pool.spawn("coder", f"Script on {grid}.", lock_grids=[grid]))["status"] == "running"
        for n in range(12):
            assert (await pool.spawn("planner", f"Plan {n}."))["status"] == "running"
        assert sum(w.status == "running" for w in pool.workers.values()) == 15
        assert pool.summary() == "15 workers running"
        hold.set()
        for worker in list(pool.workers.values()):
            await asyncio.wait_for(worker.task, 5)
        assert {w.status for w in pool.workers.values()} == {"completed"}


async def test_workers_have_no_timeout():
    assert "timeout" not in inspect.signature(WorkerPool).parameters
    hold = asyncio.Event()
    pool, brains = pool_for(offline_bridge(), make=lambda: JobBrain(hold=hold), clock=lambda: 0.0)
    await pool.spawn("planner", "Think for a very long time.")
    pool.clock = lambda: 7 * 24 * 3600.0  # a week later
    await asyncio.sleep(0.05)
    assert pool.workers["planner-1"].status == "running" and not brains["planner-1"].closed
    assert pool.list()[0]["elapsed"] == 7 * 24 * 3600
    hold.set()
    await finish(pool, "planner-1")
    assert pool.workers["planner-1"].status == "completed"


def test_worker_claude_has_no_timeout_no_soul_and_only_report_tools(tmp_path):
    link = CrewLink("http://127.0.0.1:1", "t", "worker")
    brain = WorkerBrain("claude", tmp_path, workers.worker_system_prompt("auditor", "read"), "opus", "high",
                        link, readonly=True)
    assert brain.timeout is None
    args = brain.cli_args(None, brain.system_prompt())
    assert args[args.index("--allowedTools") + 1] == "mcp__space-engineers,mcp__crew-report"
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--effort") + 1] == "high" and args[args.index("--model") + 1] == "opus"
    system = args[args.index("--append-system-prompt") + 1]
    assert "SOUL.md" not in system and "STATUS: completed | blocked | failed" in system and "read-only" in system
    servers = json.loads(brain.config.read_text())["mcpServers"]
    # Read-only, and every game write checked against the crew's locks with the worker's own token.
    assert servers["space-engineers"]["env"] == {"SE_MCP_READONLY": "1", "SE_MCP_CREW_URL": "http://127.0.0.1:1",
                                                 "SE_MCP_CREW_TOKEN": "t", "SE_MCP_CREW_ROLE": "worker"}
    assert servers["crew-report"]["env"]["SE_MCP_CREW_ROLE"] == "worker"
    assert "martin-crew" not in servers  # no nested workers
    assert brain.environment()["MCP_TOOL_TIMEOUT"] == workers.MCP_TOOL_TIMEOUT_MS
    assert not brain._soul_changed() and not brain._code_changed()


# ---------------------------------------------------------------------------------------------------- steering


async def test_steer_unblocks_request_input():
    async def ask_first(brain, text):
        if len(brain.asked) == 1:
            brain.answer = await pool.request_input("coder-1", "Overwrite the PB?", "It holds 'Airlock v2'.")

    pool, brains = pool_for(offline_bridge(), make=lambda: JobBrain(on_ask=ask_first))
    await pool.spawn("coder", "Replace the PB script.", name="pb-job")
    await until(lambda: pool.workers["coder-1"].status == "blocked")
    [cb] = pool.callbacks
    assert cb.kind == "blocked" and cb.question == "Overwrite the PB?\nIt holds 'Airlock v2'."
    assert pool.list()[0]["question"].startswith("Overwrite the PB?")
    assert pool.steer("coder-1", "Yes, overwrite it.") == "Passed on to pb-job; it carries on."
    await finish(pool, "coder-1")
    assert brains["coder-1"].answer == "Answer from Martin: Yes, overwrite it."
    assert pool.workers["coder-1"].status == "completed"
    assert "can't take a message" in pool.steer("coder-1", "more")


async def test_steering_a_running_worker_gives_it_one_more_turn():
    hold = asyncio.Event()
    pool, brains = pool_for(offline_bridge(), make=lambda: JobBrain(["first", DONE], hold=hold))
    await pool.spawn("planner", "Plan the base.")
    assert pool.steer("planner-1", "Add a refinery.").startswith("Queued for planner-1")
    hold.set()
    await finish(pool, "planner-1")
    asked = brains["planner-1"].asked
    assert len(asked) == 2 and "[Message from Martin] Add a refinery." in asked[1]
    assert pool.result("planner-1")["RADIO"] == "The hangar script compiled."


async def test_a_worker_that_ends_blocked_waits_for_an_answer():
    blocked = "STATUS: blocked\nRADIO: Which connector, port or starboard?\nRESULT: Two free connectors."
    pool, brains = pool_for(offline_bridge(), make=lambda: JobBrain([blocked, DONE]))
    await pool.spawn("pilot", "Dock the Miner.", lock_grids=["Miner"])
    await until(lambda: pool.workers["pilot-1"].status == "blocked")
    assert pool.callbacks[0].question == "Which connector, port or starboard?"
    pool.steer("pilot-1", "Port.")
    await finish(pool, "pilot-1")
    assert "Port." in brains["pilot-1"].asked[1] and pool.workers["pilot-1"].status == "completed"


async def test_cancel_releases_a_worker_waiting_for_input():
    async def ask(brain, text):
        brain.answer = await pool.request_input("coder-1", "Go ahead?")

    pool, brains = pool_for(offline_bridge(), make=lambda: JobBrain(on_ask=ask))
    await pool.spawn("coder", "x")
    await until(lambda: pool.workers["coder-1"].status == "blocked")
    await pool.cancel("coder-1")
    assert pool.workers["coder-1"].status == "cancelled" and brains["coder-1"].closed
    assert [c.kind for c in pool.callbacks] == ["blocked", "cancelled"]


# ---------------------------------------------------------------------------------------------------- shutdown


async def test_shutdown_cancels_every_running_worker_and_drops_the_news():
    async with FakeGame(game_handlers()) as game:
        hold = asyncio.Event()
        pool, brains = pool_for(Bridge(port=game.port, token=TOKEN), make=lambda: JobBrain(hold=hold))
        await pool.start()
        await pool.spawn("pilot", "Fly.", lock_grids=["Miner"])
        await pool.spawn("planner", "Plan.")
        await pool.shutdown()
        assert {w.status for w in pool.workers.values()} == {"cancelled"}
        assert all(b.closed for b in brains.values())
        assert all(w.task.done() for w in pool.workers.values())
        assert ("flight.set", {"gridId": SHIP_ID, "release": True, "dampeners": True}) in game.calls
        assert not pool.callbacks
        assert "shutting down" in await pool.spawn("planner", "More.")


# ---------------------------------------------------------------------------------------------------- the crew API and MCP proxy


async def test_crew_tools_over_http_end_to_end():
    pool, brains = pool_for(offline_bridge())
    hold = asyncio.Event()

    async def ask(brain, text):
        crew = workers_mcp.Crew(pool.url, pool.workers["coder-1"].token)
        assert await crew.call("progress", {"message": "Reading the old script."}) == "Noted."
        brain.answer = await crew.call("request_input", {"question": "Overwrite?"})
        await hold.wait()

    pool.brain_factory = lambda w, link: brains.setdefault(w.id, JobBrain(on_ask=ask))
    await pool.start()
    try:
        main = workers_mcp.create_server(pool.url, pool.main_token, "main")
        names = {t.name for t in await main.list_tools()}
        assert names == {"spawn_worker", "list_workers", "cancel_worker", "get_worker_result", "steer_worker"}
        spawned = json.loads(await call_tool(main, "spawn_worker", role="coder", goal="Write it.",
                                             lock_blocks=["Hangar PB"]))
        assert spawned["id"] == "coder-1" and spawned["status"] == "running"
        await until(lambda: pool.workers["coder-1"].status == "blocked")
        listed = json.loads(await call_tool(main, "list_workers"))
        assert listed[0]["progress"] == "Reading the old script." and listed[0]["status"] == "blocked"
        clash = await call_tool(main, "spawn_worker", role="coder", goal="Again.", lock_blocks=["Hangar PB"])
        assert clash.startswith("Can't start a second write job on 'Hangar PB'")
        assert await call_tool(main, "steer_worker", id="coder-1", message="Yes.") == "Passed on to coder-1; it carries on."
        await until(lambda: getattr(brains["coder-1"], "answer", None) is not None)
        assert brains["coder-1"].answer == "Answer from Martin: Yes."
        hold.set()
        await finish(pool, "coder-1")
        result = json.loads(await call_tool(main, "get_worker_result", id="coder-1"))
        assert result["STATUS"] == "completed"
    finally:
        await pool.shutdown()


async def test_the_crew_api_checks_tokens_and_roles():
    pool, _ = pool_for(offline_bridge())
    await pool.start()
    try:
        assert (await workers_mcp.Crew(pool.url, "nope").call("list")) == "Crew error: bad crew token"
        hold = asyncio.Event()
        pool.brain_factory = lambda w, link: JobBrain(hold=hold)
        await pool.spawn("planner", "Plan.")
        worker = workers_mcp.Crew(pool.url, pool.workers["planner-1"].token)
        assert await worker.call("spawn", {"role": "coder", "goal": "nested"}) == "Unknown crew call 'spawn'."
        assert len(pool.workers) == 1
        async with httpx.AsyncClient() as client:
            r = await client.get(pool.url + "/list")
        assert r.status_code == 405
    finally:
        await pool.shutdown()


async def test_the_crew_proxy_says_when_the_runner_is_gone():
    crew = workers_mcp.Crew("http://127.0.0.1:1", "t")
    assert "crew link to the runner is down" in await crew.call("list")


async def test_worker_proxy_has_only_the_report_tools():
    server = workers_mcp.create_server("http://127.0.0.1:1", "t", "worker")
    assert {t.name for t in await server.list_tools()} == {"report_progress", "request_input"}


# ---------------------------------------------------------------------------------------------------- read-only workers


async def test_a_readonly_worker_cannot_change_the_game():
    async with FakeGame(handlers()) as game:
        server = create_server(Bridge(port=game.port, token=TOKEN), readonly=True)
        text = await call_tool(server, "rename_block", block="Battery", new_name="Main Battery")
        assert "read_only" in text and "read-only" in text
        assert not any(m == "block.set_name" for m, _ in game.calls)
        assert "Miner" in await call_tool(server, "list_grids")  # reads still work


async def test_readonly_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("SE_MCP_READONLY", "1")
    async with FakeGame(handlers()) as game:
        text = await call_tool(create_server(Bridge(port=game.port, token=TOKEN)), "toggle_blocks",
                               on=False, type="Battery")
        assert "this worker is read-only" in text
        assert not any(m.startswith("block.") and m != "block.get" for m, _ in game.calls)


# ---------------------------------------------------------------------------------------------------- announcing


class FakeCall:
    """The voice call as the announcer sees it."""

    def __init__(self, runner):
        self.runner = runner
        self.ptt = SimpleNamespace(held=False)
        self.banner = runner.hud  # the runner's one HUD line, as in production
        self.spoken: list[str] = []

    channel_idle = VoiceCall.channel_idle

    async def announce(self, event, text, ready=None, linked=None):
        assert event["source"] == "voice" and event["type"] == "worker"
        if ready is not None and not await ready():
            return False
        self.spoken.append(text)
        return True


class Gate:
    def __init__(self, ok: bool):
        self.ok = ok
        self.checks = 0

    def gate(self, bridge) -> ai_core.AiCoreGate:
        async def check(_bridge, _tag):
            self.checks += 1
            return ai_core.Link(self.ok, "linked" if self.ok else "out of antenna range")

        statics: list[int] = []

        async def static():
            statics.append(1)

        g = ai_core.AiCoreGate(bridge, check=check, static=static, log=lambda _: None)
        g.statics = statics  # type: ignore[attr-defined]
        return g


def martin(game, reply: str = "Hangar script's in, Captain.") -> tuple[Runner, FakeBrain]:
    brain = FakeBrain(reply)
    return Runner(Bridge(port=game.port, token=TOKEN), brain, log=lambda _: None, soul=lambda: "Name: Martin\n"), brain


async def completed_pool(bridge) -> WorkerPool:
    pool, _ = pool_for(bridge)
    await pool.spawn("coder", "Hangar script.", name="hangar-script")
    await finish(pool, "coder-1")
    return pool


async def test_news_waits_for_the_core_link_then_is_announced_in_chat():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        link = Gate(ok=False)
        runner.gate = link.gate(runner.bridge)
        pool = await completed_pool(runner.bridge)
        announcer = Announcer(runner, pool, poll=0.01)
        task = asyncio.create_task(announcer.run())
        try:
            await until(lambda: link.checks >= 3)
            assert brain.asked == [] and chats(game) == []
            assert runner.gate.statics == []  # no static for news nobody called for
            link.ok = True
            await until(lambda: chats(game))
        finally:
            task.cancel()
    assert chats(game) == [("Martin", "Hangar script's in, Captain.")]
    [message] = brain.asked
    assert "[Worker] task 'hangar-script' (coder, completed)." in message
    assert "RESULT: PB 14 updated, backup kept." in message
    assert "RADIO suggestion: The hangar script compiled." in message
    assert "Do not start new work." in message


async def test_news_waits_while_answering_or_the_mic_is_keyed():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        call = FakeCall(runner)
        call.banner.enter("answering")
        pool = await completed_pool(runner.bridge)
        task = asyncio.create_task(Announcer(runner, pool, call, poll=0.01).run())
        try:
            await asyncio.sleep(0.1)
            assert brain.asked == []
            call.banner.leave("answering")
            call.ptt.held = True  # the HUD says Listening while keyed
            await asyncio.sleep(0.1)
            assert brain.asked == []
            call.ptt.held = False
            await until(lambda: call.spoken)
        finally:
            task.cancel()
    assert call.spoken == ["Hangar script's in, Captain."]
    assert chats(game) == []  # voice only: no chat echo by default


async def test_news_waits_for_a_turn_in_progress():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        pool = await completed_pool(runner.bridge)
        await runner.turn_lock.acquire()
        task = asyncio.create_task(Announcer(runner, pool, poll=0.01).run())
        try:
            await asyncio.sleep(0.1)
            assert brain.asked == []
            runner.turn_lock.release()
            await until(lambda: chats(game))
        finally:
            task.cancel()


async def test_news_is_announced_one_at_a_time_in_order():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        pool, _ = pool_for(runner.bridge)
        for name in ("first", "second"):
            await pool.spawn("planner", f"{name} plan", name=name)
        await asyncio.gather(*(w.task for w in pool.workers.values()))
        call = FakeCall(runner)
        task = asyncio.create_task(Announcer(runner, pool, call, poll=0.01).run())
        try:
            await until(lambda: len(call.spoken) == 2)
        finally:
            task.cancel()
    assert ["'first'" in brain.asked[0], "'second'" in brain.asked[1]] == [True, True]


async def test_news_that_loses_the_link_mid_wait_stays_queued():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        link = Gate(ok=True)
        runner.gate = link.gate(runner.bridge)
        pool = await completed_pool(runner.bridge)
        announcer = Announcer(runner, pool, poll=0.01)
        original = runner.link_lost

        async def drops_once():  # the link fails on think()'s own last check, the first time only
            runner.link_lost = original
            return ai_core.Link(False, "out of antenna range")

        runner.link_lost = drops_once
        await asyncio.wait_for(announcer.deliver(pool.callbacks.popleft()), 5)
    assert len(brain.asked) == 1 and chats(game) == [("Martin", "Hangar script's in, Captain.")]


async def test_voice_news_that_loses_the_link_on_the_last_check_goes_out_once_it_is_back():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        link = Gate(ok=True)
        runner.gate = link.gate(runner.bridge)
        call = VoiceCall(runner, SimpleNamespace(held=False), None, None, None, None, runner.hud)
        spoken: list[str] = []

        async def speak(text, ready=None):
            if ready is not None and not await ready():
                return False
            spoken.append(text)
            return True

        call.speak = speak
        original = runner.link_lost
        dropped = asyncio.Event()

        async def drops_once():  # the link fails on think()'s own last check, the first time only
            runner.link_lost = original
            dropped.set()
            return ai_core.Link(False, "out of antenna range")

        runner.link_lost = drops_once
        pool = await completed_pool(runner.bridge)
        task = asyncio.create_task(Announcer(runner, pool, call, poll=0.01).run())
        try:
            await asyncio.wait_for(dropped.wait(), 5)
            await until(lambda: spoken)
        finally:
            task.cancel()
    assert spoken == ["Hangar script's in, Captain."] and len(brain.asked) == 1
    assert runner.hud.state == "listening" and runner.gate.statics == []  # never stuck on Thinking; no static


async def test_a_blocked_worker_asks_through_martin_with_its_id():
    pool, _ = pool_for(offline_bridge())
    cb = workers.CallbackEvent("blocked", "pilot-2", "dock-job", "pilot", radio="Port or starboard?",
                               question="Port or starboard?")
    text = workers.worker_message({"type": "worker", "context": {}}, cb, waited=120)
    assert "QUESTION: Port or starboard?" in text and "steer_worker('pilot-2'" in text
    assert "waited 2 minutes" in text and "While you were out of range" in text
    await pool.shutdown()


async def test_voice_announce_honours_echo_chat():
    async with FakeGame(handlers()) as game:
        runner, _ = martin(game)
        for echo in (False, True):
            call = VoiceCall(runner, SimpleNamespace(held=False), None, None, None, None, CommsBanner(runner.bridge),
                             echo_chat=echo)
            spoken: list[str] = []

            async def speak(text, ready=None, spoken=spoken):
                spoken.append(text)
                return True

            call.speak = speak
            await call.announce({"type": "worker", "source": "voice", "context": {}}, "**Done**, Captain.")
            assert spoken == ["Done, Captain."]
    assert chats(game) == [("Martin", "Done, Captain.")]  # only the echo_chat=True pass


def test_channel_idle_ignores_listening_and_the_fading_comms_lost():
    now = [0.0]
    call = SimpleNamespace(ptt=SimpleNamespace(held=False), banner=CommsBanner(None, clock=lambda: now[0]))
    assert VoiceCall.channel_idle(call) and call.banner.wanted() == "listening"
    call.banner.lost_until = 6  # COMMS LOST fading
    assert VoiceCall.channel_idle(call) and call.banner.wanted() == "lost"
    for kind in ("thinking", "answering"):
        call.banner.enter(kind)
        assert VoiceCall.channel_idle(call) is False  # busy, even with COMMS LOST on the line
        call.banner.leave(kind)
    assert VoiceCall.channel_idle(call)
    call.ptt.held = True
    assert VoiceCall.channel_idle(call) is False  # keyed: the line says Listening, the radio isn't free


# ---------------------------------------------------------------------------------------------------- runner wiring


def test_mcp_config_lists_both_servers_with_the_crew(tmp_path):
    link = CrewLink("http://127.0.0.1:4567", "secret", "main")
    servers = json.loads(mcp_config(tmp_path, link).read_text())["mcpServers"]
    assert set(servers) == {"space-engineers", "martin-crew"}
    assert servers["martin-crew"]["args"] == ["-m", "se_mcp.workers_mcp"]
    assert servers["martin-crew"]["env"] == {"SE_MCP_CREW_URL": "http://127.0.0.1:4567", "SE_MCP_CREW_TOKEN": "secret",
                                             "SE_MCP_CREW_ROLE": "main"}
    # The game tools get the same link: each write is checked against the workers' locks.
    assert servers["space-engineers"]["env"] == servers["martin-crew"]["env"]
    assert "env" not in json.loads(mcp_config(tmp_path / "solo").read_text())["mcpServers"]["space-engineers"]


def test_no_workers_means_one_server_and_no_crew_rules(tmp_path):
    brain = ClaudeBrain("claude", tmp_path, Conversation(tmp_path / "c.json"))
    assert set(json.loads(brain.config.read_text())["mcpServers"]) == {"space-engineers"}
    args = brain.cli_args(None, "rules")
    assert args[args.index("--allowedTools") + 1] == "mcp__space-engineers"
    assert "spawn_worker" not in companion_rules(True)


def test_martin_gets_the_crew_tools_and_rules(tmp_path):
    brain = ClaudeBrain("claude", tmp_path / "m", Conversation(tmp_path / "c.json"),
                        crew=CrewLink("http://127.0.0.1:1", "t"))
    args = brain.cli_args(None, "rules")
    assert args[args.index("--allowedTools") + 1] == "mcp__space-engineers,mcp__martin-crew"
    assert args[args.index("--tools") + 1] == ""
    rules = companion_rules(True, crew=True)
    assert "spawn_worker" in rules and "[Worker]" in rules and "write lock" in rules


def test_worker_flags_and_no_cap_or_timeout_flags():
    args = build_parser().parse_args([])
    assert (args.worker_model, args.worker_effort, args.no_workers) == ("opus", "medium", False)
    assert (args.model, args.effort, args.idle_reset_hours) == ("opus", "medium", 0)  # Martin's defaults unchanged
    args = build_parser().parse_args(["--worker-model", "sonnet", "--worker-effort", "high", "--no-workers"])
    assert (args.worker_model, args.worker_effort, args.no_workers) == ("sonnet", "high", True)
    options = build_parser()._option_string_actions
    assert "--max-workers" not in options and "--worker-timeout" not in options
    for flag in ("--max-workers", "--worker-timeout"):
        with pytest.raises(SystemExit):
            build_parser().parse_args([flag, "3"])


def test_the_hud_line_stays_plain_while_workers_run():
    hud = CommsBanner(Bridge(port=1, token="x"))
    hud.state = "listening"
    assert hud.text() == "Listening" and not hasattr(hud, "crew")  # worker status is in list_workers, not the HUD


async def test_pool_summary_names_a_single_worker():
    hold = asyncio.Event()
    pool, _ = pool_for(offline_bridge(), make=lambda: JobBrain(hold=hold))
    assert pool.summary() == ""
    await pool.spawn("coder", "x", name="hangar-script")
    assert pool.summary() == "hangar-script running"
    await pool.shutdown()


# ---------------------------------------------------------------------------------------------------- review fixes


class Spawned(Exception):
    pass


async def started_with(monkeypatch, brain) -> tuple[list[str], dict]:
    """The args and env a brain's _start() hands to the subprocess (which isn't really started)."""
    seen: dict = {}

    async def fake_exec(*args, **kwargs):
        seen["args"], seen["env"] = list(args), kwargs["env"]
        raise Spawned

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(Spawned):
        await brain._start()
    return seen["args"], seen["env"]


async def test_martin_really_starts_with_the_crew_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    brain = ClaudeBrain("claude", tmp_path / "m", Conversation(tmp_path / "c.json"), radio=True,
                        crew=CrewLink("http://127.0.0.1:1", "t"))
    args, env = await started_with(monkeypatch, brain)
    assert "--append-system-prompt" not in args  # a file, so no newline or argv length limit can cut it
    system = Path(args[args.index("--append-system-prompt-file") + 1]).read_text(encoding="utf-8")
    assert "spawn_worker" in system and "# Your soul (SOUL.md)" in system
    assert args[args.index("--allowedTools") + 1] == "mcp__space-engineers,mcp__martin-crew"
    assert env["MCP_CONNECTION_NONBLOCKING"] == "false" and "MCP_TOOL_TIMEOUT" not in env
    assert brain.soul_stamp is not None


async def test_a_worker_really_starts_without_the_soul(monkeypatch, tmp_path):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    brain = WorkerBrain("claude", tmp_path / "w", workers.worker_system_prompt("coder", "write"), "opus", "medium",
                        CrewLink("http://127.0.0.1:1", "t", "worker"), readonly=False)
    args, env = await started_with(monkeypatch, brain)
    system = Path(args[args.index("--append-system-prompt-file") + 1]).read_text(encoding="utf-8")
    assert system == workers.worker_system_prompt("coder", "write")
    assert "se://pb-primer" in system and "request_input" in system and "# Your soul" not in system
    assert "spawn_worker" not in system
    assert env["MCP_TOOL_TIMEOUT"] == workers.MCP_TOOL_TIMEOUT_MS


class ScriptedBridge:
    """A game with two ships, Red (1) and Blue (2), each with a block called PB. `hold` makes blocks.list wait."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.hold: asyncio.Event | None = None
        self.fail_blocks = False

    async def call(self, method, params=None, **kwargs):
        params = params or {}
        self.calls.append((method, params))
        if method == "grids.list":
            return {"grids": [{"id": "1", "name": "Red"}, {"id": "2", "name": "Blue"}]}
        if method == "player.context":
            return {"controlled": {"gridId": "1", "gridName": "Red"}}
        if method == "blocks.list":
            if self.hold is not None:
                await self.hold.wait()
            if params.get("type") == "RemoteControl":
                return {"blocks": [{"id": f"rc{params['gridId']}"}]}
            if self.fail_blocks:
                raise BridgeError("timeout", "the game is busy")
            return {"blocks": [{"id": f"900000{params['gridId']}", "name": "PB", "gridId": params["gridId"]}]}
        return {}

    def writes(self) -> list[str]:
        return [m for m, _ in self.calls if m not in ("grids.list", "player.context", "blocks.list", "block.get")]


async def test_same_block_name_on_two_ships_does_not_conflict():
    bridge = ScriptedBridge()
    pool, _ = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    assert (await pool.spawn("coder", "Red PB.", lock_grids=["Red"], lock_blocks=["PB"]))["status"] == "running"
    assert (await pool.spawn("coder", "Blue PB.", lock_grids=["Blue"], lock_blocks=["PB"]))["status"] == "running"
    # The same block by id still conflicts (a read job, so no grid lock is in the way).
    assert "coder-1 holds it" in await pool.spawn("auditor", "Read Red PB.", lock_blocks=["9000001"])
    await pool.shutdown()


async def test_shutdown_waits_for_a_failed_pilots_cleanup_and_keeps_its_locks_until_then():
    bridge = ScriptedBridge()
    pool, _ = pool_for(bridge, make=lambda: JobBrain(fail=RuntimeError("crash")))
    bridge.hold = asyncio.Event()  # the stop hook's blocks.list will wait on the game
    await pool.spawn("pilot", "Fly Red.", lock_grids=["Red"])
    await until(lambda: pool.workers["pilot-1"].cleaning)
    pool.brain_factory = lambda w, link: JobBrain(hold=asyncio.Event())
    assert "pilot-1 holds it" in await pool.spawn("pilot", "Fly Red again.", lock_grids=["Red"])
    shutdown = asyncio.create_task(pool.shutdown())
    await asyncio.sleep(0.05)
    assert not shutdown.done() and "flight.set" not in bridge.writes()
    bridge.hold.set()
    await asyncio.wait_for(shutdown, 5)
    assert ("flight.set", {"gridId": "1", "release": True, "dampeners": True}) in bridge.calls
    assert pool.locks.held("pilot-1") == []


async def test_cancel_before_the_job_starts_still_cleans_up():
    bridge = ScriptedBridge()
    pool, brains = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    await pool.spawn("pilot", "Fly Red.", lock_grids=["Red"])
    await pool.cancel("pilot-1")  # no await in between: the job's task hasn't run yet
    assert brains["pilot-1"].asked == [] and brains["pilot-1"].closed
    assert ("rc.stop", {"blockId": "rc1"}) in bridge.calls and pool.locks.held("pilot-1") == []
    assert [c.kind for c in pool.callbacks] == ["cancelled"]


async def test_a_read_only_pilot_never_touches_the_ship():
    bridge = ScriptedBridge()
    pool, _ = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    await pool.spawn("pilot", "Just look at Red's flight setup.", lock_grids=["Red"], access="read")
    await pool.cancel("pilot-1")
    pool.brain_factory = lambda w, link: JobBrain(fail=RuntimeError("crash"))
    await pool.spawn("pilot", "Look again.", lock_grids=["Red"], access="read")
    await finish(pool, "pilot-2")
    assert pool.workers["pilot-2"].status == "failed"
    await pool.shutdown()
    assert bridge.writes() == []


async def test_news_waits_when_the_link_drops_during_martins_turn():
    async with FakeGame(handlers()) as game:
        link = Gate(ok=True)

        class DropsLink(FakeBrain):
            async def ask(self, text, progress=None):
                link.ok = False  # the player flies out of range while Martin words it
                return await super().ask(text, progress)

        brain = DropsLink("Hangar script's in, Captain.")
        runner = Runner(Bridge(port=game.port, token=TOKEN), brain, log=lambda _: None, soul=lambda: "Name: Martin\n")
        runner.gate = link.gate(runner.bridge)
        pool = await completed_pool(runner.bridge)
        task = asyncio.create_task(Announcer(runner, pool, poll=0.01).run())
        try:
            await until(lambda: brain.asked)
            checks = link.checks
            await until(lambda: link.checks >= checks + 3)
            assert chats(game) == [] and not runner.turn_lock.locked()  # waiting, without holding the turn
            link.ok = True
            await until(lambda: chats(game))
        finally:
            task.cancel()
    assert len(brain.asked) == 1 and chats(game) == [("Martin", "Hangar script's in, Captain.")]


async def test_news_keyed_over_during_speech_setup_waits_and_is_said_once():
    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        call = FakeCall(runner)
        original = call.announce
        tries: list[int] = []

        async def announce(event, text, ready=None, linked=None):
            tries.append(1)
            if len(tries) == 1:
                call.ptt.held = True  # keyed while the TTS was being prepared
            return await original(event, text, ready, linked)

        call.announce = announce
        pool = await completed_pool(runner.bridge)
        task = asyncio.create_task(Announcer(runner, pool, call, poll=0.01).run())
        try:
            await until(lambda: tries)
            await asyncio.sleep(0.05)
            assert call.spoken == [] and not runner.turn_lock.locked()
            call.ptt.held = False
            await until(lambda: call.spoken)
        finally:
            task.cancel()
    assert call.spoken == ["Hangar script's in, Captain."] and len(brain.asked) == 1


async def test_speech_aborted_before_the_first_audio_plays_and_posts_nothing():
    import numpy as np

    async with FakeGame(handlers()) as game:
        runner, _ = martin(game)
        played: list[int] = []
        ptt = SimpleNamespace(held=False)
        banner = CommsBanner(runner.bridge)

        async def synthesize(text):
            ptt.held = True  # the player keys the mic while the speech is generated
            banner.state = "listening"
            return np.zeros(100, dtype=np.float32)

        async def play(audio, rate):
            played.append(1)

        call = VoiceCall(runner, ptt, None, SimpleNamespace(play=play), None,
                         SimpleNamespace(synthesize=synthesize, rate=24000), banner, echo_chat=True)
        async def ready():
            return call.channel_idle()

        spoke = await call.announce({"type": "worker", "source": "voice", "context": {}}, "Done.", ready=ready)
        assert spoke is False and played == [] and banner.state == "listening"  # left alone: no Answering
    assert chats(game) == []


# ---------------------------------------------------------------------------------------------------- review fixes, round 2


async def test_full_history_cannot_hide_a_pilot_still_stopping_its_ship_from_shutdown():
    bridge = ScriptedBridge()
    pool, _ = pool_for(bridge)
    for n in range(workers.RECENT):  # the result history is full
        await pool.spawn("planner", f"Plan {n}.")
    await asyncio.gather(*(w.task for w in pool.workers.values()))
    pool.brain_factory = lambda w, link: JobBrain(fail=RuntimeError("crash"))
    bridge.hold = asyncio.Event()  # the failed pilot's stop hook waits on the game
    await pool.spawn("pilot", "Fly Red.", lock_grids=["Red"])
    await until(lambda: pool.workers["pilot-1"].cleaning)
    pool.brain_factory = lambda w, link: JobBrain()
    await pool.spawn("planner", "One more.")  # finishing it prunes the history
    await finish(pool, f"planner-{workers.RECENT + 1}")
    assert "pilot-1" in pool.workers  # not pruned while its cleanup runs
    shutdown = asyncio.create_task(pool.shutdown())
    await asyncio.sleep(0.05)
    assert not shutdown.done()
    bridge.hold.set()
    await asyncio.wait_for(shutdown, 5)
    assert ("rc.stop", {"blockId": "rc1"}) in bridge.calls
    assert ("flight.set", {"gridId": "1", "release": True, "dampeners": True}) in bridge.calls


async def test_a_failed_block_lookup_still_honours_a_resolved_write_lock():
    bridge = ScriptedBridge()
    pool, _ = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    assert (await pool.spawn("coder", "Red PB.", lock_blocks=["PB"]))["status"] == "running"
    bridge.fail_blocks = True  # the game stalls on the second lookup
    assert "coder-1 holds it" in await pool.spawn("coder", "Same PB.", lock_blocks=["PB"])
    bridge.fail_blocks = False
    assert (await pool.spawn("coder", "Blue PB.", lock_grids=["Blue"], lock_blocks=["PB"]))["status"] == "running"
    await pool.shutdown()


class SlowDevice:
    """An output device that opens only when `opened` is set (from the test), recording what's written."""

    def __init__(self):
        import threading

        self.opened = threading.Event()
        self.writes: list[int] = []
        self.closed: list[bool] = []

    def open_stream(self, rate):
        self.opened.wait(5)
        device = self

        class Stream:
            async def write(self, samples):
                device.writes.append(len(samples))

            async def close(self, drain=True):
                device.closed.append(drain)

        return Stream()


async def test_streamed_news_waits_if_the_mic_is_keyed_while_the_device_opens():
    import numpy as np

    async with FakeGame(handlers()) as game:
        runner, _ = martin(game)
        ptt = SimpleNamespace(held=False)
        banner = CommsBanner(runner.bridge)
        device = SlowDevice()
        first_chunk = asyncio.Event()

        async def stream(text):
            first_chunk.set()
            yield np.zeros(240, dtype=np.float32)

        tts = SimpleNamespace(stream=stream, rate=24000)
        call = VoiceCall(runner, ptt, None, device, None, tts, banner, echo_chat=True)

        async def ready():
            return call.channel_idle()

        speaking = asyncio.create_task(
            call.announce({"type": "worker", "source": "voice", "context": {}}, "Done.", ready=ready))
        await first_chunk.wait()
        ptt.held, banner.state = True, "listening"  # keyed while the device was still opening
        device.opened.set()
        assert await asyncio.wait_for(speaking, 5) is False
        assert device.writes == [] and device.closed == [False] and banner.state == "listening"
    assert chats(game) == []


async def test_voice_news_waits_if_the_link_drops_during_synthesis_and_echoes_once():
    import numpy as np

    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        link = Gate(ok=True)
        runner.gate = link.gate(runner.bridge)
        played: list[int] = []
        syntheses: list[int] = []

        async def synthesize(text):
            syntheses.append(1)
            if len(syntheses) == 1:
                link.ok = False  # out of range while the speech is generated
            return np.zeros(100, dtype=np.float32)

        async def play(audio, rate):
            played.append(1)

        call = VoiceCall(runner, SimpleNamespace(held=False), None, SimpleNamespace(play=play), None,
                         SimpleNamespace(synthesize=synthesize, rate=24000), CommsBanner(runner.bridge),
                         echo_chat=True)
        pool = await completed_pool(runner.bridge)
        task = asyncio.create_task(Announcer(runner, pool, call, poll=0.01).run())
        try:
            await until(lambda: syntheses)
            await asyncio.sleep(0.1)
            assert played == [] and chats(game) == []  # nothing played or posted off-link
            link.ok = True
            await until(lambda: played and chats(game))
            await asyncio.sleep(0.05)
        finally:
            task.cancel()
    assert played == [1] and chats(game) == [("Martin", "Hangar script's in, Captain.")]
    assert len(brain.asked) == 1


# ---------------------------------------------------------------------------------------------------- review fixes, round 3


class HangarBridge(ScriptedBridge):
    """Red's block is called 'Hangar PB' (id 9000001), and block.get knows it."""

    async def call(self, method, params=None, **kwargs):
        if method == "block.get":
            self.calls.append((method, params or {}))
            return {"block": {"id": params["blockId"], "name": "Hangar PB", "gridId": "1"}, "gridName": "Red"}
        result = await super().call(method, params, **kwargs)
        if method == "blocks.list" and (params or {}).get("type") != "RemoteControl":
            result = {"blocks": [{**b, "name": "Hangar PB"} for b in result["blocks"]]}
        return result


async def test_a_block_locked_by_id_still_conflicts_with_its_name_when_the_lookup_fails():
    bridge = HangarBridge()
    pool, _ = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    assert (await pool.spawn("coder", "PB by id.", lock_blocks=["9000001"]))["status"] == "running"
    assert ("block.get", {"blockId": "9000001"}) in bridge.calls
    bridge.fail_blocks = True
    assert "coder-1 holds it" in await pool.spawn("coder", "Same PB by name.", lock_blocks=["Hangar PB"])
    await pool.shutdown()


async def test_a_block_locked_by_part_of_its_name_still_conflicts_when_the_lookup_fails():
    bridge = HangarBridge()
    pool, _ = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    assert (await pool.spawn("coder", "The PB.", lock_blocks=["PB"]))["status"] == "running"
    bridge.fail_blocks = True
    assert "coder-1 holds it" in await pool.spawn("coder", "Same PB by full name.", lock_blocks=["Hangar PB"])
    await pool.shutdown()


def buffered_call(runner, device, synthesize, ptt=None, echo_chat=True):
    """A VoiceCall on the buffered (non-streamed, e.g. ElevenLabs) speech path, with a slow output device."""
    return VoiceCall(runner, ptt or SimpleNamespace(held=False), None, device, None,
                     SimpleNamespace(synthesize=synthesize, rate=24000), CommsBanner(runner.bridge),
                     echo_chat=echo_chat)


async def test_buffered_news_waits_if_the_mic_is_keyed_while_the_device_opens():
    import numpy as np

    async with FakeGame(handlers()) as game:
        runner, _ = martin(game)
        device = SlowDevice()
        synthesized = asyncio.Event()

        async def synthesize(text):
            synthesized.set()
            return np.zeros(240, dtype=np.float32)

        call = buffered_call(runner, device, synthesize)

        async def ready():
            return call.channel_idle()

        speaking = asyncio.create_task(
            call.announce({"type": "worker", "source": "voice", "context": {}}, "Done.", ready=ready))
        await synthesized.wait()
        await asyncio.sleep(0.02)  # the device is opening
        call.ptt.held, call.banner.state = True, "listening"
        device.opened.set()
        assert await asyncio.wait_for(speaking, 5) is False
        assert device.writes == [] and device.closed == [False] and call.banner.state == "listening"
    assert chats(game) == []


async def test_buffered_news_waits_if_the_link_drops_while_the_device_opens():
    import numpy as np

    async with FakeGame(handlers()) as game:
        runner, brain = martin(game)
        link = Gate(ok=True)
        runner.gate = link.gate(runner.bridge)
        device = SlowDevice()
        syntheses: list[int] = []

        async def synthesize(text):
            syntheses.append(1)
            return np.zeros(240, dtype=np.float32)

        call = buffered_call(runner, device, synthesize)
        pool = await completed_pool(runner.bridge)
        task = asyncio.create_task(Announcer(runner, pool, call, poll=0.01).run())
        try:
            await until(lambda: syntheses)
            await asyncio.sleep(0.02)  # the device is opening
            link.ok = False
            device.opened.set()
            await until(lambda: device.closed)
            await asyncio.sleep(0.05)
            assert device.writes == [] and device.closed == [False] and chats(game) == []
            link.ok = True
            await until(lambda: device.writes and chats(game))
            await asyncio.sleep(0.05)
        finally:
            task.cancel()
    assert len(device.writes) == 1 and device.closed == [False, True]
    assert chats(game) == [("Martin", "Hangar script's in, Captain.")] and len(brain.asked) == 1


# ---------------------------------------------------------------------------------------------------- review fixes, round 4


async def test_same_named_blocks_on_one_grid_locked_by_id_do_not_conflict():
    bridge = HangarBridge()  # block.get calls every block 'Hangar PB' on grid 1
    pool, _ = pool_for(bridge, make=lambda: JobBrain(hold=asyncio.Event()))
    assert (await pool.spawn("coder", "First PB.", lock_blocks=["9000001"]))["status"] == "running"
    assert (await pool.spawn("coder", "Second PB.", lock_blocks=["9000002"]))["status"] == "running"
    assert "coder-1 holds it" in await pool.spawn("coder", "First again.", lock_blocks=["9000001"])
    bridge.fail_blocks = True  # a failed name lookup still finds them
    assert "holds it" in await pool.spawn("coder", "By name.", lock_blocks=["Hangar PB"])
    await pool.shutdown()


# ---------------------------------------------------------------------------------------------------- reliability


async def test_auditors_and_planners_cannot_be_upgraded_to_write():
    pool, _ = pool_for(offline_bridge())
    for role in ("auditor", "planner"):
        refused = await pool.spawn(role, "Fix the base.", access="write")
        assert isinstance(refused, str) and "read-only" in refused
    assert pool.workers == {} and pool.locks.held("auditor-1") == []
    hold = asyncio.Event()
    pool.brain_factory = lambda w, link: JobBrain(hold=hold)
    assert (await pool.spawn("auditor", "Audit.", access="read"))["locks"]["mode"] == "read"
    assert (await pool.spawn("coder", "Read only, please.", access="read"))["locks"]["mode"] == "read"
    hold.set()
    await pool.shutdown()


T_RED, PB_RED, T_BLUE = "1000000000000011", "1000000000000012", "1000000000000021"


class LockGame(ScriptedBridge):
    """Red (1) and Blue (2): a thruster and the hangar PB on Red, a thruster on Blue."""

    BLOCKS = {T_RED: ("1", "Red", "Thruster"), PB_RED: ("1", "Red", "Hangar PB"), T_BLUE: ("2", "Blue", "Thruster")}

    async def call(self, method, params=None, **kwargs):
        if method == "block.get" and str((params or {}).get("blockId")) in self.BLOCKS:
            self.calls.append((method, params or {}))
            grid, grid_name, name = self.BLOCKS[str(params["blockId"])]
            return {"block": {"id": params["blockId"], "name": name, "gridId": grid}, "gridName": grid_name}
        return await super().call(method, params, **kwargs)


async def test_writes_to_a_grid_another_session_holds_are_refused_at_dispatch():
    hold = asyncio.Event()
    game = LockGame()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("pilot", "Fly Red.", lock_grids=["Red"])
    # Martin can't fight the pilot over Red's thrusters, by grid or by any block on it.
    for method, params in (("flight.set", {"gridId": "1", "dampeners": False}),
                           ("flight.set", {"thrusters": {T_RED: 0.5}}),
                           ("block.set_property", {"blockId": T_RED, "property": "Override", "value": 1}),
                           ("rc.fly_to", {"blockId": PB_RED, "target": [0, 0, 0]})):
        verdict = await pool.check_write("main", method, params)
        assert verdict["ok"] is False and "pilot-1" in verdict["reason"], (method, params)
    # The pilot itself may, and anything off Red is fine.
    assert (await pool.check_write("pilot-1", "flight.set", {"thrusters": {T_RED: 0.5}}))["ok"]
    assert (await pool.check_write("main", "flight.set", {"thrusters": {T_BLUE: 0.5}}))["ok"]
    assert (await pool.check_write("main", "notify", {"text": "hi"}))["ok"]
    hold.set()
    await pool.shutdown()
    assert (await pool.check_write("main", "flight.set", {"gridId": "1"}))["ok"]  # released with the job


async def test_two_sessions_cannot_overwrite_the_same_pb_script():
    hold = asyncio.Event()
    game = LockGame()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Write the hangar script.", lock_blocks=[PB_RED])
    await pool.spawn("auditor", "Audit Blue.")  # holds no write lock
    refused = await pool.check_write("main", "pb.set_code", {"blockId": PB_RED, "code": "x"})
    assert refused["ok"] is False and "coder-1" in refused["reason"]
    refused = await pool.check_write("auditor-1", "pb.set_code", {"blockId": PB_RED, "code": "x"})
    assert refused["ok"] is False and "isn't yours" in refused["reason"]
    assert (await pool.check_write("coder-1", "pb.set_code", {"blockId": PB_RED, "code": "x"}))["ok"]
    hold.set()
    await pool.shutdown()


async def test_no_write_locks_means_no_lookups():
    game = LockGame()
    pool, _ = pool_for(game)
    assert (await pool.check_write("main", "pb.set_code", {"blockId": PB_RED}))["ok"]
    assert game.calls == []


class RecordingGame:
    def __init__(self):
        self.sent: list[str] = []

    async def call(self, method, params=None, **kwargs):
        self.sent.append(method)
        return {}


async def test_game_tools_check_the_crew_locks_over_http_before_each_write():
    hold = asyncio.Event()
    pool, _ = pool_for(LockGame(), make=lambda: JobBrain(hold=hold))
    await pool.start()
    game = RecordingGame()
    try:
        await pool.spawn("pilot", "Fly Red.", lock_grids=["Red"])
        martin = CrewGuardBridge(game, pool.url, pool.main_token)
        with pytest.raises(BridgeError) as refused:
            await martin.call("flight.set", {"gridId": "1", "release": True})
        assert refused.value.kind == "locked" and "pilot-1" in str(refused.value)
        await martin.call("grid.get", {"gridId": "1"})  # reads aren't asked about
        await martin.call("flight.set", {"gridId": "2"})
        assert game.sent == ["grid.get", "flight.set"]
        pilot = CrewGuardBridge(game, pool.url, pool.workers["pilot-1"].token)
        await pilot.call("flight.set", {"gridId": "1"})
        with pytest.raises(BridgeError, match="couldn't check"):  # a bad token is no way round the locks
            await CrewGuardBridge(game, pool.url, "nope").call("flight.set", {"gridId": "1"})
    finally:
        hold.set()
        await pool.shutdown()
    with pytest.raises(BridgeError, match="couldn't check"):  # runner gone: nothing is sent unchecked
        await CrewGuardBridge(game, pool.url, pool.main_token).call("flight.set", {"gridId": "2"})
    assert game.sent == ["grid.get", "flight.set", "flight.set"]


async def test_the_game_tools_take_the_crew_link_from_the_environment(monkeypatch):
    monkeypatch.setenv("SE_MCP_CREW_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SE_MCP_CREW_TOKEN", "t")
    async with FakeGame(handlers()) as game:
        text = await call_tool(create_server(Bridge(port=game.port, token=TOKEN)), "rename_block",
                               block="Battery", new_name="Main Battery")
        assert "locked" in text and "couldn't check" in text
        assert not any(m == "block.set_name" for m, _ in game.calls)


async def test_readonly_leaves_out_the_soul_and_notes_write_tools():
    names = {t.name for t in await create_server(Bridge(port=1, token="x"), readonly=True).list_tools()}
    assert not names & {"write_ship_notes", "write_ai_soul", "use_ai_soul"}
    assert {"ship_notes", "ai_soul", "ai_soul_presets"} <= names
    full = {t.name for t in await create_server(Bridge(port=1, token="x"), readonly=False).list_tools()}
    assert {"write_ship_notes", "write_ai_soul", "use_ai_soul"} <= full


class FlakyStops(ScriptedBridge):
    """Every grid has two Remote Controls; the calls in `fail` raise (a game error, or any other exception)."""

    def __init__(self, fail: set[tuple[str, str]]):
        super().__init__()
        self.fail = fail

    async def call(self, method, params=None, **kwargs):
        params = params or {}
        target = str(params.get("blockId") or params.get("gridId"))
        if (method, target) in self.fail:
            self.calls.append((method, params))
            if target.endswith("a") or target == "1":
                raise BridgeError("game_error", "no")
            raise RuntimeError("bug")
        if method == "blocks.list" and params.get("type") == "RemoteControl":
            self.calls.append((method, params))
            return {"blocks": [{"id": f"rc{params['gridId']}a"}, {"id": f"rc{params['gridId']}b"}]}
        return await super().call(method, params, **kwargs)


async def test_stop_motion_carries_on_after_any_failed_stop():
    game = FlakyStops({("rc.stop", "rc1a"), ("rc.stop", "rc2b"), ("flight.set", "1"), ("blocks.list", "3")})
    logs: list[str] = []
    await workers.stop_motion(game, ["1", "2", "3"], logs.append)  # never raises
    stops = [p["blockId"] for m, p in game.calls if m == "rc.stop"]
    assert stops == ["rc1a", "rc1b", "rc2a", "rc2b"]  # every remote tried, past both failures
    assert [p["gridId"] for m, p in game.calls if m == "flight.set"] == ["1", "2", "3"]  # every grid released
    assert len([line for line in logs if line.startswith("!")]) == 4


async def test_cancelling_a_pilot_stops_every_locked_grid_even_if_one_fails():
    game = FlakyStops({("flight.set", "1"), ("rc.stop", "rc1a")})
    hold = asyncio.Event()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("pilot", "Fly the convoy.", lock_grids=["Red", "Blue"])
    assert pool.workers["pilot-1"].grid_ids == ["1", "2"]
    assert await pool.cancel("pilot-1") == "Cancelled pilot-1."
    assert ("flight.set", {"gridId": "2", "release": True, "dampeners": True}) in game.calls
    assert ("rc.stop", {"blockId": "rc2b"}) in game.calls
    assert pool.locks.held("pilot-1") == []  # released however the stops went


# ---------------------------------------------------------------------------------------------------- review fixes 2


async def test_a_write_checked_before_a_lock_is_taken_lands_before_the_job_starts():
    hold = asyncio.Event()
    pool, _ = pool_for(LockGame(), make=lambda: JobBrain(hold=hold))
    approved = await pool.check_write("main", "pb.set_code", {"blockId": PB_RED, "code": "x"})
    assert approved["ok"] and approved["reservation"]
    spawning = asyncio.create_task(pool.spawn("coder", "Write the hangar script.", lock_blocks=[PB_RED]))
    await asyncio.sleep(0.1)
    assert not spawning.done()  # Martin's approved write is still on its way: the job waits for it
    later = await pool.check_write("main", "pb.set_code", {"blockId": PB_RED, "code": "y"})
    assert later["ok"] is False  # but the lock is already in force for anything checked now
    pool.write_done(approved["reservation"])
    started = await asyncio.wait_for(spawning, 2)
    assert started["id"] == "coder-1"
    hold.set()
    await pool.shutdown()


async def test_the_guard_holds_its_reservation_until_the_write_has_gone_out():
    hold = asyncio.Event()
    pool, _ = pool_for(LockGame(), make=lambda: JobBrain(hold=hold))
    await pool.start()
    order: list[str] = []
    sent = asyncio.Event()
    release = asyncio.Event()

    class SlowGame:
        async def call(self, method, params=None, **kwargs):
            sent.set()
            await release.wait()
            order.append("write landed")
            return {}

    try:
        martin = CrewGuardBridge(SlowGame(), pool.url, pool.main_token)
        writing = asyncio.create_task(martin.call("pb.set_code", {"blockId": PB_RED, "code": "x"}))
        await asyncio.wait_for(sent.wait(), 2)  # checked and approved, not yet landed

        async def spawn():
            result = await pool.spawn("coder", "Write the hangar script.", lock_blocks=[PB_RED])
            order.append("job started")
            return result

        spawning = asyncio.create_task(spawn())
        await asyncio.sleep(0.1)
        assert order == [] and not spawning.done()
        release.set()
        await asyncio.wait_for(writing, 2)
        await asyncio.wait_for(spawning, 2)
        assert order == ["write landed", "job started"]
        assert pool._writes == {}  # write_done reached the pool
    finally:
        hold.set()
        await pool.shutdown()


G_RED, C_RED, LG_RED, T_ROTOR = "1000000000000013", "1000000000000014", "1000000000000015", "1000000000000031"


class GroupGame(LockGame):
    """Red (1): a thruster, the hangar PB, a gyro, a cockpit and a landing gear; Blue (2): a thruster, in its group
    'Engines'; Rotor Head (3): a thruster, attached to Red while `rotor_on` is "1" (set "3" to detach it).
    `listed` hides grids from grids.list (range, ownership) while grid.get still has the whole construct.
    `fail` names methods the game doesn't answer; `pause` holds typed blocks.list lookups until it's set."""

    TYPES = {T_RED: "Thrust", PB_RED: "MyProgrammableBlock", G_RED: "Gyro", C_RED: "Cockpit", LG_RED: "LandingGear",
             T_BLUE: "Thrust", T_ROTOR: "Thrust"}
    GRID = {T_RED: "1", PB_RED: "1", G_RED: "1", C_RED: "1", LG_RED: "1", T_BLUE: "2", T_ROTOR: "3"}

    def __init__(self):
        super().__init__()
        self.rotor_on = "1"
        self.listed = {"1", "2", "3"}
        self.fail: set[str] = set()
        self.pause: asyncio.Event | None = None
        self.inaccessible: set[str] = set()  # blocks the player can't use (blocks.list `accessible: false`)

    def construct(self, grid_id: str) -> list[str]:
        if grid_id == "2":
            return ["2"]
        return ["1", "3"] if self.rotor_on == "1" else [grid_id]

    async def call(self, method, params=None, **kwargs):
        params = params or {}
        if method in self.fail:
            self.calls.append((method, params))
            raise BridgeError("timeout", "the game is busy")
        if method == "grids.list":
            self.calls.append((method, params))
            rows = [{"id": "1", "name": "Red"}, {"id": "2", "name": "Blue"}, {"id": "3", "name": "Rotor Head"}]
            return {"grids": [g for g in rows if g["id"] in self.listed]}
        if method == "grid.get":
            self.calls.append((method, params))
            return {"grids": [{"id": g} for g in self.construct(str(params["gridId"]))]}
        if method == "groups.list":
            self.calls.append((method, params))
            groups = {"2": [{"name": "Engines", "blocks": [{"id": T_BLUE, "name": "Thruster"}]}]}
            return {"groups": groups.get(str(params.get("gridId")), [])}
        if method == "blocks.list" and params.get("type") and params.get("type") != "RemoteControl":
            self.calls.append((method, params))
            if self.pause is not None:
                await self.pause.wait()
            grids = self.construct(str(params["gridId"]))
            return {"blocks": [{"id": b, "name": t, "gridId": self.GRID[b], "accessible": b not in self.inaccessible}
                               for b, t in self.TYPES.items()
                               if self.GRID[b] in grids and params["type"].lower() in t.lower()]}
        return await super().call(method, params, **kwargs)


async def test_a_group_write_is_checked_against_locks_on_its_members():
    hold = asyncio.Event()
    pool, _ = pool_for(GroupGame(), make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Tune Blue's thruster.", lock_blocks=[T_BLUE])
    refused = await pool.check_write("main", "block.action", {"gridId": "2", "group": "engines", "action": "OnOff_Off"})
    assert refused["ok"] is False and "coder-1" in refused["reason"]
    assert (await pool.check_write("main", "block.action", {"gridId": "2", "group": "Lights", "action": "x"}))["ok"]
    hold.set()
    await pool.shutdown()


async def test_a_whole_ship_flight_write_reaching_a_locked_subgrid_is_refused():
    hold = asyncio.Event()
    pool, _ = pool_for(GroupGame(), make=lambda: JobBrain(hold=hold))
    await pool.spawn("pilot", "Spin the rotor head.", lock_grids=["Rotor Head"])
    assert pool.workers["pilot-1"].grid_ids == ["3"]
    refused = await pool.check_write("main", "flight.set", {"gridId": "1", "release": True})
    assert refused["ok"] is False and "pilot-1" in refused["reason"]  # flight.set on Red reaches its rotor subgrid
    assert (await pool.check_write("main", "flight.set", {"gridId": "2", "release": True}))["ok"]
    hold.set()
    await pool.shutdown()


async def test_a_readonly_soul_read_creates_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SE_MCP_RUNNER_DIR", str(tmp_path / "runner"))
    server = create_server(Bridge(port=1, token="x"), readonly=True)
    text = await call_tool(server, "ai_soul")
    assert "SOUL.md" in text and not (tmp_path / "runner" / "SOUL.md").exists()


async def test_a_readonly_pb_write_is_refused_before_any_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("SE_MCP_PB_BACKUPS", str(tmp_path / "backups"))
    async with FakeGame(handlers()) as game:
        server = create_server(Bridge(port=game.port, token=TOKEN), readonly=True)
        text = await call_tool(server, "write_pb_script", block="Programmable Block", code="void Main() {}")
        assert "read_only" in text
        assert game.calls == [] and not (tmp_path / "backups").exists()  # not even a lookup, let alone a backup


async def test_a_ship_wide_flight_release_is_refused_while_one_of_its_thrusters_is_locked():
    hold = asyncio.Event()
    pool, _ = pool_for(GroupGame(), make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Tune Red's thruster.", lock_blocks=[T_RED])
    refused = await pool.check_write("main", "flight.set", {"gridId": "1", "release": True})
    assert refused["ok"] is False and "coder-1" in refused["reason"]  # the release clears that thruster's override
    assert (await pool.check_write("main", "flight.set", {"gridId": "2", "release": True}))["ok"]
    # Not a whole-ship write: renaming a group on Red doesn't touch the locked thruster.
    assert (await pool.check_write("main", "group.set", {"gridId": "1", "name": "Lights", "blockIds": []}))["ok"]
    hold.set()
    await pool.shutdown()


async def test_construct_membership_is_current_not_cached():
    hold = asyncio.Event()
    game = GroupGame()
    game.rotor_on = "3"  # the rotor head is loose at first
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("pilot", "Spin the rotor head.", lock_grids=["Rotor Head"])
    assert (await pool.check_write("main", "flight.set", {"gridId": "1", "release": True}))["ok"]
    game.rotor_on = "1"  # now it attaches to Red
    refused = await pool.check_write("main", "flight.set", {"gridId": "1", "release": True})
    assert refused["ok"] is False and "pilot-1" in refused["reason"]
    hold.set()
    await pool.shutdown()


async def test_a_write_whose_targets_cannot_be_looked_up_is_refused_while_locks_are_held():
    hold = asyncio.Event()
    game = GroupGame()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Tune Blue's thruster.", lock_blocks=[T_BLUE])
    game.fail = {"groups.list"}
    refused = await pool.check_write("main", "block.action", {"gridId": "2", "group": "Engines", "action": "x"})
    assert refused["ok"] is False and "couldn't work out" in refused["reason"]
    game.fail = {"grid.get"}
    refused = await pool.check_write("main", "flight.set", {"gridId": "2", "release": True})
    assert refused["ok"] is False and "couldn't work out" in refused["reason"]
    game.fail = set()
    assert (await pool.check_write("main", "block.action", {"gridId": "2", "group": "Gone", "action": "x"}))["ok"]
    hold.set()
    await pool.shutdown()


async def test_a_write_whose_caller_gave_up_keeps_its_reservation():
    """A timed-out or cancelled write may still be queued in the game: a conflicting job waits until its
    reservation expires (by when the plugin refuses it as stale), not just until the caller stops waiting."""
    hold = asyncio.Event()
    pool, _ = pool_for(LockGame(), make=lambda: JobBrain(hold=hold))
    await pool.start()
    landed = asyncio.Event()

    class Game:
        def __init__(self, fail):
            self.fail = fail

        async def call(self, method, params=None, **kwargs):
            if self.fail == "hang":
                await landed.wait()
                return {}
            raise BridgeError(self.fail, "no")

    try:
        with pytest.raises(BridgeError):
            await CrewGuardBridge(Game("timeout"), pool.url, pool.main_token).call("pb.set_code", {"blockId": PB_RED})
        assert len(pool._writes) == 1  # still possibly queued in the game
        hanging = asyncio.create_task(
            CrewGuardBridge(Game("hang"), pool.url, pool.main_token).call("pb.set_code", {"blockId": PB_RED}))
        await until(lambda: len(pool._writes) == 2)
        hanging.cancel()
        await asyncio.gather(hanging, return_exceptions=True)
        assert len(pool._writes) == 2  # cancelled while waiting: kept too
        with pytest.raises(BridgeError):  # the game refused it outright: settled, released
            await CrewGuardBridge(Game("invalid_params"), pool.url, pool.main_token).call(
                "pb.set_code", {"blockId": PB_RED})
        assert len(pool._writes) == 2
        spawning = asyncio.create_task(pool.spawn("coder", "Write it.", lock_blocks=[PB_RED]))
        await asyncio.sleep(0.1)
        assert not spawning.done()  # waits for the unsettled writes
        for token in list(pool._writes):  # they expire
            seq, _ = pool._writes[token]
            pool._writes[token] = (seq, 0.0)
        assert (await asyncio.wait_for(spawning, 2))["id"] == "coder-1"
    finally:
        hold.set()
        await pool.shutdown()


def test_the_plugin_refuses_requests_older_than_a_reservation():
    """workers.WRITE_RESERVATION_SECONDS must outlast the plugin's stale-request limit (HostModule.cs)."""
    host = (Path(__file__).parents[2] / "plugin" / "SEMcp.Host" / "HostModule.cs").read_text(encoding="utf-8")
    limit = float(host.split("StaleRequestSeconds = ", 1)[1].split(";", 1)[0])
    assert limit + 2 < workers.WRITE_RESERVATION_SECONDS


async def test_a_block_lock_taken_while_a_ship_wide_write_is_being_checked_still_refuses_it():
    hold = asyncio.Event()
    game = GroupGame()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Tune Blue's thruster.", lock_blocks=[T_BLUE])  # an unrelated lock, so Red is checked
    game.pause = asyncio.Event()
    checking = asyncio.create_task(pool.check_write("main", "flight.set", {"gridId": "1", "release": True}))
    await until(lambda: any(m == "blocks.list" and p.get("type") for m, p in game.calls))
    # While the lookup is held up, a worker takes Red's thruster (no reservation exists yet to wait for).
    started = await asyncio.wait_for(pool.spawn("coder", "Tune Red's thruster.", lock_blocks=[T_RED]), 2)
    assert started["id"] == "coder-2" and not checking.done()
    pause, game.pause = game.pause, None
    pause.set()  # then the lookup finishes
    refused = await asyncio.wait_for(checking, 2)
    assert refused["ok"] is False and "coder-2" in refused["reason"]  # keys came from the game, not the locks
    hold.set()
    await pool.shutdown()


async def test_a_locked_subgrid_left_out_of_grids_list_still_blocks_a_ship_wide_write():
    hold = asyncio.Event()
    game = GroupGame()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("pilot", "Spin the rotor head.", lock_grids=["Rotor Head"])
    await pool.spawn("coder", "Tune the rotor head's thruster.", lock_blocks=[T_ROTOR], access="write")
    game.listed = {"1", "2"}  # out of grids.list range now, still on Red's mechanical group
    refused = await pool.check_write("main", "flight.set", {"gridId": "1", "release": True})
    assert refused["ok"] is False
    hold.set()
    await pool.shutdown()


async def test_an_unrelated_pb_lock_leaves_dampeners_thrusters_and_gear_alone():
    hold = asyncio.Event()
    pool, _ = pool_for(GroupGame(), make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Write the hangar script.", lock_blocks=[PB_RED])
    for method, params in (("flight.set", {"gridId": "1", "dampeners": False}),
                           ("flight.set", {"gridId": "1", "thrustersOn": True}),
                           ("flight.set", {"gridId": "1", "release": True}),
                           ("dock.gear", {"gridId": "1", "action": "unlock"})):
        assert (await pool.check_write("main", method, params))["ok"], (method, params)
    assert (await pool.check_write("main", "pb.set_code", {"blockId": PB_RED, "code": "x"}))["ok"] is False
    hold.set()
    await pool.shutdown()


async def test_ship_wide_writes_check_only_the_kinds_they_set():
    hold = asyncio.Event()
    pool, _ = pool_for(GroupGame(), make=lambda: JobBrain(hold=hold))

    async def allowed(method, params) -> bool:
        verdict = await pool.check_write("main", method, params)
        if verdict["ok"]:
            pool.write_done(verdict["reservation"])  # it went out: a later lock needn't wait for it
        return verdict["ok"]

    await pool.spawn("coder", "Tune Red's thruster.", lock_blocks=[T_RED])
    assert not await allowed("flight.set", {"gridId": "1", "thrustersOn": False})
    assert await allowed("flight.set", {"gridId": "1", "dampeners": True})
    assert await allowed("dock.gear", {"gridId": "1", "action": "lock"})
    await pool.spawn("coder", "Fix the gear.", lock_blocks=[LG_RED])
    assert not await allowed("dock.gear", {"gridId": "1", "action": "lock"})
    await pool.spawn("coder", "Fix the cockpit.", lock_blocks=[C_RED])
    assert not await allowed("flight.set", {"gridId": "1", "dampeners": True})
    hold.set()
    await pool.shutdown()


async def test_an_approved_write_carries_its_deadline_to_the_plugin():
    """The plugin refuses an approved write after `_notAfter` (HostModule.cs), so one delayed before it was queued
    (a reconnect) or left queued after its caller timed out can't run once its reservation has expired."""
    hold = asyncio.Event()
    pool, _ = pool_for(LockGame(), make=lambda: JobBrain(hold=hold))
    await pool.start()
    seen: list[dict] = []

    class Game:
        async def call(self, method, params=None, **kwargs):
            seen.append(dict(params or {}))
            raise BridgeError("timeout", "queued behind a busy game")

    try:
        before = time.time()
        with pytest.raises(BridgeError):
            await CrewGuardBridge(Game(), pool.url, pool.main_token).call("pb.set_code", {"blockId": PB_RED})
        not_after = seen[0].pop(NOT_AFTER_PARAM)
        assert seen == [{"blockId": PB_RED}]
        [(_, expires)] = pool._writes.values()
        # Refused in the game before the reservation here runs out, measured from approval, not from arrival.
        assert before < not_after < before + workers.WRITE_RESERVATION_SECONDS - 1
        assert not_after <= time.time() + (expires - pool.clock())
    finally:
        hold.set()
        await pool.shutdown()
    host = (Path(__file__).parents[2] / "plugin" / "SEMcp.Host" / "HostModule.cs").read_text(encoding="utf-8")
    assert f'NotAfterParam = "{NOT_AFTER_PARAM}"' in host


async def test_a_locked_thruster_the_player_cannot_use_does_not_block_a_release():
    """FlightService skips blocks without access (access.CanUse): a lock on one mustn't refuse the release of
    the thrusters it does clear, a safety stop."""
    hold = asyncio.Event()
    game = GroupGame()
    pool, _ = pool_for(game, make=lambda: JobBrain(hold=hold))
    await pool.spawn("coder", "Tune the rotor head's thruster.", lock_blocks=[T_ROTOR])
    assert (await pool.check_write("main", "flight.set", {"gridId": "1", "release": True}))["ok"] is False
    game.inaccessible = {T_ROTOR}  # access revoked: the release won't touch it, only Red's own thruster
    assert (await pool.check_write("main", "flight.set", {"gridId": "1", "release": True}))["ok"]
    hold.set()
    await pool.shutdown()
