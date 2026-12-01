using System;
using System.Collections.Generic;
using System.IO;
using System.Diagnostics;
using System.Linq;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Sandbox.Common.ObjectBuilders;
using Sandbox.Definitions;
using Sandbox.Game.Entities;
using Sandbox.Game.Multiplayer;
using Sandbox.Game.SessionComponents;
using Sandbox.Game.World;
using Sandbox.ModAPI;
using SEMcp.Core;
using VRage;
using VRage.Game;
using VRage.Game.ModAPI;
using VRage.Game.ObjectBuilders.Components;
using VRage.ModAPI;
using VRage.ObjectBuilders.Private;
using VRageMath;

namespace SEMcp.Host
{
    // director.paste: spawns a local blueprint (Blueprints\local\<name>) or a copy of a grid in the world (with its
    // rotor/piston/hinge subgrids), placed and turned for a scene. Runs over several frames, like the game's own
    // paste: the blueprint file is read off the game thread, the grids are built with the game's parallel entity
    // creation, and they're added to the world together once all are built (so mechanical links reconnect). If a
    // grid fails to build, the paste times out, the host stops or creative tools go off meanwhile, nothing is
    // added and the grids built so far are closed.
    // Placement isn't checked against terrain or other grids: a wreck can be half buried on purpose.
    internal static class DirectorPaste
    {
        private const double BuildTimeoutSeconds = 100;
        private const int MaxBlocks = 60000;
        private const string XmlFile = "bp.sbc";
        private const string ProtobufFile = "bp.sbcB5";

        private static string LocalRoot => Sandbox.Game.GUI.MyBlueprintUtils.BLUEPRINT_FOLDER_LOCAL;

        private sealed class Plan
        {
            public string Source;
            public string Folder;
            public string SourceFile;
            public List<MyObjectBuilder_CubeGrid> Grids;
            public readonly List<string> Warnings = new List<string>();
        }

        public static async Task<JsonNode> Run(JsonObject p, Dispatcher dispatcher, GameThreadQueue queue)
        {
            var plan = await queue.Run(() => Begin(p, dispatcher));
            if (plan.Folder != null)
                plan.Grids = await Task.Run(() => Load(plan));
            var job = await queue.Run(() => Place(p, dispatcher, plan));
            var built = job.Done.Task;
            if (await Task.WhenAny(built, Task.Delay(TimeSpan.FromSeconds(BuildTimeoutSeconds))) != built
                && Interlocked.CompareExchange(ref job.State, Expired, Open) == Open)
            {
                // A grid whose initialisation failed never calls back, so this is also how a failed build ends.
                // The job is now expired: the last callback, if it still comes, closes the grids instead of adding
                // them. The cleanup runs on the game thread whenever it gets there; the caller isn't kept waiting
                // for a stalled game.
                var timeout = new RpcException(ErrorKind.Timeout,
                    $"The game hadn't built all the pasted grids after {BuildTimeoutSeconds:0} s (one may have failed); nothing was added");
                built.ContinueWith(t => { _ = t.Exception; }, TaskContinuationOptions.OnlyOnFaulted);
                queue.Run(() => { Abandon(job, timeout); return true; })
                    .ContinueWith(t => { _ = t.Exception; }, TaskContinuationOptions.OnlyOnFaulted); // closed: AbortAll
                throw timeout;
            }
            // Built in time, or the last callback claimed the job first and is adding the grids.
            return await built;
        }

        private const int Open = 0, Committing = 1, Expired = 2;

        // A paste whose grids are being built. Touched on the game thread only (the build callbacks come through
        // MySandboxGame.Invoke).
        private sealed class Job
        {
            public readonly TaskCompletionSource<JsonNode> Done = new TaskCompletionSource<JsonNode>(TaskCreationOptions.RunContinuationsAsynchronously);
            public IMyEntity[] Built;   // initialised, not in the world yet
            public int Pending;         // grids still building
            public bool Over;           // added to the world, or abandoned
            public MySession Session;   // the world it was started in
            public long Deadline;       // Stopwatch timestamp after which the grids are no longer added
            public int State;           // Open, then Committing (last callback) or Expired (timeout), whichever is first
        }

        private static readonly HashSet<Job> Active = new HashSet<Job>();

        // Host stop (hot reload, unload), game thread: pastes still building are abandoned, their grids closed.
        public static void AbortAll()
        {
            foreach (var job in Active.ToList())
                Abandon(job, new RpcException(ErrorKind.NoSession, "The plugin host stopped before the pasted grids were built; nothing was added"));
        }

        private static void RefuseWhileStopping(Dispatcher dispatcher)
        {
            if (dispatcher.Stopping)
                throw new RpcException(ErrorKind.NoSession, "The plugin host is stopping; nothing was pasted");
        }

        // Game thread. Closes the grids built so far (registered with the game by id, never added to the world);
        // a grid still building is closed when its callback arrives.
        private static void Abandon(Job job, Exception error)
        {
            if (job.Over)
                return;
            job.Over = true;
            Active.Remove(job);
            foreach (var entity in job.Built)
                CloseQuietly(entity);
            job.Done.TrySetException(error);
        }

        private static void CloseQuietly(IMyEntity entity)
        {
            try
            {
                if (entity != null && !entity.MarkedForClose)
                    entity.Close();
            }
            catch (Exception)
            {
                // Already gone.
            }
        }

        // Folder names (relative to Blueprints\local, "/" between levels) that hold a blueprint, for director.status.
        public static List<string> LocalBlueprints(int limit = 300)
        {
            var result = new List<string>();
            try
            {
                if (Directory.Exists(LocalRoot))
                    Walk(LocalRoot, "", 0, result, limit);
            }
            catch (Exception)
            {
                // An unreadable folder just isn't listed.
            }
            return result;
        }

        private static void Walk(string directory, string prefix, int depth, List<string> result, int limit)
        {
            foreach (string sub in Directory.GetDirectories(directory).OrderBy(d => d, StringComparer.OrdinalIgnoreCase))
            {
                if (result.Count >= limit)
                    return;
                string name = prefix + Path.GetFileName(sub);
                if (File.Exists(Path.Combine(sub, XmlFile)) || File.Exists(Path.Combine(sub, ProtobufFile)))
                    result.Add(name);
                else if (depth < 2)
                    Walk(sub, name + "/", depth + 1, result, limit);
            }
        }

        // A blueprint folder under Blueprints\local, never outside it. A unique partial name is accepted too.
        private static string BlueprintFolder(string name)
        {
            string wanted = (name ?? "").Trim().Replace('\\', '/').Trim('/');
            if (wanted.Length == 0 || wanted.Contains(":") || wanted.Split('/').Any(part => part.Length == 0 || part == "." || part == "..")
                || wanted.IndexOfAny(Path.GetInvalidPathChars()) >= 0)
                throw new RpcException(ErrorKind.InvalidParams, "blueprint is a folder name under Blueprints\\local (see director_status)");
            string root = Path.GetFullPath(LocalRoot);
            string folder = Path.GetFullPath(Path.Combine(root, wanted.Replace('/', Path.DirectorySeparatorChar)));
            if (!folder.StartsWith(root.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new RpcException(ErrorKind.InvalidParams, "blueprint must be inside Blueprints\\local");
            if (Directory.Exists(folder) && (File.Exists(Path.Combine(folder, XmlFile)) || File.Exists(Path.Combine(folder, ProtobufFile))))
                return folder;

            var known = LocalBlueprints();
            var hits = known.Where(b => b.IndexOf(wanted, StringComparison.OrdinalIgnoreCase) >= 0).ToList();
            if (hits.Count == 1)
                return Path.Combine(root, hits[0].Replace('/', Path.DirectorySeparatorChar));
            if (hits.Count > 1)
                throw new RpcException(ErrorKind.Ambiguous, $"'{name}' matches several blueprints: {string.Join(", ", hits.Take(15))}");
            throw new RpcException(ErrorKind.NotFound,
                $"No local blueprint '{name}'. Local blueprints: {(known.Count == 0 ? "none" : string.Join(", ", known.Take(25)))}");
        }

        // Game thread: checks and the source. A grid in the world is copied now; a blueprint file is read later.
        private static Plan Begin(JsonObject p, Dispatcher dispatcher)
        {
            RefuseWhileStopping(dispatcher);
            dispatcher.RequireDirector();
            dispatcher.RequireWritable();
            var access = new Access(dispatcher);
            string blueprint = p.String("blueprint");
            bool copy = p["gridId"] != null;
            if ((blueprint != null) == copy)
                throw new RpcException(ErrorKind.InvalidParams, "Give blueprint (a local blueprint folder) or gridId (a grid to copy), one of them");
            Placement.Parse(p); // bad placement params fail before the file is read

            var plan = new Plan();
            if (blueprint != null)
            {
                plan.Folder = BlueprintFolder(blueprint);
                plan.Source = Path.GetFileName(plan.Folder);
            }
            else
            {
                var grid = DirectorGrids.RequirePhysics(access, p.Id("gridId"));
                plan.Source = Dto.GridName(grid);
                plan.SourceFile = "world";
                plan.Grids = Access.Construct(grid).Select(g => (MyObjectBuilder_CubeGrid)g.GetObjectBuilder(true)).ToList();
            }
            return plan;
        }

        // Background thread: the blueprint's grids, from bp.sbcB5 (protobuf, quick) if it loads, else bp.sbc (XML).
        // Read only: unlike the game's loader this never writes a missing bp.sbcB5.
        private static List<MyObjectBuilder_CubeGrid> Load(Plan plan)
        {
            string xml = Path.Combine(plan.Folder, XmlFile), protobuf = Path.Combine(plan.Folder, ProtobufFile);
            MyObjectBuilder_Definitions definitions = null;
            if (File.Exists(protobuf))
            {
                try
                {
                    if (MyObjectBuilderSerializerKeen.DeserializePB(protobuf, out definitions) && definitions?.ShipBlueprints != null)
                        plan.SourceFile = ProtobufFile;
                    else
                        definitions = null;
                }
                catch (Exception e)
                {
                    definitions = null;
                    plan.Warnings.Add($"{ProtobufFile} didn't load ({e.Message}); used {XmlFile}");
                }
            }
            if (definitions == null && File.Exists(xml))
            {
                if (!MyObjectBuilderSerializerKeen.DeserializeXML(xml, out definitions) || definitions?.ShipBlueprints == null)
                    throw new RpcException(ErrorKind.GameError, $"{plan.Source}: {XmlFile} isn't a ship blueprint the game can read");
                plan.SourceFile = XmlFile;
            }
            if (definitions == null)
                throw new RpcException(ErrorKind.GameError, $"{plan.Source}: neither {ProtobufFile} nor {XmlFile} could be read");
            var grids = definitions.ShipBlueprints.Where(b => b?.CubeGrids != null).SelectMany(b => b.CubeGrids).Where(g => g != null).ToList();
            if (grids.Count == 0)
                throw new RpcException(ErrorKind.InvalidParams, $"{plan.Source} has no grids");
            return grids;
        }

        // Game thread: filters what this game can't build, moves and turns the grids, gives them new entity ids,
        // and starts building them. The job's task completes (on the game thread) once they're in the world.
        private static Job Place(JsonObject p, Dispatcher dispatcher, Plan plan)
        {
            // The queue drain at host stop runs this after AbortAll's sweep could have seen it: start nothing then.
            RefuseWhileStopping(dispatcher);
            dispatcher.RequireDirector();
            dispatcher.RequireWritable();
            var access = new Access(dispatcher);
            var grids = plan.Grids;
            FilterBlocks(grids, plan.Warnings);
            if (grids.Count == 0)
                throw new RpcException(ErrorKind.InvalidParams, $"Nothing left to paste from {plan.Source}: none of its blocks exist in this game (mods or DLC?)");
            int blocks = grids.Sum(g => g.CubeBlocks.Count);
            if (blocks > MaxBlocks)
                throw new RpcException(ErrorKind.InvalidParams, $"{plan.Source} has {blocks} blocks; director paste takes at most {MaxBlocks}");

            var main = grids.OrderByDescending(g => g.CubeBlocks.Count).First();
            MatrixD mainBefore = Matrix(main);
            MatrixD toMain = MatrixD.Invert(mainBefore);
            var box = BoundingBoxD.CreateInvalid(); // every grid's blocks, in the main grid's frame
            foreach (var g in grids)
            {
                var local = LocalBox(g);
                if (!local.Valid)
                    continue;
                MatrixD m = Matrix(g) * toMain;
                for (int i = 0; i < 8; i++)
                    box.Include(Vector3D.Transform(local.GetCorner(i), m));
            }
            if (!box.Valid)
                box = new BoundingBoxD(Vector3D.Zero, Vector3D.Zero);

            var placement = Placement.Parse(p);
            var result = placement.Solve(access, box, mainBefore);
            foreach (var g in grids)
                PrepareGridBuilder(g, Matrix(g) * toMain * result.Main, g == main ? placement.Static : (bool?)null);
            if (!string.IsNullOrWhiteSpace(placement.Name))
                main.DisplayName = placement.Name.Trim();
            long identity = access.IdentityId;
            foreach (var g in grids)
                CleanForPaste(g);
            foreach (var block in grids.SelectMany(g => g.CubeBlocks))
                block.BuiltBy = identity;

            MyAPIGateway.Entities.RemapObjectBuilderCollection(grids);

            var job = new Job
            {
                Built = new IMyEntity[grids.Count],
                Pending = grids.Count,
                Session = MySession.Static,
                Deadline = Stopwatch.GetTimestamp() + (long)(BuildTimeoutSeconds * Stopwatch.Frequency),
            };
            Active.Add(job);
            void OneBuilt()
            {
                if (job.Over || --job.Pending != 0)
                    return;
                try
                {
                    // Frames have passed since the checks above: the host may be stopping, the world may have
                    // changed, or creative tools may be off now.
                    if (dispatcher.Stopping)
                        throw new RpcException(ErrorKind.NoSession, "The plugin host stopped before the pasted grids were built; nothing was added");
                    // The game may have stalled past the deadline with this callback and the timeout's abort both
                    // pending (Invoke callbacks run before the host queue drains): the caller has been, or is
                    // about to be, told nothing was added, so nothing is.
                    if (Stopwatch.GetTimestamp() > job.Deadline
                        || Interlocked.CompareExchange(ref job.State, Committing, Open) != Open)
                        throw new RpcException(ErrorKind.Timeout,
                            $"The game hadn't built all the pasted grids after {BuildTimeoutSeconds:0} s; nothing was added");
                    if (MySession.Static != job.Session)
                        throw new RpcException(ErrorKind.NoSession, "The world changed while the grids were being built; nothing was added");
                    dispatcher.RequireDirector();
                    dispatcher.RequireWritable();
                    var report = Rpc.ToNode(Finish(job.Built, grids, main, identity, plan, result, placement, dispatcher));
                    job.Over = true;
                    Active.Remove(job);
                    job.Done.TrySetResult(report);
                }
                catch (Exception e)
                {
                    Abandon(job, e);
                }
            }
            for (int i = 0; i < grids.Count; i++)
            {
                int index = i;
                var entity = MyAPIGateway.Entities.CreateFromObjectBuilderParallel(grids[i], false, e =>
                {
                    if (job.Over)
                    {
                        CloseQuietly(e); // abandoned meanwhile (timeout, host stop)
                        return;
                    }
                    job.Built[index] = e;
                    OneBuilt();
                });
                if (entity == null)
                {
                    plan.Warnings.Add($"Grid '{grids[i].DisplayName}' couldn't be created");
                    OneBuilt();
                }
            }
            return job;
        }

        internal static void PrepareGridBuilder(MyObjectBuilder_CubeGrid grid, MatrixD world, bool? staticOverride)
        {
            // MyGridClipboard enables physics on every pasted grid, including stations.
            grid.CreatePhysics = true;
            var pose = new MyPositionAndOrientation(world);
            var orientation = pose.Orientation;
            orientation.Normalize();
            pose.Orientation = orientation;
            grid.PositionAndOrientation = pose;
            grid.LinearVelocity = default;
            grid.AngularVelocity = default;
            // Keep the director's explicit main-grid override and the source's large subgrid modes.
            grid.IsStatic = staticOverride ?? (grid.GridSizeEnum == MyCubeSize.Large && grid.IsStatic);
        }

        // What the game's clipboard clears before a paste: per-block paste setup, anyone seated (a saved pilot is
        // spawned if that character isn't in the world), characters stored as a cockpit's children, cryo chamber
        // owners and landing gear locks (a copied gear would try to lock onto what it held). Rotor, piston and
        // hinge links are kept.
        private static void CleanForPaste(MyObjectBuilder_CubeGrid grid)
        {
            grid.SetupForGridPaste();
            foreach (var block in grid.CubeBlocks)
            {
                if (block is MyObjectBuilder_Cockpit cockpit)
                {
                    cockpit.ClearPilotAndAutopilot();
                    var components = cockpit.ComponentContainer?.Components;
                    if (components != null)
                        foreach (var component in components)
                            if (component.Component is MyObjectBuilder_HierarchyComponentBase hierarchy)
                                hierarchy.Children?.RemoveAll(child => child is MyObjectBuilder_Character);
                    (cockpit as MyObjectBuilder_CryoChamber)?.Clear();
                }
                else if (block is MyObjectBuilder_LandingGear gear)
                {
                    gear.IsLocked = false;
                    gear.MasterToSlave = null;
                    gear.AttachedEntityId = null;
                    gear.LockMode = SpaceEngineers.Game.ModAPI.Ingame.LandingGearMode.Unlocked;
                }
            }
        }

        // Game thread (the last build callback): adds the grids to the world together and reports them.
        private static object Finish(IMyEntity[] built, List<MyObjectBuilder_CubeGrid> grids, MyObjectBuilder_CubeGrid main,
            long identity, Plan plan, Placement.Solution solution, Placement placement, Dispatcher dispatcher)
        {
            var added = new List<IMyCubeGrid>();
            IMyCubeGrid mainGrid = null;
            for (int i = 0; i < built.Length; i++)
            {
                if (!(built[i] is IMyCubeGrid grid))
                    continue;
                MyAPIGateway.Entities.AddEntity(grid, true);
                grid.ChangeGridOwnership(identity, MyOwnershipShareModeEnum.Faction);
                added.Add(grid);
                if (grids[i] == main)
                    mainGrid = grid;
            }
            if (added.Count == 0)
                throw new RpcException(ErrorKind.GameError, $"None of {plan.Source}'s grids could be created");
            mainGrid = mainGrid ?? added[0];
            foreach (var grid in added.Where(g => g.Physics == null))
                plan.Warnings.Add($"Grid '{Dto.GridName(grid)}' (id {grid.EntityId}) has no physics. Use remove_grids to clean up this paste before retrying.");
            dispatcher.Context.Log($"director: pasted {plan.Source} as '{Dto.GridName(mainGrid)}' ({added.Count} grids)");

            var center = added.Aggregate(BoundingBoxD.CreateInvalid(), (b, g) => b.Include(g.WorldAABB)).Center;
            return new
            {
                source = plan.Source,
                sourceFile = plan.SourceFile,
                mainGridId = Dto.Id(mainGrid.EntityId),
                mainGrid = Dto.GridName(mainGrid),
                isStatic = mainGrid.IsStatic,
                grids = added.Select(g => new
                {
                    id = Dto.Id(g.EntityId),
                    name = Dto.GridName(g),
                    size = Dto.Size(g),
                    blocks = Access.BlockCount(g),
                    isStatic = g.IsStatic,
                    hasPhysics = g.Physics != null,
                }).ToList(),
                blocks = added.Sum(Access.BlockCount),
                anchor = solution.Anchor,
                target = Vec(solution.Target),
                center = Vec(center),
                forward = Vec(mainGrid.WorldMatrix.Forward, 3),
                up = Vec(mainGrid.WorldMatrix.Up, 3),
                gravityUp = solution.GravityUp == null ? null : Vec(solution.GravityUp.Value, 3),
                surface = solution.Surface,
                sizeM = Vec(solution.Size, 1),
                warnings = plan.Warnings,
            };
        }

        // Blocks whose definition is missing (an absent mod) or whose DLC the player doesn't own are left out,
        // as the game's own paste does; grids left empty are dropped.
        private static void FilterBlocks(List<MyObjectBuilder_CubeGrid> grids, List<string> warnings)
        {
            var dlc = MySession.Static.GetComponent<MySessionComponentDLC>();
            ulong me = Sync.MyId;
            var missing = new Dictionary<string, int>();
            var noDlc = new Dictionary<string, int>();
            void Count(Dictionary<string, int> into, string key) => into[key] = into.TryGetValue(key, out int n) ? n + 1 : 1;
            foreach (var grid in grids)
                grid.CubeBlocks.RemoveAll(block =>
                {
                    var id = new MyDefinitionId(block.TypeId, block.SubtypeId);
                    if (!MyDefinitionManager.Static.TryGetCubeBlockDefinition(id, out var definition))
                    {
                        Count(missing, $"{Dto.ShortType(block.TypeId.ToString())}/{block.SubtypeName}");
                        return true;
                    }
                    if (dlc != null && !dlc.HasDefinitionDLC(definition, me))
                    {
                        Count(noDlc, definition.DisplayNameText ?? block.SubtypeName);
                        return true;
                    }
                    return false;
                });
            int dropped = grids.RemoveAll(g => g.CubeBlocks.Count == 0);
            if (missing.Count > 0)
                warnings.Add($"Skipped {missing.Values.Sum()} blocks this game has no definition for (missing mod?): {Summary(missing)}");
            if (noDlc.Count > 0)
                warnings.Add($"Skipped {noDlc.Values.Sum()} blocks from DLC you don't own: {Summary(noDlc)}");
            if (dropped > 0)
                warnings.Add($"{dropped} subgrid(s) had no blocks left and were dropped");
        }

        private static string Summary(Dictionary<string, int> counts) =>
            string.Join(", ", counts.OrderByDescending(c => c.Value).Take(10).Select(c => $"{c.Key} x{c.Value}"));

        private static double[] Vec(Vector3D v, int digits = 2) =>
            new[] { Math.Round(v.X, digits), Math.Round(v.Y, digits), Math.Round(v.Z, digits) };

        private static MatrixD Matrix(MyObjectBuilder_CubeGrid grid) => grid.PositionAndOrientation?.GetMatrix() ?? MatrixD.Identity;

        // The grid's blocks in its own frame (metres), multi-cell blocks included.
        private static BoundingBoxD LocalBox(MyObjectBuilder_CubeGrid grid)
        {
            double size = MyDefinitionManager.Static.GetCubeSize(grid.GridSizeEnum);
            var box = BoundingBoxD.CreateInvalid();
            foreach (var block in grid.CubeBlocks)
            {
                Vector3I min = block.Min, max = min;
                if (MyDefinitionManager.Static.TryGetCubeBlockDefinition(new MyDefinitionId(block.TypeId, block.SubtypeId), out var definition))
                    Sandbox.Game.Entities.Cube.MySlimBlock.ComputeMax(definition, block.BlockOrientation, ref min, out max);
                box.Include(new Vector3D(Math.Min(min.X, max.X), Math.Min(min.Y, max.Y), Math.Min(min.Z, max.Z)) * size - size / 2);
                box.Include(new Vector3D(Math.Max(min.X, max.X), Math.Max(min.Y, max.Y), Math.Max(min.Z, max.Z)) * size + size / 2);
            }
            return box;
        }
    }
}
