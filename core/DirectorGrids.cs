using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;
using Sandbox.Common.ObjectBuilders;
using Sandbox.ModAPI;
using VRage.Game.ModAPI;
using VRage.ModAPI;

namespace SEMcp.Core
{
    // Director-only access to grids, including broken pastes hidden by the companion's grid tools.
    public sealed class DirectorGrids
    {
        private readonly Dispatcher dispatcher;
        private readonly Access access;

        internal DirectorGrids(Dispatcher dispatcher, Access access)
        {
            this.dispatcher = dispatcher;
            this.access = access;
        }

        internal void Register()
        {
            dispatcher.Register("director.phantoms", ListPhantoms);
            dispatcher.Register("director.remove_grids", Remove);
        }

        public static IMyCubeGrid RequirePhysics(Access access, long id)
        {
            var grid = Find(id);
            access.RequireGridAccess(grid);
            return RequirePhysics(grid);
        }

        public static IMyCubeGrid RequirePhysics(IMyCubeGrid grid)
        {
            if (grid.Physics == null)
                throw new RpcException(ErrorKind.InvalidParams,
                    $"Grid '{Dto.GridName(grid)}' (id {grid.EntityId}) has no physics (broken paste?). Use remove_grids and paste again.");
            return grid;
        }

        private static bool IsLiveGrid(IMyEntity entity) => entity is IMyCubeGrid && !entity.MarkedForClose && !entity.Closed;

        private bool IsWorldGrid(IMyEntity entity) => IsLiveGrid(entity) && !dispatcher.Context.IsGridPreview((IMyCubeGrid)entity);

        private static IMyCubeGrid Find(long id)
        {
            var entity = MyAPIGateway.Entities.GetEntityById(id);
            if (!IsLiveGrid(entity))
                throw new RpcException(ErrorKind.NotFound, $"No grid with id {id}");
            return (IMyCubeGrid)entity;
        }

        private IEnumerable<IMyCubeGrid> AllGrids()
        {
            var entities = new HashSet<IMyEntity>();
            MyAPIGateway.Entities.GetEntities(entities, IsWorldGrid);
            return entities.Cast<IMyCubeGrid>();
        }

        private object Summary(IMyCubeGrid grid) => new
        {
            id = Dto.Id(grid.EntityId),
            name = Dto.GridName(grid),
            blocks = Access.BlockCount(grid),
            position = Dto.Vector(grid.WorldAABB.Center),
            distance = Math.Round(access.Distance(grid)),
            hasPhysics = grid.Physics != null,
        };

        private object ListPhantoms(JsonObject p)
        {
            double requested = p.Number("range", dispatcher.Context.MaxRangeMeters);
            if (double.IsNaN(requested) || double.IsInfinity(requested) || requested <= 0)
                throw new RpcException(ErrorKind.InvalidParams, "range must be a positive distance in metres");
            double range = Math.Min(requested, dispatcher.Context.MaxRangeMeters);
            var grids = AllGrids().Where(g => g.Physics == null && access.Distance(g) <= range && access.CanUse(g))
                .OrderBy(access.Distance).ThenBy(g => g.EntityId).Select(Summary).ToList();
            return new { range, grids };
        }

        private object Remove(JsonObject p)
        {
            bool dryRun = p.Bool("dryRun", true);
            if (!dryRun)
                dispatcher.RequireWritable();
            if (!(p["grids"] is JsonArray targets) || targets.Count == 0)
                throw new RpcException(ErrorKind.InvalidParams, "Give at least one grid id or exact name in grids");
            bool includeSubgrids = p.Bool("includeSubgrids", false);

            var grids = new HashSet<IMyCubeGrid>();
            List<IMyCubeGrid> namedCandidates = null;
            foreach (var target in targets)
            {
                string text = target?.GetValueKind() == JsonValueKind.String ? target.GetValue<string>().Trim()
                    : target?.GetValueKind() == JsonValueKind.Number ? target.ToJsonString() : null;
                if (string.IsNullOrEmpty(text))
                    throw new RpcException(ErrorKind.InvalidParams, "Each entry in grids must be an entity id or exact grid name");
                IMyCubeGrid grid;
                if (long.TryParse(text, out long id))
                {
                    grid = Find(id);
                    if (dispatcher.Context.IsGridPreview(grid))
                        throw new RpcException(ErrorKind.InvalidParams, $"Grid {id} is a preview and cannot be removed");
                }
                else
                {
                    namedCandidates = namedCandidates ?? AllGrids().Where(g => access.InRange(g) && access.CanUse(g)).ToList();
                    grid = FindByName(text, namedCandidates);
                }
                grids.Add(grid);
            }
            if (includeSubgrids)
                grids = ExpandMechanical(grids);

            var player = access.Player;
            var character = player.Character;
            var controlledGrid = (player.Controller?.ControlledEntity?.Entity as IMyCubeBlock)?.CubeGrid;
            var characterGrid = character?.GetTopMostParent() as IMyCubeGrid;
            var ordered = grids.OrderBy(g => g.EntityId).ToList();
            foreach (var grid in ordered)
            {
                access.RequireGridAccess(grid);
                if (grid == controlledGrid || grid == characterGrid ||
                    (character != null && grid.GetFatBlocks<IMyCockpit>().Any(seat => seat.Pilot == character)))
                    throw new RpcException(ErrorKind.InvalidParams,
                        $"Get out of the seat and stop controlling '{Dto.GridName(grid)}' (id {grid.EntityId}) before removing it");
            }

            var results = ordered.Select(Summary).ToList();
            if (!dryRun)
            {
                // Close marks the grid for normal end-of-update deletion, including when it has no physics.
                foreach (var grid in ordered)
                {
                    grid.Close();
                    dispatcher.Context.Log($"director: queued removal of grid '{Dto.GridName(grid)}' (id {grid.EntityId})");
                }
            }
            return new { dryRun, grids = results };
        }

        private HashSet<IMyCubeGrid> ExpandMechanical(HashSet<IMyCubeGrid> roots)
        {
            var world = AllGrids().ToList();
            var savedLinks = SavedMechanicalLinks(world).ToLookup(link => link.From, link => link.To);
            var selected = new HashSet<IMyCubeGrid>();
            var pending = new Queue<IMyCubeGrid>(roots);
            while (pending.Count > 0)
            {
                var grid = pending.Dequeue();
                if (selected.Contains(grid))
                    continue;
                var group = grid.GetGridGroup(GridLinkTypeEnum.Mechanical)?.GetGrids(new List<IMyCubeGrid>());
                foreach (var member in (group ?? Enumerable.Empty<IMyCubeGrid>()).Prepend(grid))
                {
                    if (!IsWorldGrid(member) || !selected.Add(member))
                        continue;
                    foreach (var linked in savedLinks[member])
                        pending.Enqueue(linked);
                }
            }
            return selected;
        }

        private IEnumerable<(IMyCubeGrid From, IMyCubeGrid To)> SavedMechanicalLinks(List<IMyCubeGrid> world)
        {
            if (!world.Any(grid => grid.Physics == null))
                yield break;

            // A base can keep its saved top-block id even when attachment fails for lack of physics.
            // Include links in both directions so an explicit subgrid target can find its base and peers.
            foreach (var grid in world)
            foreach (var block in grid.GetFatBlocks<IMyMechanicalConnectionBlock>())
            {
                bool baseHasPhysics = grid.Physics != null;
                if (block.Closed || block.MarkedForClose || (baseHasPhysics && block.TopGrid?.Physics != null))
                    continue;
                if (!(block.SlimBlock?.GetObjectBuilder() is MyObjectBuilder_MechanicalConnectionBlock builder)
                    || !builder.TopBlockId.HasValue || builder.TopBlockId.Value == 0)
                    continue;
                if (!(MyAPIGateway.Entities.GetEntityById(builder.TopBlockId.Value) is IMyAttachableTopBlock top)
                    || top.Closed || top.MarkedForClose || (top.Base != null && top.Base != block))
                    continue;
                var topGrid = top.CubeGrid;
                if (!IsWorldGrid(topGrid) || topGrid == grid || (baseHasPhysics && topGrid.Physics != null))
                    continue;
                yield return (grid, topGrid);
                yield return (topGrid, grid);
            }
        }

        private static IMyCubeGrid FindByName(string name, List<IMyCubeGrid> candidates)
        {
            var matches = candidates.Where(g => string.Equals(Dto.GridName(g)?.Trim(), name, StringComparison.OrdinalIgnoreCase))
                .OrderBy(g => g.EntityId).ToList();
            if (matches.Count == 0)
                throw new RpcException(ErrorKind.NotFound, $"No accessible grid named '{name}' within range");
            if (matches.Count > 1)
                throw new RpcException(ErrorKind.Ambiguous,
                    $"Several grids are named '{name}'. Use an id: {string.Join(", ", matches.Take(10).Select(g => g.EntityId))}");
            return matches[0];
        }
    }
}
