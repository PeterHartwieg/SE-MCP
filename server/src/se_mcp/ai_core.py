"""The AI's physical home: a powered block tagged [AI-CORE] on the player's grids, reached over the antenna network.

With `se-mcp-runner --require-ai-core`, the companion answers only while
1. a functional, powered block whose name contains the tag (a programmable block, preferably) is on a grid the
   player or their faction owns, and
2. the player is seated on that grid (or a ship docked to it), or their suit or ship hears one of that grid's
   antennas, directly or through relays (the same `radio.signals` the HUD shows).

Uses the existing bridge methods only: grids.list, blocks.list, player.context and radio.signals.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

from .bridge import Bridge, BridgeError

DEFAULT_TAG = "[AI-CORE]"
# Grids the core may live on: the player's own, or shared with their faction.
OWN_RELATIONS = ("owner", "faction")
# Signals that carry the core's link to the player.
LINK_KINDS = ("antenna", "laser")


@dataclass
class Link:
    ok: bool
    reason: str
    core: dict[str, Any] | None = None  # the tagged block (from blocks.list)
    grid: str | None = None  # the name of the grid it's on
    via: str | None = None  # "seated", "antenna" or "relay" when ok


def _is_programmable(block: dict[str, Any]) -> bool:
    return "programmable" in f"{block.get('type', '')} {block.get('displayType', '')}".lower()


async def find_core(bridge: Bridge, tag: str, grids: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every block whose name contains `tag` on these grids, best candidate first: working, then programmable."""
    tagged: list[dict[str, Any]] = []
    seen_constructs: set[str] = set()
    for grid in grids:
        construct = str(grid.get("constructId") or grid["id"])
        if construct in seen_constructs:
            continue  # blocks.list already covered this ship's subgrids
        seen_constructs.add(construct)
        listing = await bridge.call("blocks.list", {"gridId": grid["id"], "nameContains": tag, "includeSubgrids": True})
        tagged += [b for b in (listing or {}).get("blocks") or [] if tag.lower() in (b.get("name") or "").lower()]
    working = lambda b: bool(b.get("functional") and b.get("working"))  # noqa: E731
    return sorted(tagged, key=lambda b: (not working(b), not _is_programmable(b)))


async def check_link(bridge: Bridge, tag: str = DEFAULT_TAG) -> Link:
    """Whether the player can reach the AI core right now, and why not."""
    try:
        listing = await bridge.call("grids.list", {})
        grids = [g for g in (listing or {}).get("grids") or []
                 if g.get("accessible") and g.get("relation") in OWN_RELATIONS]
        tagged = await find_core(bridge, tag, grids)
        if not tagged:
            return Link(False, f"no block named {tag} on your grids")
        core = tagged[0]
        by_id = {str(g["id"]): g for g in grids}
        home = by_id.get(str(core.get("gridId")), {})
        grid_name = home.get("name") or "its grid"
        if not (core.get("functional") and core.get("working")):
            return Link(False, f"{tag} on {grid_name} is unpowered or damaged", core, grid_name)

        construct = str(home.get("constructId") or core.get("gridId"))
        docked = str(home.get("dockedGroupId") or construct)
        on_grid = {str(core.get("gridId"))} | {i for i, g in by_id.items() if str(g.get("constructId") or i) == construct}
        attached = on_grid | {i for i, g in by_id.items() if str(g.get("dockedGroupId") or i) == docked}

        context = await bridge.call("player.context", {})
        controlled = (context or {}).get("controlled") or {}
        if controlled.get("gridId") is not None and str(controlled["gridId"]) in attached:
            return Link(True, f"seated on {controlled.get('gridName') or grid_name}", core, grid_name, "seated")

        heard = await bridge.call("radio.signals", {})
        for signal in (heard or {}).get("signals") or []:
            if signal.get("kind") not in LINK_KINDS or str(signal.get("entityId")) not in on_grid:
                continue
            radius, distance = signal.get("radius"), signal.get("distance")
            if signal.get("direct") and radius and distance is not None and distance > radius:
                continue
            via = "antenna" if signal.get("direct") else "relay"
            return Link(True, f"{via} link to {grid_name}", core, grid_name, via)
        return Link(False, f"out of antenna range of {grid_name}", core, grid_name)
    except BridgeError as e:
        return Link(False, f"no link to the game ({e})")


class Banner(Protocol):
    async def show(self, state: str) -> None: ...


class AiCoreGate:
    """Checks the core link before each turn, and plays the lost-comms signal (red banner, dead-channel static)."""

    def __init__(self, bridge: Bridge, tag: str = DEFAULT_TAG, banner: Banner | None = None,
                 static: Callable[[], Awaitable[None]] | None = None,
                 check: Callable[[Bridge, str], Awaitable[Link]] = check_link):
        self.bridge, self.tag, self.banner, self.static = bridge, tag, banner, static
        self._check = check
        self.last: Link | None = None

    async def check(self) -> Link:
        self.last = await self._check(self.bridge, self.tag)
        return self.last

    async def lost(self, until: Awaitable[Any] | None = None) -> None:
        """Shows COMMS LOST and plays static (when there's a speaker), lasting at least until `until` is done."""
        if self.banner is not None:
            await self.banner.show("lost")
        waits: list[Awaitable[Any]] = []
        if self.static is not None:
            waits.append(self.static())
        if until is not None:
            waits.append(until)
        await asyncio.gather(*waits)
