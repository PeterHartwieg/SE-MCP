"""Director (scene-staging) tools: kept apart from the companion, and their parameter building."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import pytest

from se_mcp import director_logic as logic
from se_mcp.bridge import Bridge, BridgeError
from se_mcp.director import DIRECTOR_TOOLS, SERVER_NAME, DirectorRefused, create_director_server, main
from se_mcp.fair import TOOLS as FAIR_TOOLS
from se_mcp.runner import ClaudeBrain, Conversation, CrewLink, mcp_config
from se_mcp.tools import CrewGuardBridge, ReadonlyBridge, create_server
from se_mcp.workers import WorkerBrain

from .fake_bridge import SHIP_ID, TOKEN, FakeGame, FakeGameError, default_handlers
from .test_tools import call_tool

RUNNER_ENV = ("SE_MCP_CREW_URL", "SE_MCP_CREW_TOKEN", "SE_MCP_CREW_ROLE", "SE_MCP_READONLY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """The director server refuses to start under the runner's variables; tests start from none of them."""
    for name in RUNNER_ENV:
        monkeypatch.delenv(name, raising=False)


async def tool_names(server) -> set[str]:
    return {t.name for t in await server.list_tools()}


def director(game: FakeGame):
    return create_director_server(Bridge(port=game.port, token=TOKEN))


# ---------------------------------------------------------------------------------------------------- separation


async def test_director_registry_matches_the_server():
    names = await tool_names(create_director_server(Bridge(port=1, token="x")))
    assert names == set(DIRECTOR_TOOLS), "list every director tool in DIRECTOR_TOOLS (and nothing else)"
    assert all(t.rpc.startswith("director.") for t in DIRECTOR_TOOLS.values())


async def test_companion_servers_never_expose_director_tools(tmp_path):
    bridge = Bridge(port=1, token="x")
    variants = {
        "default": create_server(bridge, readonly=False, crew=None),
        "readonly": create_server(bridge, readonly=True, crew=None),
        "crew": create_server(bridge, readonly=False, crew=("http://127.0.0.1:1", "t")),
        "readonly crew": create_server(bridge, readonly=True, crew=("http://127.0.0.1:1", "t")),
    }
    for label, server in variants.items():
        names = await tool_names(server)
        assert names.isdisjoint(DIRECTOR_TOOLS), f"{label}: director tools leaked into the companion's server"
    # Director tools aren't in-world abilities: no fair-play entries.
    assert set(FAIR_TOOLS).isdisjoint(DIRECTOR_TOOLS)


def test_companion_module_does_not_import_the_director():
    code = "import sys, se_mcp, se_mcp.tools, se_mcp.runner, se_mcp.workers, se_mcp.workers_mcp; " \
           "print([m for m in sys.modules if 'director' in m])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def _no_director(text: str) -> None:
    for needle in ("se_mcp.director", "se-mcp-director", SERVER_NAME, "mcp__director", "director."):
        assert needle not in text, needle


COMPANION_SERVERS = {"space-engineers": ["-m", "se_mcp"], "martin-crew": ["-m", "se_mcp.workers_mcp"],
                     "crew-report": ["-m", "se_mcp.workers_mcp"]}


def _only_companion_servers(text: str) -> None:
    _no_director(text)
    for name, server in json.loads(text)["mcpServers"].items():
        assert COMPANION_SERVERS.get(name) == server["args"], name


def test_runner_mcp_configs_never_reference_the_director(tmp_path):
    links = [None, CrewLink("http://127.0.0.1:4567", "secret", "main"), CrewLink("http://127.0.0.1:4567", "s", "worker")]
    for i, link in enumerate(links):
        for readonly in (False, True):
            _only_companion_servers(mcp_config(tmp_path / f"{i}-{readonly}", link, readonly).read_text())


def test_allowed_tools_never_include_a_director_server(tmp_path):
    brains = [
        ClaudeBrain("claude", tmp_path / "solo", Conversation(tmp_path / "c1.json")),
        ClaudeBrain("claude", tmp_path / "martin", Conversation(tmp_path / "c2.json"),
                    crew=CrewLink("http://127.0.0.1:1", "t")),
        WorkerBrain("claude", tmp_path / "w1", "system", None, None, CrewLink("http://127.0.0.1:1", "t", "worker"), False),
        WorkerBrain("claude", tmp_path / "w2", "system", None, None, CrewLink("http://127.0.0.1:1", "t", "worker"), True),
    ]
    for brain in brains:
        allowed = brain.allowed_tools()
        assert allowed[0] == "mcp__space-engineers"
        assert set(allowed) <= {"mcp__space-engineers", "mcp__martin-crew", "mcp__crew-report"}
        args = brain.cli_args(None, "rules")
        assert "--strict-mcp-config" in args
        assert set(args[args.index("--allowedTools") + 1].split(",")) <= {
            "mcp__space-engineers", "mcp__martin-crew", "mcp__crew-report"}
        _only_companion_servers(brain.config.read_text())


class RecordingBridge:
    def __init__(self):
        self.calls: list[str] = []

    async def call(self, method: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.calls.append(method)
        return {}


async def test_crew_guard_refuses_director_methods_without_asking_anyone():
    inner, posts = RecordingBridge(), []

    async def post(op: str, payload: dict[str, Any]) -> Any:
        posts.append(op)
        return {"result": {"ok": True}}

    guard = CrewGuardBridge(inner, "http://127.0.0.1:1", "t", post=post)  # type: ignore[arg-type]
    for method in ("director.status", "director.paste", "director.damage", "director.phantoms", "director.remove_grids",
                   "director.anything_new"):
        with pytest.raises(BridgeError) as error:
            await guard.call(method, {"gridId": SHIP_ID})
        assert error.value.kind == "director_only"
        assert "director" in str(error.value)
    assert inner.calls == [] and posts == []
    # Ordinary writes still go through the lock check.
    await guard.call("block.action", {"blockId": "1"})
    assert posts[0] == "check_write" and inner.calls == ["block.action"]


async def test_readonly_bridge_refuses_director_methods():
    inner = RecordingBridge()
    for method in ("director.status", "director.paste", "director.phantoms", "director.remove_grids"):
        with pytest.raises(BridgeError) as error:
            await ReadonlyBridge(inner).call(method)  # type: ignore[arg-type]
        assert error.value.kind == "read_only"
    assert inner.calls == []


@pytest.mark.parametrize("name,value", [("SE_MCP_CREW_URL", "http://127.0.0.1:9"), ("SE_MCP_CREW_TOKEN", "t"),
                                        ("SE_MCP_CREW_ROLE", "main"), ("SE_MCP_READONLY", "1")])
def test_director_refuses_to_start_under_the_runner(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    assert name in (logic.startup_refusal(os.environ) or "")
    with pytest.raises(DirectorRefused):
        create_director_server(Bridge(port=1, token="x"))
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code != 0
    assert "refuses to start" in capsys.readouterr().err


def test_director_entry_point_refuses_under_the_runner_in_a_real_process():
    env = {k: v for k, v in os.environ.items() if k not in RUNNER_ENV}
    env.update(SE_MCP_CREW_URL="http://127.0.0.1:9", SE_MCP_CREW_TOKEN="t")
    done = subprocess.run([sys.executable, "-m", "se_mcp.director"], env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert done.returncode == 2
    assert "refuses to start" in done.stderr


def test_director_refuses_the_companions_guarded_bridges():
    bridge = Bridge(port=1, token="x")
    for guarded in (ReadonlyBridge(bridge), CrewGuardBridge(bridge, "http://127.0.0.1:1", "t")):
        with pytest.raises(DirectorRefused):
            create_director_server(guarded)  # type: ignore[arg-type]


def test_startup_allows_a_clean_environment():
    assert logic.startup_refusal({}) is None
    assert logic.startup_refusal({"SE_MCP_READONLY": "  ", "PATH": "x"}) is None


# ----------------------------------------------------------------------------------------------------- the tools

GPS = [{"name": "Crash Site", "coords": [1000.0, 2000.0, -300.0], "distance": 50, "description": "", "showOnHud": True},
       {"name": "Base", "coords": [0.0, 0.0, 0.0], "distance": 5, "description": "", "showOnHud": True}]


def handlers_with(**extra):
    handlers = default_handlers()
    handlers["gps.list"] = lambda p: {"gps": GPS}
    handlers["director.phantoms"] = lambda p: {"range": 5000, "grids": []}
    handlers.update(extra)
    return handlers


PASTED = {
    "source": "SpaceX Starship S70", "sourceFile": "bp.sbcB5", "mainGridId": "9001", "mainGrid": "Starship",
    "isStatic": True, "grids": [
        {"id": "9001", "name": "Starship", "size": "large", "blocks": 1500, "isStatic": True, "hasPhysics": True},
        {"id": "9002", "name": "Flap", "size": "large", "blocks": 20, "isStatic": False, "hasPhysics": True},
    ],
    "blocks": 1520, "anchor": "bottom", "target": [1000.0, 2000.0, -300.0], "center": [1000.0, 2030.0, -300.0],
    "forward": [0.0, 0.0, -1.0], "up": [0.0, 1.0, 0.0], "gravityUp": [0.0, 1.0, 0.0], "surface": "Mars",
    "sizeM": [9.0, 60.0, 9.0], "warnings": ["Skipped 2 blocks from DLC you don't own: Hinge x2"],
}


async def paste(game: FakeGame, **arguments) -> tuple[str, dict[str, Any] | None]:
    result = await director(game).call_tool("paste_blueprint", arguments)  # not call_tool(): `name` is an argument
    text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
    sent = [p for m, p in game.calls if m == "director.paste"]
    return text, (sent[-1] if sent else None)


async def test_paste_at_a_gps_name_with_a_crash_attitude():
    async with FakeGame(handlers_with(**{"director.paste": lambda p: PASTED})) as game:
        text, sent = await paste(game, blueprint="SpaceX Starship S70", position="crash site", pitch=-20, roll=395,
                                 sink_m=4, static=True, name="Starship")
    assert sent == {"blueprint": "SpaceX Starship S70", "position": [1000.0, 2000.0, -300.0], "yaw": 0.0,
                    "pitch": -20.0, "roll": 35.0, "alignToGravity": True, "anchor": "auto", "sinkM": 4.0,
                    "static": True, "name": "Starship"}
    assert "Pasted SpaceX Starship S70 (bp.sbcB5) as 'Starship' (id 9001): 1520 blocks in 2 grids (1 subgrid)" in text
    assert "static (station)" in text and "snapped to the surface of Mars" in text
    assert "Warning: Skipped 2 blocks from DLC" in text


async def test_paste_reports_a_grid_without_physics_and_missing_definitions():
    reply = {**PASTED,
             "grids": [PASTED["grids"][0], {**PASTED["grids"][1], "hasPhysics": False}],
             "warnings": ["Skipped 18 blocks this game has no definition for (missing mod?): NeonTube x18",
                          "Grid 'Flap' (id 9002) has no physics. Use remove_grids to clean up this paste before retrying."]}
    async with FakeGame(handlers_with(**{"director.paste": lambda p: reply})) as game:
        text, _ = await paste(game, blueprint="SpaceX Starship S70", static=True)
    assert text.startswith("Paste incomplete")
    assert "Warning: Skipped 18 blocks this game has no definition for" in text
    assert "Warning: Grid 'Flap' (id 9002) has no physics" in text
    assert "remove_grids" in text


PHANTOM = {"id": "9002001", "name": "Flap", "blocks": 20, "hasPhysics": False,
           "position": {"x": 1.0, "y": 2.0, "z": 3.0}, "distance": 45}


async def test_list_phantom_grids_reports_position_distance_and_id():
    async with FakeGame(handlers_with(**{"director.phantoms": lambda p: {"range": 200, "grids": [PHANTOM]}})) as game:
        text = await call_tool(director(game), "list_phantom_grids", range_m=200)
    assert game.calls == [("director.phantoms", {"range": 200})]
    assert "within 200 m" in text
    assert "Flap (id 9002001)" in text and "20 blocks" in text
    assert "(1.00, 2.00, 3.00)" in text and "45 m away" in text


async def test_list_phantom_grids_empty_and_invalid_range():
    async with FakeGame(handlers_with()) as game:
        server = director(game)
        empty = await call_tool(server, "list_phantom_grids")
        invalid = await call_tool(server, "list_phantom_grids", range_m=0)
    assert empty == "No accessible grids without physics within 5,000 m."
    assert "positive distance" in invalid
    assert game.calls == [("director.phantoms", {})]


async def test_remove_grids_previews_by_default_and_passes_names_and_ids_to_game():
    connected = {**PHANTOM, "id": "9002002", "name": "Hinge top", "hasPhysics": True}

    def remove(p):
        return {"dryRun": p["dryRun"], "grids": [PHANTOM, connected]}

    async with FakeGame(handlers_with(**{"director.remove_grids": remove})) as game:
        server = director(game)
        preview = await call_tool(server, "remove_grids", grids=["Flap", 9002002])
        queued = await call_tool(server, "remove_grids", grids=["9002001"], include_subgrids=True, dry_run=False)
        empty = await call_tool(server, "remove_grids", grids=[" "])
    assert game.calls == [
        ("director.remove_grids", {"grids": ["Flap", "9002002"], "includeSubgrids": False, "dryRun": True}),
        ("director.remove_grids", {"grids": ["9002001"], "includeSubgrids": True, "dryRun": False}),
    ]
    assert preview.startswith("Dry run") and "Flap (id 9002001)" in preview and "no physics" in preview
    assert queued.startswith("Queued 2 grids for removal") and "Hinge top (id 9002002)" in queued
    assert "Give at least one grid" in empty


@pytest.mark.parametrize("kind,message", [
    ("invalid_params", "Get out of the seat before removing the grid"),
    ("access_denied", "Grid 'Flap' belongs to someone else"),
    ("out_of_range", "Grid 'Flap' is 7000 m away (max 5000 m)"),
    ("not_creative", "Director tools need Creative mode"),
    ("read_only", "The plugin is read-only"),
])
async def test_remove_grids_surfaces_game_refusals(kind, message):
    def refuse(_):
        raise FakeGameError(kind, message)

    async with FakeGame(handlers_with(**{"director.remove_grids": refuse})) as game:
        text = await call_tool(director(game), "remove_grids", grids=["9002001"], dry_run=False)
    assert text == f"Error ({kind}): {message}"


@pytest.mark.parametrize("tool_name,rpc,arguments", [
    ("wreck_blocks", "director.damage", {"mode": "deform"}),
    ("set_battery_charge", "director.battery_charge", {"percent": 50}),
    ("set_blocks_enabled", "director.set_enabled", {"on": False}),
])
@pytest.mark.parametrize("grid", ["Flap", PHANTOM["id"]])
async def test_director_block_tools_report_physicsless_grid(tool_name, rpc, arguments, grid):
    message = "Grid 'Flap' (id 9002001) has no physics (broken paste?). Use remove_grids and paste again."

    def refuse(p):
        assert p["gridId"] == PHANTOM["id"]
        raise FakeGameError("invalid_params", message)

    async with FakeGame(handlers_with(**{
        "director.phantoms": lambda p: {"range": 5000, "grids": [PHANTOM]}, rpc: refuse,
    })) as game:
        text = await call_tool(director(game), tool_name, grid=grid, **arguments)
    assert text == f"Error (invalid_params): {message}"


async def test_director_name_lookup_refuses_a_name_shared_by_a_phantom_and_a_live_grid():
    async with FakeGame(handlers_with(**{
        "director.phantoms": lambda p: {"range": 5000, "grids": [{**PHANTOM, "name": "Miner"}]},
    })) as game:
        text = await call_tool(director(game), "wreck_blocks", grid="Miner", mode="deform")
    assert "'Miner' matches 2 grids" in text
    assert SHIP_ID in text and PHANTOM["id"] in text
    assert not any(m == "director.damage" for m, _ in game.calls)


async def test_paste_takes_a_raw_gps_string_and_an_offset():
    async with FakeGame(handlers_with(**{"director.paste": lambda p: PASTED})) as game:
        _, sent = await paste(game, blueprint="Rover", position="GPS:Spot:10.5:-20:30:#FF75C9F1:", offset="0, -2, 1.5",
                              yaw=-90, ground=True, anchor="Center")
    assert sent["position"] == [10.5, -20.0, 30.0]
    assert sent["offset"] == [0.0, -2.0, 1.5]
    assert sent["yaw"] == -90.0 and sent["ground"] is True and sent["anchor"] == "center"
    assert not any(m == "gps.list" for m, _ in game.calls)


async def test_paste_relative_to_the_player_and_copying_a_grid():
    async with FakeGame(handlers_with(**{"director.paste": lambda p: PASTED})) as game:
        _, sent = await paste(game, grid="Miner", forward_m=80, right_m=-15, up_m=2, yaw=270)
    assert sent["gridId"] == SHIP_ID and "blueprint" not in sent
    assert sent["forwardM"] == 80 and sent["rightM"] == -15 and sent["upM"] == 2
    assert sent["yaw"] == -90.0 and "position" not in sent


@pytest.mark.parametrize("arguments,expected", [
    ({}, "Give either blueprint"),
    ({"blueprint": "A", "grid": "Miner"}, "not both"),
    ({"blueprint": "A", "position": "1, 2, 3", "forward_m": 10}, "position, or forward_m"),
    ({"blueprint": "A", "forward_m": -5}, "positive"),
    ({"blueprint": "A", "anchor": "top"}, "anchor must be"),
    ({"blueprint": "A", "offset": "up a bit"}, "offset must be three numbers"),
    ({"blueprint": "A", "position": "Nowhere"}, "No GPS entry matching 'Nowhere'"),
])
async def test_paste_argument_errors_never_reach_the_game(arguments, expected):
    async with FakeGame(handlers_with(**{"director.paste": lambda p: PASTED})) as game:
        text, sent = await paste(game, **arguments)
    assert expected in text
    assert sent is None


async def test_not_creative_is_reported_with_its_kind():
    def refuse(_):
        raise FakeGameError("not_creative", "Director tools need Creative mode or creative tools (Alt+F10 > Creative tools)")

    async with FakeGame(handlers_with(**{"director.paste": refuse, "director.damage": refuse})) as game:
        text, _ = await paste(game, blueprint="A")
        wreck = await call_tool(director(game), "wreck_blocks", grid="Miner", mode="remove", count=3)
    assert text == "Error (not_creative): Director tools need Creative mode or creative tools (Alt+F10 > Creative tools)"
    assert wreck.startswith("Error (not_creative):")


async def test_status_lists_blueprints_and_the_reason():
    status = {"allowed": False, "refusal": {"kind": "not_creative", "message": "Director tools need Creative mode"},
              "gameMode": "Survival", "creativeTools": False, "creativeRights": True, "promoteLevel": "Owner",
              "copyPaste": False, "isServer": True, "onlineMode": "OFFLINE", "readOnly": False,
              "destructibleBlocks": True, "blueprints": ["SpaceX Starship S70", "Rovers/Scout"]}
    async with FakeGame(handlers_with(**{"director.status": lambda p: status})) as game:
        text = await call_tool(director(game), "director_status")
    assert "NOT allowed (Director tools need Creative mode)" in text
    assert "Alt+F10" in text
    assert "Local blueprints (2): SpaceX Starship S70, Rovers/Scout" in text


ITEM_TYPES = {"items": [
    {"type": "Ore", "subtype": "Iron", "name": "Iron Ore"}, {"type": "Ingot", "subtype": "Iron", "name": "Iron Ingot"},
    {"type": "Ore", "subtype": "Ice", "name": "Ice"}, {"type": "Component", "subtype": "SteelPlate", "name": "Steel Plate"},
    {"type": "PhysicalGunObject", "subtype": "WelderItem", "name": "Welder"},
    {"type": "PhysicalGunObject", "subtype": "Welder4Item", "name": "Elite Welder"},
    {"type": "OxygenContainerObject", "subtype": "OxygenBottle", "name": "Oxygen Bottle"},
]}


def spawned(p: dict[str, Any]) -> dict[str, Any]:
    results = []
    for item in p["items"]:
        fits = min(item["amount"], 100)
        results.append({**item, "name": None, "inventory": p.get("inventoryIndex", 0), "requested": item["amount"],
                        "added": fits, "notAdded": item["amount"] - fits, "reason": "not enough room" if fits < item["amount"] else None})
    return {"target": "Cargo Main", "targetId": "15", "results": results,
            "inventories": [{"index": 0, "volumeL": 15000, "maxVolumeL": 15625, "fill": 96}]}


async def test_spawn_items_resolves_names_and_reports_what_did_not_fit():
    async with FakeGame(handlers_with(**{"director.item_types": lambda p: ITEM_TYPES,
                                         "director.spawn_items": spawned})) as game:
        text = await call_tool(director(game), "spawn_items", items="5000 iron ore, steel plates x 20; 1 welder, ice",
                               block="Cargo Main", grid="Miner")
    sent = next(p for m, p in game.calls if m == "director.spawn_items")
    assert sent["blockId"] == "15" and sent["fullBottles"] is True
    assert sent["items"] == [{"type": "Ore", "subtype": "Iron", "amount": 5000.0},
                             {"type": "Component", "subtype": "SteelPlate", "amount": 20.0},
                             {"type": "PhysicalGunObject", "subtype": "WelderItem", "amount": 1.0},
                             {"type": "Ore", "subtype": "Ice", "amount": 1.0}]
    assert "Iron Ore: 100 kg added (inventory 0), 4,900 kg did NOT fit (not enough room)" in text
    assert "Nothing was forced in" in text


async def test_spawn_items_with_exact_types_skips_the_lookup_and_targets_the_suit():
    async with FakeGame(handlers_with(**{"director.spawn_items": spawned})) as game:
        text = await call_tool(director(game), "spawn_items", to_suit=True,
                               items=[{"type": "OxygenContainerObject", "subtype": "OxygenBottle", "amount": 2}])
    assert not any(m == "director.item_types" for m, _ in game.calls)
    sent = next(p for m, p in game.calls if m == "director.spawn_items")
    assert sent["character"] is True and "blockId" not in sent
    assert "did NOT fit" not in text


async def test_spawn_items_into_a_refinery_output_and_ambiguous_names():
    async with FakeGame(handlers_with(**{"director.item_types": lambda p: ITEM_TYPES,
                                         "director.spawn_items": spawned})) as game:
        ok = await call_tool(director(game), "spawn_items", items=[{"item": "Ingot/Iron", "amount": 50}],
                             block="Basic Refinery", inventory="output")
        vague = await call_tool(director(game), "spawn_items", items="10 iron", block="Basic Refinery")
        neither = await call_tool(director(game), "spawn_items", items="10 ice")
    sent = [p for m, p in game.calls if m == "director.spawn_items"]
    assert len(sent) == 1 and sent[0]["inventoryIndex"] == 1
    assert sent[0]["items"] == [{"type": "Ingot", "subtype": "Iron", "amount": 50.0}]
    assert "could mean" in vague and "Iron Ore" in vague and "Iron Ingot" in vague
    assert neither.startswith("Give block")
    assert "Iron Ingot: 50 kg added (inventory 1)" in ok


def test_item_text_parsing():
    assert logic.split_items("500 kg of iron ore, welder: 2\n3x steel plate") == [
        {"item": "iron ore", "amount": 500.0}, {"item": "welder", "amount": 2.0}, {"item": "steel plate", "amount": 3.0}]
    with pytest.raises(logic.DirectorInputError):
        logic.item_lines([{"item": "ice", "amount": 0}], {("Ore", "Ice")})
    assert logic.inventory_index("input") == 0 and logic.inventory_index(2) == 2 and logic.inventory_index(None) is None
    with pytest.raises(logic.DirectorInputError):
        logic.inventory_index("left")


WRECKED = {"grid": "Miner", "mode": "integrity", "value": 30.0, "dryRun": False, "selected": 40, "removed": 0,
           "damaged": 38, "deformed": 0, "unchanged": 2, "seed": 77,
           "byType": [{"type": "Heavy Armor Block", "count": 30}, {"type": "Hydrogen Thruster", "count": 10}],
           "namedCount": 3, "named": ["Hydrogen Thruster", "Hydrogen Thruster 2", "Battery"],
           "skippedAiCore": ["[AI-CORE] Martin"], "warnings": []}


async def test_wreck_blocks_builds_the_selector():
    async with FakeGame(handlers_with(**{"director.damage": lambda p: WRECKED})) as game:
        text = await call_tool(director(game), "wreck_blocks", grid="Miner", value=30, center="Crash Site",
                               radius_m=25, fraction=0.4, seed=77, type="Armor", blocks="Hydrogen Thruster, Battery")
    sent = next(p for m, p in game.calls if m == "director.damage")
    assert sent == {"gridId": SHIP_ID, "mode": "integrity", "value": 30.0, "names": ["Hydrogen Thruster", "Battery"],
                    "center": [1000.0, 2000.0, -300.0], "radius": 25.0, "fraction": 0.4, "seed": 77, "type": "Armor",
                    "includeSubgrids": True, "allowRemove": False, "allowWholeGrid": False, "allowAiCore": False,
                    "dryRun": False, "maxBlocks": 2000}
    assert "Miner: integrity to 30% on 40 blocks." in text
    assert "38 damaged" in text and "seed 77" in text
    assert "[AI-CORE] Martin" in text and "Named blocks: Hydrogen Thruster" in text


async def test_wreck_dry_run_text():
    dry = {**WRECKED, "mode": "remove", "value": None, "dryRun": True, "damaged": 0, "unchanged": 0, "seed": None,
           "skippedAiCore": []}
    async with FakeGame(handlers_with(**{"director.damage": lambda p: dry})) as game:
        text = await call_tool(director(game), "wreck_blocks", mode="remove", count=40, dry_run=True)
    assert text.startswith("Dry run on Miner: 40 blocks would get removal.")
    assert "game frame" not in text
    assert next(p for m, p in game.calls if m == "director.damage")["count"] == 40


@pytest.mark.parametrize("mode,removed,damaged,deformed,queued", [
    ("remove", 40, 0, 0, False),
    ("integrity", 40, 0, 0, False),
    ("integrity", 0, 40, 0, True),
    ("damage", 0, 40, 0, True),
    ("deform", 0, 0, 40, False),
])
def test_wreck_timing_note_only_for_potentially_queued_damage(mode, removed, damaged, deformed, queued):
    text = logic.damage_text({**WRECKED, "mode": mode, "removed": removed, "damaged": damaged, "deformed": deformed})
    assert ("later in the game frame" in text) == queued
    assert "Damage lands on the next game frame" not in text


async def test_wreck_zero_match_warns_and_suggests_types():
    reply = {**WRECKED, "mode": "deform", "value": None, "selected": 0, "damaged": 0, "unchanged": 0,
             "seed": None, "byType": [], "namedCount": 0, "named": [], "skippedAiCore": [],
             "availableTypes": ["Light Armor Block", "Battery"]}
    async with FakeGame(handlers_with(**{"director.damage": lambda p: reply})) as game:
        text = await call_tool(director(game), "wreck_blocks", grid="Miner", mode="deform", type="Missing-Armor")
    assert text.startswith("Warning: No blocks matched on Miner.")
    assert "Light Armor Block, Battery" in text
    assert "deformation on 0 blocks" not in text


@pytest.mark.parametrize("arguments,expected", [
    ({"mode": "explode"}, "mode must be one of"),
    ({"mode": "integrity"}, "integrity mode needs value"),
    ({"mode": "integrity", "value": 150}, "integrity mode needs value"),
    ({"mode": "damage", "value": 0}, "damage mode needs value"),
    ({"mode": "remove", "value": 5}, "remove mode takes no value"),
    ({"mode": "deform", "radius_m": 5}, "needs both center and radius_m"),
    ({"mode": "deform", "center": "1,2,3", "radius_m": 0}, "radius_m must be more than 0"),
    ({"mode": "deform", "count": 3, "fraction": 0.5}, "count or fraction"),
    ({"mode": "deform", "fraction": 1.5}, "fraction is between 0 and 1"),
    ({"mode": "deform", "seed": 4}, "seed only applies"),
    ({"mode": "deform", "max_blocks": 5000}, "max_blocks is 1-2000"),
])
async def test_wreck_argument_errors(arguments, expected):
    async with FakeGame(handlers_with(**{"director.damage": lambda p: WRECKED})) as game:
        text = await call_tool(director(game), "wreck_blocks", **arguments)
    assert expected in text
    assert not any(m == "director.damage" for m, _ in game.calls)


async def test_battery_charge_percent_or_mwh():
    reply = {"grid": "Miner", "skipped": [], "batteries": [
        {"id": "11", "name": "Battery", "beforeMWh": 3.0, "afterMWh": 0.3, "maxMWh": 3.0, "percent": 10, "clamped": False}]}
    async with FakeGame(handlers_with(**{"director.battery_charge": lambda p: reply})) as game:
        text = await call_tool(director(game), "set_battery_charge", grid="Miner", batteries="Battery", percent=10)
        both = await call_tool(director(game), "set_battery_charge", percent=10, mwh=1)
        neither = await call_tool(director(game), "set_battery_charge")
        over = await call_tool(director(game), "set_battery_charge", percent=120)
        negative = await call_tool(director(game), "set_battery_charge", mwh=-1)
        mwh = await call_tool(director(game), "set_battery_charge", group="Power", mwh=1.5)
    sent = [p for m, p in game.calls if m == "director.battery_charge"]
    assert sent == [{"gridId": SHIP_ID, "percent": 10.0, "names": ["Battery"]},
                    {"gridId": SHIP_ID, "mwh": 1.5, "group": "Power"}]
    assert "- Battery: 3.00 -> 0.30 MWh of 3.00 (10%)" in text
    assert "one of them" in both and "one of them" in neither
    assert "percent is 0-100" in over and "can't be negative" in negative
    assert mwh.startswith("Battery charge on Miner")


async def test_set_blocks_enabled_and_teleport():
    switched = {"grid": "Miner", "enabled": False, "matched": 5, "changed": 3, "changedNames": ["A", "B", "C"],
                "unchanged": 1, "noSwitch": 1, "skipped": []}
    moved = {"from": {"x": 1, "y": 2, "z": 3}, "position": {"x": 1000, "y": 2000, "z": -300}, "distance": 2236,
             "forward": [1, 0, 0], "up": [0, 1, 0], "surface": "Mars", "gravityG": 0.38}
    async with FakeGame(handlers_with(**{"director.set_enabled": lambda p: switched,
                                         "director.teleport": lambda p: moved})) as game:
        off = await call_tool(director(game), "set_blocks_enabled", on=False, grid="Miner", type="Light")
        tp = await call_tool(director(game), "teleport_player", position="Crash Site", look_at="Base")
    calls = dict(game.calls)
    assert calls["director.set_enabled"] == {"gridId": SHIP_ID, "enabled": False, "includeSubgrids": True, "type": "Light"}
    assert calls["director.teleport"] == {"position": [1000.0, 2000.0, -300.0], "ground": True, "lookAt": [0.0, 0.0, 0.0]}
    assert off.startswith("Turned off 3 blocks on Miner: A, B, C.")
    assert "Teleported to Crash Site on Mars" in tp and "0.38 g" in tp


async def test_set_blocks_enabled_warns_when_no_type_matches():
    reply = {"grid": "Miner", "enabled": False, "matched": 0, "availableTypes": ["Battery", "Interior Light"],
             "warnings": ["No blocks matched on Miner."]}
    async with FakeGame(handlers_with(**{"director.set_enabled": lambda p: reply})) as game:
        text = await call_tool(director(game), "set_blocks_enabled", on=False, type="Missing-Type")
    assert text.startswith("Warning: No blocks matched on Miner.")
    assert "Battery, Interior Light" in text


def test_angles_fold_into_one_turn():
    assert logic.angle("yaw", 270) == -90
    assert logic.angle("yaw", -270) == 90
    assert logic.angle("yaw", 180) == 180 and logic.angle("yaw", -180) == 180
    assert logic.angle("yaw", 720) == 0 and logic.angle("yaw", None) == 0
    with pytest.raises(logic.DirectorInputError):
        logic.angle("yaw", float("inf"))
