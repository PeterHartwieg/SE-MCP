"""Logic for the director (scene-staging) tools in director.py: parameter checks, item and place parsing, and the
text each tool returns. Kept apart from the MCP wiring so it can be unit-tested without a game."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Mapping

from . import autopilot
from . import items as items_mod
from .bridge import Bridge
from .resolve import ResolveError

# Per-call cap on blocks director.damage touches (the plugin enforces the same, DirectorMethods.MaxBlocksPerCall).
MAX_WRECK_BLOCKS = 2000
WRECK_MODES = ("integrity", "damage", "deform", "remove")
ANCHORS = ("auto", "bottom", "center")
# Environment variables the runner sets for the sessions it starts (Martin and his workers, runner.mcp_config):
# with any of them set, the director server refuses to start.
RUNNER_ENV = ("SE_MCP_CREW_URL", "SE_MCP_CREW_TOKEN", "SE_MCP_CREW_ROLE", "SE_MCP_READONLY")


class DirectorInputError(ResolveError):
    """Bad tool arguments: returned to the model as plain text, like a failed name lookup."""


def startup_refusal(environ: Mapping[str, str]) -> str | None:
    """Why se-mcp-director must not start in this environment, or None. The runner starts Martin and every worker
    with the crew link (and read-only workers with SE_MCP_READONLY): if any of those is set, someone has wired the
    director server into a companion session."""
    present = [name for name in RUNNER_ENV if environ.get(name, "").strip()]
    if not present:
        return None
    return (f"se-mcp-director refuses to start: {', '.join(present)} {'is' if len(present) == 1 else 'are'} set, "
            "so this looks like a session started by se-mcp-runner (the in-game companion or one of its workers). "
            "Director tools are for whoever stages scenes, never for the companion. Run it from a separate MCP "
            "client entry without those variables.")


# ------------------------------------------------------------------------------------------------- numbers, places


def finite(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DirectorInputError(f"{name} must be a number, not {value!r}.") from None
    if not math.isfinite(number):
        raise DirectorInputError(f"{name} must be a finite number.")
    return number


def angle(name: str, value: float | None) -> float:
    """Degrees, folded into (-180, 180] so 270 and -90 mean the same turn."""
    number = finite(name, value) or 0.0
    folded = math.fmod(number, 360.0)
    if folded > 180:
        folded -= 360
    elif folded <= -180:
        folded += 360
    return 0.0 if folded == 0 else folded


def parse_vector(name: str, text: str | Iterable[float] | None) -> list[float] | None:
    """A vector given as "x, y, z" (or a list of three numbers)."""
    if text is None or text == "":
        return None
    if not isinstance(text, str):
        values = list(text)
        if len(values) != 3:
            raise DirectorInputError(f"{name} needs three numbers (x, y, z).")
        return [finite(name, v) for v in values]  # type: ignore[misc]
    parsed = autopilot.parse_coords(text)
    if parsed is None:
        raise DirectorInputError(f"{name} must be three numbers like '0, -5, 0', not {text!r}.")
    return [finite(name, v) for v in parsed[1]]  # type: ignore[misc]


async def resolve_place(bridge: Bridge, text: str) -> tuple[str, list[float]]:
    """A world point: "x, y, z", a pasted 'GPS:name:x:y:z:' string, or the name of one of the player's GPS entries."""
    if not text or not text.strip():
        raise DirectorInputError("Give a position: 'x, y, z', a GPS:... string or a GPS entry's name.")
    return await autopilot.resolve_target(bridge, text)


def paste_params(*, blueprint: str | None, grid_id: str | None, position: list[float] | None,
                 forward_m: float | None, right_m: float | None, up_m: float | None, yaw: float | None,
                 pitch: float | None, roll: float | None, align_to_gravity: bool, anchor: str, ground: bool | None,
                 sink_m: float | None, offset: list[float] | None, static: bool, name: str | None) -> dict[str, Any]:
    """The director.paste request. Exactly one source; a world position or offsets from the player, not both."""
    if bool(blueprint and blueprint.strip()) == bool(grid_id):
        raise DirectorInputError("Give either blueprint (a local blueprint folder name, see director_status) or grid "
                                 "(a grid in the world to copy), not both and not neither.")
    if position is not None and (forward_m is not None or right_m):
        raise DirectorInputError("Give position, or forward_m/right_m relative to you, not both.")
    anchor = (anchor or "auto").strip().lower()
    if anchor not in ANCHORS:
        raise DirectorInputError(f"anchor must be one of {', '.join(ANCHORS)}.")
    forward = finite("forward_m", forward_m)
    if forward is not None and forward < 0:
        raise DirectorInputError("forward_m is the distance ahead of you; use a positive number (turn to face the spot).")
    sink = finite("sink_m", sink_m) or 0.0
    params: dict[str, Any] = {
        "yaw": angle("yaw", yaw), "pitch": angle("pitch", pitch), "roll": angle("roll", roll),
        "alignToGravity": bool(align_to_gravity), "anchor": anchor, "sinkM": sink, "static": bool(static),
    }
    if blueprint and blueprint.strip():
        params["blueprint"] = blueprint.strip()
    else:
        params["gridId"] = grid_id
    if position is not None:
        params["position"] = position
    else:
        if forward is not None:
            params["forwardM"] = forward
        if right_m:
            params["rightM"] = finite("right_m", right_m)
    if up_m:
        params["upM"] = finite("up_m", up_m)
    if ground is not None:
        params["ground"] = bool(ground)
    if offset is not None:
        params["offset"] = offset
    if name and name.strip():
        params["name"] = name.strip()
    return params


def paste_text(r: dict[str, Any]) -> str:
    grids = r.get("grids") or []
    sub = len(grids) - 1
    where = ", ".join(f"{v:.1f}" for v in r.get("center") or [])
    outcome = "Paste incomplete for" if any(g.get("hasPhysics") is False for g in grids) else "Pasted"
    lines = [f"{outcome} {r.get('source')} ({r.get('sourceFile')}) as '{r.get('mainGrid')}' (id {r.get('mainGridId')}): "
             f"{r.get('blocks')} blocks" + (f" in {len(grids)} grids ({sub} subgrid{'s' if sub != 1 else ''})" if sub else "")
             + (", static (station)" if r.get("isStatic") else ", dynamic (ship)") + "."]
    size = r.get("sizeM")
    if size:
        lines.append(f"Size about {size[0]:.0f} x {size[1]:.0f} x {size[2]:.0f} m; centre at {where}.")
    anchor = "lowest point resting on" if r.get("anchor") == "bottom" else "centred on"
    target = ", ".join(f"{v:.1f}" for v in r.get("target") or [])
    surface = f" (snapped to the surface of {r['surface']})" if r.get("surface") else ""
    lines.append(f"Placed {anchor} {target}{surface}.")
    lines.append(f"Facing {fmt_vec(r.get('forward'))}, up {fmt_vec(r.get('up'))}"
                 + (f"; gravity up {fmt_vec(r.get('gravityUp'))}" if r.get("gravityUp") else "; no gravity there") + ".")
    if sub:
        lines.append("Grids: " + "; ".join(f"{g['name']} ({g['id']}, {g['blocks']} blocks)" for g in grids))
    for w in r.get("warnings") or []:
        lines.append(f"Warning: {w}")
    return "\n".join(lines)


def fmt_vec(v: Iterable[float] | None) -> str:
    return "(" + ", ".join(f"{x:.2f}" for x in (v or [])) + ")"


def grid_line(grid: dict[str, Any]) -> str:
    position = fmt_vec(grid["position"][axis] for axis in ("x", "y", "z"))
    physics = ", no physics" if not grid["hasPhysics"] else ""
    return (f"- {grid['name']} (id {grid['id']}), {grid['blocks']} blocks{physics}, "
            f"{grid['distance']:,.0f} m away at {position}")


def phantoms_text(r: dict[str, Any]) -> str:
    grids = r["grids"]
    radius = f"{r['range']:,.0f} m"
    if not grids:
        return f"No accessible grids without physics within {radius}."
    noun = "grid" if len(grids) == 1 else "grids"
    return "\n".join([f"Found {len(grids)} accessible {noun} without physics within {radius}."]
                     + [grid_line(grid) for grid in grids])


def remove_grids_text(r: dict[str, Any]) -> str:
    grids = r["grids"]
    targets = f"{len(grids)} grid{'s' if len(grids) != 1 else ''}"
    head = (f"Dry run would remove {targets}. Set dry_run=False to remove them."
            if r["dryRun"] else f"Queued {targets} for removal.")
    return "\n".join([head] + [grid_line(grid) for grid in grids])


# ------------------------------------------------------------------------------------------------------------ items

_AMOUNT_FIRST = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:x\b|×)?\s*(?:kg\b\s*(?:of\b)?)?\s*(.+?)\s*$", re.IGNORECASE)
_AMOUNT_LAST = re.compile(r"^\s*(.+?)\s*(?:[x×:=]\s*|\s)(\d+(?:\.\d+)?)\s*(?:kg)?\s*$", re.IGNORECASE)


def split_items(text: str) -> list[dict[str, Any]]:
    """'500 iron ingot, 20 steel plates; welder x 2' -> [{"item": "iron ingot", "amount": 500}, ...]."""
    lines = []
    for part in re.split(r"[,;\n]+", text):
        if not part.strip():
            continue
        m = _AMOUNT_FIRST.match(part)
        if m:
            lines.append({"item": m.group(2), "amount": float(m.group(1))})
            continue
        m = _AMOUNT_LAST.match(part)
        if m:
            lines.append({"item": m.group(1), "amount": float(m.group(2))})
            continue
        lines.append({"item": part.strip(), "amount": 1.0})
    if not lines:
        raise DirectorInputError("No items given. Example: '500 iron ingot, 20 steel plate'.")
    return lines


def needs_lookup(lines: list[dict[str, Any]]) -> bool:
    """Whether any line names an item in words rather than an exact type + subtype."""
    return any(not (line.get("type") and line.get("subtype")) for line in lines)


def pick_item(query: str, known: Iterable[tuple[str, str]]) -> tuple[str, str]:
    """One item type for a player's phrase: an exact 'Type/Subtype', an item whose display name is the phrase
    ('welder' -> Welder, not Elite Welder), else items.py's matching (which reports ambiguity)."""
    known = sorted(set(known))
    wanted = items_mod.words(query)
    exact = [(t, s) for t, s in known if items_mod.words(items_mod.display(t, s)) == wanted]
    if len(exact) == 1 and "/" not in query:
        return exact[0]
    return items_mod.resolve_one(query, known, "this game's items")


def item_lines(items: list[dict[str, Any]] | str, known: Iterable[tuple[str, str]] | None) -> list[dict[str, Any]]:
    """The director.spawn_items list: [{type, subtype, amount}]. Lines may give type + subtype, or a name
    ("item", "name", or "Type/Subtype" in either) resolved against `known` (the game's item types)."""
    lines = split_items(items) if isinstance(items, str) else list(items or [])
    if not lines:
        raise DirectorInputError("No items given.")
    if len(lines) > 50:
        raise DirectorInputError("At most 50 item lines per call.")
    out = []
    for line in lines:
        if not isinstance(line, dict):
            raise DirectorInputError(f"Each item is {{type, subtype, amount}} or {{item, amount}}, not {line!r}.")
        amount = finite("amount", line.get("amount", line.get("count", 1)))
        if amount is None or amount <= 0:
            raise DirectorInputError(f"The amount for {line} must be more than 0.")
        if line.get("type") and line.get("subtype"):
            out.append({"type": str(line["type"]).strip(), "subtype": str(line["subtype"]).strip(), "amount": amount})
            continue
        query = str(line.get("item") or line.get("name") or line.get("subtype") or "").strip()
        if not query:
            raise DirectorInputError(f"Item line {line} has no type/subtype or item name.")
        if known is None:
            raise DirectorInputError(f"'{query}' needs the game's item list to resolve.")
        type_, subtype = pick_item(query, known)
        out.append({"type": type_, "subtype": subtype, "amount": amount})
    return out


def inventory_index(value: int | str | None) -> int | None:
    """0/1, or 'input'/'output' for refineries and assemblers."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        word = value.strip().lower()
        if word in ("input", "in"):
            return 0
        if word in ("output", "out"):
            return 1
        if not word.isdigit():
            raise DirectorInputError("inventory is an index (0, 1, ...) or 'input' / 'output'.")
        value = int(word)
    if int(value) < 0:
        raise DirectorInputError("inventory index can't be negative.")
    return int(value)


def items_text(r: dict[str, Any]) -> str:
    lines = [f"Spawned into {r.get('target')}:"]
    short = []
    for item in r.get("results") or []:
        name = item.get("name") or items_mod.display(item["type"], item["subtype"])
        added = items_mod.amount_text(item["added"], item["type"])
        line = f"- {name}: {added} added (inventory {item.get('inventory')})"
        if item.get("notAdded", 0) > 0:
            line += f", {items_mod.amount_text(item['notAdded'], item['type'])} did NOT fit ({item.get('reason') or 'no room'})"
            short.append(name)
        lines.append(line)
    for inv in r.get("inventories") or []:
        lines.append(f"Inventory {inv['index']}: {inv['fill']:.0f}% full ({inv['volumeL']:,.0f} / {inv['maxVolumeL']:,.0f} L)")
    if short:
        lines.append("Not everything fit: " + ", ".join(short) + ". Nothing was forced in; pick a bigger container or "
                     "spawn the rest elsewhere.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------------- wrecking


def names_list(text: str | list[str] | None) -> list[str]:
    if not text:
        return []
    parts = text if isinstance(text, list) else re.split(r"[,;\n]+", text)
    return [p.strip() for p in parts if p and p.strip()]


def damage_params(*, grid_id: str, mode: str, value: float | None, blocks: list[str], group: str | None,
                  center: list[float] | None, radius_m: float | None, count: int | None, fraction: float | None,
                  seed: int | None, block_type: str | None, include_subgrids: bool, allow_remove: bool,
                  allow_whole_grid: bool, allow_ai_core: bool, dry_run: bool, max_blocks: int) -> dict[str, Any]:
    """The director.damage request, checked before anything is sent."""
    mode = (mode or "").strip().lower()
    if mode not in WRECK_MODES:
        raise DirectorInputError(f"mode must be one of {', '.join(WRECK_MODES)}.")
    value = finite("value", value)
    if mode == "integrity" and (value is None or not 0 <= value <= 100):
        raise DirectorInputError("integrity mode needs value: the integrity to leave each block at, 0-100 (%).")
    if mode == "damage" and (value is None or value <= 0):
        raise DirectorInputError("damage mode needs value: damage points per block (> 0).")
    if mode in ("deform", "remove") and value is not None:
        raise DirectorInputError(f"{mode} mode takes no value.")
    if (center is None) != (radius_m is None):
        raise DirectorInputError("A sphere needs both center and radius_m.")
    radius = finite("radius_m", radius_m)
    if radius is not None and radius <= 0:
        raise DirectorInputError("radius_m must be more than 0.")
    if count is not None and fraction is not None:
        raise DirectorInputError("Give count or fraction for a random pick, not both.")
    if count is not None and count < 0:
        raise DirectorInputError("count can't be negative.")
    fraction = finite("fraction", fraction)
    if fraction is not None and not 0 <= fraction <= 1:
        raise DirectorInputError("fraction is between 0 and 1 (0.25 = a quarter of the selected blocks).")
    if seed is not None and count is None and fraction is None:
        raise DirectorInputError("seed only applies to a random pick (count or fraction).")
    if not 1 <= max_blocks <= MAX_WRECK_BLOCKS:
        raise DirectorInputError(f"max_blocks is 1-{MAX_WRECK_BLOCKS}.")
    params: dict[str, Any] = {
        "gridId": grid_id, "mode": mode, "includeSubgrids": bool(include_subgrids), "allowRemove": bool(allow_remove),
        "allowWholeGrid": bool(allow_whole_grid), "allowAiCore": bool(allow_ai_core), "dryRun": bool(dry_run),
        "maxBlocks": int(max_blocks),
    }
    if value is not None:
        params["value"] = value
    if blocks:
        params["names"] = blocks
    if group:
        params["group"] = group.strip()
    if center is not None:
        params["center"] = center
        params["radius"] = radius
    if count is not None:
        params["count"] = int(count)
    if fraction is not None:
        params["fraction"] = fraction
    if seed is not None:
        params["seed"] = int(seed)
    if block_type:
        params["type"] = block_type.strip()
    return params


def no_matches(r: dict[str, Any]) -> list[str]:
    lines = [f"Warning: {w}" for w in r.get("warnings") or [f"No blocks matched on {r.get('grid')}."]]
    if r.get("availableTypes"):
        lines.append("Types present on the selected grids include " + ", ".join(r["availableTypes"]) + ".")
    return lines


def damage_text(r: dict[str, Any]) -> str:
    mode, value = r.get("mode"), r.get("value")
    what = {"integrity": f"integrity to {value:g}%" if value is not None else "integrity",
            "damage": f"{value:g} damage points each" if value is not None else "damage",
            "deform": "deformation", "remove": "removal"}.get(mode, mode)
    head = (f"Dry run on {r.get('grid')}: {r.get('selected')} blocks would get {what}." if r.get("dryRun")
            else f"{r.get('grid')}: {what} on {r.get('selected')} blocks.")
    selected = r.get("selected")
    lines = [head] if selected else no_matches(r)
    if not r.get("dryRun"):
        counts = [f"{r[k]} {label}" for k, label in (("damaged", "damaged"), ("deformed", "deformed"),
                                                      ("removed", "removed"), ("unchanged", "already at or below"))
                  if r.get(k)]
        if counts:
            lines.append("Result: " + ", ".join(counts) + ".")
        if r.get("damaged") and mode in ("damage", "integrity"):
            lines.append("The game can apply nonlethal damage later in the game frame.")
    if selected and r.get("seed") is not None:
        lines.append(f"Random pick with seed {r['seed']} (pass it again for the same blocks).")
    if r.get("byType"):
        lines.append("By type: " + ", ".join(f"{t['type']} x{t['count']}" for t in r["byType"]))
    named = r.get("named") or []
    if named:
        more = r.get("namedCount", len(named)) - len(named)
        lines.append("Named blocks: " + ", ".join(named) + (f" and {more} more" if more > 0 else ""))
    if r.get("skippedAiCore"):
        lines.append("Left alone ([AI-CORE], pass allow_ai_core to include): " + ", ".join(r["skippedAiCore"]))
    if selected:
        for w in r.get("warnings") or []:
            lines.append(f"Warning: {w}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------- batteries etc.


def battery_params(*, grid_id: str, batteries: list[str], group: str | None, percent: float | None,
                   mwh: float | None) -> dict[str, Any]:
    percent, mwh = finite("percent", percent), finite("mwh", mwh)
    if (percent is None) == (mwh is None):
        raise DirectorInputError("Give percent (0-100, of each battery's capacity) or mwh (per battery), one of them.")
    if percent is not None and not 0 <= percent <= 100:
        raise DirectorInputError("percent is 0-100.")
    if mwh is not None and mwh < 0:
        raise DirectorInputError("mwh can't be negative.")
    params: dict[str, Any] = {"gridId": grid_id}
    if percent is not None:
        params["percent"] = percent
    else:
        params["mwh"] = mwh
    if batteries:
        params["names"] = batteries
    if group:
        params["group"] = group.strip()
    return params


def battery_text(r: dict[str, Any]) -> str:
    rows = r.get("batteries") or []
    lines = [f"Battery charge on {r.get('grid')} ({len(rows)} batter{'y' if len(rows) == 1 else 'ies'}):"]
    for b in rows:
        clamp = " (clamped to capacity)" if b.get("clamped") else ""
        lines.append(f"- {b['name']}: {b['beforeMWh']:.2f} -> {b['afterMWh']:.2f} MWh of {b['maxMWh']:.2f} "
                     f"({b['percent']:.0f}%){clamp}")
    if r.get("skipped"):
        lines.append("Skipped: " + ", ".join(r["skipped"]))
    return "\n".join(lines)


def enabled_text(r: dict[str, Any]) -> str:
    state = "on" if r.get("enabled") else "off"
    if not r.get("matched"):
        return "\n".join(no_matches(r))
    names = r.get("changedNames") or []
    more = r.get("changed", 0) - len(names)
    lines = [f"Turned {state} {r.get('changed', 0)} blocks on {r.get('grid')}"
             + (": " + ", ".join(names) + (f" and {more} more" if more > 0 else "") if names else "") + "."]
    if r.get("unchanged"):
        lines.append(f"Already {state}: {r['unchanged']}.")
    if r.get("noSwitch"):
        lines.append(f"No on/off switch (cargo, armor-like terminal blocks): {r['noSwitch']}.")
    if r.get("skipped"):
        lines.append("Skipped: " + ", ".join(r["skipped"]))
    return "\n".join(lines)


def teleport_text(r: dict[str, Any], name: str) -> str:
    surface = f" on {r['surface']}" if r.get("surface") else ""
    return (f"Teleported to {name}{surface}: {', '.join(f'{v:.1f}' for v in (r['position']['x'], r['position']['y'], r['position']['z']))} "
            f"({r.get('distance', 0):,.0f} m from where you were), facing {fmt_vec(r.get('forward'))}"
            + (f", gravity {r['gravityG']:.2f} g" if r.get("gravityG") else ", no gravity") + ".")


def status_text(r: dict[str, Any]) -> str:
    allowed = r.get("allowed")
    lines = ["Director tools: " + ("ALLOWED" if allowed else
                                   f"NOT allowed ({(r.get('refusal') or {}).get('message', 'unknown reason')})")]
    lines.append(f"Game mode {r.get('gameMode')}, creative tools {'on' if r.get('creativeTools') else 'off'}, "
                 f"creative rights {'yes' if r.get('creativeRights') else 'no'} ({r.get('promoteLevel')}), "
                 f"{r.get('onlineMode')}, {'server' if r.get('isServer') else 'client'}"
                 + (", plugin read-only" if r.get("readOnly") else "")
                 + ("" if r.get("destructibleBlocks", True) else ", destructible blocks OFF (damage does nothing)") + ".")
    if not allowed and r.get("gameMode") != "Creative":
        lines.append("Turn on creative tools with Alt+F10 > Creative tools (or switch the world to Creative).")
    bps = r.get("blueprints") or []
    lines.append(f"Local blueprints ({len(bps)}): " + (", ".join(bps) if bps else "none"))
    return "\n".join(lines)
