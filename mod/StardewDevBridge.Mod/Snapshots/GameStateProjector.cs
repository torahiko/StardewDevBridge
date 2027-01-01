using StardewDevBridge.Mod.Runtime;
using StardewModdingAPI;
using StardewValley;
using StardewValley.Menus;

namespace StardewDevBridge.Mod.Snapshots;

/// <summary>
/// Main-thread-only projector producing pure-value snapshots from Stardew Valley &amp; SMAPI public APIs.
/// </summary>
public sealed class GameStateProjector : IBridgeReadProvider
{
    private readonly IModHelper _helper;
    private readonly SessionState _session;
    private readonly UiInspector _uiInspector;
    private long _smapiTick;

    public GameStateProjector(IModHelper helper, SessionState session, UiInspector uiInspector)
    {
        _helper = helper;
        _session = session;
        _uiInspector = uiInspector;
    }

    public long CurrentSmapiTick => Volatile.Read(ref _smapiTick);
    public int CurrentGameTicks => Game1.ticks;

    public object InspectUi() => _uiInspector.Inspect(CurrentSmapiTick);
    public ControlReadinessInput GetControlReadiness() => _uiInspector.CaptureControlReadiness();

    public void SetSmapiTick(long tick) => Volatile.Write(ref _smapiTick, tick);

    public BridgeStatusSnapshot GetStatus()
    {
        // Title-safe: never touches Game1.player or Game1.currentLocation when world is not ready.
        bool worldReady = Context.IsWorldReady && !_session.WorldInvalidated;
        bool isActive = Game1.game1?.IsActiveNoOverlay ?? false;
        bool isSinglePlayer = !Context.IsMultiplayer && !Context.IsSplitScreen;

        return new BridgeStatusSnapshot(
            InstanceId: _session.InstanceId,
            LogTag: _session.LogTag,
            Pid: _session.Pid,
            ProcessStartTimeUtc: _session.ProcessStartTimeUtc,
            LoadGeneration: _session.LoadGeneration,
            Phase: _session.Phase,
            IsWorldReady: worldReady,
            IsActiveWindow: isActive,
            IsSinglePlayer: isSinglePlayer,
            ReadOnly: !_session.InputAuthorized,
            InputAuthorized: _session.InputAuthorized,
            GameVersion: Game1.version ?? "",
            SmapiVersion: Constants.ApiVersion.ToString(),
            BridgeVersion: _session.BridgeVersion,
            ReadyMarkerEmitted: _session.ReadyMarkerEmitted,
            ReadyTick: _session.ReadyTick,
            SmapiTick: CurrentSmapiTick,
            GameTicks: Game1.ticks);
    }

    public ModsListSnapshot GetModsList()
    {
        var items = new List<ModRegistryEntry>();
        foreach (var modInfo in _helper.ModRegistry.GetAll())
        {
            items.Add(new ModRegistryEntry(
                UniqueId: modInfo.Manifest.UniqueID,
                Name: modInfo.Manifest.Name,
                Version: modInfo.Manifest.Version.ToString(),
                IsContentPack: modInfo.IsContentPack,
                RegistryOnly: true));
        }

        return new ModsListSnapshot(
            InstanceId: _session.InstanceId,
            LoadGeneration: _session.LoadGeneration,
            SmapiTick: CurrentSmapiTick,
            Mods: items);
    }

    public ObserveSnapshot ObserveMinimal() => ObserveMinimal(null);

    public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices)
    {
        bool worldReadyNow = Context.IsWorldReady;
        bool canReadWorld = _session.CanReadWorldObjects(worldReadyNow);
        bool isActive = Game1.game1?.IsActiveNoOverlay ?? false;
        bool hasFocus = Game1.game1?.HasKeyboardFocus() ?? false;

        var menu = ReadMenuShell();
        var occupancy = ReadInputOccupancy();
        var menuBindings = ReadMenuBindings();
        var moveBindings = ReadMoveBindings();
        var slotBindings = ReadInventorySlotBindings();

        if (!canReadWorld)
        {
            // Explicitly do NOT touch Game1.player or Game1.currentLocation before SaveLoaded or after invalidation.
            return new ObserveSnapshot(
                Phase: _session.Phase,
                IsWorldReady: false,
                WorldInvalidated: _session.WorldInvalidated,
                LoadGeneration: _session.LoadGeneration,
                SmapiTick: CurrentSmapiTick,
                GameTicks: Game1.ticks,
                IsActiveWindow: isActive,
                HasKeyboardFocus: hasFocus,
                Location: null,
                Player: null,
                ActionReadiness: null,
                Menu: menu,
                InputOccupancy: occupancy,
                MenuBindings: menuBindings,
                MoveBindings: moveBindings,
                InventorySlotBindings: slotBindings,
                PauseWhenOutOfFocus: Game1.options?.pauseWhenOutOfFocus);
        }

        var loc = Game1.currentLocation;
        var player = Game1.player;

        var locationSnap = loc == null
            ? null
            : new LocationMinimalSnapshot(
                Name: loc.Name ?? "",
                DisplayName: loc.DisplayName ?? "");

        PlayerMinimalSnapshot? playerSnap = null;
        if (player != null)
        {
            int curToolIndex = player.CurrentToolIndex;
            int itemCount = player.Items?.Count ?? 0;
            bool curIdxValid = curToolIndex >= 0 && curToolIndex < itemCount;
            Item? selectedItem = curIdxValid ? player.Items![curToolIndex] : null;
            bool hasTemp = player.TemporaryItem != null;
            bool stowed = player.netItemStowed.Value;
            Item? heldItem = player.CurrentItem;

            var selectedSnap = ProjectItem(curToolIndex, curIdxValid, selectedItem, isTemp: false, stowed: false, isHandSnapshot: false);
            var heldSnap = ProjectItem(hasTemp ? null : curToolIndex, true, heldItem, isTemp: hasTemp, stowed: stowed, isHandSnapshot: true);

            List<ItemSlotSnapshot>? watched = null;
            if (slotIndices is { Count: > 0 })
            {
                watched = new List<ItemSlotSnapshot>(slotIndices.Count);
                foreach (int idx in slotIndices)
                {
                    bool valid = idx >= 0 && idx < itemCount;
                    Item? slotItem = valid ? player.Items![idx] : null;
                    watched.Add(ProjectItem(idx, valid, slotItem, isTemp: false, stowed: false, isHandSnapshot: false));
                }
            }

            playerSnap = new PlayerMinimalSnapshot(
                PixelX: player.Position.X,
                PixelY: player.Position.Y,
                StandingPixelX: player.StandingPixel.X,
                StandingPixelY: player.StandingPixel.Y,
                TileX: (int)player.Tile.X,
                TileY: (int)player.Tile.Y,
                FacingDirection: player.FacingDirection,
                CanMove: player.CanMove,
                UsingTool: player.UsingTool,
                CurrentToolIndex: curToolIndex,
                SelectedSlot: selectedSnap,
                EffectiveHeldItem: heldSnap,
                WatchedSlots: watched);
        }

        var readiness = new ActionReadinessSnapshot(
            IsPlayerFree: Context.IsPlayerFree,
            IsActiveWindow: isActive,
            HasKeyboardFocus: hasFocus,
            Paused: Game1.paused,
            FreezeControls: Game1.freezeControls,
            EventUp: Game1.eventUp,
            GlobalFade: Game1.globalFade,
            FadeToBlack: Game1.fadeToBlack,
            IsWarping: Game1.isWarping,
            CurrentMinigameType: Game1.currentMinigame?.GetType().FullName);

        return new ObserveSnapshot(
            Phase: _session.Phase,
            IsWorldReady: true,
            WorldInvalidated: false,
            LoadGeneration: _session.LoadGeneration,
            SmapiTick: CurrentSmapiTick,
            GameTicks: Game1.ticks,
            IsActiveWindow: isActive,
            HasKeyboardFocus: hasFocus,
            Location: locationSnap,
            Player: playerSnap,
            ActionReadiness: readiness,
            Menu: menu,
            InputOccupancy: occupancy,
            MenuBindings: menuBindings,
            MoveBindings: moveBindings,
            InventorySlotBindings: slotBindings,
            PauseWhenOutOfFocus: Game1.options?.pauseWhenOutOfFocus);
    }

    public WorldNearbySnapshot? QueryNearbyCharacters(int radiusTiles, int maxCount, bool includeInvisible)
    {
        if (!_session.CanReadWorldObjects(Context.IsWorldReady))
            return null;
        var loc = Game1.currentLocation;
        var player = Game1.player;
        if (loc == null || player == null)
            return null;

        int originX = (int)player.Tile.X;
        int originY = (int)player.Tile.Y;
        var all = new List<NearbyCharacterSnapshot>();
        foreach (var npc in loc.characters)
        {
            if (npc == null)
                continue;
            int tx = (int)npc.Tile.X;
            int ty = (int)npc.Tile.Y;
            double dx = tx - originX;
            double dy = ty - originY;
            double dist = Math.Round(Math.Sqrt(dx * dx + dy * dy), 3);
            all.Add(new NearbyCharacterSnapshot(
                Name: npc.Name ?? "",
                DisplayName: npc.displayName ?? npc.Name ?? "",
                PixelX: npc.Position.X,
                PixelY: npc.Position.Y,
                TileX: tx,
                TileY: ty,
                FacingDirection: npc.FacingDirection,
                DistanceTiles: dist,
                IsVillager: npc.IsVillager,
                IsInvisible: npc.IsInvisible,
                IsMonster: npc.IsMonster));
        }

        var filtered = WorldQueryProjection.FilterAndSortCharacters(all, radiusTiles, maxCount, includeInvisible);
        return new WorldNearbySnapshot(
            LocationName: loc.Name ?? "",
            OriginTileX: originX,
            OriginTileY: originY,
            RadiusTiles: radiusTiles,
            MaxCount: maxCount,
            IncludeInvisible: includeInvisible,
            TotalInLocation: all.Count,
            Characters: filtered);
    }

    public WorldTileSnapshot? QueryTile(int x, int y, IReadOnlyList<string> layers)
    {
        if (!_session.CanReadWorldObjects(Context.IsWorldReady))
            return null;
        var loc = Game1.currentLocation;
        if (loc == null)
            return null;

        // Read lowercase field directly; NEVER touch uppercase loc.Map which triggers updateMap().
        var map = loc.map;
        string mapStatus = map == null ? "map_not_loaded" : "loaded";
        var layerSnaps = new List<TileLayerSnapshot>(layers.Count);
        foreach (string layerId in layers)
        {
            if (map == null)
            {
                layerSnaps.Add(new TileLayerSnapshot(layerId, "map_not_loaded", null, null, false, null, null, null));
                continue;
            }
            try
            {
                var layer = map.GetLayer(layerId);
                if (layer == null)
                {
                    layerSnaps.Add(new TileLayerSnapshot(layerId, "missing_layer", null, null, false, null, null, null));
                    continue;
                }
                if (x < 0 || y < 0 || x >= layer.LayerWidth || y >= layer.LayerHeight)
                {
                    layerSnaps.Add(new TileLayerSnapshot(layerId, "out_of_bounds", null, null, false, null, layer.LayerWidth, layer.LayerHeight));
                    continue;
                }
                var tile = layer.Tiles[x, y];
                if (tile == null)
                {
                    layerSnaps.Add(new TileLayerSnapshot(layerId, "empty", null, null, false, null, layer.LayerWidth, layer.LayerHeight));
                }
                else if (tile is xTile.Tiles.AnimatedTile anim)
                {
                    layerSnaps.Add(new TileLayerSnapshot(
                        layerId,
                        "tile",
                        anim.TileSheet?.Id,
                        anim.TileIndex,
                        IsAnimated: true,
                        FrameCount: anim.TileFrames?.Length ?? 0,
                        LayerWidth: layer.LayerWidth,
                        LayerHeight: layer.LayerHeight));
                }
                else
                {
                    layerSnaps.Add(new TileLayerSnapshot(
                        layerId,
                        "tile",
                        tile.TileSheet?.Id,
                        tile.TileIndex,
                        IsAnimated: false,
                        FrameCount: null,
                        LayerWidth: layer.LayerWidth,
                        LayerHeight: layer.LayerHeight));
                }
            }
            catch (Exception)
            {
                layerSnaps.Add(new TileLayerSnapshot(layerId, "read_error", null, null, false, null, null, null));
            }
        }

        TileObjectSnapshot objSnap;
        var key = new Microsoft.Xna.Framework.Vector2(x, y);
        if (loc.Objects != null && loc.Objects.TryGetValue(key, out var obj) && obj != null)
        {
            var proj = ProjectItem(null, true, obj, isTemp: false, stowed: false, isHandSnapshot: false);
            objSnap = new TileObjectSnapshot(
                Status: "present",
                Name: obj.Name,
                QualifiedItemId: proj.QualifiedItemId,
                TypeDefinitionId: proj.TypeDefinitionId,
                Stack: proj.Stack,
                ItemType: proj.ItemType,
                LegacyUnmigrated: proj.LegacyUnmigrated,
                Note: "read_from_objects_dict");
        }
        else
        {
            objSnap = new TileObjectSnapshot(
                Status: "none_in_objects_dict",
                Name: null,
                QualifiedItemId: null,
                TypeDefinitionId: null,
                Stack: null,
                ItemType: null,
                LegacyUnmigrated: false,
                Note: "absence_in_objects_dict_does_not_imply_walkable_or_no_furniture");
        }

        return new WorldTileSnapshot(
            LocationName: loc.Name ?? "",
            TileX: x,
            TileY: y,
            MapStatus: mapStatus,
            Layers: layerSnaps,
            Object: objSnap);
    }

    private static ItemSlotSnapshot ProjectItem(
        int? slotIndex,
        bool indexValid,
        Item? item,
        bool isTemp,
        bool stowed,
        bool isHandSnapshot)
    {
        if (!indexValid || item == null)
        {
            return ItemSlotProjection.ProjectRaw(
                slotIndex, indexValid, hasItem: false, isTemporaryItem: isTemp, itemStowed: stowed,
                typeDefinitionId: null, rawItemIdValue: null, rawStackValue: null, itemTypeName: null,
                isTool: false, isHandSnapshot: isHandSnapshot);
        }

        // Read backing NetString/NetInt values directly to avoid triggering Item.MigrateLegacyItemId().
        return ItemSlotProjection.ProjectRaw(
            slotIndex,
            indexValid: true,
            hasItem: true,
            isTemporaryItem: isTemp,
            itemStowed: stowed,
            typeDefinitionId: item.TypeDefinitionId,
            rawItemIdValue: item.itemId?.Value,
            rawStackValue: item.stack?.Value,
            itemTypeName: item.GetType().FullName,
            isTool: item is Tool,
            isHandSnapshot: isHandSnapshot);
    }

    private static IReadOnlyList<string> ReadMenuBindings() => ReadKeyboardButtons(Game1.options?.menuButton);

    private static IReadOnlyDictionary<string, IReadOnlyList<string>> ReadMoveBindings()
    {
        var opts = Game1.options;
        return new Dictionary<string, IReadOnlyList<string>>(StringComparer.Ordinal)
        {
            ["up"] = ReadKeyboardButtons(opts?.moveUpButton),
            ["down"] = ReadKeyboardButtons(opts?.moveDownButton),
            ["left"] = ReadKeyboardButtons(opts?.moveLeftButton),
            ["right"] = ReadKeyboardButtons(opts?.moveRightButton),
        };
    }

    private static IReadOnlyList<IReadOnlyList<string>> ReadInventorySlotBindings()
    {
        var opts = Game1.options;
        return new[]
        {
            ReadKeyboardButtons(opts?.inventorySlot1),
            ReadKeyboardButtons(opts?.inventorySlot2),
            ReadKeyboardButtons(opts?.inventorySlot3),
            ReadKeyboardButtons(opts?.inventorySlot4),
            ReadKeyboardButtons(opts?.inventorySlot5),
            ReadKeyboardButtons(opts?.inventorySlot6),
            ReadKeyboardButtons(opts?.inventorySlot7),
            ReadKeyboardButtons(opts?.inventorySlot8),
            ReadKeyboardButtons(opts?.inventorySlot9),
            ReadKeyboardButtons(opts?.inventorySlot10),
            ReadKeyboardButtons(opts?.inventorySlot11),
            ReadKeyboardButtons(opts?.inventorySlot12),
        };
    }

    private static IReadOnlyList<string> ReadKeyboardButtons(InputButton[]? bindings)
    {
        var list = new List<string>();
        if (bindings == null)
            return list;
        foreach (var b in bindings)
        {
            if (b.mouseLeft || b.mouseRight || b.key == Microsoft.Xna.Framework.Input.Keys.None)
                continue;
            string name = b.key.ToString();
            if (!list.Contains(name, StringComparer.OrdinalIgnoreCase))
                list.Add(name);
        }
        return list;
    }

    private static MenuShellSnapshot ReadMenuShell()
    {
        var active = Game1.activeClickableMenu;
        var chain = new List<string>();
        IClickableMenu? cursor = active;
        int depthGuard = 0;
        while (cursor != null && depthGuard < 16)
        {
            chain.Add(cursor.GetType().FullName ?? cursor.GetType().Name);
            cursor = cursor.GetChildMenu();
            depthGuard++;
        }

        return new MenuShellSnapshot(
            ActiveMenuType: active?.GetType().FullName,
            ChildMenuChain: chain,
            NextMenuCount: Game1.nextClickableMenu?.Count ?? 0,
            OverlayMenuType: Game1.overlayMenu?.GetType().FullName);
    }

    private static InputOccupancySnapshot ReadInputOccupancy()
    {
        return new InputOccupancySnapshot(
            ChatActive: Game1.chatBox?.isActive() ?? false,
            KeyboardSubscriberActive: Game1.keyboardDispatcher?.Subscriber != null,
            TextEntryActive: Game1.textEntry != null,
            EmoteMenuActive: Game1.emoteMenu != null);
    }
}
