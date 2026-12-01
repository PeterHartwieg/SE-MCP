using System;
using System.Collections.Generic;
using System.Linq;
using VRage.Game.ModAPI;

namespace SEMcp.Core
{
    // The director's type filter also covers slim blocks such as armor. Companion filters have their own rules.
    public sealed class DirectorBlockType
    {
        private readonly string query;

        public DirectorBlockType(string query) => this.query = Normalize(query);

        public bool Matches(IMySlimBlock block)
        {
            var def = block.BlockDefinition;
            return Matches(def.Id.TypeId.ToString(), def.Id.SubtypeName, def.DisplayNameText);
        }

        public bool Matches(string typeId, string subtype, string displayName)
        {
            if (query.Length == 0)
                return false;
            string type = Normalize(typeId), sub = Normalize(subtype), name = Normalize(displayName);
            if (query == "lightarmor" || query == "heavyarmor" || query == "armor")
            {
                if (type != "myobjectbuildercubeblock" && type != "cubeblock")
                    return false;
                string shape = sub.StartsWith("large", StringComparison.Ordinal) || sub.StartsWith("small", StringComparison.Ordinal)
                    ? sub.Substring(5) : sub;
                // Vanilla armor uses shape prefixes or Armor...Panel. Blast doors use ArmorCenter/ArmorSide.
                bool armor = shape.StartsWith("blockarmor", StringComparison.Ordinal)
                    || shape.StartsWith("heavyblockarmor", StringComparison.Ordinal)
                    || shape.StartsWith("blockheavyarmor", StringComparison.Ordinal)
                    || shape.StartsWith("roundarmor", StringComparison.Ordinal)
                    || shape.Contains("halfarmor") || shape.Contains("halfslopearmor")
                    || (shape.StartsWith("armor", StringComparison.Ordinal) && shape.Contains("panel"));
                bool heavyName = name.Contains("heavyarmor") || name.Contains("heavyroundarmor");
                bool lightName = name.Contains("lightarmor") || name.Contains("lightroundarmor");
                bool heavy = shape.Contains("heavy") || heavyName;
                return (armor || heavyName || lightName) && (query == "armor" || (query == "heavyarmor") == heavy);
            }
            return type.Contains(query) || sub.Contains(query) || name.Contains(query);
        }

        public static string DisplayName(IMySlimBlock block)
        {
            var def = block.BlockDefinition;
            return def.DisplayNameText ?? def.Id.SubtypeName;
        }

        public static List<string> Suggestions(IEnumerable<IMySlimBlock> blocks) => blocks
            .Select(DisplayName).Where(name => !string.IsNullOrWhiteSpace(name))
            .GroupBy(name => name, StringComparer.OrdinalIgnoreCase)
            .OrderByDescending(group => group.Count()).ThenBy(group => group.Key, StringComparer.OrdinalIgnoreCase)
            .Take(10).Select(group => group.Key).ToList();

        private static string Normalize(string text) => text == null ? "" :
            new string(text.Where(c => !char.IsWhiteSpace(c) && c != '_' && c != '-').ToArray()).ToLowerInvariant();
    }
}
