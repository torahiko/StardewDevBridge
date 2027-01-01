namespace StardewDevBridge.Mod.Snapshots;

public sealed record RectSnapshot(int X, int Y, int Width, int Height);

public sealed record PointSnapshot(int X, int Y);

public sealed record GameMenuTabSnapshot(
    int Index,
    string Name,
    int ResolvedTabNumber,
    RectSnapshot BoundsUi,
    RectSnapshot? VisibleBoundsUi,
    bool IsVisible,
    bool IsPartiallyClipped,
    PointSnapshot? SafeClickUi,
    string? RejectReason);

public sealed record VanillaGameMenuSnapshot(
    long MenuInstanceId,
    int CurrentTab,
    string? CurrentPageType,
    bool Invisible,
    bool ForcePreventClose,
    bool HasChildMenu,
    IReadOnlyList<GameMenuTabSnapshot> Tabs);

public sealed record ItemSlotSnapshot(
    int? SlotIndex,
    string Status,
    string? QualifiedItemId,
    string? TypeDefinitionId,
    int? Stack,
    string? ItemType,
    bool IsTool,
    bool IsTemporaryItem,
    bool ItemStowed,
    bool LegacyUnmigrated);

/// <summary>
/// Pure .NET 6 geometry and item-slot projection helpers for P1-C2 (no side effects).
/// Never invokes ClickableComponent.containsPoint or Item.ItemId/QualifiedItemId migration.
/// </summary>
public static class VanillaTabGeometry
{
    public static GameMenuTabSnapshot ComputeTabTarget(
        int index,
        string name,
        int resolvedTabNumber,
        bool componentVisible,
        RectSnapshot boundsUi,
        int uiViewportWidth,
        int uiViewportHeight,
        bool menuInvisible,
        bool forcePreventClose,
        bool hasChildMenu,
        string? overlayMenuType,
        int minVisibleEdgePx = 4)
    {
        if (menuInvisible)
            return Reject(index, name, resolvedTabNumber, boundsUi, "menu_invisible");
        if (forcePreventClose)
            return Reject(index, name, resolvedTabNumber, boundsUi, "force_prevent_close");
        if (hasChildMenu)
            return Reject(index, name, resolvedTabNumber, boundsUi, "child_menu_blocking");
        if (overlayMenuType != null)
            return Reject(index, name, resolvedTabNumber, boundsUi, "overlay_blocking");
        if (!componentVisible)
            return Reject(index, name, resolvedTabNumber, boundsUi, "tab_not_visible");
        if (resolvedTabNumber < 0 || resolvedTabNumber != index)
            return Reject(index, name, resolvedTabNumber, boundsUi, "tab_identity_mismatch");
        if (boundsUi.Width <= 0 || boundsUi.Height <= 0 || uiViewportWidth <= 0 || uiViewportHeight <= 0)
            return Reject(index, name, resolvedTabNumber, boundsUi, "out_of_viewport");

        int x0 = Math.Max(0, boundsUi.X);
        int y0 = Math.Max(0, boundsUi.Y);
        int x1 = Math.Min(uiViewportWidth, boundsUi.X + boundsUi.Width);
        int y1 = Math.Min(uiViewportHeight, boundsUi.Y + boundsUi.Height);
        int visW = x1 - x0;
        int visH = y1 - y0;

        if (visW < minVisibleEdgePx || visH < minVisibleEdgePx)
            return Reject(index, name, resolvedTabNumber, boundsUi, "out_of_viewport");

        var visibleRect = new RectSnapshot(x0, y0, visW, visH);
        bool clipped = visW < boundsUi.Width || visH < boundsUi.Height;
        var safePoint = new PointSnapshot(x0 + visW / 2, y0 + visH / 2);

        return new GameMenuTabSnapshot(
            Index: index,
            Name: name,
            ResolvedTabNumber: resolvedTabNumber,
            BoundsUi: boundsUi,
            VisibleBoundsUi: visibleRect,
            IsVisible: true,
            IsPartiallyClipped: clipped,
            SafeClickUi: safePoint,
            RejectReason: null);
    }

    private static GameMenuTabSnapshot Reject(
        int index,
        string name,
        int resolvedTabNumber,
        RectSnapshot boundsUi,
        string reason) =>
        new(
            Index: index,
            Name: name,
            ResolvedTabNumber: resolvedTabNumber,
            BoundsUi: boundsUi,
            VisibleBoundsUi: null,
            IsVisible: false,
            IsPartiallyClipped: false,
            SafeClickUi: null,
            RejectReason: reason);
}

public static class ItemSlotProjection
{
    public static ItemSlotSnapshot ProjectRaw(
        int? slotIndex,
        bool indexValid,
        bool hasItem,
        bool isTemporaryItem,
        bool itemStowed,
        string? typeDefinitionId,
        string? rawItemIdValue,
        int? rawStackValue,
        string? itemTypeName,
        bool isTool,
        bool isHandSnapshot)
    {
        if (!indexValid)
        {
            return new ItemSlotSnapshot(
                slotIndex, "invalid_index", null, null, null, null, false, isTemporaryItem, itemStowed, false);
        }

        if (!hasItem)
        {
            return new ItemSlotSnapshot(
                slotIndex, isHandSnapshot ? "empty_hand" : "empty_slot", null, null, null, null, false, isTemporaryItem, itemStowed, false);
        }

        if (rawItemIdValue == null)
        {
            return new ItemSlotSnapshot(
                slotIndex, "unreadable_legacy_id", null, typeDefinitionId, rawStackValue, itemTypeName, isTool, isTemporaryItem, itemStowed, true);
        }

        if (typeDefinitionId == null)
        {
            return new ItemSlotSnapshot(
                slotIndex, "unreadable", null, null, rawStackValue, itemTypeName, isTool, isTemporaryItem, itemStowed, false);
        }

        return new ItemSlotSnapshot(
            SlotIndex: slotIndex,
            Status: "item",
            QualifiedItemId: typeDefinitionId + rawItemIdValue,
            TypeDefinitionId: typeDefinitionId,
            Stack: rawStackValue,
            ItemType: itemTypeName,
            IsTool: isTool,
            IsTemporaryItem: isTemporaryItem,
            ItemStowed: itemStowed,
            LegacyUnmigrated: false);
    }
}
