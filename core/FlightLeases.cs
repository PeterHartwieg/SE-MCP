using System.Collections.Generic;
using Sandbox.ModAPI;
using Sandbox.ModAPI.Interfaces;

namespace SEMcp.Core
{
    // The flight dead-man switch. Every thruster override, gyro override and Remote Control autopilot a bridge
    // client turns on is leased to that client (its connection). When the client disconnects (a crashed, killed
    // or cancelled MCP server, the runner stopping) or the host stops (hot reload, unload), whatever it still holds
    // is released, so nothing keeps thrusting, spinning or flying on behalf of a controller that is gone.
    // Game thread only, like the dispatcher.
    internal sealed class FlightLeases
    {
        // Client 0 is the host itself (watches, overlay bindings): it never takes a lease.
        public const long HostClient = 0;

        private readonly Dictionary<long, long> owners = new Dictionary<long, long>(); // block id -> client

        public int Count => owners.Count;

        // Whether this block is a flight control we lease (thrusters, gyros, Remote Controls).
        public static bool IsFlightBlock(IMyTerminalBlock block) =>
            block is IMyThrust || block is IMyGyro || block is IMyRemoteControl;

        // A thrust override above 0, a gyro override, or an engaged autopilot.
        public static bool Overriding(IMyTerminalBlock block)
        {
            switch (block)
            {
                case IMyThrust thrust: return thrust.ThrustOverridePercentage > 0;
                case IMyGyro gyro: return gyro.GyroOverride;
                case IMyRemoteControl rc: return rc.IsAutoPilotEnabled;
                default: return false;
            }
        }

        // After any write to a flight block: the lease follows the block's state (taken by the client that left
        // it overriding, dropped once nothing overrides it any more).
        public void Sync(long client, IMyTerminalBlock block)
        {
            if (block == null || !IsFlightBlock(block))
                return;
            if (Overriding(block) && client != HostClient)
                owners[block.EntityId] = client;
            else if (!Overriding(block))
                owners.Remove(block.EntityId);
        }

        // Releases what `client` holds (null: every client). Returns the names of the blocks it stopped.
        public List<string> Release(long? client)
        {
            var ids = new List<long>();
            foreach (var kv in owners)
                if (client == null || kv.Value == client.Value)
                    ids.Add(kv.Key);
            var stopped = new List<string>();
            foreach (long id in ids)
            {
                owners.Remove(id);
                try
                {
                    if (MyAPIGateway.Entities?.GetEntityById(id) is IMyTerminalBlock block && !block.Closed && Stop(block))
                        stopped.Add(block.CustomName);
                }
                catch (System.Exception)
                {
                    // One block that won't stop (removed mid-release, say) mustn't keep the others running.
                }
            }
            return stopped;
        }

        // Drops one block's override (true when there was one).
        public static bool Stop(IMyTerminalBlock block)
        {
            if (!Overriding(block))
                return false;
            switch (block)
            {
                case IMyThrust thrust:
                    thrust.ThrustOverridePercentage = 0;
                    break;
                case IMyGyro gyro:
                    gyro.SetValueFloat("Pitch", 0);
                    gyro.SetValueFloat("Yaw", 0);
                    gyro.SetValueFloat("Roll", 0);
                    gyro.GyroOverride = false;
                    break;
                case IMyRemoteControl rc:
                    rc.SetAutoPilotEnabled(false);
                    break;
            }
            return true;
        }
    }
}
