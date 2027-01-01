namespace StardewDevBridge.Mod.Snapshots;

public sealed record NearbyCharacterSnapshot(
    string Name,
    string DisplayName,
    float PixelX,
    float PixelY,
    int TileX,
    int TileY,
    int FacingDirection,
    double DistanceTiles,
    bool IsVillager,
    bool IsInvisible,
    bool IsMonster);

public sealed record WorldNearbySnapshot(
    string LocationName,
    int OriginTileX,
    int OriginTileY,
    int RadiusTiles,
    int MaxCount,
    bool IncludeInvisible,
    int TotalInLocation,
    IReadOnlyList<NearbyCharacterSnapshot> Characters);

public sealed record TileLayerSnapshot(
    string LayerId,
    string Status,
    string? TileSheetId,
    int? TileIndex,
    bool IsAnimated,
    int? FrameCount,
    int? LayerWidth,
    int? LayerHeight);

public sealed record TileObjectSnapshot(
    string Status,
    string? Name,
    string? QualifiedItemId,
    string? TypeDefinitionId,
    int? Stack,
    string? ItemType,
    bool LegacyUnmigrated,
    string Note);

public sealed record WorldTileSnapshot(
    string LocationName,
    int TileX,
    int TileY,
    string MapStatus,
    IReadOnlyList<TileLayerSnapshot> Layers,
    TileObjectSnapshot Object);

/// <summary>
/// Pure .NET 6 character filtering and sorting helper for bounded world.nearby queries.
/// </summary>
public static class WorldQueryProjection
{
    public static IReadOnlyList<NearbyCharacterSnapshot> FilterAndSortCharacters(
        IEnumerable<NearbyCharacterSnapshot> candidates,
        int radiusTiles,
        int maxCount,
        bool includeInvisible)
    {
        return candidates
            .Where(c => includeInvisible || !c.IsInvisible)
            .Where(c => c.DistanceTiles <= radiusTiles + 1e-6)
            .OrderBy(c => c.DistanceTiles)
            .ThenBy(c => c.Name, StringComparer.Ordinal)
            .Take(Math.Max(1, maxCount))
            .ToArray();
    }
}
