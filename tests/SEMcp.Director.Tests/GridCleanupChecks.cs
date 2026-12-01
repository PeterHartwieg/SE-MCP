using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Sandbox.Common.ObjectBuilders;
using Sandbox.ModAPI;
using SEMcp.Core;
using VRage.Game;
using VRage.Game.ModAPI;
using VRage.ModAPI;
using VRageMath;

internal static class GridCleanupChecks
{
    public static void Run()
    {
        var entities = new Dictionary<long, IMyEntity>();
        var previews = new HashSet<IMyCubeGrid>();
        var closed = new List<long>();
        var links = new Dictionary<IMyCubeGrid, IMyMechanicalConnectionBlock[]>();
        IMyGridGroupData group = null;
        IMyCubeGrid occupied = null, foreign = null, distant = null;
        var dispatcher = new Dispatcher(new CoreContext
        {
            IsSessionReady = () => true,
            DirectorRefusal = () => null,
            IsGridPreview = previews.Contains,
            MaxRangeMeters = 100,
        });

        var body = AddGrid(1, "Body", save: false);
        var flap = AddGrid(2, "Flap");
        var tip = AddGrid(3, "Tip");
        var peer = AddGrid(4, "Peer");
        var runtimePreview = AddGrid(5, "Body", save: false);
        var savedPreview = AddGrid(6, "Preview Wing", save: false);
        previews.UnionWith(new[] { runtimePreview, savedPreview });

        links[body] = new[] { MakeBase(AddTop(20, flap)), MakeBase(AddTop(60, savedPreview)), MakeBase(999), MakeBase(0) };
        links[flap] = new[] { MakeBase(AddTop(30, tip)) };
        group = Stub<IMyGridGroupData>((method, _) => method.Name switch
        {
            "GetGrids" => new List<IMyCubeGrid> { tip, peer, runtimePreview },
            _ => throw new NotSupportedException(method.Name),
        });

        MyAPIGateway.Entities = Stub<IMyEntities>((method, args) => method.Name switch
        {
            "GetEntityById" => entities.GetValueOrDefault((long)args[0]),
            "GetEntities" => Collect((HashSet<IMyEntity>)args[0], (Func<IMyEntity, bool>)args[1]),
            _ => throw new NotSupportedException(method.Name),
        });
        var character = Stub<IMyCharacter>((method, _) => method.Name == "GetTopMostParent" ? occupied
            : throw new NotSupportedException(method.Name));
        var player = Stub<IMyPlayer>((method, _) => method.Name switch
        {
            "get_Character" => character,
            "get_Controller" => null,
            "get_IdentityId" => 77L,
            "GetPosition" => Vector3D.Zero,
            "GetRelationTo" => MyRelationsBetweenPlayerAndBlock.Enemies,
            _ => throw new NotSupportedException(method.Name),
        });
        MyAPIGateway.Session = Stub<IMySession>((method, _) => method.Name == "get_Player" ? player
            : throw new NotSupportedException(method.Name));
        try
        {
            AssertIds(dispatcher.Dispatch("director.phantoms", null), 1, 2, 3, 4);
            AssertIds(Remove("Body", include: false), 1);
            Refuses(() => Remove("5", dryRun: false), ErrorKind.InvalidParams);
            Refuses(() => Remove("Preview Wing", dryRun: false), ErrorKind.NotFound);

            AssertIds(Remove("1"), 1, 2, 3, 4);
            AssertIds(Remove("4"), 1, 2, 3, 4);
            Assert(closed.Count == 0, "Discovery and previews must not close grids");

            distant = tip;
            Refuses(() => Remove("1", dryRun: false), ErrorKind.OutOfRange);
            distant = null;
            foreign = flap;
            Refuses(() => Remove("1", dryRun: false), ErrorKind.AccessDenied);
            foreign = null;
            occupied = peer;
            Refuses(() => Remove("1", dryRun: false), ErrorKind.InvalidParams);
            occupied = null;
            Assert(closed.Count == 0, "A failed check on any expanded grid must leave the entire selection open");

            AssertIds(Remove("1", dryRun: false), 1, 2, 3, 4);
            Assert(closed.SequenceEqual(new long[] { 1, 2, 3, 4 }), "Removal must use the same selection as dry run");
        }
        finally
        {
            MyAPIGateway.Entities = null;
            MyAPIGateway.Session = null;
        }

        object Remove(string target, bool include = true, bool dryRun = true) => dispatcher.Dispatch("director.remove_grids",
            new JsonObject { ["grids"] = new JsonArray(target), ["includeSubgrids"] = include, ["dryRun"] = dryRun });

        IMyCubeGrid AddGrid(long id, string name, bool save = true)
        {
            var grid = Stub<IMyCubeGrid>((method, _) => method.Name switch
            {
                "get_EntityId" => id,
                "get_Save" => save,
                "get_Closed" => false,
                "get_MarkedForClose" => closed.Contains(id),
                "get_Physics" => null,
                "get_CustomName" => name,
                "get_BigOwners" => entities[id] == foreign ? new List<long> { 88 } : new List<long>(),
                "get_WorldAABB" => new BoundingBoxD(entities[id] == distant ? new Vector3D(200) : Vector3D.Zero,
                    entities[id] == distant ? new Vector3D(200) : Vector3D.Zero),
                "GetBlocks" => null,
                "GetGridGroup" => id == 3 || id == 4 ? group : null,
                "GetFatBlocks" => method.GetGenericArguments()[0] == typeof(IMyMechanicalConnectionBlock)
                    ? links.GetValueOrDefault((IMyCubeGrid)entities[id]) ?? Array.Empty<IMyMechanicalConnectionBlock>()
                    : Array.Empty<IMyCockpit>(),
                "Close" => Close(id),
                _ => throw new NotSupportedException(method.Name),
            });
            entities.Add(id, grid);
            return grid;
        }

        long AddTop(long id, IMyCubeGrid grid)
        {
            entities.Add(id, Stub<IMyAttachableTopBlock>((method, _) => method.Name switch
            {
                "get_Closed" or "get_MarkedForClose" => false,
                "get_Base" => null,
                "get_CubeGrid" => grid,
                _ => throw new NotSupportedException(method.Name),
            }));
            return id;
        }

        object Collect(HashSet<IMyEntity> destination, Func<IMyEntity, bool> predicate)
        {
            destination.UnionWith(entities.Values.Where(predicate));
            return null;
        }

        object Close(long id)
        {
            closed.Add(id);
            return null;
        }
    }

    private static IMyMechanicalConnectionBlock MakeBase(long topId)
    {
        var slim = Stub<IMySlimBlock>((method, _) => method.Name == "GetObjectBuilder"
            ? new MyObjectBuilder_MechanicalConnectionBlock { TopBlockId = topId }
            : throw new NotSupportedException(method.Name));
        return Stub<IMyMechanicalConnectionBlock>((method, _) => method.Name switch
        {
            "get_Closed" or "get_MarkedForClose" => false,
            "get_TopGrid" => null,
            "get_SlimBlock" => slim,
            _ => throw new NotSupportedException(method.Name),
        });
    }

    private static void AssertIds(object result, params long[] expected)
    {
        var ids = JsonSerializer.SerializeToElement(result).GetProperty("grids").EnumerateArray()
            .Select(grid => long.Parse(grid.GetProperty("id").GetString())).ToArray();
        Assert(ids.SequenceEqual(expected), $"Expected grid IDs {string.Join(", ", expected)}, got {string.Join(", ", ids)}");
    }

    private static void Refuses(Action call, string kind)
    {
        try { call(); }
        catch (RpcException error) when (error.Kind == kind) { return; }
        throw new InvalidOperationException($"Expected {kind}");
    }

    private static void Assert(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    private static T Stub<T>(Func<MethodInfo, object[], object> invoke) where T : class
    {
        T stub = DispatchProxy.Create<T, ApiStub>();
        ((ApiStub)(object)stub).Call = invoke;
        return stub;
    }

    private class ApiStub : DispatchProxy
    {
        public Func<MethodInfo, object[], object> Call { get; set; }
        protected override object Invoke(MethodInfo targetMethod, object[] args) => Call(targetMethod, args);
    }
}
