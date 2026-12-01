using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using Sandbox.Definitions;
using Sandbox.Game.Entities;
using Sandbox.Game.Entities.Cube;
using Sandbox.Game.Multiplayer;
using Sandbox.Game.World;
using Sandbox.ModAPI;
using SEMcp.Core;
using VRage.Game;
using VRage.Game.ModAPI;
using VRageMath;
using IngameBlockGroup = Sandbox.ModAPI.Ingame.IMyBlockGroup;
using IngameTerminalBlock = Sandbox.ModAPI.Ingame.IMyTerminalBlock;

namespace SEMcp.Host
{
    // Director (scene-staging) methods that need game internals: whether they're allowed at all (creative tools),
    // director.status, wrecking blocks and setting battery charge. director.paste is DirectorPaste (it runs across
    // several frames); the ModAPI-only ones are Core's DirectorService. Only the separate se-mcp-director MCP
    // server calls these; the companion's server refuses the whole director.* prefix before it reaches the game.
    internal static class DirectorMethods
    {
        public const int MaxBlocksPerCall = 2000;
        private const string AiCoreTag = "[AI-CORE]";
        private const int MaxListed = 60;
        // The least integrity mode leaves on a block it isn't allowed to remove (the game destroys at ~1/65535).
        private const float MinIntegrityLeft = 0.01f;

        public static void Register(Dispatcher dispatcher)
        {
            var access = new Access(dispatcher);
            dispatcher.Register(Dispatcher.DirectorStatus, p => Status(dispatcher));
            dispatcher.Register("director.damage", p => Damage(access, dispatcher, p));
            dispatcher.Register("director.battery_charge", p => BatteryCharge(access, dispatcher, p));
        }

        // CoreContext.DirectorRefusal: director tools are for staging scenes in a world where the player could do
        // the same by hand, i.e. Creative mode, or creative tools turned on (Alt+F10 > Creative tools, which
        // needs creative rights: always there in singleplayer, space master or above on a server). Game thread.
        public static RpcException Refusal()
        {
            var session = MySession.Static;
            if (session == null || !session.Ready)
                return new RpcException(ErrorKind.NoSession, "No world is loaded");
            if (!Sync.IsServer)
                return new RpcException(ErrorKind.FeatureDisabled,
                    "Director tools only work where this game runs the world (singleplayer, or hosting it), not as a multiplayer client");
            if (session.CreativeMode || session.CreativeToolsEnabled(Sync.MyId))
                return null;
            return new RpcException(ErrorKind.NotCreative,
                "Director tools need Creative mode or creative tools (Alt+F10 > Creative tools)");
        }

        // Not gated: says whether the other director methods would run, and why not.
        private static object Status(Dispatcher dispatcher)
        {
            dispatcher.RequireSession();
            var session = MySession.Static;
            var refusal = Refusal();
            return new
            {
                allowed = refusal == null,
                refusal = refusal == null ? null : new { kind = refusal.Kind, message = refusal.Message },
                gameMode = session.CreativeMode ? "Creative" : "Survival",
                creativeTools = session.CreativeToolsEnabled(Sync.MyId),
                creativeRights = session.HasCreativeRights,
                promoteLevel = session.GetUserPromoteLevel(Sync.MyId).ToString(),
                copyPaste = session.IsCopyPastingEnabled,
                isServer = Sync.IsServer,
                onlineMode = session.OnlineMode.ToString(),
                readOnly = dispatcher.Context.ReadOnly,
                destructibleBlocks = session.Settings.DestructibleBlocks,
                blueprints = DirectorPaste.LocalBlueprints(),
            };
        }

        // ---------------------------------------------------------------------------------------------- wrecking

        // Wrecks blocks for a scene. Selection: names and/or a group (else every block of the ship), narrowed by
        // type, a sphere (center + radius) and a random pick (count or fraction, seeded). Modes:
        // - integrity: damage each block down to value % of its full integrity through the normal damage path
        //   (components break as in a real hit, so welding it back needs new ones; below the block's functional
        //   ratio it stops working). Never removes a block unless value is 0 and allowRemove.
        // - damage: value damage points per block through the normal path (block and world damage modifiers apply).
        // - deform: the armor bend a destroyed neighbour makes (bones around the block), plus the damage it does.
        // - remove: deletes the blocks (creative remove).
        // Blocks named [AI-CORE] are left out unless allowAiCore; hitting every block of a grid needs allowWholeGrid.
        private static object Damage(Access access, Dispatcher dispatcher, JsonObject p)
        {
            bool dryRun = p.Bool("dryRun", false);
            if (!dryRun)
                dispatcher.RequireWritable();
            var grid = DirectorGrids.RequirePhysics(access, p.Id("gridId"));
            string mode = (p.String("mode") ?? "integrity").Trim().ToLowerInvariant();
            double value = p.Number("value", double.NaN);
            bool allowRemove = p.Bool("allowRemove", false);
            switch (mode)
            {
                case "integrity":
                    if (double.IsNaN(value) || value < 0 || value > 100)
                        throw new RpcException(ErrorKind.InvalidParams, "integrity mode needs value: the integrity to leave, 0-100 %");
                    break;
                case "damage":
                    if (double.IsNaN(value) || value <= 0)
                        throw new RpcException(ErrorKind.InvalidParams, "damage mode needs value: damage points per block, more than 0");
                    break;
                case "deform":
                case "remove":
                    break;
                default:
                    throw new RpcException(ErrorKind.InvalidParams, "mode must be integrity, damage, deform or remove");
            }
            int max = (int)Math.Min(p.Number("maxBlocks", MaxBlocksPerCall), MaxBlocksPerCall);
            if (max < 1)
                throw new RpcException(ErrorKind.InvalidParams, "maxBlocks must be at least 1");

            var grids = p.Bool("includeSubgrids", true) ? Access.Construct(grid) : new List<IMyCubeGrid> { grid };
            foreach (var member in grids)
                DirectorGrids.RequirePhysics(member);
            string type = p.String("type");
            var pool = SelectBlocks(grid, grids, type, p, out int? seed);

            var aiCore = pool.Where(IsAiCore).ToList();
            if (aiCore.Count > 0 && !p.Bool("allowAiCore", false))
                pool.RemoveAll(IsAiCore);
            else
                aiCore.Clear();

            if (pool.Count > max)
                throw new RpcException(ErrorKind.InvalidParams,
                    $"That selects {pool.Count} blocks; the limit is {max} per call. Narrow it (type, center + radius) or pick a random count or fraction.");

            bool removing = mode == "remove" || (mode == "integrity" && value <= 0 && allowRemove);
            bool destructive = removing || mode == "damage" || mode == "deform";
            if (destructive && !p.Bool("allowWholeGrid", false))
                foreach (var hit in pool.GroupBy(b => b.CubeGrid))
                {
                    int total = Access.BlockCount(hit.Key);
                    if (hit.Count() >= total)
                        throw new RpcException(ErrorKind.InvalidParams,
                            $"That hits every block of '{Dto.GridName(hit.Key)}' ({total}), which could delete the whole grid. Pass allowWholeGrid to do it anyway.");
                }

            var named = pool.Select(b => (b.FatBlock as Sandbox.ModAPI.IMyTerminalBlock)?.CustomName).Where(n => n != null).ToList();
            var byType = pool.GroupBy(DirectorBlockType.DisplayName)
                .OrderByDescending(g => g.Count()).Take(15)
                .Select(g => new { type = g.Key, count = g.Count() }).ToList();
            var warnings = new List<string>();
            List<string> availableTypes = null;
            if (pool.Count == 0)
            {
                warnings.Add($"No blocks matched on {Dto.GridName(grid)}.");
                if (type != null)
                    availableTypes = DirectorBlockType.Suggestions(AllBlocks(grids));
            }
            if (destructive || mode == "integrity")
                foreach (var g in pool.Select(b => b.CubeGrid).Distinct())
                    if (!((MyCubeGrid)g).BlocksDestructionEnabled && mode != "remove")
                        warnings.Add($"'{Dto.GridName(g)}' or the world has destructible blocks off: damage doesn't change it (remove still works)");

            // Any positive hit on an armed, working warhead detonates it (MyWarhead's IMyDestroyableObject.DoDamage
            // runs before the slim block's integrity is touched), which would blow up blocks outside the selection.
            // Integrity mode means "leave it standing", so those are left alone; damage mode still hits them.
            var armed = mode == "integrity" && !removing ? pool.Where(IsArmedWarhead).ToList() : new List<IMySlimBlock>();
            if (armed.Count > 0)
                warnings.Add($"Left {armed.Count} armed warhead(s) alone (any hit would detonate them; disarm first): "
                    + string.Join(", ", armed.Take(MaxListed).Select(b => ((Sandbox.ModAPI.IMyTerminalBlock)b.FatBlock).CustomName)));

            int removed = 0, damaged = 0, deformed = 0, unchanged = 0;
            if (!dryRun)
            {
                var raze = new List<IMySlimBlock>();
                foreach (var block in pool)
                {
                    var slim = (MySlimBlock)block;
                    switch (mode)
                    {
                        case "remove":
                            raze.Add(block);
                            break;
                        case "integrity":
                            if (value <= 0 && allowRemove)
                            {
                                raze.Add(block);
                                break;
                            }
                            if (armed.Contains(block))
                                break;
                            // At 0 without allowRemove: as low as it goes while still standing. Never below
                            // MinIntegrityLeft, so rounding can't make it lethal.
                            float target = (float)Math.Max(value / 100 * slim.MaxIntegrity, value <= 0 ? 1 : MinIntegrityLeft);
                            // DoDamage only queues nonlethal damage (AccumulatedDamage, applied by the grid later
                            // in the frame), so count what's already pending: a second call in the same frame
                            // (or a weapon hit) must not add up to a lethal total.
                            float standing = slim.Integrity - slim.AccumulatedDamage;
                            if (standing <= target)
                            {
                                unchanged++;
                                break;
                            }
                            float scale = DamageScale(slim);
                            if (scale <= 0)
                            {
                                unchanged++;
                                break;
                            }
                            block.DoDamage((standing - target) / scale, MyDamageType.Deformation, true);
                            damaged++;
                            break;
                        case "damage":
                            block.DoDamage((float)value, MyDamageType.Deformation, true);
                            damaged++;
                            break;
                        case "deform":
                            block.CubeGrid.ApplyDestructionDeformation(block);
                            deformed++;
                            break;
                    }
                }
                foreach (var group in raze.GroupBy(b => b.CubeGrid))
                {
                    group.Key.RazeBlocks(group.Select(b => b.Position).ToList());
                    removed += group.Count();
                }
                dispatcher.Context.Log($"director: {mode} on {pool.Count} blocks of {Dto.GridName(grid)}");
            }

            return new
            {
                grid = Dto.GridName(grid),
                mode,
                value = double.IsNaN(value) ? (double?)null : value,
                dryRun,
                selected = pool.Count,
                removed,
                damaged,
                deformed,
                unchanged,
                seed,
                byType,
                namedCount = named.Count,
                named = named.Take(MaxListed).ToList(),
                skippedAiCore = aiCore.Select(b => ((Sandbox.ModAPI.IMyTerminalBlock)b.FatBlock).CustomName).ToList(),
                availableTypes,
                warnings,
            };
        }

        private static List<IMySlimBlock> SelectBlocks(IMyCubeGrid grid, List<IMyCubeGrid> grids, string type, JsonObject p, out int? seed)
        {
            seed = null;
            var names = Strings(p["names"]);
            string groupName = p.String("group");
            List<IMySlimBlock> pool;
            if (names.Count > 0 || groupName != null)
            {
                var chosen = new HashSet<IMySlimBlock>();
                var terminals = grids.SelectMany(g => g.GetFatBlocks<Sandbox.ModAPI.IMyTerminalBlock>()).ToList();
                var missing = new List<string>();
                foreach (string name in names)
                {
                    var hits = terminals.Where(b => string.Equals(b.CustomName?.Trim(), name.Trim(), StringComparison.OrdinalIgnoreCase)).ToList();
                    if (hits.Count == 0)
                        missing.Add(name);
                    foreach (var b in hits)
                        chosen.Add(b.SlimBlock);
                }
                if (missing.Count > 0)
                    throw new RpcException(ErrorKind.NotFound,
                        $"No block named {string.Join(", ", missing.Select(m => $"'{m}'"))} on '{Dto.GridName(grid)}' (names must match exactly; see list_blocks)");
                if (groupName != null)
                    foreach (var b in GroupMembers(grid, grids, groupName))
                        chosen.Add(b.SlimBlock);
                pool = chosen.Where(b => b != null).ToList();
            }
            else
            {
                pool = AllBlocks(grids);
            }

            if (type != null)
                pool = pool.Where(new DirectorBlockType(type).Matches).ToList();

            if (p["center"] != null)
            {
                Vector3D center = Params.Vector(p["center"], "center");
                double radius = p.Number("radius", double.NaN);
                if (!(radius > 0))
                    throw new RpcException(ErrorKind.InvalidParams, "center needs radius (m) > 0");
                pool = pool.Where(b =>
                {
                    b.ComputeWorldCenter(out var at);
                    return Vector3D.Distance(at, center) <= radius;
                }).ToList();
            }

            double count = p.Number("count", double.NaN), fraction = p.Number("fraction", double.NaN);
            if (!double.IsNaN(count) || !double.IsNaN(fraction))
            {
                if (!double.IsNaN(count) && !double.IsNaN(fraction))
                    throw new RpcException(ErrorKind.InvalidParams, "Give count or fraction, not both");
                if (!double.IsNaN(count) && count < 0)
                    throw new RpcException(ErrorKind.InvalidParams, "count must be 0 or more");
                if (!double.IsNaN(fraction) && (fraction < 0 || fraction > 1))
                    throw new RpcException(ErrorKind.InvalidParams, "fraction must be between 0 and 1");
                seed = p["seed"] != null ? (int)p.Number("seed", 0) : new Random().Next(1, 1000000);
                // A stable order first, so the same seed picks the same blocks on the same grid.
                pool = pool.OrderBy(b => b.CubeGrid.EntityId).ThenBy(b => b.Position.X).ThenBy(b => b.Position.Y).ThenBy(b => b.Position.Z).ToList();
                var random = new Random(seed.Value);
                for (int i = pool.Count - 1; i > 0; i--)
                {
                    int j = random.Next(i + 1);
                    var swap = pool[i];
                    pool[i] = pool[j];
                    pool[j] = swap;
                }
                int take = !double.IsNaN(count) ? (int)Math.Min(count, pool.Count) : (int)Math.Round(fraction * pool.Count);
                pool = pool.Take(take).ToList();
            }
            return pool;
        }

        // How much integrity one raw damage point takes off this block now (what MySlimBlock.DoDamage multiplies by:
        // block and grid damage modifiers, the definition's multiplier and DamageRatio, which grows as the block is
        // less built). Lets integrity mode ask for exactly the damage that leaves the requested integrity.
        private static float DamageScale(MySlimBlock slim)
        {
            var grid = slim.CubeGrid;
            var root = Sandbox.Engine.Physics.MyGridPhysicalHierarchy.Static.GetRoot(grid) ?? grid;
            float gridModifier = Math.Min(grid.GridGeneralDamageModifier.Value, root.GridGeneralDamageModifier.Value);
            return slim.BlockGeneralDamageModifier * gridModifier * slim.BlockDefinition.GeneralDamageMultiplier * slim.DamageRatio;
        }

        private static bool IsArmedWarhead(IMySlimBlock block) =>
            block.FatBlock is IMyWarhead warhead && warhead.IsArmed && warhead.IsFunctional;

        private static bool IsAiCore(IMySlimBlock block) =>
            (block.FatBlock as Sandbox.ModAPI.IMyTerminalBlock)?.CustomName?.IndexOf(AiCoreTag, StringComparison.OrdinalIgnoreCase) >= 0;

        private static List<IMySlimBlock> AllBlocks(IEnumerable<IMyCubeGrid> grids)
        {
            var blocks = new List<IMySlimBlock>();
            foreach (var grid in grids)
                grid.GetBlocks(blocks);
            return blocks;
        }

        // A named group's members on the grids being worked on. The terminal system shares (and merges) groups
        // across ships docked by connectors, so members on a docked ship are left out: a director change stays on
        // the chosen ship (and its subgrids, if included).
        private static List<Sandbox.ModAPI.IMyTerminalBlock> GroupMembers(IMyCubeGrid grid, List<IMyCubeGrid> scope, string name)
        {
            var groups = new List<IngameBlockGroup>();
            MyAPIGateway.TerminalActionsHelper.GetTerminalSystemForGrid(grid)?.GetBlockGroups(groups);
            var group = groups.FirstOrDefault(g => string.Equals(g.Name, name, StringComparison.OrdinalIgnoreCase))
                ?? throw new RpcException(ErrorKind.NotFound, $"No block group '{name}' on '{Dto.GridName(grid)}'");
            var members = new List<IngameTerminalBlock>();
            group.GetBlocks(members);
            var grids = new HashSet<IMyCubeGrid>(scope);
            return members.OfType<Sandbox.ModAPI.IMyTerminalBlock>().Where(b => grids.Contains(b.CubeGrid)).ToList();
        }

        private static List<string> Strings(JsonNode node)
        {
            if (node == null)
                return new List<string>();
            if (node is JsonArray array)
                return array.Select(n => n?.GetValue<string>()).Where(s => !string.IsNullOrWhiteSpace(s)).ToList();
            throw new RpcException(ErrorKind.InvalidParams, "names must be a list of block names");
        }

        // ---------------------------------------------------------------------------------------------- batteries

        // Sets stored energy directly (what a creative world could do by waiting): named batteries, a group, or
        // every battery on the ship. percent of each battery's capacity, or mwh per battery (clamped to capacity).
        private static object BatteryCharge(Access access, Dispatcher dispatcher, JsonObject p)
        {
            dispatcher.RequireWritable();
            var grid = DirectorGrids.RequirePhysics(access, p.Id("gridId"));
            bool hasPercent = p["percent"] != null, hasMwh = p["mwh"] != null;
            if (hasPercent == hasMwh)
                throw new RpcException(ErrorKind.InvalidParams, "Give percent (0-100) or mwh (per battery), one of them");
            double percent = p.Number("percent", 0), mwh = p.Number("mwh", 0);
            if (hasPercent && (percent < 0 || percent > 100))
                throw new RpcException(ErrorKind.InvalidParams, "percent must be 0-100");
            if (hasMwh && mwh < 0)
                throw new RpcException(ErrorKind.InvalidParams, "mwh must be 0 or more");

            var grids = p.Bool("includeSubgrids", true) ? Access.Construct(grid) : new List<IMyCubeGrid> { grid };
            foreach (var member in grids)
                DirectorGrids.RequirePhysics(member);
            var all = grids.SelectMany(g => g.GetFatBlocks<Sandbox.ModAPI.IMyTerminalBlock>()).OfType<MyBatteryBlock>().ToList();
            var names = Strings(p["names"]);
            string groupName = p.String("group");
            var batteries = new List<MyBatteryBlock>();
            if (names.Count > 0 || groupName != null)
            {
                var missing = new List<string>();
                foreach (string name in names)
                {
                    var hits = all.Where(b => string.Equals(b.CustomName?.ToString().Trim(), name.Trim(), StringComparison.OrdinalIgnoreCase)).ToList();
                    if (hits.Count == 0)
                        missing.Add(name);
                    batteries.AddRange(hits);
                }
                if (missing.Count > 0)
                    throw new RpcException(ErrorKind.NotFound,
                        $"No battery named {string.Join(", ", missing.Select(m => $"'{m}'"))} on '{Dto.GridName(grid)}'");
                if (groupName != null)
                    batteries.AddRange(GroupMembers(grid, grids, groupName).OfType<MyBatteryBlock>());
                batteries = batteries.Distinct().ToList();
            }
            else
            {
                batteries = all;
            }
            if (batteries.Count == 0)
                throw new RpcException(ErrorKind.NotFound, $"No batteries matched on '{Dto.GridName(grid)}'");

            var results = new List<object>();
            var skipped = new List<string>();
            foreach (var battery in batteries)
            {
                var block = (Sandbox.ModAPI.IMyTerminalBlock)battery;
                if (!access.CanUse(block))
                {
                    skipped.Add($"{block.CustomName} (no access)");
                    continue;
                }
                float before = battery.CurrentStoredPower, capacity = battery.MaxStoredPower;
                float wanted = hasPercent ? (float)(percent / 100 * capacity) : (float)mwh;
                battery.CurrentStoredPower = Math.Min(wanted, capacity);
                float after = battery.CurrentStoredPower;
                results.Add(new
                {
                    id = Dto.Id(battery.EntityId),
                    name = block.CustomName,
                    beforeMWh = Math.Round(before, 3),
                    afterMWh = Math.Round(after, 3),
                    maxMWh = Math.Round(capacity, 3),
                    percent = Dto.Percent(after, capacity),
                    clamped = wanted > capacity,
                });
            }
            dispatcher.Context.Log($"director: set charge of {results.Count} batteries on {Dto.GridName(grid)}");
            return new { grid = Dto.GridName(grid), batteries = results, skipped };
        }
    }
}
