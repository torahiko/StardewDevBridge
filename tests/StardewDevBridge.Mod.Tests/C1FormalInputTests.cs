using System.Diagnostics;
using System.Text;
using System.Text.Json;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class C1FormalInputTests
{
    private sealed class FakeInputExecutor : IBridgeInputExecutor
    {
        public int Calls { get; private set; }
        public Task<BridgeResponse> ExecuteCursorMoveAsync(BridgeRequest request, string connectionId)
        {
            Calls++;
            return Task.FromResult(BridgeResponse.Ok(request.Id, new { ok = true }));
        }
        public BridgeResponse ExecuteInputArm(BridgeRequest request, string connectionId)
        {
            Calls++;
            return BridgeResponse.Ok(request.Id, new { ok = true });
        }
        public BridgeResponse ExecuteInputFinish(BridgeRequest request, string connectionId)
        {
            Calls++;
            return BridgeResponse.Ok(request.Id, new { ok = true });
        }
    }

    private sealed class FakeRead : IBridgeReadProvider
    {
        public long CurrentSmapiTick => 10;
        public BridgeStatusSnapshot GetStatus() => new("i", "t", 1, "2027-01-01T00:00:00Z", 1, "in_world", true, true, true, true, false, "1.6.15", "4.5.2", "0.1.0", true, 0, 10, 10);
        public ModsListSnapshot GetModsList() => new("i", 1, 10, Array.Empty<ModRegistryEntry>());
        public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices) => new("in_world", true, false, 1, 10, 10, true, true, null, null, null, new MenuShellSnapshot(null, Array.Empty<string>(), 0, null), new InputOccupancySnapshot(false, false, false, false));
    }

    [Fact]
    public void LegacyB2ProbeOpsAreRemovedAndUnenabledActionsAreRejected()
    {
        var session = new SessionState("i", "t", 1, "2027-01-01T00:00:00Z", "0.1.0", "d.dll", "abc");
        session.OnSaveLoaded();
        var lease = new InputLeaseManager();
        var exec = new FakeInputExecutor();
        var router = new BridgeRouter("i", "t", "0.1.0", "tok", new FakeRead(), session, new EventRingBuffer(), lease, null, null, null, exec);
        var conn = new ConnectionSessionState { Authenticated = true };
        lease.Grant(conn.ConnectionId, 1);

        foreach (string removed in new[] { "probe.smapi_press", "probe.smapi_hold", "probe.win_prepare", "probe.cursor_move", "probe.stop" })
        {
            Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes($"{{\"v\":1,\"id\":\"r1\",\"op\":\"{removed}\",\"args\":{{}}}}"), out var req, out _));
            Assert.Equal(BridgeErrorCodes.UnknownOp, router.Route(req!, conn).ImmediateResponse!.Error!.Code);
        }

        foreach (string unenabled in new[] { "input.move", "input.scroll", "input.press", "input.click" })
        {
            Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes($"{{\"v\":1,\"id\":\"r2\",\"op\":\"{unenabled}\",\"args\":{{}}}}"), out var req, out _));
            Assert.Equal(BridgeErrorCodes.UnsupportedAction, router.Route(req!, conn).ImmediateResponse!.Error!.Code);
        }

        Assert.Equal(0, exec.Calls);

        // Without inputExecutor (read-only router), input.move/input.arm return read_only_rejected.
        var roRouter = new BridgeRouter("i", "t", "0.1.0", "tok", new FakeRead(), session, new EventRingBuffer(), lease);
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"r3","op":"input.move","args":{}}"""), out var moveReq, out _));
        Assert.Equal(BridgeErrorCodes.ReadOnlyRejected, roRouter.Route(moveReq!, conn).ImmediateResponse!.Error!.Code);
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"r4","op":"input.arm","load":1,"args":{"opId":"a1","action":"press","button":"E"}}"""), out var armReq, out _));
        Assert.Equal(BridgeErrorCodes.ReadOnlyRejected, roRouter.Route(armReq!, conn).ImmediateResponse!.Error!.Code);
    }

    [Fact]
    public void RouterEnforcesLeaseAndLoadOnFormalInputOps()
    {
        var session = new SessionState("i", "t", 1, "2027-01-01T00:00:00Z", "0.1.0", "d.dll", "abc");
        session.OnSaveLoaded(); // loadGeneration = 1
        var lease = new InputLeaseManager();
        var exec = new FakeInputExecutor();
        var router = new BridgeRouter("i", "t", "0.1.0", "tok", new FakeRead(), session, new EventRingBuffer(), lease, null, null, null, exec);
        var conn = new ConnectionSessionState { Authenticated = true };

        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"a1","op":"input.arm","load":1,"args":{"opId":"op1","action":"press","button":"E"}}"""), out var armReq, out _));
        // No lease -> lease_required, zero executor calls.
        Assert.Equal(BridgeErrorCodes.LeaseRequired, router.Route(armReq!, conn).ImmediateResponse!.Error!.Code);
        Assert.Equal(0, exec.Calls);

        lease.Grant(conn.ConnectionId, 1);
        // Stale load=0 -> load_generation_mismatch, zero executor calls.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"a2","op":"input.arm","load":0,"args":{"opId":"op2","action":"press","button":"E"}}"""), out var staleReq, out _));
        Assert.Equal(BridgeErrorCodes.LoadGenerationMismatch, router.Route(staleReq!, conn).ImmediateResponse!.Error!.Code);
        Assert.Equal(0, exec.Calls);

        // Valid lease & load -> allowed.
        var okDec = router.Route(armReq!, conn);
        Assert.True(okDec.DispatchToMainThread);
        Assert.Equal("ok", okDec.MainThreadHandler!().Status);
        Assert.Equal(1, exec.Calls);
    }

    [Fact]
    public void PreflightChecksOverlayMenuChainActiveTabAndFocus()
    {
        var baseOk = new PreflightCheckInput(
            RequireLease: true, LeaseAuthorized: true, IsActiveWindow: true, HasKeyboardFocus: true,
            IsSinglePlayer: true, IsWorldReady: true, WorldInvalidated: false, HasActiveOp: false,
            ExpectedMenuType: "GameMenu", ActualMenuType: "GameMenu",
            ExpectedLayoutId: "L1", ActualLayoutId: "L1",
            TargetAlreadyDown: false, TargetSuppressed: false, ModifierConflict: false,
            UserTakeoverDetected: false, ChatActive: false, TextEntryActive: false,
            OverlayMenuType: null, KeyboardSubscriberActive: false, EmoteMenuActive: false,
            ExpectedMenuChain: new[] { "GameMenu" }, ActualMenuChain: new[] { "GameMenu" },
            ExpectedActiveTab: 0, ActualActiveTab: 0);

        Assert.True(PreflightEvaluator.Evaluate(baseOk).Allowed);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { OverlayMenuType = "SomeOverlay" }).PrimaryErrorCode);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { KeyboardSubscriberActive = true }).PrimaryErrorCode);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { EmoteMenuActive = true }).PrimaryErrorCode);
        Assert.Equal("stale_target", PreflightEvaluator.Evaluate(baseOk with { ActualMenuChain = new[] { "GameMenu", "ChildMenu" } }).PrimaryErrorCode);
        Assert.Equal("stale_target", PreflightEvaluator.Evaluate(baseOk with { ActualActiveTab = 1 }).PrimaryErrorCode);
    }

    [Fact]
    public void InputSessionCoordinatorReadbackSubmitWindowAndDisconnectGraceWork()
    {
        var coord = new InputSessionCoordinator();
        long deadline = Stopwatch.GetTimestamp() + Stopwatch.Frequency;
        var task = coord.RegisterCursorReadback("req1", "c1", 400, 300, "ui", moveGameTicks: 50, loadGeneration: 1, deadline);

        coord.CompletePendingCursorReadbackIfReady(new CursorReadbackValues(400, 300, 400, 300, "L1", Array.Empty<object>(), true, true, 50, 50, null, 0));
        Assert.False(task.IsCompleted);

        coord.CompletePendingCursorReadbackIfReady(new CursorReadbackValues(400, 300, 400, 300, "L1", Array.Empty<object>(), true, true, 51, 51, null, 0));
        Assert.True(task.IsCompleted);
        Assert.Equal("ok", task.Result.Status);

        // Submit window tracking bounded at MaxSubmitWindowForceTicks
        coord.MarkSubmitWindow("op-sw");
        Assert.True(coord.IsTrackingSubmitWindow);
        for (int i = 0; i < InputSessionCoordinator.MaxSubmitWindowForceTicks; i++)
            coord.RecordSampleCycle();
        Assert.False(coord.IsTrackingSubmitWindow);

        coord.MarkSubmitWindow("op-sw2");
        var (subOp, count) = coord.CaptureDeactivateWindow();
        Assert.Equal("op-sw2", subOp);
        Assert.Equal(0, count);

        // Disconnect trace grace expires exactly after graceTicks
        coord.ArmDisconnectTraceGrace("op-disc", graceTicks: 3);
        Assert.Equal("op-disc", coord.DisconnectGraceOpId);
        Assert.Null(coord.TickDisconnectTraceGrace());
        Assert.Null(coord.TickDisconnectTraceGrace());
        Assert.Equal("op-disc", coord.TickDisconnectTraceGrace());
        Assert.Null(coord.DisconnectGraceOpId);
    }

    [Fact]
    public async Task WaitCoordinatorDistinguishesMenuStateAndTimeoutIncludesLastFacts()
    {
        var ring = new EventRingBuffer(64);
        var waits = new WaitCoordinator(ring);
        ControlReadinessInput MakeReady(int tick, string? menu) => new(
            LoadGeneration: 1, IsWorldReady: true, WorldInvalidated: false,
            IsActiveWindow: true, HasKeyboardFocus: true, IsSinglePlayer: true, GameTicks: tick,
            ActiveMenuType: menu, HasChildMenu: false, NextMenuCount: 0, OverlayMenuType: null,
            ChatActive: false, KeyboardSubscriberActive: false, TextEntryActive: false, EmoteMenuActive: false,
            EventUp: false, CurrentMinigameType: null, Paused: false, FreezeControls: false,
            GlobalFade: false, FadeToBlack: false, IsWarping: false, UsingTool: false, CanMove: true,
            IsPlayerFree: menu == null);

        // Event wait timeout carries structured lastFacts in Data.
        var evTask = waits.Register(new WaitRequestSpec(
            "w-ev", 1, "event", null, 1, 0, new[] { "menu.changed" }, Stopwatch.GetTimestamp() - 1), MakeReady(1, null));
        waits.Tick(1, MakeReady(1, "GameMenu"));
        var evResp = await evTask;
        Assert.Equal(BridgeErrorCodes.DeadlineExceeded, evResp.Error!.Code);
        Assert.NotNull(evResp.Data);
        Assert.Contains("expectedKinds", JsonSerializer.Serialize(evResp.Data));

        // State wait timeout carries blockers & activeMenuType in Data.
        var stTask = waits.Register(new WaitRequestSpec(
            "w-st", 1, "state", true, 3, 0, Array.Empty<string>(), Stopwatch.GetTimestamp() - 1), MakeReady(2, "GameMenu"));
        waits.Tick(2, MakeReady(2, "GameMenu"));
        var stResp = await stTask;
        Assert.Equal(BridgeErrorCodes.DeadlineExceeded, stResp.Error!.Code);
        string stJson = JsonSerializer.Serialize(stResp.Data);
        Assert.Contains("active_menu:GameMenu", stJson);
        Assert.Contains("activeMenuType", stJson);

        // StableMenuTracker succeeds only after 2 consecutive advancing ticks with GameMenu.
        var menuTask = waits.Register(new WaitRequestSpec(
            "w-menu", 1, "state", null, 2, 0, Array.Empty<string>(), Stopwatch.GetTimestamp() + Stopwatch.Frequency, ExpectedMenuType: "GameMenu"), MakeReady(3, null));
        waits.Tick(4, MakeReady(4, "GameMenu"));
        Assert.False(menuTask.IsCompleted);
        waits.Tick(5, MakeReady(5, "GameMenu"));
        Assert.True(menuTask.IsCompleted);
        Assert.Equal("ok", menuTask.Result.Status);
    }

    [Fact]
    public void ObserverForceRecordLogsExplicitFalseSamplesAndSingleDeactivateEvent()
    {
        var ring = new EventRingBuffer(64);
        var lease = new InputLeaseManager();
        var observer = new TargetInputObserver(ring, lease);
        observer.StartTrace("op-exp", 1, new[] { "E" }, 10, 10);

        observer.OnLateUpdateTicking("E", false, false, 11, 10, null, forceRecord: true);
        observer.OnLateUpdateTicked("E", false, false, 11, 11, null, 0f, 0f, forceRecord: true);
        observer.OnFocusChanged(active: false, 11, 11, samplesBetweenSubmitAndDeactivate: 1, fallbackOpId: "op-exp");

        var events = ring.GetSince(0, 50).Events;
        Assert.Single(events, e => e.Kind == "ticking.recheck");
        Assert.Single(events, e => e.Kind == "ticked.visible");
        var focusEv = Assert.Single(events, e => e.Kind == "focus.deactivated");
        Assert.Contains("samplesBetweenSubmitAndDeactivate", JsonSerializer.Serialize(focusEv.Data));
    }
}
