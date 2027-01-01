using System.Diagnostics;
using System.Security.Cryptography;
using System.Text.Json;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using StardewDevBridge.Mod.Snapshots;
using StardewDevBridge.Mod.Transport;
using StardewModdingAPI;
using StardewModdingAPI.Events;
using StardewValley;

namespace StardewDevBridge.Mod;

/// <summary>
/// Formal C1 SMAPI bridge entry point.
/// Input execution path (locked at Decision Gate G): Windows foreground SendInput + SMAPI observation.
/// Contains NO SMAPI synthetic key injection (Helper.Input.Press) and NO focus-switching P/Invoke hooks.
/// </summary>
public sealed class ModEntry : StardewModdingAPI.Mod, IBridgeInputExecutor
{
    private readonly ConnectionInfoFile _connectionInfoFile = new();
    private readonly EventRingBuffer _eventRing = new(512);
    private readonly InputLeaseManager _lease = new();
    private readonly InputSessionCoordinator _inputSession = new();
    private WaitCoordinator? _waits;
    private TargetInputObserver? _observer;
    private SessionState? _session;
    private UiInspector? _uiInspector;
    private GameStateProjector? _projector;
    private MainThreadDispatcher? _dispatcher;
    private LoopbackJsonlServer? _server;
    private string? _lastAuthenticatedConnectionId;
    private int _cleanedUp;
    private bool _gameRunnerHooked;

    public override void Entry(IModHelper helper)
    {
        using var process = Process.GetCurrentProcess();
        int pid = process.Id;
        string processStartTimeUtc = process.StartTime.ToUniversalTime().ToString("O");
        string instanceId = Guid.NewGuid().ToString("N");
        string logTag = instanceId[..12];
        string bridgeVersion = ModManifest.Version.ToString();
        string entryPath = Path.Combine(helper.DirectoryPath, ModManifest.EntryDll ?? "");
        string entrySha256 = SessionState.ComputeFileSha256OrEmpty(entryPath);

        _session = new SessionState(
            instanceId: instanceId,
            logTag: logTag,
            pid: pid,
            processStartTimeUtc: processStartTimeUtc,
            bridgeVersion: bridgeVersion,
            bridgeEntryPath: entryPath,
            bridgeEntrySha256: entrySha256);

        _uiInspector = new UiInspector(_session);
        _projector = new GameStateProjector(helper, _session, _uiInspector);
        _waits = new WaitCoordinator(_eventRing);

        string token = Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant();
        _dispatcher = new MainThreadDispatcher(maxQueueDepth: 32, secretToRedact: token);

        _observer = new TargetInputObserver(
            _eventRing,
            _lease,
            pushEvent: payload => _server?.BroadcastEvent(payload));

        var router = new BridgeRouter(
            instanceId,
            logTag,
            bridgeVersion,
            token,
            _projector,
            _session,
            _eventRing,
            _lease,
            _observer,
            _waits,
            onAuthenticatedConnection: connId => Volatile.Write(ref _lastAuthenticatedConnectionId, connId),
            inputExecutor: this);

        _server = new LoopbackJsonlServer(
            router,
            _dispatcher,
            token,
            log: msg => Monitor.Log($"[DevBridge] {msg}", LogLevel.Warn),
            onConnectionClosed: connId =>
            {
                long smapiTick = _projector?.CurrentSmapiTick ?? 0;
                _eventRing.Append(smapiTick, Game1.ticks, "connection.closed", data: new { connectionId = connId });
                string? activeOp = _observer?.ActiveOpId;
                bool ownerDisconnected = _lease.OnConnectionClosed(connId, preserveWatchedButtons: !string.IsNullOrEmpty(activeOp));
                if (ownerDisconnected)
                {
                    if (!string.IsNullOrEmpty(activeOp))
                        _inputSession.ArmDisconnectTraceGrace(activeOp, InputSessionCoordinator.DefaultDisconnectGraceTicks);
                    else
                        _inputSession.ClearSubmitWindow();
                }
            });

        int port = _server.Start();

        var info = new BridgeConnectionInfo(
            ProtocolVersion: BridgeProtocol.ProtocolVersion,
            InstanceId: instanceId,
            LogTag: logTag,
            Pid: pid,
            ProcessStartTimeUtc: processStartTimeUtc,
            Host: "127.0.0.1",
            Port: port,
            Token: token,
            BridgeVersion: bridgeVersion,
            CreatedAtUtc: DateTime.UtcNow.ToString("O"));

        _connectionInfoFile.Write(info);

        // Log only non-sensitive instance marker; NEVER log token.
        Monitor.Log($"SDB-INSTANCE:{logTag}", LogLevel.Info);

        helper.ConsoleCommands.Add(
            "sdb_auth",
            "Manage DevBridge input lease (never accepts secrets): sdb_auth grant | revoke | clear_takeover | status",
            OnAuthConsoleCommand);

        helper.Events.GameLoop.GameLaunched += OnGameLaunched;
        helper.Events.GameLoop.SaveLoaded += OnSaveLoaded;
        helper.Events.GameLoop.Saving += OnSaving;
        helper.Events.GameLoop.Saved += OnSaved;
        helper.Events.GameLoop.ReturnedToTitle += OnReturnedToTitle;
        helper.Events.GameLoop.UpdateTicking += OnUpdateTickingLow;
        helper.Events.GameLoop.UpdateTicked += OnUpdateTickedLow;
        helper.Events.Input.ButtonPressed += OnButtonPressed;
        helper.Events.Input.ButtonReleased += OnButtonReleased;
        helper.Events.Input.MouseWheelScrolled += OnMouseWheelScrolled;
        helper.Events.Display.MenuChanged += OnMenuChanged;
        helper.Events.Display.Rendered += OnRendered;
        helper.Events.Display.RenderedActiveMenu += OnRenderedActiveMenu;
        AppDomain.CurrentDomain.ProcessExit += OnProcessExit;
    }

    public Task<BridgeResponse> ExecuteCursorMoveAsync(BridgeRequest request, string connectionId)
    {
        if (_session == null || _uiInspector == null || _projector == null)
            return Task.FromResult(BridgeResponse.Fail(request.Id, BridgeErrorCodes.InternalError, "Bridge not ready."));
        if (!request.Load.HasValue)
            return Task.FromResult(BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "input.cursor_move requires explicit 'load' generation."));

        string? opId = GetStr(request.Args, "opId");
        int? x = GetInt(request.Args, "x");
        int? y = GetInt(request.Args, "y");
        string space = GetStr(request.Args, "space") ?? "raw";
        string? expectedLayoutId = GetStr(request.Args, "expectedLayoutId");
        string? expectedMenuType = GetStr(request.Args, "expectedMenuType");
        var expectedMenuChain = GetStringList(request.Args, "expectedMenuChain");
        int? expectedActiveTab = GetInt(request.Args, "expectedActiveTab");

        if (string.IsNullOrWhiteSpace(opId) || x == null || y == null || space is not ("raw" or "ui"))
            return Task.FromResult(BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "input.cursor_move requires opId, x, y, and space ('raw'|'ui')."));

        var deadlineTicks = Stopwatch.GetTimestamp() + (long)(request.TimeoutMs * (Stopwatch.Frequency / 1000.0));
        var tcs = new TaskCompletionSource<BridgeResponse>(TaskCreationOptions.RunContinuationsAsynchronously);

        var enqueueTask = _dispatcher!.EnqueueAsync(request, deadlineTicks, () =>
        {
            if (!_session.ValidateLoadGeneration(request.Load))
            {
                var mismatch = BridgeResponse.Fail(request.Id, BridgeErrorCodes.LoadGenerationMismatch, "Load generation mismatch.", _projector.CurrentSmapiTick, _session.LoadGeneration);
                tcs.TrySetResult(mismatch);
                return mismatch;
            }

            var uiBefore = _uiInspector.Inspect(_projector.CurrentSmapiTick);
            var pre = PreflightEvaluator.Evaluate(BuildPreflightInput(
                connectionId, expectedMenuType, expectedLayoutId, expectedMenuChain, expectedActiveTab, uiBefore, targetButton: null));
            if (!pre.Allowed)
            {
                var failResp = BridgeResponse.Fail(request.Id, pre.PrimaryErrorCode ?? BridgeErrorCodes.PreflightFailed, string.Join(",", pre.Reasons), _projector.CurrentSmapiTick, _session.LoadGeneration);
                tcs.TrySetResult(failResp);
                return failResp;
            }

            int maxW = space == "ui" ? uiBefore.UiViewportWidth : uiBefore.ClientWidth;
            int maxH = space == "ui" ? uiBefore.UiViewportHeight : uiBefore.ClientHeight;
            if (maxW <= 0 || maxH <= 0 || x.Value < 0 || x.Value >= maxW || y.Value < 0 || y.Value >= maxH)
            {
                var oobResp = BridgeResponse.Fail(request.Id, BridgeErrorCodes.OutOfBounds, $"Cursor ({x.Value},{y.Value}) outside {space} bounds {maxW}x{maxH}.", _projector.CurrentSmapiTick, _session.LoadGeneration);
                tcs.TrySetResult(oobResp);
                return oobResp;
            }

            if (space == "ui")
                Game1.setMousePosition(x.Value, y.Value, ui_scale: true);
            else
                Game1.setMousePositionRaw(x.Value, y.Value);

            _eventRing.Append(_projector.CurrentSmapiTick, Game1.ticks, "input.cursor_moved", opId, new { x = x.Value, y = y.Value, space });

            var innerTask = _inputSession.RegisterCursorReadback(
                request.Id, opId, x.Value, y.Value, space, Game1.ticks, _session.LoadGeneration, deadlineTicks);
            _ = innerTask.ContinueWith(t => tcs.TrySetResult(t.Result), TaskScheduler.Default);
            return BridgeResponse.Ok(request.Id, new { queued = true });
        }, CancellationToken.None);

        _ = enqueueTask.ContinueWith(t =>
        {
            if (t.IsCompletedSuccessfully && t.Result.Status == "error")
                tcs.TrySetResult(t.Result);
        }, TaskScheduler.Default);

        return tcs.Task;
    }

    public BridgeResponse ExecuteInputArm(BridgeRequest request, string connectionId)
    {
        if (_session == null || _uiInspector == null || _projector == null || _observer == null)
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InternalError, "Bridge not ready.");
        if (!request.Load.HasValue)
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "input.arm requires explicit 'load' generation.");

        string? opId = GetStr(request.Args, "opId");
        string? action = GetStr(request.Args, "action");
        string? buttonName = GetStr(request.Args, "button");
        string? expectedMenuType = GetStr(request.Args, "expectedMenuType");
        string? expectedLayoutId = GetStr(request.Args, "expectedLayoutId");
        var expectedMenuChain = GetStringList(request.Args, "expectedMenuChain");
        int? expectedActiveTab = GetInt(request.Args, "expectedActiveTab");

        if (string.IsNullOrWhiteSpace(opId) || string.IsNullOrWhiteSpace(action) || string.IsNullOrWhiteSpace(buttonName))
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "input.arm requires opId, action, and button.");
        if (action is not ("press" or "click" or "move" or "scroll"))
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.UnsupportedAction, $"Action '{action}' is not supported.");

        if (action == "scroll")
        {
            if (!string.Equals(buttonName, "MouseWheel", StringComparison.OrdinalIgnoreCase))
                return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "Action 'scroll' only supports button 'MouseWheel'.");

            var scrollUi = _uiInspector.Inspect(_projector.CurrentSmapiTick);
            var scrollPre = PreflightEvaluator.Evaluate(BuildPreflightInput(
                connectionId, expectedMenuType, expectedLayoutId, expectedMenuChain, expectedActiveTab, scrollUi, targetButton: null));
            if (!scrollPre.Allowed)
                return BridgeResponse.Fail(request.Id, scrollPre.PrimaryErrorCode ?? BridgeErrorCodes.PreflightFailed, string.Join(",", scrollPre.Reasons), _projector.CurrentSmapiTick, _session.LoadGeneration);

            if (!_lease.TryRegisterOp(opId, out string? scrollReject))
                return BridgeResponse.Fail(request.Id, scrollReject ?? BridgeErrorCodes.Busy, $"Op rejected: {scrollReject}.", _projector.CurrentSmapiTick, _session.LoadGeneration);

            var scrollRec = _observer.StartTrace(opId, _session.LoadGeneration, new[] { "MouseWheel" }, _projector.CurrentSmapiTick, Game1.ticks);
            int scrollWheelValue = Game1.input.GetMouseState().ScrollWheelValue;
            var scrollArmEv = _eventRing.Append(_projector.CurrentSmapiTick, Game1.ticks, "input.armed", opId, new
            {
                action,
                button = "MouseWheel",
                source = "windows_sendinput",
                layoutId = scrollUi.LayoutId,
                scrollWheelValue
            });

            return BridgeResponse.Ok(request.Id, new
            {
                opId,
                action,
                ready = true,
                source = "windows_sendinput",
                button = "MouseWheel",
                armSeq = scrollArmEv.Seq,
                startCursorSeq = scrollRec.StartCursorSeq,
                smapiTick = _projector.CurrentSmapiTick,
                gameTicks = Game1.ticks,
                layoutId = scrollUi.LayoutId,
                menuChain = scrollUi.MenuChain,
                overlayMenuType = scrollUi.OverlayMenuType,
                activeTab = scrollUi.ActiveTab,
                mouseRawX = scrollUi.MouseRawX,
                mouseRawY = scrollUi.MouseRawY,
                mouseUiX = scrollUi.MouseUiX,
                mouseUiY = scrollUi.MouseUiY,
                scrollWheelValue
            }, tick: _projector.CurrentSmapiTick, load: _session.LoadGeneration);
        }

        if (!Enum.TryParse<SButton>(buttonName, true, out var sButton))
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, $"Unknown button '{buttonName}'.");
        if (action == "click" && sButton != SButton.MouseLeft)
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "Action 'click' only supports button 'MouseLeft'.");
        if (action == "move" && (Game1.activeClickableMenu != null || !Context.IsPlayerFree))
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.PreflightFailed, "player_not_free_for_move", _projector.CurrentSmapiTick, _session.LoadGeneration);

        var ui = _uiInspector.Inspect(_projector.CurrentSmapiTick);
        var pre = PreflightEvaluator.Evaluate(BuildPreflightInput(
            connectionId, expectedMenuType, expectedLayoutId, expectedMenuChain, expectedActiveTab, ui, sButton));
        if (!pre.Allowed)
            return BridgeResponse.Fail(request.Id, pre.PrimaryErrorCode ?? BridgeErrorCodes.PreflightFailed, string.Join(",", pre.Reasons), _projector.CurrentSmapiTick, _session.LoadGeneration);

        if (!_lease.TryRegisterOp(opId, out string? reject))
            return BridgeResponse.Fail(request.Id, reject ?? BridgeErrorCodes.Busy, $"Op rejected: {reject}.", _projector.CurrentSmapiTick, _session.LoadGeneration);

        var rec = _observer.StartTrace(opId, _session.LoadGeneration, new[] { sButton.ToString() }, _projector.CurrentSmapiTick, Game1.ticks);
        var armEv = _eventRing.Append(_projector.CurrentSmapiTick, Game1.ticks, "input.armed", opId, new
        {
            action,
            button = sButton.ToString(),
            source = "windows_sendinput",
            layoutId = ui.LayoutId
        });
        _inputSession.MarkSubmitWindow(opId);

        return BridgeResponse.Ok(request.Id, new
        {
            opId,
            action,
            ready = true,
            source = "windows_sendinput",
            button = sButton.ToString(),
            armSeq = armEv.Seq,
            startCursorSeq = rec.StartCursorSeq,
            smapiTick = _projector.CurrentSmapiTick,
            gameTicks = Game1.ticks,
            layoutId = ui.LayoutId,
            menuChain = ui.MenuChain,
            overlayMenuType = ui.OverlayMenuType,
            activeTab = ui.ActiveTab
        }, tick: _projector.CurrentSmapiTick, load: _session.LoadGeneration);
    }

    public BridgeResponse ExecuteInputFinish(BridgeRequest request, string connectionId)
    {
        if (_session == null || _projector == null || _observer == null)
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InternalError, "Bridge not ready.");

        string? opId = GetStr(request.Args, "opId");
        bool submitted = GetBool(request.Args, "submitted") ?? false;
        string reason = GetStr(request.Args, "reason") ?? "finished";

        if (string.IsNullOrWhiteSpace(opId))
            return BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidField, "input.finish requires opId.");

        if (submitted)
            _lease.MarkOpSubmitted(opId);
        _lease.EndOp(opId);
        _inputSession.ClearSubmitWindow();
        _inputSession.ClearDisconnectTraceGrace(opId);

        var stopped = _observer.StopTrace(opId, reason, _projector.CurrentSmapiTick, Game1.ticks);
        return BridgeResponse.Ok(request.Id, new
        {
            opId,
            submitted,
            stopped = stopped != null,
            audit = stopped?.ToDto()
        }, tick: _projector.CurrentSmapiTick, load: _session.LoadGeneration);
    }

    private PreflightCheckInput BuildPreflightInput(
        string connectionId,
        string? expectedMenuType,
        string? expectedLayoutId,
        IReadOnlyList<string>? expectedMenuChain,
        int? expectedActiveTab,
        UiInspectSnapshot ui,
        SButton? targetButton)
    {
        int gen = _session?.LoadGeneration ?? 0;
        var leaseSnap = _lease.GetSnapshot();
        string? actualMenu = ui.MenuChain.Count > 0 ? ui.MenuChain[0].Type : null;
        var actualChain = ui.MenuChain.Select(n => n.Type).ToArray();
        bool alreadyDown = targetButton.HasValue && Helper.Input.IsDown(targetButton.Value);
        bool suppressed = targetButton.HasValue && Helper.Input.IsSuppressed(targetButton.Value);
        bool modConflict = Helper.Input.IsDown(SButton.LeftShift) || Helper.Input.IsDown(SButton.RightShift)
            || Helper.Input.IsDown(SButton.LeftControl) || Helper.Input.IsDown(SButton.RightControl)
            || Helper.Input.IsDown(SButton.LeftAlt) || Helper.Input.IsDown(SButton.RightAlt);

        return new PreflightCheckInput(
            RequireLease: true,
            LeaseAuthorized: _lease.IsAuthorizedFor(connectionId, gen),
            IsActiveWindow: ui.IsActiveWindow,
            HasKeyboardFocus: ui.HasKeyboardFocus,
            IsSinglePlayer: !Context.IsMultiplayer && !Context.IsSplitScreen,
            IsWorldReady: Context.IsWorldReady,
            WorldInvalidated: _session?.WorldInvalidated ?? true,
            HasActiveOp: leaseSnap.ActiveOpId != null,
            ExpectedMenuType: expectedMenuType,
            ActualMenuType: actualMenu,
            ExpectedLayoutId: expectedLayoutId,
            ActualLayoutId: ui.LayoutId,
            TargetAlreadyDown: alreadyDown,
            TargetSuppressed: suppressed,
            ModifierConflict: modConflict,
            UserTakeoverDetected: leaseSnap.UserTakeoverDetected,
            ChatActive: Game1.chatBox?.isActive() ?? false,
            TextEntryActive: Game1.textEntry != null,
            OverlayMenuType: ui.OverlayMenuType,
            KeyboardSubscriberActive: Game1.keyboardDispatcher?.Subscriber != null,
            EmoteMenuActive: Game1.emoteMenu != null,
            ExpectedMenuChain: expectedMenuChain,
            ActualMenuChain: actualChain,
            ExpectedActiveTab: expectedActiveTab,
            ActualActiveTab: ui.ActiveTab);
    }

    private void OnAuthConsoleCommand(string command, string[] args)
    {
        if (_session == null)
            return;

        string sub = args.Length > 0 ? args[0].ToLowerInvariant() : "status";
        switch (sub)
        {
            case "grant":
                string? connId = Volatile.Read(ref _lastAuthenticatedConnectionId);
                if (string.IsNullOrEmpty(connId))
                {
                    Monitor.Log("[sdb_auth] No authenticated client connection to grant.", LogLevel.Warn);
                    return;
                }
                _lease.Grant(connId, _session.LoadGeneration);
                Monitor.Log($"[sdb_auth] Granted lease to connection={connId}, load={_session.LoadGeneration}.", LogLevel.Info);
                break;

            case "clear_takeover":
                _lease.ClearUserTakeover();
                Monitor.Log("[sdb_auth] Cleared user takeover flag.", LogLevel.Info);
                break;

            case "revoke":
                _inputSession.ClearSubmitWindow();
                _lease.Revoke("console_revoked");
                _waits?.CancelAll("Lease revoked by console.");
                Monitor.Log("[sdb_auth] Lease revoked.", LogLevel.Info);
                break;

            default:
                var snap = _lease.GetSnapshot();
                Monitor.Log($"[sdb_auth] authorized={snap.Authorized}, owner={snap.OwnerConnectionId ?? "none"}, load={snap.BoundLoadGeneration?.ToString() ?? "none"}, activeOp={snap.ActiveOpId ?? "none"}, takeover={snap.UserTakeoverDetected}", LogLevel.Info);
                break;
        }
    }

    private void OnGameLaunched(object? sender, GameLaunchedEventArgs e)
    {
        _session?.OnGameLaunched();
        if (!_gameRunnerHooked && GameRunner.instance != null)
        {
            GameRunner.instance.Deactivated += OnWindowDeactivated;
            GameRunner.instance.Activated += OnWindowActivated;
            _gameRunnerHooked = true;
        }
    }

    private void OnWindowDeactivated(object? sender, EventArgs e)
    {
        var (subOpId, samplesBetween) = _inputSession.CaptureDeactivateWindow();
        long smapiTick = _projector?.CurrentSmapiTick ?? 0;
        if (_observer != null)
            _observer.OnFocusChanged(active: false, smapiTick, Game1.ticks, samplesBetween, subOpId);
        else
            _eventRing.Append(smapiTick, Game1.ticks, "focus.deactivated", subOpId, new { active = false, samplesBetweenSubmitAndDeactivate = samplesBetween });
    }

    private void OnWindowActivated(object? sender, EventArgs e)
    {
        _observer?.OnFocusChanged(active: true, _projector?.CurrentSmapiTick ?? 0, Game1.ticks);
    }

    private void OnSaveLoaded(object? sender, SaveLoadedEventArgs e)
    {
        if (_session == null)
            return;
        int gen = _session.OnSaveLoaded();
        _inputSession.CancelAll("save_loaded");
        _lease.OnLoadGenerationChanged(gen);
        _observer?.ResetForLoadChange("save_loaded");
        _waits?.CancelAll("Load generation changed.");
        _eventRing.Clear();
        _eventRing.Append(_projector?.CurrentSmapiTick ?? 0, Game1.ticks, "load.changed", data: new { loadGeneration = gen });
        Monitor.Log($"SDB-LOAD:{_session.LogTag}:gen={gen}", LogLevel.Trace);
    }

    private void OnSaving(object? sender, SavingEventArgs e)
    {
        _session?.OnSaving();
        _inputSession.ClearSubmitWindow();
        _lease.Revoke("saving");
    }

    private void OnSaved(object? sender, SavedEventArgs e) => _session?.OnSaved();

    private void OnReturnedToTitle(object? sender, ReturnedToTitleEventArgs e)
    {
        _session?.OnReturnedToTitle();
        _inputSession.CancelAll("returned_to_title");
        _lease.OnWorldInvalidated();
        _observer?.ResetForLoadChange("returned_to_title");
        _waits?.CancelAll("Returned to title.");
        _eventRing.Clear();
    }

    private void OnButtonPressed(object? sender, ButtonPressedEventArgs e)
    {
        if (_observer == null)
            return;
        _observer.OnButtonPressed(
            e.Button.ToString(),
            Helper.Input.IsSuppressed(e.Button),
            Helper.Input.IsDown(e.Button),
            _projector?.CurrentSmapiTick ?? 0,
            Game1.ticks,
            Game1.activeClickableMenu?.GetType().FullName);
    }

    private void OnButtonReleased(object? sender, ButtonReleasedEventArgs e)
    {
        if (_observer == null)
            return;
        _observer.OnButtonReleased(
            e.Button.ToString(),
            Helper.Input.IsSuppressed(e.Button),
            Helper.Input.IsDown(e.Button),
            _projector?.CurrentSmapiTick ?? 0,
            Game1.ticks,
            Game1.activeClickableMenu?.GetType().FullName);
    }

    private void OnMouseWheelScrolled(object? sender, MouseWheelScrolledEventArgs e)
    {
        _observer?.OnMouseWheelScrolled(
            e.OldValue,
            e.NewValue,
            e.Delta,
            _projector?.CurrentSmapiTick ?? 0,
            Game1.ticks,
            Game1.activeClickableMenu?.GetType().FullName);
    }

    private void OnMenuChanged(object? sender, MenuChangedEventArgs e)
    {
        _eventRing.Append(
            _projector?.CurrentSmapiTick ?? 0,
            Game1.ticks,
            "menu.changed",
            data: new
            {
                oldMenu = e.OldMenu?.GetType().FullName,
                newMenu = e.NewMenu?.GetType().FullName
            });
    }

    private void OnRendered(object? sender, RenderedEventArgs e) => _uiInspector?.IncrementDrawSeq();
    private void OnRenderedActiveMenu(object? sender, RenderedActiveMenuEventArgs e) => _uiInspector?.IncrementMenuDrawSeq();

    [EventPriority(EventPriority.Low)]
    private void OnUpdateTickingLow(object? sender, UpdateTickingEventArgs e)
    {
        bool forceRecord = _inputSession.IsTrackingSubmitWindow;
        _inputSession.RecordSampleCycle();
        if (_observer == null || _observer.ActiveOpId == null)
            return;

        string? menuType = Game1.activeClickableMenu?.GetType().FullName;
        foreach (string btnName in _lease.GetSnapshot().WatchedButtons)
        {
            if (Enum.TryParse<SButton>(btnName, ignoreCase: true, out var btn))
            {
                _observer.OnLateUpdateTicking(
                    btnName,
                    Helper.Input.IsDown(btn),
                    Helper.Input.IsSuppressed(btn),
                    e.Ticks,
                    Game1.ticks,
                    menuType,
                    forceRecord: forceRecord);
            }
        }
    }

    [EventPriority(EventPriority.Low)]
    private void OnUpdateTickedLow(object? sender, UpdateTickedEventArgs e)
    {
        if (_session == null || _projector == null || _uiInspector == null)
            return;

        _projector.SetSmapiTick(e.Ticks);

        string? readyMarker = _session.TryEmitReadyMarker(e.Ticks);
        if (readyMarker != null)
            Monitor.Log(readyMarker, LogLevel.Info);

        if (_session.UpdateWorldReadyObservation(Context.IsWorldReady))
        {
            _inputSession.CancelAll("world_invalidated");
            _lease.OnWorldInvalidated();
            _observer?.ResetForLoadChange("world_invalidated");
            _waits?.CancelAll("World invalidated.");
        }

        // Complete any pending independent cursor readback from a prior tick.
        var uiNow = _uiInspector.Inspect(e.Ticks);
        _inputSession.CompletePendingCursorReadbackIfReady(new CursorReadbackValues(
            uiNow.MouseRawX, uiNow.MouseRawY, uiNow.MouseUiX, uiNow.MouseUiY,
            uiNow.LayoutId, uiNow.MenuChain, uiNow.IsActiveWindow, uiNow.HasKeyboardFocus,
            e.Ticks, Game1.ticks, uiNow.OverlayMenuType, uiNow.ActiveTab));

        if (_observer != null && _observer.ActiveOpId != null)
        {
            bool canReadWorld = _session.CanReadWorldObjects(Context.IsWorldReady);
            float? px = canReadWorld ? Game1.player?.Position.X : null;
            float? py = canReadWorld ? Game1.player?.Position.Y : null;
            string? menuType = Game1.activeClickableMenu?.GetType().FullName;
            var kbState = Game1.input.GetKeyboardState();
            var msState = Game1.input.GetMouseState();

            foreach (string btnName in _lease.GetSnapshot().WatchedButtons)
            {
                if (!Enum.TryParse<SButton>(btnName, ignoreCase: true, out var btn))
                    continue;
                _observer.OnLateUpdateTicked(
                    btnName,
                    Helper.Input.IsDown(btn),
                    IsGameVisibleDown(btn, kbState, msState),
                    e.Ticks,
                    Game1.ticks,
                    menuType,
                    px,
                    py,
                    forceRecord: _inputSession.IsTrackingSubmitWindow);
            }
        }

        // Close out traces gracefully after disconnect so button_released edges remain observable.
        string? graceExpiredOpId = _inputSession.TickDisconnectTraceGrace();
        if (graceExpiredOpId != null)
            _observer?.StopTrace(graceExpiredOpId, "owner_disconnected_settled", e.Ticks, Game1.ticks);

        _dispatcher?.DrainOnMainThread(maxItemsPerTick: 8);
        _waits?.Tick(e.Ticks, _uiInspector.CaptureControlReadiness());
    }

    private static bool IsGameVisibleDown(
        SButton button,
        Microsoft.Xna.Framework.Input.KeyboardState kb,
        Microsoft.Xna.Framework.Input.MouseState ms)
    {
        if (button == SButton.MouseLeft) return ms.LeftButton == Microsoft.Xna.Framework.Input.ButtonState.Pressed;
        if (button == SButton.MouseRight) return ms.RightButton == Microsoft.Xna.Framework.Input.ButtonState.Pressed;
        if (button == SButton.MouseMiddle) return ms.MiddleButton == Microsoft.Xna.Framework.Input.ButtonState.Pressed;
        if (button.TryGetKeyboard(out var key)) return kb.IsKeyDown(key);
        return false;
    }

    private static string? GetStr(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var p) && p.ValueKind == JsonValueKind.String
            ? p.GetString()
            : null;

    private static int? GetInt(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var p) && p.ValueKind == JsonValueKind.Number && p.TryGetInt32(out int v)
            ? v
            : null;

    private static bool? GetBool(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var p)
            ? p.ValueKind switch { JsonValueKind.True => true, JsonValueKind.False => false, _ => null }
            : null;

    private static IReadOnlyList<string>? GetStringList(JsonElement obj, string key)
    {
        if (obj.ValueKind != JsonValueKind.Object || !obj.TryGetProperty(key, out var p) || p.ValueKind != JsonValueKind.Array)
            return null;
        var list = new List<string>();
        foreach (var item in p.EnumerateArray())
        {
            if (item.ValueKind == JsonValueKind.String && item.GetString() is { } s)
                list.Add(s);
        }
        return list;
    }

    private void OnProcessExit(object? sender, EventArgs e) => Cleanup();

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            AppDomain.CurrentDomain.ProcessExit -= OnProcessExit;
            if (_gameRunnerHooked && GameRunner.instance != null)
            {
                GameRunner.instance.Deactivated -= OnWindowDeactivated;
                GameRunner.instance.Activated -= OnWindowActivated;
                _gameRunnerHooked = false;
            }
            Cleanup();
        }
        base.Dispose(disposing);
    }

    private void Cleanup()
    {
        if (Interlocked.Exchange(ref _cleanedUp, 1) != 0)
            return;

        _inputSession.CancelAll("Bridge shutting down.");
        _waits?.CancelAll("Bridge shutting down.");
        _server?.Dispose();
        _connectionInfoFile.CleanupOwnFile();
    }
}
