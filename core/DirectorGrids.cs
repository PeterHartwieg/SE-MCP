using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;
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

        private static IMyCubeGrid Find(long id)
        {
            var entity = MyAPIGateway.Entities.GetEntityById(id);
            if (!IsLiveGrid(entity))
                throw new RpcException(ErrorKind.NotFound, $"No grid with id {id}");
            return (IMyCubeGrid)entity;
        }

        private static IEnumerable<IMyCubeGrid> AllGrids()
        {
            var entities = new HashSet<IMyEntity>();
            MyAPIGateway.Entities.GetEntities(entities, IsLiveGrid);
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
                    grid = Find(id);
                else
                {
                    namedCandidates = namedCandidates ?? AllGrids().Where(g => access.InRange(g) && access.CanUse(g)).ToList();
                    grid = FindByName(text, namedCandidates);
                }
                if (includeSubgrids)
                    grids.UnionWith(Access.Construct(grid));
                else
                    grids.Add(grid);
            }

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
