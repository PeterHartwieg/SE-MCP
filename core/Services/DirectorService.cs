using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using Sandbox.Common.ObjectBuilders.Definitions;
using Sandbox.Definitions;
using Sandbox.ModAPI;
using VRage;
using VRage.Game;
using VRage.Game.ModAPI;
using VRage.ModAPI;
using VRage.ObjectBuilders;
using VRageMath;
using IngameItemType = VRage.Game.ModAPI.Ingame.MyItemType;

namespace SEMcp.Core.Services
{
    // Director (scene-staging) methods that ModAPI covers: spawning items, bulk on/off, moving the player.
    // Out-of-world tools for whoever stages a scene (the separate se-mcp-director MCP server), never the
    // companion's. Dispatcher.Dispatch refuses every director.* method outside Creative mode / creative tools.
    // The ones that need game internals (status, paste, damage, battery charge) are the host's DirectorMethods.
    internal sealed class DirectorService
    {
        private const int MaxItemLines = 50;
        private const int MaxListed = 60;

        private readonly Dispatcher dispatcher;
        private readonly Access access;

        public DirectorService(Dispatcher dispatcher, Access access)
        {
            this.dispatcher = dispatcher;
            this.access = access;
        }

        public void Register()
        {
            new DirectorGrids(dispatcher, access).Register();
            dispatcher.Register("director.item_types", _ => ItemTypes());
            dispatcher.Register("director.spawn_items", SpawnItems);
            dispatcher.Register("director.set_enabled", SetEnabled);
            dispatcher.Register("director.teleport", Teleport);
        }

        private void Log(string message) => dispatcher.Context.Log("director: " + message);

        // Every public physical item the game knows (vanilla, DLC and mods), for name resolution.
        private static object ItemTypes() => new
        {
            items = MyDefinitionManager.Static.GetPhysicalItemDefinitions()
                .Where(d => d.Public)
                .Select(d => new { type = Dto.ShortType(d.Id.TypeId.ToString()), subtype = d.Id.SubtypeName, name = d.DisplayNameText })
                .OrderBy(i => i.type).ThenBy(i => i.subtype)
                .ToList(),
        };

        // Items straight into a block's inventory or the player's suit, as creative spawning does. Only what fits
        // is added (volume, mass and the inventory's item constraints); the rest is reported, never forced in.
        private object SpawnItems(JsonObject p)
        {
            dispatcher.RequireWritable();
            IMyEntity owner;
            string ownerName;
            if (p.Bool("character", false))
            {
                owner = access.Player.Character
                    ?? throw new RpcException(ErrorKind.NotFound, "The player has no character (dead or spectating?)");
                ownerName = "your suit";
            }
            else
            {
                var block = access.Block(p.Id("blockId"));
                owner = block;
                ownerName = block.CustomName;
            }
            if (!owner.HasInventory || owner.InventoryCount == 0)
                throw new RpcException(ErrorKind.InvalidParams, $"'{ownerName}' has no inventory");

            int? index = null;
            if (p["inventoryIndex"] != null)
            {
                index = (int)p.Number("inventoryIndex", 0);
                if (index < 0 || index >= owner.InventoryCount)
                    throw new RpcException(ErrorKind.InvalidParams,
                        $"'{ownerName}' has inventories 0 to {owner.InventoryCount - 1} (e.g. a refinery: 0 input, 1 output)");
            }
            bool fullBottles = p.Bool("fullBottles", true);

            if (!(p["items"] is JsonArray list) || list.Count == 0)
                throw new RpcException(ErrorKind.InvalidParams, "items must be a non-empty list of {type, subtype, amount}");
            if (list.Count > MaxItemLines)
                throw new RpcException(ErrorKind.InvalidParams, $"At most {MaxItemLines} item lines per call");

            // Every line is checked before anything is added.
            var lines = new List<(MyPhysicalItemDefinition def, double amount)>();
            foreach (var node in list)
            {
                if (!(node is JsonObject item))
                    throw new RpcException(ErrorKind.InvalidParams, "Each item must be {type, subtype, amount}");
                var def = FindItem(item.String("type", required: true), item.String("subtype", required: true));
                double amount = item.Number("amount", 0);
                string what = $"{Dto.ShortType(def.Id.TypeId.ToString())}/{def.Id.SubtypeName}";
                if (!(amount > 0) || double.IsInfinity(amount) || amount > 1e9)
                    throw new RpcException(ErrorKind.InvalidParams, $"The amount of {what} must be more than 0 (and sane)");
                if (def.HasIntegralAmounts && amount != Math.Floor(amount))
                    throw new RpcException(ErrorKind.InvalidParams, $"{what} comes in whole units, not {amount}");
                lines.Add((def, amount));
            }

            var inventories = Dto.Inventories(owner).ToList();
            var results = new List<object>();
            foreach (var (def, amount) in lines)
            {
                var type = new IngameItemType(def.Id.TypeId, def.Id.SubtypeId);
                bool integral = def.HasIntegralAmounts;
                int chosen = index ?? Math.Max(0, inventories.FindIndex(inv => Accepts(inv, type, integral)));
                var inventory = inventories[chosen];
                double fits = AmountThatFits(inventory, type, amount, integral);
                // AddItems runs its own capacity check, which rounds differently from CanItemsBeAdded, and
                // refuses the whole amount if that doesn't fit; so size the add by it too.
                double? capacity = dispatcher.Context.ItemCapacity(inventory, def.Id);
                if (capacity != null)
                    fits = Math.Min(fits, integral ? Math.Floor(capacity.Value) : Math.Floor(capacity.Value * 100) / 100);
                // What was added is measured, not assumed: AddItems doesn't say whether it took the items.
                double before = (double)inventory.GetItemAmount(type);
                if (fits > 0)
                {
                    var ob = (MyObjectBuilder_PhysicalObject)MyObjectBuilderSerializer.CreateNewObject(def.Id);
                    if (fullBottles && ob is MyObjectBuilder_GasContainerObject bottle)
                        bottle.GasLevel = 1f;
                    inventory.AddItems((MyFixedPoint)fits, ob);
                }
                double added = Math.Max(0, (double)inventory.GetItemAmount(type) - before);
                string reason = null;
                if (added < amount)
                    reason = fits <= 0 && !Accepts(inventory, type, integral)
                        ? "this inventory doesn't take that item, or is full"
                        : fits > 0 && added <= 0 ? "the inventory refused it" : "not enough room";
                results.Add(new
                {
                    type = Dto.ShortType(def.Id.TypeId.ToString()),
                    subtype = def.Id.SubtypeName,
                    name = def.DisplayNameText,
                    inventory = chosen,
                    requested = amount,
                    added = Math.Round(added, 2),
                    notAdded = Math.Round(Math.Max(0, amount - added), 2),
                    reason,
                });
            }
            Log($"spawned items into {ownerName}: " + string.Join(", ", lines.Select(l => $"{l.amount} {l.def.Id.SubtypeName}")));
            return new
            {
                target = ownerName,
                targetId = Dto.Id(owner.EntityId),
                results,
                inventories = inventories.Select((inv, i) => new
                {
                    index = i,
                    volumeL = Dto.Liters(inv.CurrentVolume),
                    maxVolumeL = Dto.Liters(inv.MaxVolume),
                    fill = Dto.Percent((double)inv.CurrentVolume, (double)inv.MaxVolume),
                }).ToList(),
            };
        }

        // "Ingot" + "Iron", case-insensitive, including items hidden from the G menu.
        private static MyPhysicalItemDefinition FindItem(string type, string subtype)
        {
            string full = type.StartsWith("MyObjectBuilder_", StringComparison.Ordinal) ? type : "MyObjectBuilder_" + type;
            if (!MyObjectBuilderType.TryParse(full, out var obType))
                throw new RpcException(ErrorKind.InvalidParams,
                    $"Unknown item type '{type}' (Ore, Ingot, Component, AmmoMagazine, PhysicalGunObject, OxygenContainerObject, GasContainerObject, ConsumableItem, ...)");
            if (MyDefinitionManager.Static.TryGetPhysicalItemDefinition(new MyDefinitionId(obType, subtype), out var def))
                return def;
            return MyDefinitionManager.Static.GetPhysicalItemDefinitions()
                       .FirstOrDefault(d => d.Id.TypeId == obType && string.Equals(d.Id.SubtypeName, subtype, StringComparison.OrdinalIgnoreCase))
                   ?? throw new RpcException(ErrorKind.NotFound, $"No item {type}/{subtype} in this game (missing mod?)");
        }

        private static bool Accepts(IMyInventory inventory, IngameItemType type, bool integral) =>
            inventory.CanItemsBeAdded((MyFixedPoint)(integral ? 1.0 : 0.01), type);

        // The most of `wanted` the inventory takes (whole units for components, tools...; 0.01 kg for ore/ingots).
        private static double AmountThatFits(IMyInventory inventory, IngameItemType type, double wanted, bool integral)
        {
            if (inventory.CanItemsBeAdded((MyFixedPoint)wanted, type))
                return wanted;
            if (integral)
            {
                double lo = 0, hi = wanted; // lo fits, hi doesn't
                while (hi - lo > 1)
                {
                    double mid = Math.Floor((lo + hi) / 2);
                    if (inventory.CanItemsBeAdded((MyFixedPoint)mid, type)) lo = mid; else hi = mid;
                }
                return lo;
            }
            double low = 0, high = wanted;
            for (int i = 0; i < 50 && high - low > 0.005; i++)
            {
                double mid = (low + high) / 2;
                if (inventory.CanItemsBeAdded((MyFixedPoint)mid, type)) low = mid; else high = mid;
            }
            return Math.Floor(low * 100) / 100;
        }

        // Bulk on/off over a ship's functional blocks. Use BlockService for group and name selection.
        private object SetEnabled(JsonObject p)
        {
            dispatcher.RequireWritable();
            if (p["enabled"] == null)
                throw new RpcException(ErrorKind.InvalidParams, "Missing 'enabled' (true = on, false = off)");
            bool on = p.Bool("enabled", true);
            var grid = DirectorGrids.RequirePhysics(access, p.Id("gridId"));
            bool includeSubgrids = p.Bool("includeSubgrids", true);
            // A group can reach a ship docked by a connector (the terminal system shares groups across it); the
            // director switches only the chosen ship (and its subgrids, if included).
            var scope = new HashSet<IMyCubeGrid>(includeSubgrids ? Access.Construct(grid) : new List<IMyCubeGrid> { grid });
            foreach (var member in scope)
                DirectorGrids.RequirePhysics(member);
            string type = p.String("type");
            var blocks = BlockService.Select(grid, null, p.String("nameContains"), p.String("group"), includeSubgrids);
            blocks = blocks.Where(b => scope.Contains(b.CubeGrid)).ToList();
            if (type != null)
            {
                var matcher = new DirectorBlockType(type);
                blocks = blocks.Where(b => matcher.Matches(b.SlimBlock)).ToList();
            }
            var warnings = new List<string>();
            List<string> availableTypes = null;
            if (blocks.Count == 0)
            {
                warnings.Add($"No blocks matched on {Dto.GridName(grid)}.");
                if (type != null)
                    availableTypes = DirectorBlockType.Suggestions(scope
                        .SelectMany(g => g.GetFatBlocks<IMyTerminalBlock>()).Select(b => b.SlimBlock));
            }

            var changed = new List<string>();
            var skipped = new List<string>();
            int unchanged = 0, noSwitch = 0;
            foreach (var block in blocks)
            {
                if (!(block is IMyFunctionalBlock functional))
                {
                    noSwitch++;
                    continue;
                }
                if (!access.CanUse(block))
                {
                    skipped.Add($"{block.CustomName} (no access)");
                    continue;
                }
                if (functional.Enabled == on)
                {
                    unchanged++;
                    continue;
                }
                functional.Enabled = on;
                changed.Add(block.CustomName);
            }
            if (changed.Count > 0)
                Log($"turned {(on ? "on" : "off")} {changed.Count} blocks on {Dto.GridName(grid)}");
            return new
            {
                grid = Dto.GridName(grid),
                enabled = on,
                matched = blocks.Count,
                changed = changed.Count,
                changedNames = changed.Take(MaxListed).ToList(),
                unchanged,
                noSwitch,
                skipped = skipped.Take(MaxListed).ToList(),
                availableTypes,
                warnings,
            };
        }

        // Moves the player's character (on foot) to a point, standing upright in the local gravity and facing
        // lookAt (else the way it faced). Refused while seated: leaving a seat takes a frame, so get out first.
        private object Teleport(JsonObject p)
        {
            dispatcher.RequireWritable();
            var player = access.Player;
            var character = player.Character
                ?? throw new RpcException(ErrorKind.NotFound, "The player has no character (dead or spectating?)");
            var controlled = player.Controller?.ControlledEntity?.Entity;
            if (controlled != null && !(controlled is IMyCharacter))
                throw new RpcException(ErrorKind.InvalidParams, "The player is seated or controlling a block; get out first (F), then teleport");

            Vector3D target = Params.Vector(p["position"], "position");
            Vector3 gravity = MyAPIGateway.Physics.CalculateNaturalGravityAt(target, out _);
            bool inGravity = gravity.LengthSquared() > 1e-4f;
            Vector3D up = inGravity ? -Vector3D.Normalize((Vector3D)gravity) : character.WorldMatrix.Up;

            string surface = null;
            if (inGravity && p.Bool("ground", true))
            {
                var hit = dispatcher.Context.VoxelHit(target + up * 200, target - up * 2000);
                if (hit != null)
                {
                    target = hit.Item2 + up * 0.5;
                    surface = hit.Item1;
                }
            }

            Vector3D forward = p["lookAt"] != null ? Params.Vector(p["lookAt"], "lookAt") - target : character.WorldMatrix.Forward;
            forward -= up * Vector3D.Dot(forward, up);
            if (forward.LengthSquared() < 1e-6)
                forward = Vector3D.CalculatePerpendicularVector(up);
            forward.Normalize();

            Vector3D from = character.GetPosition();
            character.Teleport(MatrixD.CreateWorld(target, forward, up));
            if (character.Physics != null)
                character.Physics.LinearVelocity = Vector3.Zero;
            Log($"teleported the player {Vector3D.Distance(from, target):F0} m");
            return new
            {
                from = Dto.Vector(from),
                position = Dto.Vector(target),
                distance = Math.Round(Vector3D.Distance(from, target)),
                forward = SensingService.Vec(forward, 3),
                up = SensingService.Vec(up, 3),
                surface,
                gravityG = Math.Round(gravity.Length() / 9.81, 2),
            };
        }
    }
}
