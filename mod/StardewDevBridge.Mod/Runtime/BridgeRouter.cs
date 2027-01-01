using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Snapshots;

namespace StardewDevBridge.Mod.Runtime;

public sealed record BridgeStatusSnapshot(
    string InstanceId,
    string LogTag,
    int Pid,
    string ProcessStartTimeUtc,
    int LoadGeneration,
    string Phase,
    bool IsWorldReady,
    bool IsActiveWindow,
    bool IsSinglePlayer,
    bool ReadOnly,
    bool InputAuthorized,
    string GameVersion,
    string SmapiVersion,
    string BridgeVersion,
    bool ReadyMarkerEmitted,
    long? ReadyTick,
    long SmapiTick,
    int GameTicks);

public sealed record ModRegistryEntry(
    string UniqueId,
    string Name,
    string Version,
    bool IsContentPack,
    bool RegistryOnly);

public sealed record ModsListSnapshot(
    string InstanceId,
    int LoadGeneration,
    long SmapiTick,
    IReadOnlyList<ModRegistryEntry> Mods);

public sealed record LocationMinimalSnapshot(string Name, string DisplayName);

public sealed record PlayerMinimalSnapshot(
    float PixelX,
    float PixelY,
    int StandingPixelX,
    int StandingPixelY,
    int TileX,
    int TileY,
    int FacingDirection,
    bool CanMove,
    bool UsingTool,
    int CurrentToolIndex = -1,
    ItemSlotSnapshot? SelectedSlot = null,
    ItemSlotSnapshot? EffectiveHeldItem = null,
    IReadOnlyList<ItemSlotSnapshot>? WatchedSlots = null);

public sealed record ActionReadinessSnapshot(
    bool IsPlayerFree,
    bool IsActiveWindow,
    bool HasKeyboardFocus,
    bool Paused,
    bool FreezeControls,
    bool EventUp,
    bool GlobalFade,
    bool FadeToBlack,
    bool IsWarping,
    string? CurrentMinigameType);

public sealed record MenuShellSnapshot(
    string? ActiveMenuType,
    IReadOnlyList<string> ChildMenuChain,
    int NextMenuCount,
    string? OverlayMenuType);

public sealed record InputOccupancySnapshot(
    bool ChatActive,
    bool KeyboardSubscriberActive,
    bool TextEntryActive,
    bool EmoteMenuActive);

public sealed record ObserveSnapshot(
    string Phase,
    bool IsWorldReady,
    bool WorldInvalidated,
    int LoadGeneration,
    long SmapiTick,
    int GameTicks,
    bool IsActiveWindow,
    bool HasKeyboardFocus,
    LocationMinimalSnapshot? Location,
    PlayerMinimalSnapshot? Player,
    ActionReadinessSnapshot? ActionReadiness,
    MenuShellSnapshot Menu,
    InputOccupancySnapshot InputOccupancy,
    IReadOnlyList<string>? MenuBindings = null,
    IReadOnlyDictionary<string, IReadOnlyList<string>>? MoveBindings = null,
    IReadOnlyList<IReadOnlyList<string>>? InventorySlotBindings = null,
    bool? PauseWhenOutOfFocus = null);

public interface IBridgeInputExecutor
{
    Task<BridgeResponse> ExecuteCursorMoveAsync(BridgeRequest request, string connectionId);
    BridgeResponse ExecuteInputArm(BridgeRequest request, string connectionId);
    BridgeResponse ExecuteInputFinish(BridgeRequest request, string connectionId);
}

public interface IBridgeReadProvider
{
    BridgeStatusSnapshot GetStatus();
    ModsListSnapshot GetModsList();
    ObserveSnapshot ObserveMinimal() => ObserveMinimal(null);
    ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices);
    WorldNearbySnapshot? QueryNearbyCharacters(int radiusTiles, int maxCount, bool includeInvisible) => null;
    WorldTileSnapshot? QueryTile(int x, int y, IReadOnlyList<string> layers) => null;
    object? InspectUi() => null;
    ControlReadinessInput? GetControlReadiness() => null;
    int CurrentGameTicks => 0;
    long CurrentSmapiTick { get; }
}

public sealed class ConnectionSessionState
{
    public string ConnectionId { get; init; } = Guid.NewGuid().ToString("N")[..12];
    public bool Authenticated { get; set; }
    public string? ClientName { get; set; }
}

public sealed record RouteDecision(
    bool DispatchToMainThread,
    BridgeResponse? ImmediateResponse,
    Func<BridgeResponse>? MainThreadHandler,
    bool CloseConnectionAfterResponse = false,
    Func<Task<BridgeResponse>>? AsyncHandler = null);

public sealed class BridgeRouter
{
    private readonly string _instanceId;
    private readonly string _logTag;
    private readonly string _bridgeVersion;
    private readonly byte[] _expectedTokenUtf8;
    private readonly IBridgeReadProvider _readProvider;
    private readonly SessionState? _sessionState;
    private readonly EventRingBuffer? _eventRing;
    private readonly InputLeaseManager? _lease;
    private readonly TargetInputObserver? _observer;
    private readonly WaitCoordinator? _waits;
    private readonly Action<string>? _onAuthenticatedConnection;
    private readonly IBridgeInputExecutor? _inputExecutor;

    public BridgeRouter(
        string instanceId,
        string logTag,
        string bridgeVersion,
        string token,
        IBridgeReadProvider readProvider,
        SessionState? sessionState = null,
        EventRingBuffer? eventRing = null,
        InputLeaseManager? lease = null,
        TargetInputObserver? observer = null,
        WaitCoordinator? waits = null,
        Action<string>? onAuthenticatedConnection = null,
        IBridgeInputExecutor? inputExecutor = null)
    {
        _instanceId = instanceId;
        _logTag = logTag;
        _bridgeVersion = bridgeVersion;
        _expectedTokenUtf8 = Encoding.UTF8.GetBytes(token);
        _readProvider = readProvider;
        _sessionState = sessionState;
        _eventRing = eventRing;
        _lease = lease;
        _observer = observer;
        _waits = waits;
        _onAuthenticatedConnection = onAuthenticatedConnection;
        _inputExecutor = inputExecutor;
    }

    public RouteDecision Route(BridgeRequest request, ConnectionSessionState session)
    {
        if (string.Equals(request.Op, "hello", StringComparison.Ordinal))
            return HandleHello(request, session);

        if (!session.Authenticated)
        {
            return new RouteDecision(
                DispatchToMainThread: false,
                ImmediateResponse: BridgeResponse.Fail(
                    request.Id,
                    BridgeErrorCodes.AuthRequired,
                    "Authenticate with 'hello' first."),
                MainThreadHandler: null);
        }

        if (BridgeProtocol.IsMutatingOp(request.Op))
        {
            if (_inputExecutor != null && request.Op is "input.move" or "input.scroll" or "input.press" or "input.click")
            {
                return new RouteDecision(
                    DispatchToMainThread: false,
                    ImmediateResponse: BridgeResponse.Fail(
                        request.Id,
                        BridgeErrorCodes.UnsupportedAction,
                        $"Direct '{request.Op}' is not supported on the bridge socket; use the Host Windows-foreground executor with input.arm/input.cursor_move."),
                    MainThreadHandler: null);
            }

            return new RouteDecision(
                DispatchToMainThread: false,
                ImmediateResponse: BridgeResponse.Fail(
                    request.Id,
                    BridgeErrorCodes.ReadOnlyRejected,
                    $"Operation '{request.Op}' is rejected in read-only mode."),
                MainThreadHandler: null);
        }

        return request.Op switch
        {
            "ping" => DispatchSimple(request, () => BridgeResponse.Ok(
                request.Id,
                new { pong = true, instanceId = _instanceId, logTag = _logTag },
                tick: _readProvider.CurrentSmapiTick,
                load: _sessionState?.LoadGeneration)),

            "status" => DispatchSimple(request, () =>
            {
                var snap = _readProvider.GetStatus();
                return BridgeResponse.Ok(request.Id, snap, tick: snap.SmapiTick, load: snap.LoadGeneration);
            }),

            "mods.list" => DispatchSimple(request, () =>
            {
                var snap = _readProvider.GetModsList();
                return BridgeResponse.Ok(request.Id, snap, tick: snap.SmapiTick, load: snap.LoadGeneration);
            }),

            "observe" => HandleObserve(request),
            "world.nearby" => HandleWorldNearby(request),
            "world.tile" => HandleWorldTile(request),

            "ui.inspect" => DispatchSimple(request, () =>
            {
                var ui = _readProvider.InspectUi();
                if (ui == null)
                    return BridgeResponse.Fail(request.Id, BridgeErrorCodes.UnknownOp, "UI inspector is not configured.");
                return BridgeResponse.Ok(request.Id, ui, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration);
            }),

            "events.since" => HandleEventsSince(request),
            "trace.start" => HandleTraceStart(request),
            "trace.stop" => HandleTraceStop(request),
            "op.audit" => HandleOpAudit(request),
            "op.cancel" => HandleOpCancel(request),
            "auth.status" => HandleAuthStatus(request, session),
            "auth.revoke" => HandleAuthRevoke(request),
            "wait" => HandleWait(request),
            "input.cursor_move" => HandleInputCursorMove(request, session),
            "input.arm" => HandleInputSync(request, session, (r, cid) => _inputExecutor!.ExecuteInputArm(r, cid)),
            "input.finish" => HandleInputSync(request, session, (r, cid) => _inputExecutor!.ExecuteInputFinish(r, cid)),

            _ => new RouteDecision(
                DispatchToMainThread: false,
                ImmediateResponse: BridgeResponse.Fail(
                    request.Id,
                    BridgeErrorCodes.UnknownOp,
                    $"Unknown operation '{request.Op}'."),
                MainThreadHandler: null)
        };
    }

    private RouteDecision HandleObserve(BridgeRequest request)
    {
        IReadOnlyList<int>? slotIndices = null;
        if (request.Args.ValueKind == JsonValueKind.Object && request.Args.TryGetProperty("slotIndices", out var prop))
        {
            if (prop.ValueKind != JsonValueKind.Array)
                return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "observe 'slotIndices' must be an array of integers.");
            var list = new List<int>();
            foreach (var elem in prop.EnumerateArray())
            {
                if (elem.ValueKind != JsonValueKind.Number || !elem.TryGetInt32(out int idx) || idx is < 0 or > 11)
                    return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "observe 'slotIndices' entries must be integers in 0..11.");
                list.Add(idx);
            }
            if (list.Count > 2)
                return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "observe 'slotIndices' accepts at most 2 hotbar indices.");
            slotIndices = list;
        }

        return DispatchSimple(request, () =>
        {
            var snap = _readProvider.ObserveMinimal(slotIndices);
            return BridgeResponse.Ok(request.Id, snap, tick: snap.SmapiTick, load: snap.LoadGeneration);
        });
    }

    private RouteDecision HandleWorldNearby(BridgeRequest request)
    {
        int radiusTiles = (int)(TryGetInt64(request.Args, "radiusTiles") ?? 12);
        int maxCount = (int)(TryGetInt64(request.Args, "maxCount") ?? 20);
        bool includeInvisible = TryGetBool(request.Args, "includeInvisible") ?? true;
        if (radiusTiles is < 1 or > 32)
            return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "world.nearby 'radiusTiles' must be in 1..32.");
        if (maxCount is < 1 or > 50)
            return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "world.nearby 'maxCount' must be in 1..50.");

        return DispatchSimple(request, () =>
        {
            var snap = _readProvider.QueryNearbyCharacters(radiusTiles, maxCount, includeInvisible);
            if (snap == null)
                return BridgeResponse.Fail(request.Id, BridgeErrorCodes.PreflightFailed, "World is not ready for nearby character query.", _readProvider.CurrentSmapiTick, _sessionState?.LoadGeneration);
            return BridgeResponse.Ok(request.Id, snap, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration);
        });
    }

    private RouteDecision HandleWorldTile(BridgeRequest request)
    {
        long? xLong = TryGetInt64(request.Args, "x");
        long? yLong = TryGetInt64(request.Args, "y");
        if (!xLong.HasValue || !yLong.HasValue)
            return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "world.tile requires integer 'x' and 'y'.");

        IReadOnlyList<string> layers = TryGetStringList(request.Args, "layers");
        if (layers.Count == 0)
            layers = new[] { "Back", "Buildings", "Front", "AlwaysFront" };
        else if (layers.Count > 8)
            return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "world.tile accepts at most 8 layers per request.");

        int x = (int)Math.Clamp(xLong.Value, int.MinValue, int.MaxValue);
        int y = (int)Math.Clamp(yLong.Value, int.MinValue, int.MaxValue);

        return DispatchSimple(request, () =>
        {
            var snap = _readProvider.QueryTile(x, y, layers);
            if (snap == null)
                return BridgeResponse.Fail(request.Id, BridgeErrorCodes.PreflightFailed, "World is not ready for tile query.", _readProvider.CurrentSmapiTick, _sessionState?.LoadGeneration);
            return BridgeResponse.Ok(request.Id, snap, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration);
        });
    }

    private RouteDecision DispatchSimple(BridgeRequest request, Func<BridgeResponse> inner) =>
        new(
            DispatchToMainThread: true,
            ImmediateResponse: null,
            MainThreadHandler: () =>
            {
                if (!CheckLoad(request, out var mismatch))
                    return mismatch!;
                return inner();
            });

    private RouteDecision HandleEventsSince(BridgeRequest request)
    {
        if (_eventRing == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Event ring buffer is not configured.");

        long after = TryGetInt64(request.Args, "after") ?? 0;
        int maxCount = (int)(TryGetInt64(request.Args, "maxCount") ?? 200);
        var slice = _eventRing.GetSince(after, maxCount);
        return new RouteDecision(false, BridgeResponse.Ok(request.Id, new
        {
            events = slice.Events,
            gap = slice.Gap,
            oldestRetainedSeq = slice.OldestRetainedSeq,
            latestSeq = slice.LatestSeq
        }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration), null);
    }

    private RouteDecision HandleTraceStart(BridgeRequest request)
    {
        if (_observer == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Target input observer is not configured.");

        string? opId = TryGetString(request.Args, "opId");
        var buttons = TryGetStringList(request.Args, "buttons");
        if (string.IsNullOrWhiteSpace(opId) || buttons.Count == 0)
            return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "trace.start requires 'opId' and non-empty 'buttons'.");

        return DispatchSimple(request, () =>
        {
            var rec = _observer.StartTrace(
                opId,
                _sessionState?.LoadGeneration ?? 0,
                buttons,
                _readProvider.CurrentSmapiTick,
                _readProvider.CurrentGameTicks);
            return BridgeResponse.Ok(request.Id, new
            {
                opId = rec.OpId,
                startCursorSeq = rec.StartCursorSeq,
                targetButtons = rec.TargetButtons
            }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration);
        });
    }

    private RouteDecision HandleTraceStop(BridgeRequest request)
    {
        if (_observer == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Target input observer is not configured.");

        string? opId = TryGetString(request.Args, "opId");
        string reason = TryGetString(request.Args, "reason") ?? "requested";

        return DispatchSimple(request, () =>
        {
            var stopped = _observer.StopTrace(opId, reason, _readProvider.CurrentSmapiTick, _readProvider.CurrentGameTicks);
            if (stopped == null)
                return BridgeResponse.Ok(request.Id, new { stopped = false }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration);
            return BridgeResponse.Ok(request.Id, new { stopped = true, audit = stopped.ToDto() }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration);
        });
    }

    private RouteDecision HandleOpAudit(BridgeRequest request)
    {
        if (_observer == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Target input observer is not configured.");

        string? opId = TryGetString(request.Args, "opId");
        object? audit = _observer.GetAudit(opId);
        return new RouteDecision(false, BridgeResponse.Ok(request.Id, new { audit }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration), null);
    }

    private RouteDecision HandleOpCancel(BridgeRequest request)
    {
        string? reqIdToCancel = TryGetString(request.Args, "requestId");
        string? opIdToCancel = TryGetString(request.Args, "opId");
        bool waitCancelled = false;
        CancelResultKind opCancelKind = CancelResultKind.NotFound;

        if (!string.IsNullOrWhiteSpace(reqIdToCancel) && _waits != null)
            waitCancelled = _waits.Cancel(reqIdToCancel, "Cancelled by client request.");
        if (!string.IsNullOrWhiteSpace(opIdToCancel) && _lease != null)
            opCancelKind = _lease.CancelOp(opIdToCancel);

        return new RouteDecision(false, BridgeResponse.Ok(request.Id, new
        {
            waitCancelled,
            opCancel = opCancelKind switch
            {
                CancelResultKind.CancelledBeforeSubmit => "cancelled_before_submit",
                CancelResultKind.CancelledAfterSubmit => "cancelled_after_submit",
                _ => "not_found"
            }
        }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration), null);
    }

    private RouteDecision HandleAuthStatus(BridgeRequest request, ConnectionSessionState session)
    {
        if (_lease == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Lease manager is not configured.");

        var snap = _lease.GetSnapshot();
        int gen = _sessionState?.LoadGeneration ?? 0;
        bool isCallerAuthorized = _lease.IsAuthorizedFor(session.ConnectionId, gen);
        return new RouteDecision(false, BridgeResponse.Ok(request.Id, new
        {
            connectionId = session.ConnectionId,
            callerAuthorized = isCallerAuthorized,
            authorized = snap.Authorized,
            ownerConnectionId = snap.OwnerConnectionId,
            boundLoadGeneration = snap.BoundLoadGeneration,
            activeOpId = snap.ActiveOpId,
            userTakeoverDetected = snap.UserTakeoverDetected,
            lastRevokeReason = snap.LastRevokeReason,
            watchedButtons = snap.WatchedButtons
        }, tick: _readProvider.CurrentSmapiTick, load: gen), null);
    }

    private RouteDecision HandleAuthRevoke(BridgeRequest request)
    {
        if (_lease == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Lease manager is not configured.");
        string reason = TryGetString(request.Args, "reason") ?? "client_revoked";
        _lease.Revoke(reason);
        _waits?.CancelAll("Lease revoked.");
        return new RouteDecision(false, BridgeResponse.Ok(request.Id, new { revoked = true, reason }, tick: _readProvider.CurrentSmapiTick, load: _sessionState?.LoadGeneration), null);
    }

    private RouteDecision HandleWait(BridgeRequest request)
    {
        if (_waits == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.UnknownOp, "Wait coordinator is not configured.");

        string mode = TryGetString(request.Args, "mode") ?? "state";
        if (mode is not ("state" or "event"))
            return ImmediateFail(request.Id, BridgeErrorCodes.InvalidField, "wait 'mode' must be 'state' or 'event'.");

        bool? playerControl = TryGetBool(request.Args, "playerControl");
        string? expectedMenuType = TryGetString(request.Args, "menuType");
        int stableTicks = Math.Clamp((int)(TryGetInt64(request.Args, "stableTicks") ?? 3), 1, 30);
        long afterSeq = TryGetInt64(request.Args, "after") ?? 0;
        var kinds = TryGetStringList(request.Args, "kinds");

        long deadlineTicks = Stopwatch.GetTimestamp()
            + (long)(request.TimeoutMs * (Stopwatch.Frequency / 1000.0));
        int expectedLoad = request.Load ?? (_sessionState?.LoadGeneration ?? 0);

        return new RouteDecision(
            DispatchToMainThread: false,
            ImmediateResponse: null,
            MainThreadHandler: null,
            CloseConnectionAfterResponse: false,
            AsyncHandler: () =>
            {
                if (!CheckLoad(request, out var mismatch))
                    return Task.FromResult(mismatch!);

                var spec = new WaitRequestSpec(
                    RequestId: request.Id,
                    ExpectedLoadGeneration: expectedLoad,
                    Mode: mode,
                    PlayerControl: playerControl,
                    StableTicks: stableTicks,
                    AfterSeq: afterSeq,
                    Kinds: kinds,
                    DeadlineTimestamp: deadlineTicks,
                    ExpectedMenuType: expectedMenuType);

                return _waits.Register(spec, _readProvider.GetControlReadiness());
            });
    }

    private bool CheckLoad(BridgeRequest request, out BridgeResponse? errorResponse)
    {
        errorResponse = null;
        if (_sessionState == null || request.Load == null)
            return true;

        if (!_sessionState.ValidateLoadGeneration(request.Load))
        {
            errorResponse = BridgeResponse.Fail(
                request.Id,
                BridgeErrorCodes.LoadGenerationMismatch,
                $"Requested load generation {request.Load.Value} does not match current generation {_sessionState.LoadGeneration}.",
                tick: _readProvider.CurrentSmapiTick,
                load: _sessionState.LoadGeneration);
            return false;
        }
        return true;
    }

    private RouteDecision HandleHello(BridgeRequest request, ConnectionSessionState session)
    {
        string? suppliedInstanceId = TryGetString(request.Args, "instanceId");
        string? suppliedToken = TryGetString(request.Args, "token");
        string? clientName = TryGetString(request.Args, "clientName");

        if (string.IsNullOrEmpty(suppliedInstanceId) || string.IsNullOrEmpty(suppliedToken))
        {
            return new RouteDecision(
                false,
                BridgeResponse.Fail(request.Id, BridgeErrorCodes.InvalidRequest, "hello requires 'instanceId' and 'token'."),
                null,
                CloseConnectionAfterResponse: true);
        }

        if (!string.Equals(suppliedInstanceId, _instanceId, StringComparison.Ordinal))
        {
            return new RouteDecision(
                false,
                BridgeResponse.Fail(request.Id, BridgeErrorCodes.InstanceMismatch, "Instance ID does not match this process."),
                null,
                CloseConnectionAfterResponse: true);
        }

        byte[] suppliedBytes = Encoding.UTF8.GetBytes(suppliedToken);
        bool tokenMatch = CryptographicOperations.FixedTimeEquals(suppliedBytes, _expectedTokenUtf8);
        if (!tokenMatch)
        {
            return new RouteDecision(
                false,
                BridgeResponse.Fail(request.Id, BridgeErrorCodes.AuthFailed, "Authentication failed."),
                null,
                CloseConnectionAfterResponse: true);
        }

        session.Authenticated = true;
        session.ClientName = string.IsNullOrWhiteSpace(clientName) ? "unknown" : clientName;
        _onAuthenticatedConnection?.Invoke(session.ConnectionId);

        var data = new
        {
            protocolVersion = BridgeProtocol.ProtocolVersion,
            instanceId = _instanceId,
            logTag = _logTag,
            connectionId = session.ConnectionId,
            bridgeVersion = _bridgeVersion,
            loadGeneration = _sessionState?.LoadGeneration ?? 0,
            readOnly = true,
            inputAuthorized = false,
            capabilities = new[]
            {
                "hello", "ping", "status", "mods.list", "observe",
                "world.nearby", "world.tile",
                "ui.inspect", "events.since", "wait",
                "trace.start", "trace.stop", "op.audit", "op.cancel",
                "auth.status", "auth.revoke",
                "input.cursor_move", "input.arm", "input.finish"
            }
        };

        return new RouteDecision(
            false,
            BridgeResponse.Ok(request.Id, data, load: _sessionState?.LoadGeneration),
            null,
            CloseConnectionAfterResponse: false);
    }

    private RouteDecision HandleInputCursorMove(BridgeRequest request, ConnectionSessionState session)
    {
        if (_inputExecutor == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.ReadOnlyRejected, "Input executor is not configured.");
        if (!CheckLoad(request, out var mismatch))
            return new RouteDecision(false, mismatch, null);
        int gen = _sessionState?.LoadGeneration ?? 0;
        if (_lease == null || !_lease.IsAuthorizedFor(session.ConnectionId, gen))
            return ImmediateFail(request.Id, BridgeErrorCodes.LeaseRequired, "Input lease is required for input operations.");
        return new RouteDecision(false, null, null, false, () =>
        {
            if (!CheckLoad(request, out var mismatchInner))
                return Task.FromResult(mismatchInner!);
            return _inputExecutor.ExecuteCursorMoveAsync(request, session.ConnectionId);
        });
    }

    private RouteDecision HandleInputSync(BridgeRequest request, ConnectionSessionState session, Func<BridgeRequest, string, BridgeResponse> fn)
    {
        if (_inputExecutor == null)
            return ImmediateFail(request.Id, BridgeErrorCodes.ReadOnlyRejected, "Input executor is not configured.");
        if (!CheckLoad(request, out var mismatch))
            return new RouteDecision(false, mismatch, null);
        int gen = _sessionState?.LoadGeneration ?? 0;
        if (_lease == null || !_lease.IsAuthorizedFor(session.ConnectionId, gen))
            return ImmediateFail(request.Id, BridgeErrorCodes.LeaseRequired, "Input lease is required for input operations.");
        return DispatchSimple(request, () => fn(request, session.ConnectionId));
    }

    private static RouteDecision ImmediateFail(string id, string code, string message) =>
        new(false, BridgeResponse.Fail(id, code, message), null);

    private static string? TryGetString(JsonElement obj, string key)
    {
        if (obj.ValueKind == JsonValueKind.Object
            && obj.TryGetProperty(key, out var prop)
            && prop.ValueKind == JsonValueKind.String)
        {
            return prop.GetString();
        }
        return null;
    }

    private static long? TryGetInt64(JsonElement obj, string key)
    {
        if (obj.ValueKind == JsonValueKind.Object
            && obj.TryGetProperty(key, out var prop)
            && prop.ValueKind == JsonValueKind.Number
            && prop.TryGetInt64(out long val))
        {
            return val;
        }
        return null;
    }

    private static bool? TryGetBool(JsonElement obj, string key)
    {
        if (obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var prop))
        {
            if (prop.ValueKind == JsonValueKind.True) return true;
            if (prop.ValueKind == JsonValueKind.False) return false;
        }
        return null;
    }

    private static IReadOnlyList<string> TryGetStringList(JsonElement obj, string key)
    {
        if (obj.ValueKind != JsonValueKind.Object
            || !obj.TryGetProperty(key, out var prop)
            || prop.ValueKind != JsonValueKind.Array)
        {
            return Array.Empty<string>();
        }
        var list = new List<string>();
        foreach (var item in prop.EnumerateArray())
        {
            if (item.ValueKind == JsonValueKind.String)
            {
                string? s = item.GetString();
                if (!string.IsNullOrWhiteSpace(s))
                    list.Add(s);
            }
        }
        return list;
    }
}
