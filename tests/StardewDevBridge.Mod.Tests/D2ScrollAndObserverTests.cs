using System.Text;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using StardewDevBridge.Mod.Snapshots;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class D2ScrollAndObserverTests
{
    private sealed class FakeRead : IBridgeReadProvider
    {
        public long CurrentSmapiTick => 50;
        public BridgeStatusSnapshot GetStatus() => new("i", "t", 1, "2027-01-01T00:00:00Z", 1, "in_world", true, true, true, true, false, "1.6.15", "4.5.2", "0.1.0", true, 0, 50, 50);
        public ModsListSnapshot GetModsList() => new("i", 1, 50, Array.Empty<ModRegistryEntry>());
        public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices) => new("in_world", true, false, 1, 50, 50, true, true, null, null, null, new MenuShellSnapshot(null, Array.Empty<string>(), 0, null), new InputOccupancySnapshot(false, false, false, false));
    }

    private sealed class FakeInputExec : IBridgeInputExecutor
    {
        public int ArmCalls { get; private set; }
        public Task<BridgeResponse> ExecuteCursorMoveAsync(BridgeRequest request, string connectionId) => Task.FromResult(BridgeResponse.Ok(request.Id, new { ok = true }));
        public BridgeResponse ExecuteInputArm(BridgeRequest request, string connectionId) { ArmCalls++; return BridgeResponse.Ok(request.Id, new { ok = true }); }
        public BridgeResponse ExecuteInputFinish(BridgeRequest request, string connectionId) => BridgeResponse.Ok(request.Id, new { ok = true });
    }

    [Fact]
    public void ObserverRecordsMouseWheelOnlyWhenWatchingMouseWheel()
    {
        var ring = new EventRingBuffer(64);
        var lease = new InputLeaseManager();
        var obs = new TargetInputObserver(ring, lease);

        // Watching E: wheel events are ignored.
        obs.StartTrace("op-key", 1, new[] { "E" }, 10, 100);
        obs.OnMouseWheelScrolled(0, -120, -120, 11, 101, "SomeMenu");
        var keyAudit = obs.StopTrace("op-key", "done", 12, 102)!;
        Assert.Empty(keyAudit.WheelSamples);

        // Watching MouseWheel: wheel events are captured in ring & WheelSamples.
        var rec = obs.StartTrace("op-wheel", 1, new[] { "MouseWheel" }, 20, 200);
        obs.OnMouseWheelScrolled(0, -120, -120, 21, 201, "FakeScrollMenu");
        obs.OnMouseWheelScrolled(-120, 0, 120, 22, 202, "FakeScrollMenu");
        var wheelAudit = obs.StopTrace("op-wheel", "done", 23, 203)!;

        Assert.Equal(2, wheelAudit.WheelSamples.Count);
        Assert.Equal(-120, wheelAudit.WheelSamples[0].Delta);
        Assert.Equal(-120, wheelAudit.WheelSamples[0].NewValue);
        Assert.Equal("FakeScrollMenu", wheelAudit.WheelSamples[0].MenuType);
        Assert.Equal(120, wheelAudit.WheelSamples[1].Delta);
        Assert.Equal(0, wheelAudit.WheelSamples[1].NewValue);

        var events = ring.GetSince(rec.StartCursorSeq, 20).Events.Where(e => e.Kind == "mouse.wheel").ToArray();
        Assert.Equal(2, events.Length);
    }

    [Fact]
    public void UiInspectSnapshotCarriesScrollWheelValueAndDirectScrollStaysRejected()
    {
        var snap = new UiInspectSnapshot(
            InstanceId: "inst",
            LoadGeneration: 1,
            SmapiTick: 10,
            GameTicks: 100,
            DrawSeq: 5,
            MenuDrawSeq: 5,
            IsActiveWindow: true,
            HasKeyboardFocus: true,
            LayoutId: "layout-a",
            MenuChain: Array.Empty<MenuNodeSnapshot>(),
            OverlayMenuType: null,
            NextMenuCount: 0,
            ClientWidth: 1280,
            ClientHeight: 720,
            SdlWindowHandleHex: "0x1",
            IsSdlHandle: true,
            UiScale: 1f,
            ZoomLevel: 1f,
            ViewportX: 0,
            ViewportY: 0,
            ViewportWidth: 1280,
            ViewportHeight: 720,
            UiViewportWidth: 1280,
            UiViewportHeight: 720,
            MouseRawX: 100,
            MouseRawY: 200,
            MouseUiX: 100,
            MouseUiY: 200,
            MouseWorldX: 100,
            MouseWorldY: 200,
            ScrollWheelValue: -240);
        Assert.Equal(-240, snap.ScrollWheelValue);

        var session = new SessionState("i", "t", 1, "2027-01-01T00:00:00Z", "0.1.0", "d.dll", "abc");
        session.OnSaveLoaded();
        var lease = new InputLeaseManager();
        var exec = new FakeInputExec();
        var router = new BridgeRouter("i", "t", "0.1.0", "tok", new FakeRead(), session, new EventRingBuffer(), lease, null, null, null, exec);
        var conn = new ConnectionSessionState { Authenticated = true };
        lease.Grant(conn.ConnectionId, 1);

        // Direct socket input.scroll remains unsupported_action.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"ds1","op":"input.scroll","args":{}}"""), out var directScroll, out _));
        Assert.Equal(BridgeErrorCodes.UnsupportedAction, router.Route(directScroll!, conn).ImmediateResponse!.Error!.Code);

        // Formal input.arm(action="scroll", button="MouseWheel") routes to executor.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"as1","op":"input.arm","load":1,"args":{"opId":"sc1","action":"scroll","button":"MouseWheel"}}"""), out var armScroll, out _));
        Assert.Equal("ok", router.Route(armScroll!, conn).MainThreadHandler!().Status);
        Assert.Equal(1, exec.ArmCalls);
    }
}
