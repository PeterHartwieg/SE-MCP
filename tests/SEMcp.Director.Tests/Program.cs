using System;
using SEMcp.Core;
using SEMcp.Host;
using VRage.Game;
using VRageMath;

// Runs against the installed object-builder assemblies without a game session.
CheckPasteBuilders();
CheckTypeFilter();
GridCleanupChecks.Run();
Console.WriteLine("Director paste builder, block type and grid cleanup checks passed.");

static void CheckPasteBuilders()
{
    var main = new MyObjectBuilder_CubeGrid { CreatePhysics = false, GridSizeEnum = MyCubeSize.Large };
    var smallSubgrid = new MyObjectBuilder_CubeGrid { CreatePhysics = false, GridSizeEnum = MyCubeSize.Small, IsStatic = true };
    var largeSubgrid = new MyObjectBuilder_CubeGrid { CreatePhysics = false, GridSizeEnum = MyCubeSize.Large };
    var world = MatrixD.CreateWorld(new Vector3D(10, 20, 30), Vector3D.Right, Vector3D.Up);

    foreach (var grid in new[] { main, smallSubgrid, largeSubgrid })
    {
        grid.LinearVelocity = Vector3.One;
        grid.AngularVelocity = Vector3.One;
        DirectorPaste.PrepareGridBuilder(grid, world, grid == main ? true : (bool?)null);
        Check(grid.CreatePhysics, "Paste must turn on physics for every grid");
        Check((Vector3)grid.LinearVelocity == Vector3.Zero && (Vector3)grid.AngularVelocity == Vector3.Zero,
            "Paste must clear velocity");
        var pasted = grid.PositionAndOrientation.Value.GetMatrix();
        Check(pasted.Translation == world.Translation && Vector3D.Distance(pasted.Forward, world.Forward) < 1e-6,
            "The prepared builder must keep the requested position and orientation");
    }

    Check(main.IsStatic && !smallSubgrid.IsStatic && !largeSubgrid.IsStatic, "Paste must set the intended static modes");
}

static void CheckTypeFilter()
{
    const string cube = "MyObjectBuilder_CubeBlock";
    var light = new DirectorBlockType("LIGHT-armor");
    var heavy = new DirectorBlockType(" Heavy_Armor ");
    var armor = new DirectorBlockType("Armor");
    foreach (var (subtype, isHeavy) in new[]
    {
        ("LargeBlockArmorBlock", false), ("SmallBlockArmorSlope", false),
        ("LargeBlockArmorRoundSlope", false), ("LargeRoundArmor_Slope", false), ("HalfSlopeArmorBlock", false),
        ("LargeHeavyBlockArmorBlock", true), ("SmallHeavyBlockArmorCorner", true),
        ("SmallBlockHeavyArmorCornerSquare", true), ("LargeHeavyHalfArmorBlock", true),
        ("SmallArmorPanelLight", false), ("LargeArmor2x1HalfSlopedPanelHeavyRight", true),
    })
    {
        Check(light.Matches(cube, subtype, null) == !isHeavy, $"Light armor filter misclassified {subtype}");
        Check(heavy.Matches(cube, subtype, null) == isHeavy, $"Heavy armor filter misclassified {subtype}");
        Check(armor.Matches(cube, subtype, null), $"Armor filter missed {subtype}");
    }

    Check(!armor.Matches(cube, "ArmorCenter", "Blast Door"), "Armor alias must exclude blast doors");
    Check(!armor.Matches("MyObjectBuilder_Door", "HeavyArmorDoor", "Heavy Armor Door"), "Armor alias must exclude doors");
    Check(new DirectorBlockType("my_object-builder THRUST").Matches("MyObjectBuilder_Thrust", "", ""), "Type id matching");
    Check(new DirectorBlockType("LARGE-round armor_slope").Matches(cube, "LargeRoundArmor_Slope", ""), "Subtype matching");
    Check(new DirectorBlockType("lIgHt_ARMOR-slope").Matches(cube, "", "Light Armor Slope"), "Display name matching");
    Check(!new DirectorBlockType(" _- ").Matches(cube, "SmallBlockArmorSlope", "Light Armor Slope"), "Empty filter");
}

static void Check(bool condition, string message)
{
    if (!condition)
        throw new InvalidOperationException(message);
}
