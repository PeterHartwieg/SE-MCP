"""Which grids and blocks a game write names, so the worker pool can check it against its locks (workers.py)."""

from __future__ import annotations

from typing import Any

# Params that name one block, one grid, or several blocks (see protocol.md).
BLOCK_KEYS = ("blockId", "fromBlockId", "toBlockId", "targetBlockId")
GRID_KEYS = ("gridId",)
BLOCK_LIST_KEYS = ("blockIds",)
# flight.set: {thruster id: fraction}, {gyro id: [pitch, yaw, roll]}.
BLOCK_MAP_KEYS = ("thrusters", "gyros")
# Writes that, given a `gridId`, set blocks of some kinds all over that ship's mechanical construct (see
# whole_grid_types): FlightService's thrustersOn / dampeners / release and DockingService's gear by grid.
WHOLE_GRID_METHODS = frozenset({"flight.set", "dock.gear"})
# blocks.list `type` filters for ship controllers (the blocks with dampeners): cockpits, seats and remote controls.
SHIP_CONTROLLERS = ("Cockpit", "RemoteControl")


def _id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    return text or None


def write_targets(params: dict[str, Any] | None) -> tuple[set[str], set[str]]:
    """(grid ids, block ids) a write's params name."""
    p = params or {}
    grids = {g for g in (_id(p.get(k)) for k in GRID_KEYS) if g}
    blocks = {b for b in (_id(p.get(k)) for k in BLOCK_KEYS) if b}
    for key in BLOCK_LIST_KEYS:
        value = p.get(key)
        if isinstance(value, list):
            blocks |= {b for b in map(_id, value) if b}
    for key in BLOCK_MAP_KEYS:
        value = p.get(key)
        if isinstance(value, dict):
            blocks |= {b for b in map(_id, value) if b}
    renames = p.get("renames")
    if isinstance(renames, list):
        blocks |= {b for b in (_id(r.get("blockId")) for r in renames if isinstance(r, dict)) if b}
    return grids, blocks


def whole_grid_types(method: str, params: dict[str, Any] | None) -> list[str]:
    """The block kinds (blocks.list `type`) a whole-ship write sets on the construct of its `gridId`: thrusters
    for thrustersOn, ship controllers for dampeners, thrusters and gyros for release, landing gear for dock.gear.
    Nothing for other writes, or without a gridId (then only the blocks it names are touched)."""
    p = params or {}
    if method not in WHOLE_GRID_METHODS or _id(p.get("gridId")) is None:
        return []
    if method == "dock.gear":
        return [] if _id(p.get("blockId")) else ["LandingGear"]
    kinds: list[str] = []
    if p.get("thrustersOn") is not None or p.get("release"):
        kinds.append("Thrust")
    if p.get("release"):
        kinds.append("Gyro")
    if p.get("dampeners") is not None:
        kinds.extend(SHIP_CONTROLLERS)
    return kinds
