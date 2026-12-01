using System;

namespace SEMcp.Core
{
    // What the host tells Core about the environment. Core can't learn these through ModAPI alone
    // (MyAPIGateway.Session is never cleared after a world unloads, so it can't say "no world").
    public sealed class CoreContext
    {
        public string HostVersion { get; set; }
        public int Generation { get; set; }
        public string GameVersion { get; set; }
        public string Runtime { get; set; }
        public Func<bool> IsSessionReady { get; set; } = () => false;
        public double MaxRangeMeters { get; set; } = 50000;
        public bool ReadOnly { get; set; }
        public bool AllowPbCodePush { get; set; } = true;
        public bool AllowAutopilot { get; set; } = true;
        // First point where a line enters an asteroid or planet surface, from the voxel data itself (physics raycasts
        // miss voxels that have no physics generated, i.e. away from ships). Null = clear, or the host can't tell.
        public Func<VRageMath.Vector3D, VRageMath.Vector3D, Tuple<string, VRageMath.Vector3D>> VoxelHit { get; set; } = (_, __) => null;
        // Pulling triggers is opt-in; aiming and target settings are not gated.
        public bool AllowWeapons { get; set; }
        // A weapon's loaded magazine subtype, and switching it (game internals: MyGunBase). Null/false when unavailable.
        public Func<Sandbox.ModAPI.IMyTerminalBlock, string> CurrentMagazine { get; set; } = _ => null;
        // Rounds left in the magazine the weapon has loaded (not counting magazines still in its inventory).
        public Func<Sandbox.ModAPI.IMyTerminalBlock, int?> LoadedRounds { get; set; } = _ => null;
        public Func<Sandbox.ModAPI.IMyTerminalBlock, VRage.Game.MyDefinitionId, bool> SwitchMagazine { get; set; } = (_, __) => false;
        // Compiler messages of a programmable block. The game keeps them private (only its editor shows them), so the host supplies them.
        public Func<Sandbox.ModAPI.IMyProgrammableBlock, System.Collections.Generic.IList<string>> PbCompilerErrors { get; set; } = _ => null;
        // Conveyor pathfinding between two blocks for one item type (size-aware), as the inventory screen does it.
        // Works for blocks without an inventory too (conveyor junctions). Null when the host can't tell.
        public Func<VRage.ModAPI.IMyEntity, VRage.ModAPI.IMyEntity, VRage.Game.ModAPI.Ingame.MyItemType, bool?> CanConvey { get; set; } = (_, __, ___) => null;
        // Move one item stack the way the inventory screen does: a player request the server carries out, so it
        // also works as a multiplayer client. Null = not available (Core falls back to the server-only ModAPI move).
        public Action<VRage.Game.ModAPI.IMyInventory, VRage.Game.ModAPI.IMyInventory, uint, VRage.MyFixedPoint> TransferByUser { get; set; }
        // How much of an item the inventory's AddItems accepts (its own capacity check, which rounds differently
        // from CanItemsBeAdded). Null when the host can't tell.
        public Func<VRage.Game.ModAPI.IMyInventory, VRage.Game.MyDefinitionId, double?> ItemCapacity { get; set; } = (_, __) => null;
        // Whether director.* (scene-staging) methods may run now: null = allowed, else the error to throw (not_creative
        // unless the world is in Creative mode or the local player has creative tools on). The host supplies it; it
        // needs game internals (MySession.CreativeToolsEnabled). Refuses by default.
        public Func<RpcException> DirectorRefusal { get; set; } =
            () => new RpcException(ErrorKind.FeatureDisabled, "Director tools aren't available in this host");
        // The game marks clipboard previews separately from saved grids. ModAPI doesn't expose IsPreview.
        public Func<VRage.Game.ModAPI.IMyCubeGrid, bool> IsGridPreview { get; set; } = _ => false;
        // Every write is logged here (the SE log), so the player can see what the assistant changed.
        public Action<string> Log { get; set; } = _ => { };
    }
}
