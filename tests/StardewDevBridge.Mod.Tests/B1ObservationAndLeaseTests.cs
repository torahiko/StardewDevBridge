using System.Diagnostics;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using StardewDevBridge.Mod.Transport;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class B1ObservationAndLeaseTests
{
    private static ControlReadinessInput ReadyInput(int tick, int loadGen = 1, string? menu = null, bool paused = false, bool active = true) =>
        new(
            LoadGeneration: loadGen,
            IsWorldReady: true,
            WorldInvalidated: false,
            IsActiveWindow: active,
            HasKeyboardFocus: active,
            IsSinglePlayer: true,
            GameTicks: tick,
            ActiveMenuType: menu,
            HasChildMenu: false,
            NextMenuCount: 0,
            OverlayMenuType: null,
            ChatActive: false,
            KeyboardSubscriberActive: false,
            TextEntryActive: false,
            EmoteMenuActive: false,
            EventUp: false,
            CurrentMinigameType: null,
            Paused: paused,
            FreezeControls: false,
            GlobalFade: false,
            FadeToBlack: false,
            IsWarping: false,
            UsingTool: false,
            CanMove: true,
            IsPlayerFree: menu == null);

    [Fact]
    public void EventRingBufferDetectsCursorGap()
    {
        var ring = new EventRingBuffer(capacity: 4);
        for (int i = 1; i <= 6; i++)
            ring.Append(i, i * 10, "e", data: i);

        var fresh = ring.GetSince(afterSeq: 2);
        Assert.False(fresh.Gap);
        Assert.Equal(3, fresh.OldestRetainedSeq);
        Assert.Equal(6, fresh.LatestSeq);
        Assert.Equal(4, fresh.Events.Count);

        var stale = ring.GetSince(afterSeq: 1);
        Assert.True(stale.Gap);
        Assert.Equal(3, stale.OldestRetainedSeq);
    }

    [Fact]
    public void LeaseEnforcesSingleOwnerDuplicateBusyAndCancel()
    {
        var lease = new InputLeaseManager();
        Assert.True(lease.Grant("connA", 1));
        Assert.True(lease.IsAuthorizedFor("connA", 1));
        Assert.False(lease.IsAuthorizedFor("connB", 1));
        Assert.False(lease.IsAuthorizedFor("connA", 2));

        Assert.True(lease.TryRegisterOp("op1", out var r1));
        Assert.Null(r1);
        Assert.False(lease.TryRegisterOp("op1", out var dup));
        Assert.Equal("duplicate_request", dup);
        Assert.False(lease.TryRegisterOp("op2", out var busy));
        Assert.Equal("busy", busy);

        Assert.Equal(CancelResultKind.CancelledBeforeSubmit, lease.CancelOp("op1"));
        Assert.True(lease.WasCancelledBeforeSubmit("op1"));

        Assert.True(lease.TryRegisterOp("op2", out _));
        lease.MarkOpSubmitted("op2");
        Assert.Equal(CancelResultKind.CancelledAfterSubmit, lease.CancelOp("op2"));
        lease.EndOp("op2");

        lease.OnConnectionClosed("connA");
        Assert.False(lease.GetSnapshot().Authorized);
        Assert.Equal("owner_disconnected", lease.GetSnapshot().LastRevokeReason);

        lease.Grant("connB", 1);
        lease.OnLoadGenerationChanged(2);
        Assert.False(lease.GetSnapshot().Authorized);
        lease.Grant("connB", 2);
        lease.OnWorldInvalidated();
        Assert.False(lease.GetSnapshot().Authorized);
    }

    [Fact]
    public void StableConditionTrackerIgnoresPausedStalledAndReopenedMenu()
    {
        var tracker = new StableConditionTracker(expectedLoadGeneration: 1, requiredStableTicks: 3);

        Assert.False(tracker.Update(ReadyInput(10), out _));
        Assert.Equal(1, tracker.ConsecutiveTicks);
        // Same GameTicks read twice must NOT increment.
        Assert.False(tracker.Update(ReadyInput(10), out _));
        Assert.Equal(1, tracker.ConsecutiveTicks);
        // Pause resets streak.
        Assert.False(tracker.Update(ReadyInput(11, paused: true), out _));
        Assert.Equal(0, tracker.ConsecutiveTicks);

        // Two good ticks then menu reopens -> reset to 0.
        Assert.False(tracker.Update(ReadyInput(12), out _));
        Assert.False(tracker.Update(ReadyInput(13), out _));
        Assert.Equal(2, tracker.ConsecutiveTicks);
        Assert.False(tracker.Update(ReadyInput(14, menu: "StardewValley.Menus.GameMenu"), out var menuEval));
        Assert.Equal(0, tracker.ConsecutiveTicks);
        Assert.Contains("active_menu:StardewValley.Menus.GameMenu", menuEval.Blockers);

        // Three fresh valid advancing ticks succeed.
        Assert.False(tracker.Update(ReadyInput(15), out _));
        Assert.False(tracker.Update(ReadyInput(16), out _));
        Assert.True(tracker.Update(ReadyInput(17), out _));
        Assert.Equal(3, tracker.ConsecutiveTicks);
    }

    [Fact]
    public void PreflightRejectsAllUnsafeConditions()
    {
        var baseOk = new PreflightCheckInput(
            RequireLease: true, LeaseAuthorized: true, IsActiveWindow: true, HasKeyboardFocus: true,
            IsSinglePlayer: true, IsWorldReady: true, WorldInvalidated: false, HasActiveOp: false,
            ExpectedMenuType: "M", ActualMenuType: "M", ExpectedLayoutId: "L1", ActualLayoutId: "L1",
            TargetAlreadyDown: false, TargetSuppressed: false, ModifierConflict: false,
            UserTakeoverDetected: false, ChatActive: false, TextEntryActive: false);

        Assert.True(PreflightEvaluator.Evaluate(baseOk).Allowed);
        Assert.Equal("lease_required", PreflightEvaluator.Evaluate(baseOk with { LeaseAuthorized = false }).PrimaryErrorCode);
        Assert.Equal("stale_target", PreflightEvaluator.Evaluate(baseOk with { ActualLayoutId = "L2" }).PrimaryErrorCode);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { TargetAlreadyDown = true }).PrimaryErrorCode);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { TargetSuppressed = true }).PrimaryErrorCode);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { ModifierConflict = true }).PrimaryErrorCode);
        Assert.Equal("preflight_failed", PreflightEvaluator.Evaluate(baseOk with { UserTakeoverDetected = true }).PrimaryErrorCode);
    }

    [Fact]
    public void ObserverPushesFirstPressOmitsNonTargetKeyNameAndSurvivesDisconnectReadonly()
    {
        var ring = new EventRingBuffer();
        var lease = new InputLeaseManager();
        var pushed = new List<object>();
        var observer = new TargetInputObserver(ring, lease, pushed.Add);

        observer.StartTrace("op-b1", 1, new[] { "K" }, smapiTick: 100, gameTicks: 200);
        // Non-target key sets takeover without recording key text.
        observer.OnButtonPressed("SecretPasswordChar", false, true, 101, 201, null);
        Assert.True(lease.GetSnapshot().UserTakeoverDetected);
        var sliceJson = JsonSerializer.Serialize(ring.GetSince(0).Events);
        Assert.DoesNotContain("SecretPasswordChar", sliceJson);

        // First target press triggers push notification exactly once.
        observer.OnButtonPressed("K", suppressed: true, smapiDown: true, 102, 202, "SettingsMenu");
        observer.OnButtonPressed("K", suppressed: true, smapiDown: true, 103, 203, "SettingsMenu");
        Assert.Single(pushed);
        Assert.Contains("target_press_observed", JsonSerializer.Serialize(pushed[0]));

        // Suppressed release still logged cleanly.
        observer.OnButtonReleased("K", suppressed: true, smapiDown: false, 104, 204, "SettingsMenu");
        observer.StopTrace("op-b1", "done", 105, 205);

        // Audit remains readable in same load generation.
        var auditJson = JsonSerializer.Serialize(observer.GetAudit("op-b1"));
        Assert.Contains("button_pressed", auditJson);
        Assert.Contains("button_released", auditJson);
    }

    [Fact]
    public void ObserverDoesNotSpamIdleTicksAndCapsAuditSamples()
    {
        var ring = new EventRingBuffer(capacity: 512);
        var lease = new InputLeaseManager();
        var observer = new TargetInputObserver(ring, lease);

        var rec = observer.StartTrace("op-idle", 1, new[] { "E", "Escape", "MouseLeft" }, smapiTick: 10, gameTicks: 10);
        long afterStartSeq = ring.LatestSeq;

        // 500 idle ticks across 3 watched buttons must emit zero ring events and zero audit samples.
        for (int t = 11; t <= 510; t++)
        {
            foreach (string btn in new[] { "E", "Escape", "MouseLeft" })
            {
                observer.OnLateUpdateTicking(btn, smapiDown: false, suppressed: false, t, t, null);
                observer.OnLateUpdateTicked(btn, smapiDown: false, gameVisibleDown: false, t, t, null, 100f, 200f);
            }
        }
        Assert.Equal(afterStartSeq, ring.LatestSeq);
        Assert.Empty(rec.Samples);

        // Real press -> hold -> release emits layered edge & post-edge samples cleanly.
        observer.OnButtonPressed("E", suppressed: false, smapiDown: true, 511, 511, null);
        observer.OnLateUpdateTicking("E", smapiDown: true, suppressed: false, 511, 511, "GameMenu");
        observer.OnLateUpdateTicked("E", smapiDown: true, gameVisibleDown: true, 511, 511, "GameMenu", 100f, 200f);
        observer.OnButtonReleased("E", suppressed: false, smapiDown: false, 512, 512, "GameMenu");
        for (int t = 512; t <= 520; t++)
        {
            observer.OnLateUpdateTicking("E", smapiDown: false, suppressed: false, t, t, "GameMenu");
            observer.OnLateUpdateTicked("E", smapiDown: false, gameVisibleDown: false, t, t, "GameMenu", 100f, 200f);
        }

        Assert.False(ring.GetSince(afterStartSeq).Gap);
        Assert.Equal(1, rec.HeldGameTicks);
        Assert.Contains(rec.Samples, s => s.Stage == "button_pressed" && s.Button == "E");
        Assert.Contains(rec.Samples, s => s.Stage == "update_ticking_recheck" && s.Button == "E");
        Assert.Contains(rec.Samples, s => s.Stage == "update_ticked_visible" && s.Button == "E");
        Assert.Contains(rec.Samples, s => s.Stage == "button_released" && s.Button == "E");
        Assert.False(rec.SamplesTruncated);
        Assert.True(rec.Samples.Count < 20);
    }

    [Fact]
    public async Task SameConnectionCanCancelPendingWaitAndReceivePushEvent()
    {
        const string token = "tok-b1-concurrent-test";
        var ring = new EventRingBuffer();
        var lease = new InputLeaseManager();
        var waits = new WaitCoordinator(ring);
        var observer = new TargetInputObserver(ring, lease);
        var provider = new DummyProvider();
        var dispatcher = new MainThreadDispatcher(maxQueueDepth: 8, secretToRedact: token);
        var router = new BridgeRouter("inst-b1", "tag-b1", "0.1.0", token, provider, null, ring, lease, observer, waits);
        using var server = new LoopbackJsonlServer(router, dispatcher, token);
        int port = server.Start();

        using var client = new TcpClient();
        await client.ConnectAsync("127.0.0.1", port);
        using var stream = client.GetStream();

        await WriteLineAsync(stream, JsonSerializer.Serialize(new { v = 1, id = "h1", op = "hello", args = new { instanceId = "inst-b1", token } }));
        var helloResp = await ReadJsonLineAsync(stream);
        Assert.Equal("ok", helloResp.GetProperty("status").GetString());

        // Start a wait that will never satisfy on its own.
        await WriteLineAsync(stream, """{"v":1,"id":"w1","op":"wait","args":{"mode":"state","playerControl":true,"stableTicks":3},"timeoutMs":5000}""");
        await Task.Delay(40);

        // Broadcast a push event while wait is pending.
        server.BroadcastEvent(new { @event = "target_press_observed", opId = "op-x", button = "K", seq = 7 });

        // Cancel w1 from the SAME connection!
        await WriteLineAsync(stream, """{"v":1,"id":"c1","op":"op.cancel","args":{"requestId":"w1"}}""");

        var received = new List<JsonElement>();
        for (int i = 0; i < 3; i++)
            received.Add(await ReadJsonLineAsync(stream));

        Assert.Contains(received, r => r.TryGetProperty("event", out var ev) && ev.GetString() == "target_press_observed");
        Assert.Contains(received, r => r.TryGetProperty("id", out var id) && id.GetString() == "c1" && r.GetProperty("data").GetProperty("waitCancelled").GetBoolean());
        Assert.Contains(received, r => r.TryGetProperty("id", out var id) && id.GetString() == "w1" && r.GetProperty("error").GetProperty("code").GetString() == "cancelled");
    }

    private sealed class DummyProvider : IBridgeReadProvider
    {
        public long CurrentSmapiTick => 1;
        public BridgeStatusSnapshot GetStatus() => new("inst-b1", "tag-b1", 1, "2027-01-01T00:00:00Z", 0, "title", false, true, true, true, false, "1.6.15", "4.5.2", "0.1.0", true, 0, 1, 1);
        public ModsListSnapshot GetModsList() => new("inst-b1", 0, 1, Array.Empty<ModRegistryEntry>());
        public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices) => new("title", false, false, 0, 1, 1, true, true, null, null, null, new MenuShellSnapshot(null, Array.Empty<string>(), 0, null), new InputOccupancySnapshot(false, false, false, false));
    }

    private static async Task WriteLineAsync(NetworkStream s, string line)
    {
        byte[] bytes = Encoding.UTF8.GetBytes(line + "\n");
        await s.WriteAsync(bytes);
        await s.FlushAsync();
    }

    private static async Task<JsonElement> ReadJsonLineAsync(NetworkStream s)
    {
        using var ms = new MemoryStream();
        var buf = new byte[1];
        while (true)
        {
            int n = await s.ReadAsync(buf);
            if (n == 0) throw new EndOfStreamException();
            if (buf[0] == (byte)'\n') break;
            ms.WriteByte(buf[0]);
        }
        using var doc = JsonDocument.Parse(ms.ToArray());
        return doc.RootElement.Clone();
    }
}
