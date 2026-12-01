using System;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using System.Threading.Tasks;
using Sandbox.Game.Entities;
using Sandbox.Game.World;
using SEMcp.Core;
using SEMcp.Loader;
using VRage.Game;

namespace SEMcp.Host
{
    // Created by the loader on every (re)load. Owns the config, the TCP server and the game-thread queue.
    // Rule that keeps hot reload safe: never subscribe to game events or register anything with the game;
    // everything reaches the game through the queue drained in Update(). The exceptions (ChatInbox's chat hook,
    // CommsChannel's and CameraCapture's Harmony patches, ScreensLink's resolver and SEScreens) are undone in Stop().
    public sealed class HostModule : IHostModule
    {
        private const double FrameBudgetMs = 2;
        // A client request still waiting for the game thread after this long is refused instead of run: its caller
        // gave up long ago.
        private const double StaleRequestSeconds = 25;
        // A write the runner's lock check approved carries its deadline (wall-clock epoch seconds, same machine):
        // after it the write is refused, not run, since its reservation there has expired and a worker may hold
        // the target by now (tools.py NOT_AFTER_PARAM, workers.py _approve). Taken off before dispatch.
        private const string NotAfterParam = "_notAfter";

        private ILoaderContext loader;
        private Config config;
        private GameThreadQueue queue;
        private Dispatcher dispatcher;
        private TcpServer server;
        private CameraCapture capture;
        private EventHub events;
        private Watches watches;
        private ChatInbox chat;
        private CommsChannel comms;

        public void Start(ILoaderContext context)
        {
            loader = context;
            config = Config.LoadOrCreate();
            ScreensLink.Open(Log);
            ScreensLink.Start(Log);
            ScreensLink.StartBlockMenu(Log);
            queue = new GameThreadQueue();
            dispatcher = new Dispatcher(new CoreContext
            {
                HostVersion = typeof(HostModule).Assembly.GetName().Version.ToString(),
                Generation = context.Generation,
                GameVersion = MyFinalBuildConstants.APP_VERSION_STRING_DOTS.ToString(),
                Runtime = RuntimeInformation.FrameworkDescription,
                IsSessionReady = () => MySession.Static?.Ready == true,
                MaxRangeMeters = config.MaxRangeMeters,
                ReadOnly = config.ReadOnly,
                AllowPbCodePush = config.AllowPbCodePush,
                AllowAutopilot = config.AllowAutopilot,
                AllowWeapons = config.AllowWeapons,
                CurrentMagazine = HostMethods.CurrentMagazine,
                LoadedRounds = HostMethods.LoadedRounds,
                VoxelHit = HostMethods.VoxelHit,
                SwitchMagazine = HostMethods.SwitchMagazine,
                PbCompilerErrors = HostMethods.PbCompilerErrors,
                CanConvey = HostMethods.CanConvey,
                TransferByUser = HostMethods.TransferByUser,
                ItemCapacity = HostMethods.ItemCapacity,
                DirectorRefusal = DirectorMethods.Refusal,
                IsGridPreview = grid => grid is MyCubeGrid cubeGrid && cubeGrid.IsPreview,
                Log = message => context.Log(message),
            });

            HostMethods.Register(dispatcher);
            ToolbarMethods.Register(dispatcher);
            OverlayMethods.Register(dispatcher);
            PathMethods.Register(dispatcher);
            DirectorMethods.Register(dispatcher);
            MirrorMethods.Register(dispatcher, config.AllowWindowMirror);
            MirrorMethods.BrowserAllowed = config.AllowBrowser;
            StartCapture();

            events = new EventHub();
            OverlayMethods.Events = events;
            watches = new Watches(events, dispatcher, Log);
            watches.Register();
            watches.Load();
            if (!string.IsNullOrWhiteSpace(config.ChatPrefix))
            {
                chat = new ChatInbox(config.ChatPrefix, events, Log);
                chat.Start();
                StartComms();
            }
            dispatcher.Register("comms.post", p =>
            {
                if (comms == null)
                    throw new RpcException(ErrorKind.FeatureDisabled, "The Comms tab Suit AI is off");
                CommsChannel.Post(p.String("sender"), p.String("text", required: true));
                return new { posted = true };
            });

            server = new TcpServer(config.Port, config.Token, Handle, ClientClosed, Log);
            server.Start();
        }

        public void Update()
        {
            queue.Drain(FrameBudgetMs);
            try
            {
                watches?.Tick();
            }
            catch (Exception e)
            {
                Log($"Watches failed: {e}");
            }
            try
            {
                ScreensLink.Update();
            }
            catch (Exception e)
            {
                Log($"Window mirrors failed: {e}");
            }
        }

        public void Stop()
        {
            // Game thread. No client request runs from here on (the ones still queued are refused when the queue
            // drains below), so the flight dead-man release can go first, before any teardown that might throw.
            try
            {
                dispatcher?.StopAccepting();
                dispatcher?.ReleaseAllFlight();
            }
            catch (Exception e)
            {
                Log($"Flight release failed: {e.Message}");
            }
            try
            {
                StopRest();
            }
            finally
            {
                // Whatever the teardown did: pastes still building are abandoned (after the queue drain, which
                // can't start new ones while stopping) and anything that still got through is released too.
                try
                {
                    DirectorPaste.AbortAll();
                }
                catch (Exception e)
                {
                    Log($"Paste abort failed: {e.Message}");
                }
                dispatcher?.ReleaseAllFlight();
            }
            Log("Host stopped");
        }

        private void StopRest()
        {
            server?.Stop();
            chat?.Stop();
            chat = null;
            comms?.Dispose();
            comms = null;
            watches = null;
            OverlayMethods.Events = null;
            events?.Close();
            HostMethods.ClearAllHighlights();
            OverlayMethods.Close();
            ScreensLink.Close();
            capture?.Dispose();
            capture = null;
            AppDomain.CurrentDomain.AssemblyResolve -= ResolveLoaded;
            queue?.Close();
        }

        // Background thread. Host-level methods are answered here; everything else runs on the game thread.
        // Background thread. A client's connection closed: what it left overriding (thrust, gyros, autopilot) is
        // released on the game thread. After Stop the queue is closed; Stop already released everything.
        private void ClientClosed(long client)
        {
            var q = queue;
            if (q == null)
                return;
            q.Run(() => { dispatcher.ClientClosed(client); return true; })
                .ContinueWith(t => { _ = t.Exception; }, TaskContinuationOptions.OnlyOnFaulted);
        }

        private Task<JsonNode> Handle(string method, JsonObject parameters, long client)
        {
            double? notAfter = null;
            if (parameters != null && parameters.TryGetPropertyValue(NotAfterParam, out var deadline))
            {
                parameters.Remove(NotAfterParam);
                try { notAfter = deadline?.GetValue<double>(); }
                catch (Exception) { return Task.FromException<JsonNode>(new RpcException(ErrorKind.InvalidParams, $"{NotAfterParam} must be a number")); }
            }
            switch (method)
            {
                case "debug.reload":
                    // Respond first; the reload closes this connection on the next frame.
                    Task.Delay(200).ContinueWith(_ => loader.RequestReload());
                    return Task.FromResult<JsonNode>(new JsonObject { ["reloading"] = true });
                case "camera.capture":
                    return CaptureMethod.Run(parameters, dispatcher, queue, capture, config.AllowScreenshots);
                case "events.poll":
                    // Long poll, so it waits here rather than on the game thread.
                    return events.Poll(parameters);
                case "events.recent":
                    return Task.FromResult(events.Recent(parameters));
                case "director.paste":
                    // Spans frames (file read, parallel grid building), so it isn't a plain dispatcher handler.
                    return DirectorPaste.Run(parameters ?? new JsonObject(), dispatcher, queue);
            }

            var waiting = System.Diagnostics.Stopwatch.StartNew();
            return queue.Run(() =>
            {
                if (waiting.Elapsed.TotalSeconds > StaleRequestSeconds)
                    throw new RpcException(ErrorKind.Timeout, $"'{method}' waited over {StaleRequestSeconds:0} s for the game and wasn't run");
                if (notAfter is double limit && DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0 > limit)
                    throw new RpcException(ErrorKind.Timeout, $"'{method}' arrived after its write-lock approval expired and wasn't run");
                return Rpc.ToNode(dispatcher.Dispatch(method, parameters, client));
            });
        }

        // Harmony (0Harmony) is loaded by Pulsar, not from the game folder, so point our references at that copy.
        private static System.Reflection.Assembly ResolveLoaded(object sender, ResolveEventArgs args)
        {
            string name = new System.Reflection.AssemblyName(args.Name).Name;
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
                if (assembly.GetName().Name == name)
                    return assembly;
            return null;
        }

        // Separate method so the Harmony reference only resolves after ResolveLoaded is registered.
        [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
        private void StartCapture()
        {
            AppDomain.CurrentDomain.AssemblyResolve += ResolveLoaded;
            try
            {
                capture = CreateCapture();
            }
            catch (Exception e)
            {
                Log($"Offscreen camera capture unavailable: {e}");
            }
        }

        [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
        private CameraCapture CreateCapture() => new CameraCapture(Log);

        // Also touches Harmony, so it runs after StartCapture registered ResolveLoaded.
        [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
        private void StartComms()
        {
            try
            {
                comms = new CommsChannel(events, config.ChatPrefix.Trim());
                Log("Comms tab: the bot conversation is now the Suit AI");
            }
            catch (Exception e)
            {
                Log($"Comms tab Suit AI unavailable: {e.Message}");
            }
        }

        private void Log(string message) => loader.Log(message);
    }
}
