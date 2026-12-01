using System;
using System.Text.Json.Nodes;
using Sandbox.ModAPI;
using SEMcp.Core;
using VRage.ModAPI;
using VRageMath;

namespace SEMcp.Host
{
    // Where director.paste puts a blueprint and how it's turned.
    // - Point: `position` (world), else relative to the player: forwardM ahead (default: clear of the blueprint's
    //   size), rightM, upM, in the player's frame levelled to gravity (or the player's own frame in space).
    // - Ground: in gravity the point drops (or rises) to the voxel surface first: by default for player-relative
    //   placement, `ground` overrides. upM then lifts it off the surface.
    // - Turn: by default the blueprint's up is gravity's up and its forward the player's horizontal forward
    //   (alignToGravity=false keeps the blueprint's own saved orientation instead); then yaw (+ turns right),
    //   pitch (+ nose up), roll (+ right side down), degrees, each about the axes as turned so far.
    // - Anchor: "bottom" rests the lowest corner of the bounding box on the point (default in gravity), "center"
    //   puts the box centre there (default in space). sinkM then moves it down along gravity, offset by a vector.
    internal sealed class Placement
    {
        public Vector3D? Position;
        public double? ForwardM;
        public double RightM, UpM, Yaw, Pitch, Roll, SinkM;
        public Vector3D Offset;
        public bool AlignToGravity = true;
        public bool? Ground;
        public string Anchor = "auto";
        public bool Static;
        public string Name;

        public sealed class Solution
        {
            public MatrixD Main;
            public Vector3D Target;
            public string Anchor;
            public Vector3D? GravityUp;
            public string Surface;
            public Vector3D Size;
        }

        public static Placement Parse(JsonObject p)
        {
            var x = new Placement();
            if (p["position"] != null)
                x.Position = Params.Vector(p["position"], "position");
            bool relative = p["forwardM"] != null || p["rightM"] != null;
            if (x.Position != null && relative)
                throw new RpcException(ErrorKind.InvalidParams, "Give position, or forwardM/rightM (relative to the player), not both");
            if (p["forwardM"] != null)
                x.ForwardM = p.Number("forwardM", 0);
            x.RightM = p.Number("rightM", 0);
            x.UpM = p.Number("upM", 0);
            x.Yaw = p.Number("yaw", 0);
            x.Pitch = p.Number("pitch", 0);
            x.Roll = p.Number("roll", 0);
            x.SinkM = p.Number("sinkM", 0);
            x.Offset = p["offset"] != null ? Params.Vector(p["offset"], "offset") : Vector3D.Zero;
            x.AlignToGravity = p.Bool("alignToGravity", true);
            if (p["ground"] != null)
                x.Ground = p.Bool("ground", false);
            x.Anchor = (p.String("anchor") ?? "auto").Trim().ToLowerInvariant();
            if (x.Anchor != "auto" && x.Anchor != "bottom" && x.Anchor != "center")
                throw new RpcException(ErrorKind.InvalidParams, "anchor must be auto, bottom or center");
            x.Static = p.Bool("static", false);
            x.Name = p.String("name");
            foreach (double v in new[] { x.ForwardM ?? 0, x.RightM, x.UpM, x.Yaw, x.Pitch, x.Roll, x.SinkM, x.Offset.X, x.Offset.Y, x.Offset.Z })
                if (double.IsNaN(v) || double.IsInfinity(v))
                    throw new RpcException(ErrorKind.InvalidParams, "Placement numbers must be finite");
            return x;
        }

        // box: every grid's blocks in the main grid's frame; mainBefore: the main grid's saved world matrix.
        // Returns the main grid's new world matrix (the others keep their place relative to it).
        public Solution Solve(Access access, BoundingBoxD box, MatrixD mainBefore)
        {
            var player = access.Player;
            IMyEntity body = player.Controller?.ControlledEntity?.Entity ?? player.Character;
            MatrixD view = body?.WorldMatrix ?? MatrixD.Identity;
            Vector3D origin = access.Origin;

            Vector3D baseUp = GravityUp(origin) ?? view.Up;
            Vector3D baseForward = Horizontal(view.Forward, baseUp, view.Up);
            Vector3D baseRight = Vector3D.Cross(baseForward, baseUp);

            Vector3D target = Position ?? origin + baseForward * (ForwardM ?? Math.Ceiling(box.HalfExtents.Length() + 10)) + baseRight * RightM;
            Vector3D? gravityUp = GravityUp(target);
            string surface = null;
            if (gravityUp != null && (Ground ?? Position == null))
            {
                var hit = HostMethods.VoxelHit(target + gravityUp.Value * 300, target - gravityUp.Value * 3000);
                if (hit != null)
                {
                    target = hit.Item2;
                    surface = hit.Item1;
                }
            }
            target += (gravityUp ?? baseUp) * UpM;

            Vector3D forward, up;
            if (AlignToGravity)
            {
                up = gravityUp ?? baseUp;
                forward = Horizontal(baseForward, up, baseUp);
            }
            else
            {
                up = mainBefore.Up;
                forward = mainBefore.Forward;
            }
            Turn(ref forward, ref up, Yaw, Pitch, Roll);
            MatrixD main = MatrixD.CreateWorld(Vector3D.Zero, forward, up);

            Vector3D worldUp = gravityUp ?? up;
            bool bottom = Anchor == "bottom" || (Anchor == "auto" && gravityUp != null);
            Vector3D translation = target - Vector3D.TransformNormal(box.Center, main);
            if (bottom)
            {
                double lowest = double.MaxValue;
                for (int i = 0; i < 8; i++)
                    lowest = Math.Min(lowest, Vector3D.Dot(Vector3D.TransformNormal(box.GetCorner(i), main) + translation - target, worldUp));
                translation -= worldUp * lowest;
            }
            translation += Offset - worldUp * SinkM;
            main.Translation = translation;
            return new Solution
            {
                Main = main,
                Target = target,
                Anchor = bottom ? "bottom" : "center",
                GravityUp = gravityUp,
                Surface = surface,
                Size = box.Size,
            };
        }

        private static Vector3D? GravityUp(Vector3D point)
        {
            Vector3 gravity = MyAPIGateway.Physics.CalculateNaturalGravityAt(point, out _);
            return gravity.LengthSquared() > 1e-4f ? -Vector3D.Normalize((Vector3D)gravity) : (Vector3D?)null;
        }

        // `direction` flattened onto the plane square to `up` (else `fallback`, e.g. when looking straight down).
        private static Vector3D Horizontal(Vector3D direction, Vector3D up, Vector3D fallback)
        {
            foreach (var v in new[] { direction, fallback })
            {
                var flat = v - up * Vector3D.Dot(v, up);
                if (flat.LengthSquared() > 1e-6)
                    return Vector3D.Normalize(flat);
            }
            return Vector3D.CalculatePerpendicularVector(up);
        }

        // Yaw, pitch, roll in degrees, each about the axes as turned so far (right = forward x up).
        public static void Turn(ref Vector3D forward, ref Vector3D up, double yaw, double pitch, double roll)
        {
            if (yaw != 0)
                forward = Rotate(forward, up, -MathHelper.ToRadians(yaw)); // a right-handed turn about up goes left
            if (pitch != 0)
            {
                var right = Vector3D.Cross(forward, up);
                forward = Rotate(forward, right, MathHelper.ToRadians(pitch));
                up = Rotate(up, right, MathHelper.ToRadians(pitch));
            }
            if (roll != 0)
                up = Rotate(up, forward, MathHelper.ToRadians(roll));
            forward = Vector3D.Normalize(forward);
            up = Vector3D.Normalize(up - forward * Vector3D.Dot(up, forward));
        }

        // Rodrigues: v turned by `angle` radians about the unit `axis`, right-handed.
        private static Vector3D Rotate(Vector3D v, Vector3D axis, double angle)
        {
            axis = Vector3D.Normalize(axis);
            double cos = Math.Cos(angle), sin = Math.Sin(angle);
            return v * cos + Vector3D.Cross(axis, v) * sin + axis * Vector3D.Dot(axis, v) * (1 - cos);
        }
    }
}
