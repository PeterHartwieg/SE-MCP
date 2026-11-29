"""The [AI-CORE] link check: a powered tagged block on the player's grids, and a seat on it or antenna range."""

from __future__ import annotations

from se_mcp import ai_core
from se_mcp.bridge import Bridge

from .fake_bridge import TOKEN, FakeGame, FakeGameError

HAB, ROVER, ARM, PIRATE = "500", "600", "501", "900"


def grid(id: str, name: str, relation: str = "owner", construct: str | None = None, docked: str | None = None) -> dict:
    return {"id": id, "name": name, "relation": relation, "accessible": relation != "enemy",
            "constructId": construct or id, "dockedGroupId": docked or construct or id}


def block(id: str, name: str, grid_id: str, type: str = "MyProgrammableBlock", working: bool = True,
          functional: bool = True) -> dict:
    return {"id": id, "name": name, "type": type, "displayType": type.removeprefix("My"), "gridId": grid_id,
            "enabled": True, "functional": functional, "working": working}


def signal(entity: str, kind: str = "antenna", direct: bool = True, distance: float = 800, radius: float = 2000) -> dict:
    return {"antennaId": "a" + entity, "entityId": entity, "name": "Hab Antenna", "kind": kind, "direct": direct,
            "distance": distance, "radius": radius, "relation": "owner"}


def handlers(grids=None, blocks=None, controlled=None, signals=None) -> dict:
    grids = grids if grids is not None else [grid(HAB, "Mars Hab", construct=HAB), grid(ROVER, "Rover")]
    blocks = blocks if blocks is not None else {HAB: [block("71", "Hab AI [AI-CORE]", HAB)]}
    sigs = signals if signals is not None else []

    def blocks_list(p: dict) -> dict:
        found = [b for b in blocks.get(p["gridId"], []) if p["nameContains"].lower() in b["name"].lower()]
        return {"total": len(found), "offset": 0, "blocks": found}

    return {
        "grids.list": lambda p: {"range": 50000, "grids": grids},
        "blocks.list": blocks_list,
        "player.context": lambda p: {"player": "Engineer", "controlled": controlled or {"kind": "Character"}},
        "radio.signals": lambda p: {"listener": "Engineer", "listenerKind": "suit", "signals": sigs},
    }


async def check(h: dict, tag: str = ai_core.DEFAULT_TAG) -> ai_core.Link:
    async with FakeGame(h) as game:
        return await ai_core.check_link(Bridge(port=game.port, token=TOKEN), tag)


async def test_seated_on_the_core_grid_is_linked_without_antennas():
    link = await check(handlers(controlled={"kind": "Cockpit", "gridId": HAB, "gridName": "Mars Hab"}))
    assert link.ok and link.via == "seated" and link.grid == "Mars Hab" and link.core["id"] == "71"


async def test_a_ship_docked_to_the_core_grid_counts_as_attached():
    grids = [grid(HAB, "Mars Hab", docked="D"), grid(ROVER, "Rover", docked="D")]
    link = await check(handlers(grids=grids, controlled={"kind": "Cockpit", "gridId": ROVER, "gridName": "Rover"}))
    assert link.ok and link.via == "seated"


async def test_on_foot_in_range_of_the_core_antenna():
    link = await check(handlers(signals=[signal(ROVER), signal(HAB)]))
    assert link.ok and link.via == "antenna" and "Mars Hab" in link.reason


async def test_heard_only_through_a_relay():
    link = await check(handlers(signals=[signal(HAB, direct=False, distance=90000, radius=50000)]))
    assert link.ok and link.via == "relay"


async def test_an_antenna_on_a_subgrid_of_the_core_ship_counts():
    grids = [grid(HAB, "Mars Hab", construct=HAB), grid(ARM, "Mars Hab arm", construct=HAB)]
    link = await check(handlers(grids=grids, signals=[signal(ARM)]))
    assert link.ok and link.via == "antenna"


async def test_out_of_antenna_range_loses_comms():
    link = await check(handlers(signals=[signal(ROVER)]))  # the game relays nothing from the hab
    assert not link.ok and link.reason == "out of antenna range of Mars Hab"


async def test_a_signal_the_game_receives_counts_even_past_the_ship_centre_distance():
    # `distance` is from the listening ship's centre; its antenna, nearer the edge, still hears the hab
    link = await check(handlers(signals=[signal(HAB, distance=2050, radius=2000)]))
    assert link.ok and link.via == "antenna"


async def test_a_tagged_block_on_a_foreign_subgrid_is_not_your_core():
    grids = [grid(ROVER, "Rover")]  # the pirate subgrid on the rover's crane isn't one of yours
    blocks = {ROVER: [block("9", "Pirate [AI-CORE]", PIRATE)]}
    link = await check(handlers(grids=grids, blocks=blocks, signals=[signal(PIRATE)]))
    assert not link.ok and link.reason == "no block named [AI-CORE] on your grids"


async def test_an_unreachable_core_does_not_hide_a_reachable_one():
    blocks = {HAB: [block("71", "Hab AI [AI-CORE]", HAB)],
              ROVER: [block("81", "Rover [AI-CORE]", ROVER, type="MyTerminalBlock")]}
    link = await check(handlers(blocks=blocks, controlled={"kind": "Cockpit", "gridId": ROVER, "gridName": "Rover"}))
    assert link.ok and link.via == "seated" and link.core["id"] == "81" and link.grid == "Rover"
    link = await check(handlers(blocks=blocks, signals=[signal(ROVER)]))
    assert link.ok and link.via == "antenna" and link.core["id"] == "81"
    link = await check(handlers(blocks=blocks))
    assert not link.ok and link.reason == "out of antenna range of Mars Hab"  # the preferred core is named


async def test_beacons_and_suits_do_not_carry_the_link():
    link = await check(handlers(signals=[signal(HAB, kind="beacon"), signal(HAB, kind="suit")]))
    assert not link.ok


async def test_an_unpowered_core_loses_comms_even_when_seated():
    blocks = {HAB: [block("71", "Hab AI [AI-CORE]", HAB, working=False)]}
    link = await check(handlers(blocks=blocks, controlled={"kind": "Cockpit", "gridId": HAB}))
    assert not link.ok and link.reason == "[AI-CORE] on Mars Hab is unpowered or damaged"


async def test_a_destroyed_core_loses_comms():
    blocks = {HAB: [block("71", "Hab AI [AI-CORE]", HAB, working=False, functional=False)]}
    assert not (await check(handlers(blocks=blocks, signals=[signal(HAB)]))).ok


async def test_a_working_core_wins_over_a_broken_one_and_programmable_blocks_first():
    blocks = {HAB: [block("70", "Old [AI-CORE]", HAB, working=False),
                    block("72", "[AI-CORE] light", HAB, type="MyInteriorLight"),
                    block("71", "Hab AI [AI-CORE]", HAB)]}
    link = await check(handlers(blocks=blocks, signals=[signal(HAB)]))
    assert link.ok and link.core["id"] == "71"


async def test_no_tagged_block_loses_comms():
    link = await check(handlers(blocks={HAB: [block("71", "Hab AI", HAB)]}, signals=[signal(HAB)]))
    assert not link.ok and link.reason == "no block named [AI-CORE] on your grids"


async def test_a_core_on_an_enemy_grid_is_not_yours():
    grids = [grid(PIRATE, "Pirate Base", relation="enemy")]
    link = await check(handlers(grids=grids, blocks={PIRATE: [block("9", "[AI-CORE]", PIRATE)]},
                                signals=[signal(PIRATE)]))
    assert not link.ok


async def test_faction_grids_and_a_custom_tag():
    grids = [grid(HAB, "Mars Hab", relation="faction")]
    blocks = {HAB: [block("71", "Hab <JARVIS>", HAB)]}
    link = await check(handlers(grids=grids, blocks=blocks, signals=[signal(HAB)]), tag="<jarvis>")
    assert link.ok


async def test_no_game_means_no_link():
    def down(_):
        raise FakeGameError("no_session", "No world is loaded")

    link = await check({**handlers(), "grids.list": down})
    assert not link.ok and "No world is loaded" in link.reason


async def test_the_gate_shows_the_lost_banner_and_plays_static_while_held():
    shown, played, released = [], [], []

    class Banner:
        async def show(self, state):
            shown.append(state)

    async def static():
        played.append(True)

    async def release():
        released.append(True)

    async def lost_link(bridge, tag):
        return ai_core.Link(False, "out of antenna range of Mars Hab")

    gate = ai_core.AiCoreGate(None, banner=Banner(), static=static, check=lost_link)
    assert not (await gate.check()).ok and gate.last.reason.startswith("out of")
    await gate.lost(until=release())
    assert shown == ["lost"] and played == [True] and released == [True]


async def test_the_gate_without_a_speaker_only_shows_the_banner():
    shown = []

    class Banner:
        async def show(self, state):
            shown.append(state)

    await ai_core.AiCoreGate(None, banner=Banner()).lost()
    assert shown == ["lost"]


async def test_static_that_fails_to_play_still_shows_the_banner():
    shown, logged = [], []

    class Banner:
        async def show(self, state):
            shown.append(state)

    async def unplugged():
        raise OSError("Device unavailable")

    gate = ai_core.AiCoreGate(None, banner=Banner(), static=unplugged, log=logged.append)
    await gate.lost()
    assert shown == ["lost"] and logged == ["! Couldn't play the static: Device unavailable"]


async def test_a_failed_radio_lookup_does_not_hide_the_core_you_are_seated_on():
    blocks = {HAB: [block("71", "Hab AI [AI-CORE]", HAB)],
              ROVER: [block("81", "Rover [AI-CORE]", ROVER, type="MyTerminalBlock")]}

    def timeout(_):
        raise FakeGameError("timeout", "radio.signals timed out")

    seated = {"kind": "Cockpit", "gridId": ROVER, "gridName": "Rover"}
    link = await check({**handlers(blocks=blocks, controlled=seated), "radio.signals": timeout})
    assert link.ok and link.via == "seated" and link.core["id"] == "81"
    # with the radio working, the preferred (programmable) core still wins when it's reachable
    link = await check(handlers(blocks=blocks, controlled=seated, signals=[signal(HAB)]))
    assert link.ok and link.via == "antenna" and link.core["id"] == "71"
    # and without a seat, a failed radio lookup is still no link
    link = await check({**handlers(blocks=blocks), "radio.signals": timeout})
    assert not link.ok and "timed out" in link.reason


async def test_a_world_unload_during_the_radio_lookup_is_no_link_even_when_seated():
    blocks = {HAB: [block("71", "Hab AI [AI-CORE]", HAB)],
              ROVER: [block("81", "Rover [AI-CORE]", ROVER, type="MyTerminalBlock")]}

    def unloaded(_):
        raise FakeGameError("no_session", "No world is loaded")

    seated = {"kind": "Cockpit", "gridId": ROVER, "gridName": "Rover"}
    link = await check({**handlers(blocks=blocks, controlled=seated), "radio.signals": unloaded})
    assert not link.ok and "No world is loaded" in link.reason


async def test_a_radio_timeout_accepts_the_seat_only_after_revalidating_it():
    blocks = {HAB: [block("71", "Hab AI [AI-CORE]", HAB)],
              ROVER: [block("81", "Rover [AI-CORE]", ROVER, type="MyTerminalBlock")]}
    seated = {"kind": "Cockpit", "gridId": ROVER, "gridName": "Rover"}
    h = handlers(blocks=blocks, controlled=seated)
    contexts = iter([{"player": "Engineer", "controlled": seated}, {"player": "Engineer", "controlled": {"kind": "Character"}}])

    def timeout(_):
        raise FakeGameError("timeout", "radio.signals timed out")

    # the player left the seat while the radio lookup timed out
    link = await check({**h, "radio.signals": timeout, "player.context": lambda p: next(contexts)})
    assert not link.ok

    # the world unloaded after the radio timed out: the recheck fails, so no link
    calls = []

    def context_then_gone(p):
        calls.append(p)
        if len(calls) > 1:
            raise FakeGameError("no_session", "No world is loaded")
        return {"player": "Engineer", "controlled": seated}

    link = await check({**h, "radio.signals": timeout, "player.context": context_then_gone})
    assert not link.ok and "No world is loaded" in link.reason


async def test_a_radio_timeout_rejects_the_seat_after_undocking_from_the_core():
    # seated in the rover docked to the habitat; a preferred core elsewhere sends the check to the radio, and
    # the rover undocks while radio.signals times out
    outpost = grid(ARM, "Outpost")
    docked = [grid(HAB, "Mars Hab", docked="D"), grid(ROVER, "Rover", docked="D"), outpost]
    undocked = [grid(HAB, "Mars Hab"), grid(ROVER, "Rover"), outpost]
    listings = iter([docked, undocked])
    blocks = {ARM: [block("61", "Outpost AI [AI-CORE]", ARM)],
              HAB: [block("71", "Hab [AI-CORE]", HAB, type="MyTerminalBlock")]}
    seated = {"kind": "Cockpit", "gridId": ROVER, "gridName": "Rover"}
    h = handlers(grids=docked, blocks=blocks, controlled=seated)

    def timeout(_):
        raise FakeGameError("timeout", "radio.signals timed out")

    link = await check({**h, "radio.signals": timeout, "grids.list": lambda p: {"grids": next(listings)}})
    assert not link.ok
    # still docked on the recheck: the seat stands
    link = await check({**h, "radio.signals": timeout})
    assert link.ok and link.via == "seated" and link.core["id"] == "71"
