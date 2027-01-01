using System.Text;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class SessionAndIdentityTests
{
    private sealed class TitleSafeReadProvider : IBridgeReadProvider
    {
        private readonly SessionState _session;
        public bool WorldObjectsAccessed { get; private set; }
        public long CurrentSmapiTick => 55;

        public TitleSafeReadProvider(SessionState session) => _session = session;

        public BridgeStatusSnapshot GetStatus() =>
            new(
                _session.InstanceId,
                _session.LogTag,
                _session.Pid,
                _session.ProcessStartTimeUtc,
                _session.LoadGeneration,
                _session.Phase,
                IsWorldReady: false,
                IsActiveWindow: true,
                IsSinglePlayer: true,
                ReadOnly: true,
                InputAuthorized: _session.InputAuthorized,
                GameVersion: "1.6.15",
                SmapiVersion: "4.5.2",
                BridgeVersion: _session.BridgeVersion,
                ReadyMarkerEmitted: _session.ReadyMarkerEmitted,
                ReadyTick: _session.ReadyTick,
                SmapiTick: CurrentSmapiTick,
                GameTicks: 10);

        public ModsListSnapshot GetModsList() =>
            new(_session.InstanceId, _session.LoadGeneration, CurrentSmapiTick, new[]
            {
                new ModRegistryEntry("StardewDevBridge.Mod", "Stardew DevBridge", "0.1.0", false, true)
            });

        public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices)
        {
            if (_session.CanReadWorldObjects(isWorldReadyNow: false))
                WorldObjectsAccessed = true;

            return new ObserveSnapshot(
                _session.Phase,
                IsWorldReady: false,
                WorldInvalidated: _session.WorldInvalidated,
                LoadGeneration: _session.LoadGeneration,
                SmapiTick: CurrentSmapiTick,
                GameTicks: 10,
                IsActiveWindow: true,
                HasKeyboardFocus: true,
                Location: null,
                Player: null,
                ActionReadiness: null,
                Menu: new MenuShellSnapshot(null, Array.Empty<string>(), 0, null),
                InputOccupancy: new InputOccupancySnapshot(false, false, false, false));
        }
    }

    private static SessionState NewSession() =>
        new("inst-a2", "tag-a2", 1234, "2027-01-01T00:00:00Z", "0.1.0", "fake.dll", "abc123");

    [Fact]
    public void ReadyMarkerEmittedOnceOnFirstPostLaunchTick()
    {
        var session = NewSession();
        Assert.Null(session.TryEmitReadyMarker(1));

        session.OnGameLaunched();
        string? first = session.TryEmitReadyMarker(2);
        string? second = session.TryEmitReadyMarker(3);

        Assert.Equal("SDB-READY:tag-a2", first);
        Assert.Null(second);
        Assert.True(session.ReadyMarkerEmitted);
        Assert.Equal(2, session.ReadyTick);
    }

    [Fact]
    public void SaveLoadedIncrementsLoadGenerationAndInvalidationBlocksImmediately()
    {
        var session = NewSession();
        Assert.Equal(0, session.LoadGeneration);
        Assert.False(session.CanReadWorldObjects(isWorldReadyNow: false));

        int gen1 = session.OnSaveLoaded();
        Assert.Equal(1, gen1);
        Assert.Equal(BridgePhases.InWorld, session.Phase);
        Assert.True(session.CanReadWorldObjects(isWorldReadyNow: true));
        Assert.False(session.InputAuthorized);

        // Before ReturnedToTitle fires, detecting !IsWorldReady immediately invalidates world.
        Assert.True(session.UpdateWorldReadyObservation(isWorldReady: false));
        Assert.True(session.WorldInvalidated);
        Assert.Equal(BridgePhases.ReturningToTitle, session.Phase);
        Assert.False(session.CanReadWorldObjects(isWorldReadyNow: true));
        Assert.False(session.CanExecuteWorldActions(isWorldReadyNow: true));

        session.OnReturnedToTitle();
        Assert.Equal(BridgePhases.Title, session.Phase);

        int gen2 = session.OnSaveLoaded();
        Assert.Equal(2, gen2);
        Assert.False(session.WorldInvalidated);
        Assert.False(session.ValidateLoadGeneration(1));
        Assert.True(session.ValidateLoadGeneration(2));
    }

    [Fact]
    public void TitleSafeObserveAndLoadGenerationMismatchRejection()
    {
        var session = NewSession();
        var provider = new TitleSafeReadProvider(session);
        var router = new BridgeRouter("inst-a2", "tag-a2", "0.1.0", "tok-a2", provider, session);
        var conn = new ConnectionSessionState { Authenticated = true };

        // Observe at title does not touch world objects.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"o1","op":"observe"}"""), out var obsReq, out _));
        var obsDecision = router.Route(obsReq!, conn);
        Assert.True(obsDecision.DispatchToMainThread);
        var obsResp = obsDecision.MainThreadHandler!();
        Assert.Equal("ok", obsResp.Status);
        Assert.False(provider.WorldObjectsAccessed);

        // Advance load generation and verify stale load is rejected.
        session.OnSaveLoaded();
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"o2","op":"observe","load":0}"""), out var staleReq, out _));
        var staleResp = router.Route(staleReq!, conn).MainThreadHandler!();
        Assert.Equal("error", staleResp.Status);
        Assert.Equal(BridgeErrorCodes.LoadGenerationMismatch, staleResp.Error!.Code);

        // mods.list works with matching load generation.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"m1","op":"mods.list","load":1}"""), out var modsReq, out _));
        var modsResp = router.Route(modsReq!, conn).MainThreadHandler!();
        Assert.Equal("ok", modsResp.Status);
        Assert.Equal(1, modsResp.Load);
    }
}
