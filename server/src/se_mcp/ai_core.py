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
# Bridge errors that mean the game itself is gone (world unloaded, plugin reloaded): never a seated link.
SESSION_LOST = ("no_session", "disconnected", "not_running", "auth")


@dataclass
class Link:
    ok: bool
    reason: str
    core: dict[str, Any] | None = None  # the tagged block (from blocks.list)
    grid: str | None = None  # the name of the grid it's on
    via: str | None = None  # "seated", "antenna" or "relay" when ok


class CommsLost(Exception):
    """Raised instead of asking the brain when the final link check before a turn fails."""

    def __init__(self, link: Link):
        super().__init__(link.reason)
        self.link = link


def _is_programmable(block: dict[str, Any]) -> bool:
    return "programmable" in f"{block.get('type', '')} {block.get('displayType', '')}".lower()


async def find_core(bridge: Bridge, tag: str, grids: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every block whose name contains `tag` on these grids, best candidate first: working, then programmable.
    Blocks on subgrids that aren't in `grids` (someone else's, docked or mechanically attached) are skipped."""
    eligible = {str(g["id"]) for g in grids}
    tagged: list[dict[str, Any]] = []
    seen_constructs: set[str] = set()
    for grid in grids:
        construct = str(grid.get("constructId") or grid["id"])
        if construct in seen_constructs:
            continue  # blocks.list already covered this ship's subgrids
        seen_constructs.add(construct)
        listing = await bridge.call("blocks.list", {"gridId": grid["id"], "nameContains": tag, "includeSubgrids": True})
        tagged += [b for b in (listing or {}).get("blocks") or []
                   if tag.lower() in (b.get("name") or "").lower() and str(b.get("gridId")) in eligible]
    return sorted(tagged, key=lambda b: (not _is_working(b), not _is_programmable(b)))


def _is_working(block: dict[str, Any]) -> bool:
    return bool(block.get("functional") and block.get("working"))


async def check_link(bridge: Bridge, tag: str = DEFAULT_TAG) -> Link:
    """Whether the player can reach the AI core right now, and why not. Of several working cores, the first one
    the player can reach wins (programmable blocks first)."""
    try:
        listing = await bridge.call("grids.list", {})
        grids = _own_grids(listing)
        tagged = await find_core(bridge, tag, grids)
        if not tagged:
            return Link(False, f"no block named {tag} on your grids")
        by_id = {str(g["id"]): g for g in grids}

        def grid_name(core: dict[str, Any]) -> str:
            return by_id.get(str(core.get("gridId")), {}).get("name") or "its grid"

        working = [b for b in tagged if _is_working(b)]
        if not working:
            core = tagged[0]
            return Link(False, f"{tag} on {grid_name(core)} is unpowered or damaged", core, grid_name(core))

        context = await bridge.call("player.context", {})
        controlled = (context or {}).get("controlled") or {}
        seat = str(controlled["gridId"]) if controlled.get("gridId") is not None else None
        def reach(core: dict[str, Any]) -> tuple[set[str], set[str]]:
            return _reach(core, by_id)

        def seated_link(core: dict[str, Any]) -> Link:
            name = grid_name(core)
            return Link(True, f"seated on {controlled.get('gridName') or name}", core, name, "seated")

        # Found before asking the radio, so a failed (optional) radio lookup can't hide the core under the seat.
        seated = next((c for c in working if seat is not None and seat in reach(c)[1]), None)
        heard: list[dict[str, Any]] | None = None
        for core in working:
            name = grid_name(core)
            on_grid, _ = reach(core)
            if core is seated:
                return seated_link(core)

            if heard is None:
                try:
                    heard = ((await bridge.call("radio.signals", {})) or {}).get("signals") or []
                except BridgeError as e:
                    if seated is None or e.kind in SESSION_LOST:
                        raise
                    # Only the radio failed (a timeout, say): accept the seat once the game confirms the player
                    # is still in it, still on or docked to the core's grid, and the core still works. Any error there is no link.
                    if await _still_seated(bridge, tag, seated, seat):
                        return seated_link(seated)
                    return Link(False, f"no link to the game ({e})")
            # radio.signals lists only what the game relays to the listener; `direct` comes from its receivers.
            for signal in heard:
                if signal.get("kind") in LINK_KINDS and str(signal.get("entityId")) in on_grid:
                    via = "antenna" if signal.get("direct") else "relay"
                    return Link(True, f"{via} link to {name}", core, name, via)
        core = working[0]
        return Link(False, f"out of antenna range of {grid_name(core)}", core, grid_name(core))
    except BridgeError as e:
        return Link(False, f"no link to the game ({e})")


def _own_grids(listing: Any) -> list[dict[str, Any]]:
    return [g for g in (listing or {}).get("grids") or []
            if g.get("accessible") and g.get("relation") in OWN_RELATIONS]


def _reach(core: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> tuple[set[str], set[str]]:
    """The core's own grids (a ship and its subgrids), and those plus anything docked to it."""
    home = by_id.get(str(core.get("gridId")), {})
    construct = str(home.get("constructId") or core.get("gridId"))
    docked = str(home.get("dockedGroupId") or construct)
    on_grid = {str(core.get("gridId"))} | {i for i, g in by_id.items()
                                           if str(g.get("constructId") or i) == construct}
    return on_grid, on_grid | {i for i, g in by_id.items() if str(g.get("dockedGroupId") or i) == docked}


async def _still_seated(bridge: Bridge, tag: str, core: dict[str, Any], seat: str | None) -> bool:
    """Whether the player is still on `seat`, that seat is still on or docked to `core`'s grid and `core` still
    works, all asked afresh (raises BridgeError)."""
    context = await bridge.call("player.context", {})
    controlled = (context or {}).get("controlled") or {}
    if controlled.get("gridId") is None or str(controlled["gridId"]) != seat:
        return False
    by_id = {str(g["id"]): g for g in _own_grids(await bridge.call("grids.list", {}))}
    home = by_id.get(str(core.get("gridId")))
    if home is None or seat not in _reach(core, by_id)[1]:
        return False
    return any(str(b.get("id")) == str(core.get("id")) and _is_working(b)
               for b in await find_core(bridge, tag, [home]))


class Banner(Protocol):
    async def show(self, state: str) -> None: ...


class AiCoreGate:
    """Checks the core link before each turn, and plays the lost-comms signal (red banner, dead-channel static)."""

    def __init__(self, bridge: Bridge, tag: str = DEFAULT_TAG, banner: Banner | None = None,
                 static: Callable[[], Awaitable[None]] | None = None,
                 check: Callable[[Bridge, str], Awaitable[Link]] = check_link,
                 log: Callable[[str], None] = print):
        self.bridge, self.tag, self.banner, self.static = bridge, tag, banner, static
        self._check = check
        self.log = log
        self.last: Link | None = None

    async def check(self) -> Link:
        self.last = await self._check(self.bridge, self.tag)
        return self.last

    async def _play_static(self) -> None:
        """Best effort: a missing or unplugged output device mustn't stop the turn (or the runner)."""
        assert self.static is not None
        try:
            await self.static()
        except Exception as e:
            self.log(f"! Couldn't play the static: {e}")

    async def lost(self, until: Awaitable[Any] | None = None) -> None:
        """Shows COMMS LOST and plays static (when there's a speaker), lasting at least until `until` is done."""
        if self.banner is not None:
            await self.banner.show("lost")
        waits: list[Awaitable[Any]] = []
        if self.static is not None:
            waits.append(self._play_static())
        if until is not None:
            waits.append(until)
        await asyncio.gather(*waits)
