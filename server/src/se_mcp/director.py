"""The director MCP server (se-mcp-director): scene-staging tools for whoever sets up a scene, e.g. a crash-landed
wreck for a recording. Out-of-world admin tools: paste blueprints, spawn items, wreck blocks, set battery charge,
switch blocks in bulk, move the player.

Kept apart from the companion on purpose. tools.create_server() (the companion, its workers, plain se-mcp) never
registers these tools, and there is no flag to add them there: they exist only on this server, started by its own
entry point. On top of that every director RPC uses the `director.` method prefix, which the companion's bridge
wrappers refuse (tools.CrewGuardBridge, tools.ReadonlyBridge), and this server refuses to start in an environment
the runner set up (director_logic.startup_refusal). In the game every director RPC but director.status needs
Creative mode or creative tools (Alt+F10)."""

from __future__ import annotations

import os
import sys
from typing import Any, Awaitable, Callable, NamedTuple

from mcp.server.mcpserver import MCPServer

from . import director_logic as logic
from . import resolve
from .bridge import Bridge
from .tools import CrewGuardBridge, ReadonlyBridge, _friendly_errors

SERVER_NAME = "space-engineers-director"
# Pastes read the blueprint and build every grid; the plugin gives up after 100 s of building.
PASTE_TIMEOUT = 180.0
WRECK_TIMEOUT = 60.0

INSTRUCTIONS = (
    "Director (scene-staging) tools for Space Engineers 1, for the person setting up a scene, not for an in-game "
    "character: paste blueprints, remove grids, spawn items, wreck blocks, set battery charge, switch blocks in bulk, "
    "teleport the player. They need Creative mode or creative tools (Alt+F10 > Creative tools); start with director_status, which "
    "also lists the local blueprints. Positions take 'x, y, z', a pasted GPS:... string or the name of one of the "
    "player's GPS entries. remove_grids takes exact names or ids. list_phantom_grids finds grids from broken pastes. "
    "Use the space-engineers server's list_grids, list_blocks and screenshot to look around."
)


class DirectorTool(NamedTuple):
    rpc: str
    writes: bool
    summary: str


# Every director tool and the RPC it uses. A test checks this matches what the server registers, so a director
# tool can't appear without being listed here (and these stay out of fair.TOOLS: they aren't in-world abilities).
DIRECTOR_TOOLS: dict[str, DirectorTool] = {
    "director_status": DirectorTool("director.status", False, "whether director tools are allowed; local blueprints"),
    "paste_blueprint": DirectorTool("director.paste", True, "spawn a local blueprint or a copy of a grid"),
    "list_phantom_grids": DirectorTool("director.phantoms", False, "find nearby grids without physics"),
    "remove_grids": DirectorTool("director.remove_grids", True, "preview or remove grids by exact name or id"),
    "spawn_items": DirectorTool("director.spawn_items", True, "add items to a block's inventory or the suit"),
    "wreck_blocks": DirectorTool("director.damage", True, "damage, deform or remove blocks for a wreck"),
    "set_battery_charge": DirectorTool("director.battery_charge", True, "set stored energy of batteries"),
    "set_blocks_enabled": DirectorTool("director.set_enabled", True, "bulk on/off of a ship's blocks"),
    "teleport_player": DirectorTool("director.teleport", True, "move the player's character"),
}


class DirectorRefused(RuntimeError):
    """The director server was asked to start where the companion runs."""


def create_director_server(bridge: Bridge | None = None) -> MCPServer:
    """The director's MCP server. Refuses (DirectorRefused) in a runner-started environment, or when handed one of
    the companion's guarded bridges."""
    reason = logic.startup_refusal(os.environ)
    if reason:
        raise DirectorRefused(reason)
    if isinstance(bridge, (CrewGuardBridge, ReadonlyBridge)):
        raise DirectorRefused("The director server takes a plain game bridge, not the companion's guarded one.")
    bridge = bridge or Bridge()
    server = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS)

    def tool(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        assert fn.__name__ in DIRECTOR_TOOLS, f"add {fn.__name__} to DIRECTOR_TOOLS"
        return server.tool(structured_output=False)(_friendly_errors(fn))

    async def grid_id(grid: str | None) -> str:
        if not grid or grid.strip().lower() in ("current", "this", "my ship", "this ship") or resolve._is_id(grid):
            return (await resolve.grid(bridge, grid))["id"]
        live = (await bridge.call("grids.list", {}))["grids"]
        phantoms = (await bridge.call("director.phantoms"))["grids"]
        return resolve._pick(grid, live + phantoms, "grid")["id"]

    @tool
    async def director_status() -> str:
        """Whether director tools work right now (they need Creative mode, or creative tools: Alt+F10 > Creative
        tools), the game mode, and the names of the local blueprints paste_blueprint can use."""
        return logic.status_text(await bridge.call("director.status"))

    @tool
    async def paste_blueprint(
        blueprint: str | None = None,
        grid: str | None = None,
        position: str | None = None,
        forward_m: float | None = None,
        right_m: float = 0,
        up_m: float = 0,
        yaw: float = 0,
        pitch: float = 0,
        roll: float = 0,
        align_to_gravity: bool = True,
        anchor: str = "auto",
        ground: bool | None = None,
        sink_m: float = 0,
        offset: str | None = None,
        static: bool = False,
        name: str | None = None,
    ) -> str:
        """Spawn a blueprint (or a copy of a grid) into the world for a scene, with all its subgrids (rotors,
        pistons, hinges stay connected). Owned by the player; new entity ids, so it never clashes with what exists.

        Source, one of: blueprint = a folder name under Blueprints\\local (director_status lists them; a unique
        part of the name is enough), or grid = a grid in the world to copy (name or id).
        Where: position = 'x, y, z', a 'GPS:name:x:y:z:' string or one of the player's GPS names. Otherwise it's
        placed relative to the player: forward_m ahead (default: just clear of the blueprint's size), right_m to
        the right (negative = left); up_m lifts it (metres, along gravity's up).
        ground: snap the point to the planet surface first (default: on for player-relative placement in gravity,
        off for an explicit position).
        Turn: by default the blueprint stands upright in local gravity, facing the way the player faces
        (align_to_gravity=False keeps the blueprint's own saved orientation). Then yaw (+ = turn right), pitch
        (+ = nose up), roll (+ = right side down), in degrees, e.g. pitch=-20, roll=35 for a crash.
        anchor: 'bottom' rests the lowest point on the position (default in gravity), 'center' centres it there
        (default in space). sink_m then pushes it down into the ground along gravity (metres); offset adds a world
        vector 'x, y, z' (metres).
        static=True makes the main grid a stationary grid with physics, suitable for a half-buried wreck.
        A dynamic grid inside terrain gets thrown out. name renames the main grid.
        Placement is not checked for collisions. Blocks from mods or DLC this game lacks are skipped (reported)."""
        source_grid = await grid_id(grid) if grid else None
        point = None
        if position:
            _, point = await logic.resolve_place(bridge, position)
        params = logic.paste_params(
            blueprint=blueprint, grid_id=source_grid, position=point, forward_m=forward_m, right_m=right_m,
            up_m=up_m, yaw=yaw, pitch=pitch, roll=roll, align_to_gravity=align_to_gravity, anchor=anchor,
            ground=ground, sink_m=sink_m, offset=logic.parse_vector("offset", offset), static=static, name=name)
        return logic.paste_text(await bridge.call("director.paste", params, timeout=PASTE_TIMEOUT))

    @tool
    async def list_phantom_grids(range_m: float | None = None) -> str:
        """List accessible world grids without physics, including broken blueprint pastes hidden by list_grids.
        Shows grid ids, names, block counts, positions and distances. range_m defaults to the plugin's range limit."""
        radius = logic.finite("range_m", range_m)
        if radius is not None and radius <= 0:
            return "range_m must be a positive distance in metres."
        return logic.phantoms_text(await bridge.call("director.phantoms", {"range": radius} if radius is not None else {}))

    @tool
    async def remove_grids(
        grids: list[str | int],
        include_subgrids: bool = False,
        dry_run: bool = True,
    ) -> str:
        """Remove whole accessible world grids with or without physics. Give grid ids or exact names.
        dry_run=True (default) previews all selected grids. Set dry_run=False to remove them.
        include_subgrids=True also follows mechanical connections, including saved links on broken pastes.
        Clipboard previews are protected.
        Get out of the seat and stop controlling any selected grid before removing it."""
        targets = [str(grid).strip() for grid in grids]
        if not targets or not all(targets):
            return "Give at least one grid id or exact name. Each entry must be non-empty."
        params = {"grids": targets, "includeSubgrids": include_subgrids, "dryRun": dry_run}
        return logic.remove_grids_text(await bridge.call("director.remove_grids", params))

    @tool
    async def spawn_items(
        items: list[dict[str, Any]] | str,
        block: str | None = None,
        grid: str | None = None,
        inventory: int | str | None = None,
        to_suit: bool = False,
        full_bottles: bool = True,
    ) -> str:
        """Add items out of thin air to a block's inventory (cargo container, refinery, assembler, connector, ...)
        or the player's suit (to_suit=True).

        items: a list of {type, subtype, amount} (type: Ore, Ingot, Component, AmmoMagazine, PhysicalGunObject,
        OxygenContainerObject, GasContainerObject, ConsumableItem, ...), or {item, amount} with a name, or text
        like '5000 iron ore, 500 steel plate, 2 welder'. Ore and ingots are in kg; everything else in units.
        block: the block's name or id (grid narrows the name search). inventory: index for blocks with several
        (0/'input', 1/'output' on refineries and assemblers); default the first that takes the item.
        Only what fits is added (volume, mass, what that inventory accepts); the rest is reported, never forced.
        Gas bottles come full unless full_bottles=False."""
        if to_suit == bool(block):
            return "Give block (a block with an inventory) or to_suit=True, one of them."
        parsed = logic.split_items(items) if isinstance(items, str) else list(items or [])
        known = None
        if logic.needs_lookup(parsed):  # names in words: resolve them against the game's own item list
            known = {(i["type"], i["subtype"]) for i in (await bridge.call("director.item_types"))["items"]}
        lines = logic.item_lines(parsed, known)
        params: dict[str, Any] = {"items": lines, "fullBottles": full_bottles}
        if to_suit:
            params["character"] = True
        else:
            params["blockId"] = (await resolve.block(bridge, block, grid))["id"]  # type: ignore[arg-type]
        index = logic.inventory_index(inventory)
        if index is not None:
            params["inventoryIndex"] = index
        return logic.items_text(await bridge.call("director.spawn_items", params))

    @tool
    async def wreck_blocks(
        grid: str | None = None,
        mode: str = "integrity",
        value: float | None = None,
        blocks: str | None = None,
        group: str | None = None,
        center: str | None = None,
        radius_m: float | None = None,
        type: str | None = None,
        count: int | None = None,
        fraction: float | None = None,
        seed: int | None = None,
        include_subgrids: bool = True,
        allow_remove: bool = False,
        allow_whole_grid: bool = False,
        allow_ai_core: bool = False,
        dry_run: bool = False,
        max_blocks: int = logic.MAX_WRECK_BLOCKS,
    ) -> str:
        """Damage, deform or remove blocks to make a wreck. Try dry_run=True first: it lists what would be hit.

        Which blocks (all filters combine): blocks = comma-separated exact block names, group = a block group;
        neither = every block of the ship (with subgrids unless include_subgrids=False). type narrows by block type,
        subtype or display name (e.g. 'Thrust', 'Light Armor Slope', 'Battery'), ignoring case, spaces, underscores
        and hyphens. 'LightArmor', 'HeavyArmor' and 'Armor' select armor families on both grid sizes.
        center ('x, y, z', GPS string or GPS name) + radius_m keeps blocks within that sphere. count or fraction
        (0-1) then picks at random; seed repeats a pick.
        Modes:
        - integrity: leave each block at value % integrity (0-100) through the normal damage path: components break
          as in a real hit, so repairs need new ones; below its functional level a block stops working. value 0
          removes the block only with allow_remove=True (else it's left barely standing).
          Armed warheads are skipped (any hit sets them off).
        - damage: value damage points per block through the normal path (block and world damage modifiers apply;
          light armor has ~100-200 integrity, heavy armor several thousand).
        - deform: bend the armor around each block like an impact (also damages it a little).
        - remove: delete the blocks.
        Safeguards: blocks named [AI-CORE] are left out unless allow_ai_core; hitting every block of a grid with a
        destructive mode needs allow_whole_grid; at most max_blocks (<= 2000) per call. Does nothing to damage
        modes if the world has destructible blocks off."""
        target = await grid_id(grid)
        point = None
        if center:
            _, point = await logic.resolve_place(bridge, center)
        params = logic.damage_params(
            grid_id=target, mode=mode, value=value, blocks=logic.names_list(blocks), group=group, center=point,
            radius_m=radius_m, count=count, fraction=fraction, seed=seed, block_type=type,
            include_subgrids=include_subgrids, allow_remove=allow_remove, allow_whole_grid=allow_whole_grid,
            allow_ai_core=allow_ai_core, dry_run=dry_run, max_blocks=max_blocks)
        return logic.damage_text(await bridge.call("director.damage", params, timeout=WRECK_TIMEOUT))

    @tool
    async def set_battery_charge(
        grid: str | None = None,
        batteries: str | None = None,
        group: str | None = None,
        percent: float | None = None,
        mwh: float | None = None,
    ) -> str:
        """Set how much energy batteries hold: named batteries (comma-separated exact names), a group, or every
        battery on the ship (and its subgrids). percent = 0-100 of each battery's capacity, or mwh = MWh per
        battery (clamped to its capacity; a large battery holds 3 MWh). Reports each battery before and after."""
        params = logic.battery_params(grid_id=await grid_id(grid), batteries=logic.names_list(batteries),
                                      group=group, percent=percent, mwh=mwh)
        return logic.battery_text(await bridge.call("director.battery_charge", params))

    @tool
    async def set_blocks_enabled(
        on: bool,
        grid: str | None = None,
        type: str | None = None,
        name_contains: str | None = None,
        group: str | None = None,
        include_subgrids: bool = True,
    ) -> str:
        """Switch many blocks on or off at once, e.g. power down a whole wreck. With no filter it switches every
        block with an on/off switch on the ship. type matches terminal block type, subtype or display name
        (e.g. 'Thrust', 'Interior Light', 'Reactor'), ignoring case, spaces, underscores and hyphens.
        name_contains and group also narrow the selection."""
        params: dict[str, Any] = {"gridId": await grid_id(grid), "enabled": on, "includeSubgrids": include_subgrids}
        for key, val in (("type", type), ("nameContains", name_contains), ("group", group)):
            if val:
                params[key] = val
        return logic.enabled_text(await bridge.call("director.set_enabled", params))

    @tool
    async def teleport_player(position: str, look_at: str | None = None, ground: bool = True) -> str:
        """Move the player's character (on foot) to a place: 'x, y, z', a GPS:... string or a GPS entry's name.
        It stands upright in local gravity, facing look_at (same forms) or the way it already faced. ground=True
        (default) puts it on the planet surface at that spot. Refused while seated: get out of the seat first."""
        name, point = await logic.resolve_place(bridge, position)
        params: dict[str, Any] = {"position": point, "ground": ground}
        if look_at:
            params["lookAt"] = (await logic.resolve_place(bridge, look_at))[1]
        return logic.teleport_text(await bridge.call("director.teleport", params), name)

    return server


def main() -> None:
    reason = logic.startup_refusal(os.environ)
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(2)
    create_director_server().run()


if __name__ == "__main__":
    main()
