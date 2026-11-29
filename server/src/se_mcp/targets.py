"""Which grids and blocks a game write names, so the worker pool can check it against its locks (workers.py)."""

from __future__ import annotations

from typing import Any

# Params that name one block, one grid, or several blocks (see protocol.md).
BLOCK_KEYS = ("blockId", "fromBlockId", "toBlockId", "targetBlockId")
GRID_KEYS = ("gridId",)
BLOCK_LIST_KEYS = ("blockIds",)
# flight.set: {thruster id: fraction}, {gyro id: [pitch, yaw, roll]}.
BLOCK_MAP_KEYS = ("thrusters", "gyros")
# Writes that, given a `gridId`, act on blocks all over that ship (flight.set: every thruster, gyro and ship
# controller; dock.gear: every landing gear), so they touch every locked block on it.
WHOLE_GRID_METHODS = frozenset({"flight.set", "dock.gear"})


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
