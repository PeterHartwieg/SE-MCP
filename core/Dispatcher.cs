using System;
using System.Collections.Generic;
using System.Text.Json.Nodes;
using SEMcp.Core.Services;

namespace SEMcp.Core
{
    // Routes RPC method names to handlers. Must be called on the game thread.
    // Handlers return any JSON-serializable object, or throw RpcException.
    public sealed class Dispatcher
    {
        private readonly Dictionary<string, Func<JsonObject, object>> handlers = new Dictionary<string, Func<JsonObject, object>>();

        public CoreContext Context { get; }

        // The bridge connection whose request is running (0: the host itself). Flight overrides are leased to it.
        public long CurrentClient { get; private set; }

        internal FlightLeases Flight { get; } = new FlightLeases();

        // Director (scene-staging) methods: out-of-world admin tools for whoever stages a scene, served by the
        // separate se-mcp-director MCP server and never by the companion's. Every method with this prefix except
        // director.status is refused here unless the session allows creative actions (RequireDirector).
        public const string DirectorPrefix = "director.";
        public const string DirectorStatus = "director.status";

        // Connections that have closed, and whether the host is stopping. A request is handed to the game thread
        // after it's read, so one from a client can still be queued when its disconnect is: whatever runs after
        // the release (ClientClosed) or the host stop is refused, so it can't leave an override nobody releases.
        private readonly HashSet<long> closedClients = new HashSet<long>();
        private bool stopping;

        public Dispatcher(CoreContext context)
        {
            Context = context;
            var access = new Access(this);
            new SessionService(this).Register();
            new GridService(this, access).Register();
            new BlockService(this, access).Register();
            new InventoryService(this, access).Register();
            new PlayerService(this, access).Register();
            new ControlService(this, access).Register();
            new ProductionService(this, access).Register();
            new ProgrammableBlockService(this, access).Register();
            new AutopilotService(this, access).Register();
            new SensingService(this, access).Register();
            new BuildService(this, access).Register();
            new ScreenService(this, access).Register();
            new WeaponService(this, access).Register();
            new RadioService(this, access).Register();
            new DockingService(this, access).Register();
            new FlightService(this, access).Register();
            new HudService(this, access).Register();
            new DirectorService(this, access).Register();
        }

        public void Register(string method, Func<JsonObject, object> handler)
        {
            handlers[method] = handler;
        }

        public bool Has(string method) => handlers.ContainsKey(method);

        public object Dispatch(string method, JsonObject parameters) => Dispatch(method, parameters, FlightLeases.HostClient);

        // `client` identifies the bridge connection (any non-zero number), so what it leaves overriding can be
        // released when it disconnects (ClientClosed).
        public object Dispatch(string method, JsonObject parameters, long client)
        {
            if (!handlers.TryGetValue(method, out var handler))
                throw new RpcException(ErrorKind.UnknownMethod, $"Unknown method '{method}'");
            if (client != FlightLeases.HostClient && (stopping || closedClients.Contains(client)))
                throw new RpcException(ErrorKind.GameError, "The connection closed before this request ran");
            if (IsDirector(method) && method != DirectorStatus)
                RequireDirector();

            long outer = CurrentClient;
            CurrentClient = client;
            try
            {
                return handler(parameters ?? new JsonObject());
            }
            catch (RpcException)
            {
                throw;
            }
            catch (Exception e)
            {
                throw new RpcException(ErrorKind.GameError, $"{e.GetType().Name}: {e.Message}");
            }
            finally
            {
                CurrentClient = outer;
            }
        }

        // The flight dead-man switch: a bridge client went away, so the thruster and gyro overrides and the
        // autopilots it left on are released. Game thread only.
        // Game thread queue order makes it final: requests from this client that run later are refused.
        public void ClientClosed(long client)
        {
            closedClients.Add(client);
            ReleaseFlight(client, "disconnected");
        }

        // Host stop: from now on no client request runs (the ones still queued are refused when the queue drains).
        // Game thread only.
        public void StopAccepting() => stopping = true;

        // The host is stopping (hot reload, unload): work that finishes across frames must not change the world now.
        public bool Stopping => stopping;

        // Host stop (hot reload, unload): every client's flight overrides are released. Game thread only.
        public void ReleaseAllFlight() => ReleaseFlight(null, "the host stopped");

        private void ReleaseFlight(long? client, string why)
        {
            if (Flight.Count == 0)
                return;
            try
            {
                var stopped = Flight.Release(client);
                if (stopped.Count > 0)
                    Context.Log($"flight released ({(client == null ? "" : $"client {client} ")}{why}): {string.Join(", ", stopped)}");
            }
            catch (Exception e)
            {
                Context.Log($"flight release failed: {e.Message}");
            }
        }

        // Thruster and gyro overrides and autopilot, however they're written (flight.set, rc.*, or a generic
        // property or action), obey allowAutopilot.
        public void RequireFlight()
        {
            RequireWritable();
            if (!Context.AllowAutopilot)
                throw new RpcException(ErrorKind.FeatureDisabled, "Flying is turned off (allowAutopilot in config.json)");
        }

        public void RequireSession()
        {
            if (!Context.IsSessionReady())
                throw new RpcException(ErrorKind.NoSession, "No world is loaded");
        }

        public static bool IsDirector(string method) =>
            method != null && method.StartsWith(DirectorPrefix, StringComparison.Ordinal);

        // Director methods run only in Creative mode or with creative tools on (Alt+F10), on the server.
        public void RequireDirector()
        {
            RequireSession();
            var refusal = Context.DirectorRefusal();
            if (refusal != null)
                throw refusal;
        }

        public void RequireWritable()
        {
            if (Context.ReadOnly)
                throw new RpcException(ErrorKind.ReadOnly, "The plugin is in read-only mode (readOnly in config.json)");
        }
    }
}
