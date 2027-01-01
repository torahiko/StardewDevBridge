using System.Text;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Snapshots;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class C2VanillaMenuAndItemTests
{
    [Fact]
    public void VanillaTabGeometryHandlesNormalClippedAndOutOfViewport()
    {
        // Normal fully visible skills tab inside 1280x720 UI viewport.
        var ok = VanillaTabGeometry.ComputeTabTarget(
            index: 1, name: "skills", resolvedTabNumber: 1, componentVisible: true,
            boundsUi: new RectSnapshot(328, 60, 64, 64),
            uiViewportWidth: 1280, uiViewportHeight: 720,
            menuInvisible: false, forcePreventClose: false, hasChildMenu: false, overlayMenuType: null);
        Assert.True(ok.IsVisible);
        Assert.False(ok.IsPartiallyClipped);
        Assert.Equal(new PointSnapshot(360, 92), ok.SafeClickUi);
        Assert.Null(ok.RejectReason);

        // Spec §6 A example: 1280x720, UI 125% -> uiH=576; tab top=-36, height=64 -> visible y=0..28.
        var clipped = VanillaTabGeometry.ComputeTabTarget(
            index: 1, name: "skills", resolvedTabNumber: 1, componentVisible: true,
            boundsUi: new RectSnapshot(328, -36, 64, 64),
            uiViewportWidth: 1024, uiViewportHeight: 576,
            menuInvisible: false, forcePreventClose: false, hasChildMenu: false, overlayMenuType: null);
        Assert.True(clipped.IsVisible);
        Assert.True(clipped.IsPartiallyClipped);
        Assert.Equal(new RectSnapshot(328, 0, 64, 28), clipped.VisibleBoundsUi);
        Assert.Equal(new PointSnapshot(360, 14), clipped.SafeClickUi);

        // Fully clipped / too small intersection (< 4px) rejected.
        var tiny = VanillaTabGeometry.ComputeTabTarget(
            index: 1, name: "skills", resolvedTabNumber: 1, componentVisible: true,
            boundsUi: new RectSnapshot(328, -62, 64, 64),
            uiViewportWidth: 1024, uiViewportHeight: 576,
            menuInvisible: false, forcePreventClose: false, hasChildMenu: false, overlayMenuType: null);
        Assert.False(tiny.IsVisible);
        Assert.Null(tiny.SafeClickUi);
        Assert.Equal("out_of_viewport", tiny.RejectReason);
    }

    [Theory]
    [InlineData(true, false, false, null, true, 1, "menu_invisible")]
    [InlineData(false, true, false, null, true, 1, "force_prevent_close")]
    [InlineData(false, false, true, null, true, 1, "child_menu_blocking")]
    [InlineData(false, false, false, "OverlayMenu", true, 1, "overlay_blocking")]
    [InlineData(false, false, false, null, false, 1, "tab_not_visible")]
    [InlineData(false, false, false, null, true, 2, "tab_identity_mismatch")]
    public void VanillaTabGeometryRejectsBlockedOrMismatchedTabs(
        bool invisible, bool forcePreventClose, bool hasChild, string? overlay, bool visible, int resolved, string expectedReason)
    {
        var tab = VanillaTabGeometry.ComputeTabTarget(
            index: 1, name: "skills", resolvedTabNumber: resolved, componentVisible: visible,
            boundsUi: new RectSnapshot(328, 60, 64, 64),
            uiViewportWidth: 1280, uiViewportHeight: 720,
            menuInvisible: invisible, forcePreventClose: forcePreventClose, hasChildMenu: hasChild, overlayMenuType: overlay);
        Assert.False(tab.IsVisible);
        Assert.Null(tab.SafeClickUi);
        Assert.Equal(expectedReason, tab.RejectReason);
    }

    [Fact]
    public void ItemSlotProjectionSeparatesAllStatusesWithoutMigration()
    {
        var validItem = ItemSlotProjection.ProjectRaw(0, true, true, false, false, "(O)", "388", 15, "StardewValley.Object", false, false);
        Assert.Equal("item", validItem.Status);
        Assert.Equal("(O)388", validItem.QualifiedItemId);
        Assert.Equal(15, validItem.Stack);
        Assert.False(validItem.LegacyUnmigrated);

        var emptySlot = ItemSlotProjection.ProjectRaw(1, true, false, false, false, null, null, null, null, false, false);
        Assert.Equal("empty_slot", emptySlot.Status);

        var emptyHand = ItemSlotProjection.ProjectRaw(1, true, false, false, true, null, null, null, null, false, true);
        Assert.Equal("empty_hand", emptyHand.Status);
        Assert.True(emptyHand.ItemStowed);

        var invalidIdx = ItemSlotProjection.ProjectRaw(99, false, false, false, false, null, null, null, null, false, false);
        Assert.Equal("invalid_index", invalidIdx.Status);

        var legacy = ItemSlotProjection.ProjectRaw(2, true, true, false, false, "(O)", null, 3, "StardewValley.Object", false, false);
        Assert.Equal("unreadable_legacy_id", legacy.Status);
        Assert.True(legacy.LegacyUnmigrated);
        Assert.Null(legacy.QualifiedItemId);
    }

    [Fact]
    public void ProtocolAllowsObserveSlotIndicesAndRejectsBadArgs()
    {
        Assert.True(BridgeProtocol.TryParseRequest(
            Encoding.UTF8.GetBytes("""{"v":1,"id":"o1","op":"observe","args":{"slotIndices":[0,5]}}"""),
            out _, out _));

        Assert.False(BridgeProtocol.TryParseRequest(
            Encoding.UTF8.GetBytes("""{"v":1,"id":"o2","op":"observe","args":{"bogus":1}}"""),
            out _, out var err));
        Assert.Equal(BridgeErrorCodes.InvalidField, err!.Error!.Code);
    }
}
