from __future__ import annotations

import asyncio
import contextlib
import json

import pytest

from se_mcp.bridge import Bridge
from se_mcp.runner import (
    SILENT,
    VOICE_TURN_HINT,
    ClaudeBrain,
    Conversation,
    RULES,
    CommsBanner,
    Runner,
    Turn,
    build_parser,
    chat_lines,
    companion_rules,
    context_line,
    event_message,
    idle_reset_seconds,
    spoken_text,
)

from .fake_bridge import TOKEN, FakeGame, default_handlers

SOUL = "# Soul\n\nName: Suit AI\n"


def chat(text: str, source: str = "chat", **context) -> dict:
    ctx = {"player": "Engineer", "persona": "suit", "ship": None, "shipId": None, **context}
    return {"id": 1, "type": "chat", "source": source, "text": text, "context": ctx, "data": {}}


def watch_event(text: str = "Suit oxygen low: oxygen is 12 (< 20)", note: str | None = "Warn the player.") -> dict:
    return {"id": 2, "type": "watch", "source": "character.status", "text": text,
            "context": {"player": "Engineer", "persona": "suit"}, "data": {"watch": "suit-oxygen", "note": note}}


class FakeBrain:
    def __init__(self, reply: str = "Hydrogen is at 80%.", fail: Exception | None = None):
        self.reply, self.fail = reply, fail
        self.asked: list[str] = []
        self.resets = 0

    async def ask(self, text: str, progress=None) -> Turn:
        self.asked.append(text)
        if progress:
            progress("ship_hud")
        if self.fail:
            raise self.fail
        return Turn(self.reply, "session-2")

    async def reset(self) -> None:
        self.resets += 1


def make_runner(game: FakeGame, brain: FakeBrain, soul: str = SOUL, radio: bool = False) -> Runner:
    return Runner(Bridge(port=game.port, token=TOKEN), brain, log=lambda _: None, soul=lambda: soul, radio=radio)


def handlers() -> dict:
    h = default_handlers()
    h["comms.post"] = lambda p: {"posted": True}
    h["overlay.set"] = lambda p: {"set": [e["id"] for e in p["elements"]], "total": 2}
    h["overlay.remove"] = lambda p: {"removed": len(p["ids"]), "total": 0}
    return h


def statuses(game: FakeGame) -> list[tuple[str, str]]:
    """(text, colour) of each HUD line drawn."""
    return [(e["text"], e["color"]) for m, p in game.calls if m == "overlay.set"
            for e in p["elements"] if e["id"] == CommsBanner.ID]


def chats(game: FakeGame) -> list[tuple[str, str]]:
    return [(p["sender"], p["text"]) for m, p in game.calls if m == "notify" and p.get("kind") == "chat"]


def comms(game: FakeGame) -> list[tuple[str, str]]:
    return [(p["sender"], p["text"]) for m, p in game.calls if m == "comms.post"]


async def test_chat_gets_an_answer_with_its_context():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        await make_runner(game, brain).handle(chat("how much hydrogen?"))

    assert brain.asked[0].startswith("[Context: Engineer is on foot in their suit. Sent from the chat at ")
    assert brain.asked[0].endswith("\nhow much hydrogen?")
    assert chats(game) == [("Suit AI", "Hydrogen is at 80%.")]
    assert statuses(game) == [("Thinking", CommsBanner.LABELS["thinking"][1]),
                              ("Listening", CommsBanner.LABELS["listening"][1])]


def test_the_hud_has_only_four_plain_states():
    hud = CommsBanner(None, "[HAB]")
    assert set(CommsBanner.LABELS) == {"listening", "thinking", "answering", "lost"}
    for state, text in (("listening", "Listening"), ("thinking", "Thinking"), ("answering", "Answering"),
                        ("lost", "COMMS LOST — NO LINK TO [HAB]")):
        hud.state = state
        assert hud.text() == text
    with pytest.raises(ValueError):
        asyncio.run(hud.show("error"))


async def test_a_failed_turn_goes_back_to_listening_and_shows_no_error():
    class Broken(FakeBrain):
        async def ask(self, text, progress=None):
            raise RuntimeError("claude crashed")

    async with FakeGame(handlers()) as game:
        await make_runner(game, Broken()).handle(chat("hi"))

    assert [t for t, _ in statuses(game)] == ["Thinking", "Listening"]
    assert chats(game) == [("Suit AI", "I couldn't answer that: claude crashed")]  # chat replies, as before


async def test_the_hud_is_kept_up_and_comms_lost_fades_back_to_listening():
    now = [0.0]
    drawn: list[tuple[str, int]] = []

    class Hud(CommsBanner):
        async def draw(self):
            self.drawn_at = self.clock()
            drawn.append((self.text(), self.LOST_TTL if self.state == "lost" else self.TTL))

    hud = Hud(None, clock=lambda: now[0])
    await hud.tick()
    assert drawn == []  # nothing shown yet: nothing to keep up
    await hud.show("listening")
    now[0] = 10
    await hud.tick()
    assert drawn == [("Listening", 75)]
    now[0] = 26
    await hud.tick()
    assert drawn[-1] == ("Listening", 75) and len(drawn) == 2  # redrawn before the ttl runs out
    await hud.show("lost")
    now[0] = 30
    await hud.tick()
    assert hud.state == "lost"
    now[0] = 32
    await hud.tick()
    assert hud.state == "listening" and drawn[-2:] == [("COMMS LOST — NO LINK TO [AI-CORE]", 6), ("Listening", 75)]


async def test_messages_sent_mid_turn_are_answered_in_order():
    sent = [chat("first"), chat("second"), chat("third")]

    class SlowBrain(FakeBrain):
        async def ask(self, text, progress=None):
            await asyncio.sleep(1.3)  # long enough for the HUD keeper to tick
            return await super().ask(text, progress)

    h = handlers()
    h["events.poll"] = lambda p: {"events": [sent.pop(0)] if sent else []}
    brain = SlowBrain("ok")
    async with FakeGame(h) as game:
        runner = make_runner(game, brain)
        task = asyncio.create_task(runner.run())
        while len(brain.asked) < 3:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert [a.rsplit("\n", 1)[1] for a in brain.asked] == ["first", "second", "third"]
    assert {text for text, _ in statuses(game)} == {"Listening", "Thinking"}  # no queue counts or timers
    assert ("overlay.remove", {"ids": [CommsBanner.ID]}) in game.calls


async def test_comms_messages_are_answered_in_the_comms_tab():
    brain = FakeBrain("On it.")
    async with FakeGame(handlers()) as game:
        await make_runner(game, brain).handle(chat("open the hangar", source="comms", persona="ship", ship="Red Ship", shipId="7"))

    assert "seated in the ship 'Red Ship' (id 7). Sent from the Comms tab" in brain.asked[0]
    assert comms(game) == [("Ship AI", "On it.")]
    assert chats(game) == []


async def test_a_name_in_the_soul_is_used_in_chat():
    async with FakeGame(handlers()) as game:
        await make_runner(game, FakeBrain("Aye."), soul="Name: Jarvis\n").handle(chat("hi"))
    assert chats(game) == [("Jarvis", "Aye.")]


async def test_reset_starts_a_fresh_conversation_without_asking():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        await make_runner(game, brain).handle(chat("Reset"))

    assert brain.asked == []
    assert brain.resets == 1
    assert chats(game) == [("Suit AI", "Fresh start. What do you need?")]


async def test_failure_is_told_to_the_player():
    brain = FakeBrain(fail=RuntimeError("Claude stopped (not logged in)"))
    async with FakeGame(handlers()) as game:
        await make_runner(game, brain).handle(chat("hello"))

    assert chats(game) == [("Suit AI", "I couldn't answer that: Claude stopped (not logged in)")]


async def test_watch_event_is_passed_on_with_its_note():
    brain = FakeBrain("Oxygen's at 12%, top up soon.")
    async with FakeGame(handlers()) as game:
        await make_runner(game, brain).handle(watch_event())

    assert "[Event] Suit oxygen low: oxygen is 12 (< 20)" in brain.asked[0]
    assert "Note from when the watch was set: Warn the player." in brain.asked[0]
    assert chats(game) == [("Suit AI", "Oxygen's at 12%, top up soon.")]
    assert not any(p.get("kind") == "hud" for m, p in game.calls if m == "notify")


async def test_the_ai_can_stay_quiet_about_an_event():
    async with FakeGame(handlers()) as game:
        await make_runner(game, FakeBrain(SILENT + ".")).handle(watch_event())
    assert chats(game) == []


async def test_poll_returns_queued_events():
    h = handlers()
    h["events.poll"] = lambda p: {"events": [chat("hi")] if p["waitMs"] > 0 else []}
    async with FakeGame(h) as game:
        assert [e["text"] for e in await make_runner(game, FakeBrain()).poll_once()] == ["hi"]


def test_idle_conversation_expires(tmp_path):
    now = [10_000.0]
    conversation = Conversation(tmp_path / "c.json", session_id="old", last_at=0, idle_reset_seconds=3600,
                                clock=lambda: now[0])
    assert conversation.current() is None
    conversation.update("new")
    now[0] += 60
    assert conversation.current() == "new"
    assert Conversation(tmp_path / "c.json").load().session_id == "new"


def test_idle_conversation_never_expires_when_reset_is_disabled(tmp_path):
    now = [10_000.0]
    conversation = Conversation(tmp_path / "c.json", session_id="keep", last_at=0, clock=lambda: now[0])
    assert conversation.idle_reset_seconds == 0
    now[0] += 10 * 3600
    assert conversation.current() == "keep"


def test_context_lines():
    assert "on foot in their suit. Sent from the chat" in context_line(chat("x"))
    assert "Event at" in context_line(watch_event())
    assert "in their suit (creative mode). Sent" in context_line(chat("x", creative=True))
    assert "Note from" not in event_message(watch_event(note=None))


def test_long_replies_split_between_words():
    lines = chat_lines("word " * 100, width=50)
    assert all(len(line) <= 50 for line in lines)
    assert " ".join(lines).split() == ["word"] * 100
    assert chat_lines("one\n\ntwo") == ["one", "two"]
    assert chat_lines("") == ["(no answer)"]


def test_companion_rules_ask_for_short_spoken_replies():
    assert RULES == companion_rules()
    assert "one or two short spoken sentences" in companion_rules()
    assert "No markdown, lists, headings or code blocks." in companion_rules()
    radio = companion_rules(radio=True)
    assert "suit radio" in radio
    assert "talking into a mic" in radio
    assert SILENT in radio


def test_voice_turns_get_a_hint_to_skip_tools_on_banter():
    radio = companion_rules(radio=True)
    assert "push-to-talk radio are voice turns" in radio and "without calling any tools" in radio
    assert "voice turns" not in companion_rules()  # /ai chat without --radio is unchanged
    spoken = context_line(chat("hello there", source="voice"))
    assert spoken.startswith("[Context: Engineer is on foot in their suit. Sent from push-to-talk radio")
    assert spoken.endswith(f"{VOICE_TURN_HINT}]") and "no tools" in VOICE_TURN_HINT
    for source in ("chat", "comms"):  # typed turns keep today's tool use
        assert "Voice turn" not in context_line(chat("hello there", source=source))


def test_spoken_text_strips_markdown_and_lists():
    assert spoken_text("**Oxygen** is at `12%`.\n- Top up soon.") == "Oxygen is at 12%. Top up soon."
    assert spoken_text("# Status\n1. Batteries are fine.") == "Status Batteries are fine."
    assert spoken_text("Suit O2 is 94%, battery at 62%.") == "Suit O2 is 94%, battery at 62%."
    assert spoken_text("") == ""


def test_idle_reset_seconds_helper():
    assert idle_reset_seconds(0) == 0
    assert idle_reset_seconds(3) == 3 * 3600
    assert idle_reset_seconds(0.5) == 1800
    with pytest.raises(ValueError):
        idle_reset_seconds(-1)


def test_parser_defaults_and_flags():
    args = build_parser().parse_args([])
    assert args.model == "opus"
    assert args.effort == "medium"
    assert args.idle_reset_hours == 0
    assert args.radio is False
    args = build_parser().parse_args(["--effort", "high", "--idle-reset-hours", "3", "--radio", "--model", "sonnet"])
    assert args.effort == "high"
    assert args.idle_reset_hours == 3
    assert args.radio is True
    assert args.model == "sonnet"
    assert idle_reset_seconds(args.idle_reset_hours) == 3 * 3600


def test_parser_rejects_unknown_effort_and_negative_idle_reset():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--effort", "turbo"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--idle-reset-hours", "-1"])


def test_claude_cli_args_include_effort_model_and_resume(tmp_path):
    conversation = Conversation(tmp_path / "c.json")
    brain = ClaudeBrain("claude", tmp_path, conversation, model="opus", effort="medium", radio=True)
    args = brain.cli_args(session="abc", system="rules here")
    assert args[0] == "claude"
    assert args[args.index("--effort") + 1] == "medium"
    assert args[args.index("--model") + 1] == "opus"
    assert args[args.index("--resume") + 1] == "abc"
    assert args[args.index("--append-system-prompt") + 1] == "rules here"
    assert "--mcp-config" in args
    assert brain.radio is True


async def test_radio_mode_flattens_markdown_replies():
    brain = FakeBrain("**Oxygen** is at 12%.\n- Top up soon.")
    async with FakeGame(handlers()) as game:
        await make_runner(game, brain, radio=True).handle(chat("status"))
    assert chats(game) == [("Suit AI", "Oxygen is at 12%. Top up soon.")]


async def test_radio_mode_still_stays_quiet_about_silent_events():
    async with FakeGame(handlers()) as game:
        await make_runner(game, FakeBrain(SILENT + "."), radio=True).handle(watch_event())
    assert chats(game) == []


# ------------------------------------------------------------------------------------------- pre-warm

class FakeClaudeProcess:
    """Stands in for a running claude: answers each stream-json message with one result line."""

    def __init__(self):
        self.returncode = None
        self.sent: list[dict] = []
        self._lines: asyncio.Queue[bytes] = asyncio.Queue()
        process = self

        class Stdin:
            def write(self, data: bytes) -> None:
                message = json.loads(data)
                process.sent.append(message)
                process._lines.put_nowait(json.dumps(
                    {"type": "result", "result": "Online.", "session_id": "s-1"}).encode() + b"\n")

            async def drain(self) -> None:
                pass

        class Stdout:
            async def readline(self) -> bytes:
                return await process._lines.get()

        self.stdin, self.stdout = Stdin(), Stdout()


def stub_brain(tmp_path, fail: int = 0, delay: float = 0.05,
               conversation: Conversation | None = None) -> tuple[ClaudeBrain, list[FakeClaudeProcess]]:
    """A ClaudeBrain whose _start() makes a FakeClaudeProcess (after `delay`; the first `fail` starts raise)."""
    brain = ClaudeBrain("claude", tmp_path, conversation or Conversation(tmp_path / "c.json"), log=lambda _: None)
    started: list[FakeClaudeProcess] = []
    calls = [0]

    async def stop():
        if brain.process is not None:
            brain.process.returncode = 0
        brain.process = None

    async def start():
        calls[0] += 1
        await asyncio.sleep(delay)
        if calls[0] <= fail:
            raise RuntimeError("game tools not ready")
        brain.started_session = brain.conversation.current()
        brain.process = FakeClaudeProcess()
        brain.process.session = brain.started_session
        started.append(brain.process)
        return brain.process

    brain._start = start
    brain._stop = stop
    brain._soul_changed = lambda: False
    brain._code_changed = lambda: False
    brain.starts = calls
    return brain, started


async def test_warm_starts_claude_once(tmp_path):
    brain, started = stub_brain(tmp_path)
    assert await brain.warm() and await brain.warm()
    assert brain.starts[0] == 1 and len(started) == 1
    brain, started = stub_brain(tmp_path)
    assert all(await asyncio.gather(brain.warm(), brain.warm()))  # overlapping: the second waits for the first
    assert brain.starts[0] == 1 and len(started) == 1


async def test_a_first_turn_during_warm_up_shares_the_started_process(tmp_path):
    brain, started = stub_brain(tmp_path, delay=0.2)
    warm = asyncio.create_task(brain.warm())
    await asyncio.sleep(0.01)  # warm-up holds the lock, mid-start
    turn = await brain.ask("status?")
    await warm
    assert turn.reply == "Online." and brain.starts[0] == 1 and len(started) == 1
    assert started[0].sent[0]["message"]["content"] == "status?"  # the turn is the first message: no dummy prompt


async def test_warm_sends_no_message(tmp_path):
    brain, started = stub_brain(tmp_path)
    await brain.warm()
    assert started[0].sent == []


async def test_a_failed_warm_up_leaves_the_brain_usable(tmp_path):
    lines: list[str] = []
    brain, started = stub_brain(tmp_path, fail=1)
    brain.log = lines.append
    assert await brain.warm() is False
    assert brain.process is None and any("Pre-warm failed" in line for line in lines)
    turn = await brain.ask("hello")  # starts it again, normally
    assert turn.reply == "Online." and brain.starts[0] == 2 and len(started) == 1


async def test_runner_warms_the_brain_once_the_game_answers():
    class WarmBrain(FakeBrain):
        def __init__(self):
            super().__init__()
            self.warmed = 0

        async def warm(self):
            self.warmed += 1
            return True

    polls: list[int] = []
    h = handlers()

    def poll(p):
        polls.append(p["waitMs"])
        return {"events": []}

    h["events.poll"] = poll
    brain = WarmBrain()
    async with FakeGame(h) as game:
        runner = make_runner(game, brain)
        task = asyncio.create_task(runner.run())
        while len(polls) < 3:
            await asyncio.sleep(0.02)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert brain.warmed == 1 and brain.asked == []  # warmed once, without a turn
    assert polls[0] == 0 and polls[1] > 0  # the first poll doesn't wait, so warm-up isn't held up 25 s
    assert ("Listening", CommsBanner.LABELS["listening"][1]) in statuses(game)


async def test_runner_survives_a_failing_warm_up():
    class BadWarm(FakeBrain):
        async def warm(self):
            raise RuntimeError("no claude")

    lines: list[str] = []
    h = handlers()
    sent = [chat("hi")]
    h["events.poll"] = lambda p: {"events": [sent.pop(0)] if sent else []}
    brain = BadWarm()
    async with FakeGame(h) as game:
        runner = Runner(Bridge(port=game.port, token=TOKEN), brain, log=lines.append, soul=lambda: SOUL)
        task = asyncio.create_task(runner.run())
        while not brain.asked:
            await asyncio.sleep(0.02)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert any("Couldn't pre-warm" in line for line in lines) and brain.asked


async def test_a_pre_warmed_session_that_idles_out_before_the_first_turn_starts_fresh(tmp_path):
    now = [10_000.0]
    conversation = Conversation(tmp_path / "c.json", session_id="old", last_at=now[0], idle_reset_seconds=3600,
                                clock=lambda: now[0])
    brain, started = stub_brain(tmp_path, conversation=conversation)
    await brain.warm()
    assert started[0].session == "old"  # resumable when the bridge connected
    now[0] += 3601  # idles out before the player's first turn
    await brain.ask("hello")
    assert brain.starts[0] == 2 and started[1].session is None and started[0].sent == []
    assert started[1].sent[0]["message"]["content"] == "hello"
    await brain.ask("again")  # later turns reuse the process as usual
    assert brain.starts[0] == 2


async def test_a_pre_warmed_session_still_fresh_is_reused(tmp_path):
    now = [10_000.0]
    conversation = Conversation(tmp_path / "c.json", session_id="old", last_at=now[0], idle_reset_seconds=3600,
                                clock=lambda: now[0])
    brain, started = stub_brain(tmp_path, conversation=conversation)
    await brain.warm()
    now[0] += 60
    await brain.ask("hello")
    assert brain.starts[0] == 1 and started[0].sent[0]["message"]["content"] == "hello"
