using System.Runtime.CompilerServices;
using System.Security.Cryptography;
using System.Text;
using StardewDevBridge.Mod.Runtime;
using StardewModdingAPI;
using StardewValley;
using StardewValley.Menus;

namespace StardewDevBridge.Mod.Snapshots;

public sealed record MenuNodeSnapshot(
    string Type,
    int X,
    int Y,
    int Width,
    int Height,
    long InstanceId = 0);

public sealed record UiInspectSnapshot(
    string InstanceId,
    int LoadGeneration,
    long SmapiTick,
    int GameTicks,
    long DrawSeq,
    long MenuDrawSeq,
    bool IsActiveWindow,
    bool HasKeyboardFocus,
    string LayoutId,
    IReadOnlyList<MenuNodeSnapshot> MenuChain,
    string? OverlayMenuType,
    int NextMenuCount,
    int ClientWidth,
    int ClientHeight,
    string SdlWindowHandleHex,
    bool IsSdlHandle,
    float UiScale,
    float ZoomLevel,
    int ViewportX,
    int ViewportY,
    int ViewportWidth,
    int ViewportHeight,
    int UiViewportWidth,
    int UiViewportHeight,
    int MouseRawX,
    int MouseRawY,
    int MouseUiX,
    int MouseUiY,
    int MouseWorldX,
    int MouseWorldY,
    int? ActiveTab = null,
    VanillaGameMenuSnapshot? VanillaGameMenu = null,
    int ScrollWheelValue = 0);

/// <summary>
/// Main-thread-only UI, viewport, cursor, and scaling inspector.
/// Never calls hit-test methods that mutate drag state.
/// </summary>
public sealed class UiInspector
{
    private readonly SessionState _session;
    private readonly ConditionalWeakTable<IClickableMenu, StrongBox<long>> _menuIds = new();
    private long _nextMenuInstanceId;
    private long _drawSeq;
    private long _menuDrawSeq;

    public UiInspector(SessionState session)
    {
        _session = session;
    }

    private long GetMenuInstanceId(IClickableMenu menu) =>
        _menuIds.GetValue(menu, _ => new StrongBox<long>(Interlocked.Increment(ref _nextMenuInstanceId))).Value;

    public long DrawSeq => Volatile.Read(ref _drawSeq);
    public long MenuDrawSeq => Volatile.Read(ref _menuDrawSeq);

    public void IncrementDrawSeq() => Interlocked.Increment(ref _drawSeq);
    public void IncrementMenuDrawSeq() => Interlocked.Increment(ref _menuDrawSeq);

    public UiInspectSnapshot Inspect(long smapiTick)
    {
        var chain = new List<MenuNodeSnapshot>();
        IClickableMenu? cursor = Game1.activeClickableMenu;
        int guard = 0;
        while (cursor != null && guard < 16)
        {
            chain.Add(new MenuNodeSnapshot(
                Type: cursor.GetType().FullName ?? cursor.GetType().Name,
                X: cursor.xPositionOnScreen,
                Y: cursor.yPositionOnScreen,
                Width: cursor.width,
                Height: cursor.height,
                InstanceId: GetMenuInstanceId(cursor)));
            cursor = cursor.GetChildMenu();
            guard++;
        }

        var clientBounds = GameRunner.instance?.Window?.ClientBounds ?? default;
        IntPtr sdlHandle = GameRunner.instance?.Window?.Handle ?? IntPtr.Zero;

        float uiScale = Game1.options?.uiScale ?? 1f;
        float zoomLevel = Game1.options?.zoomLevel ?? 1f;
        if (uiScale <= 0f) uiScale = 1f;
        if (zoomLevel <= 0f) zoomLevel = 1f;

        var rawMouse = Game1.getMousePositionRaw();
        var uiMouse = Game1.getMousePosition(ui_scale: true);
        int scrollWheelValue = Game1.input.GetMouseState().ScrollWheelValue;
        int worldMouseX = (int)(rawMouse.X / zoomLevel) + Game1.viewport.X;
        int worldMouseY = (int)(rawMouse.Y / zoomLevel) + Game1.viewport.Y;

        string layoutId = ComputeLayoutId(chain, clientBounds.Width, clientBounds.Height, uiScale, zoomLevel);

        string? overlayType = Game1.overlayMenu?.GetType().FullName;
        int? activeTab = null;
        VanillaGameMenuSnapshot? vanillaGameMenu = null;
        if (Game1.activeClickableMenu is GameMenu gm)
        {
            activeTab = gm.currentTab;
            long menuInstanceId = GetMenuInstanceId(gm);
            bool hasChild = gm.GetChildMenu() != null;
            var tabSnapshots = new List<GameMenuTabSnapshot>(gm.tabs.Count);
            for (int i = 0; i < gm.tabs.Count; i++)
            {
                var tab = gm.tabs[i];
                string tabName = tab.name ?? "";
                int resolved = gm.getTabNumberFromName(tabName);
                var b = tab.bounds;
                tabSnapshots.Add(VanillaTabGeometry.ComputeTabTarget(
                    index: i,
                    name: tabName,
                    resolvedTabNumber: resolved,
                    componentVisible: tab.visible,
                    boundsUi: new RectSnapshot(b.X, b.Y, b.Width, b.Height),
                    uiViewportWidth: Game1.uiViewport.Width,
                    uiViewportHeight: Game1.uiViewport.Height,
                    menuInvisible: gm.invisible,
                    forcePreventClose: GameMenu.forcePreventClose,
                    hasChildMenu: hasChild,
                    overlayMenuType: overlayType));
            }
            vanillaGameMenu = new VanillaGameMenuSnapshot(
                MenuInstanceId: menuInstanceId,
                CurrentTab: gm.currentTab,
                CurrentPageType: gm.GetCurrentPage()?.GetType().FullName,
                Invisible: gm.invisible,
                ForcePreventClose: GameMenu.forcePreventClose,
                HasChildMenu: hasChild,
                Tabs: tabSnapshots);
        }

        return new UiInspectSnapshot(
            InstanceId: _session.InstanceId,
            LoadGeneration: _session.LoadGeneration,
            SmapiTick: smapiTick,
            GameTicks: Game1.ticks,
            DrawSeq: DrawSeq,
            MenuDrawSeq: MenuDrawSeq,
            IsActiveWindow: Game1.game1?.IsActiveNoOverlay ?? false,
            HasKeyboardFocus: Game1.game1?.HasKeyboardFocus() ?? false,
            LayoutId: layoutId,
            MenuChain: chain,
            OverlayMenuType: overlayType,
            NextMenuCount: Game1.nextClickableMenu?.Count ?? 0,
            ClientWidth: clientBounds.Width,
            ClientHeight: clientBounds.Height,
            SdlWindowHandleHex: $"0x{sdlHandle.ToInt64():X}",
            IsSdlHandle: true,
            UiScale: uiScale,
            ZoomLevel: zoomLevel,
            ViewportX: Game1.viewport.X,
            ViewportY: Game1.viewport.Y,
            ViewportWidth: Game1.viewport.Width,
            ViewportHeight: Game1.viewport.Height,
            UiViewportWidth: Game1.uiViewport.Width,
            UiViewportHeight: Game1.uiViewport.Height,
            MouseRawX: rawMouse.X,
            MouseRawY: rawMouse.Y,
            MouseUiX: uiMouse.X,
            MouseUiY: uiMouse.Y,
            MouseWorldX: worldMouseX,
            MouseWorldY: worldMouseY,
            ActiveTab: activeTab,
            VanillaGameMenu: vanillaGameMenu,
            ScrollWheelValue: scrollWheelValue);
    }

    public ControlReadinessInput CaptureControlReadiness()
    {
        bool worldReadyNow = Context.IsWorldReady;
        bool canReadWorld = _session.CanReadWorldObjects(worldReadyNow);
        var active = Game1.activeClickableMenu;

        return new ControlReadinessInput(
            LoadGeneration: _session.LoadGeneration,
            IsWorldReady: worldReadyNow,
            WorldInvalidated: _session.WorldInvalidated,
            IsActiveWindow: Game1.game1?.IsActiveNoOverlay ?? false,
            HasKeyboardFocus: Game1.game1?.HasKeyboardFocus() ?? false,
            IsSinglePlayer: !Context.IsMultiplayer && !Context.IsSplitScreen,
            GameTicks: Game1.ticks,
            ActiveMenuType: active?.GetType().FullName,
            HasChildMenu: active?.GetChildMenu() != null,
            NextMenuCount: Game1.nextClickableMenu?.Count ?? 0,
            OverlayMenuType: Game1.overlayMenu?.GetType().FullName,
            ChatActive: Game1.chatBox?.isActive() ?? false,
            KeyboardSubscriberActive: Game1.keyboardDispatcher?.Subscriber != null,
            TextEntryActive: Game1.textEntry != null,
            EmoteMenuActive: Game1.emoteMenu != null,
            EventUp: canReadWorld && Game1.eventUp,
            CurrentMinigameType: canReadWorld ? Game1.currentMinigame?.GetType().FullName : null,
            Paused: Game1.paused,
            FreezeControls: canReadWorld && Game1.freezeControls,
            GlobalFade: canReadWorld && Game1.globalFade,
            FadeToBlack: canReadWorld && Game1.fadeToBlack,
            IsWarping: canReadWorld && Game1.isWarping,
            UsingTool: canReadWorld && (Game1.player?.UsingTool ?? false),
            CanMove: canReadWorld && (Game1.player?.CanMove ?? false),
            IsPlayerFree: canReadWorld && Context.IsPlayerFree);
    }

    private static string ComputeLayoutId(
        IReadOnlyList<MenuNodeSnapshot> chain,
        int clientW,
        int clientH,
        float uiScale,
        float zoomLevel)
    {
        var sb = new StringBuilder();
        sb.Append(clientW).Append('x').Append(clientH)
          .Append("|ui=").Append(uiScale.ToString("F3"))
          .Append("|zm=").Append(zoomLevel.ToString("F3"));
        foreach (var node in chain)
        {
            sb.Append('|').Append(node.Type)
              .Append("#id=").Append(node.InstanceId)
              .Append('@').Append(node.X).Append(',').Append(node.Y)
              .Append(':').Append(node.Width).Append('x').Append(node.Height);
        }
        using var sha = SHA256.Create();
        byte[] hash = sha.ComputeHash(Encoding.UTF8.GetBytes(sb.ToString()));
        return Convert.ToHexString(hash)[..16].ToLowerInvariant();
    }
}
