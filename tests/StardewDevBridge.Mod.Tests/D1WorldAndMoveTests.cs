using System.Text;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using StardewDevBridge.Mod.Snapshots;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class D1WorldAndMoveTests
{
    private sealed class FakeRead : IBridgeReadProvider
    {
        private readonly bool _worldReady;
        public FakeRead(bool worldReady) => _worldReady = worldReady;
        public long CurrentSmapiTick => 20;
        public BridgeStatusSnapshot GetStatus() => new("i", "t", 1, "2027-01-01T00:00:00Z", 1, "in_world", _worldReady, true, true, true, false, "1.6.15", "4.5.2", "0.1.0", true, 0, 20, 20);
        public ModsListSnapshot GetModsList() => new("i", 1, 20, Array.Empty<ModRegistryEntry>());
        public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices) => new("in_world", _worldReady, false, 1, 20, 20, true, true, null, null, null, new MenuShellSnapshot(null, Array.Empty<string>(), 0, null), new InputOccupancySnapshot(false, false, false, false));
        public WorldNearbySnapshot? QueryNearbyCharacters(int radiusTiles, int maxCount, bool includeInvisible) =>
            _worldReady ? new WorldNearbySnapshot("Town", 10, 10, radiusTiles, maxCount, includeInvisible, 0, Array.Empty<NearbyCharacterSnapshot>()) : null;
        public WorldTileSnapshot? QueryTile(int x, int y, IReadOnlyList<string> layers) =>
            _worldReady ? new WorldTileSnapshot("Town", x, y, "loaded", Array.Empty<TileLayerSnapshot>(), new TileObjectSnapshot("none_in_objects_dict", null, null, null, null, null, false, "note")) : null;
    }

    private sealed class FakeInputExec : IBridgeInputExecutor
    {
        public int Calls { get; private set; }
        public Task<BridgeResponse> ExecuteCursorMoveAsync(BridgeRequest request, string connectionId) => Task.FromResult(BridgeResponse.Ok(request.Id, new { ok = true }));
        public BridgeResponse ExecuteInputArm(BridgeRequest request, string connectionId) { Calls++; return BridgeResponse.Ok(request.Id, new { ok = true }); }
        public BridgeResponse ExecuteInputFinish(BridgeRequest request, string connectionId) => BridgeResponse.Ok(request.Id, new { ok = true });
    }

    [Fact]
    public void FilterAndSortCharactersHandlesRadiusInvisibleAndMaxCount()
    {
        var list = new[]
        {
            new NearbyCharacterSnapshot("Lewis", "Lewis", 0, 0, 10, 10, 2, 5.0, true, false, false),
            new NearbyCharacterSnapshot("Ghost", "Ghost", 0, 0, 10, 10, 2, 1.0, false, true, false),
            new NearbyCharacterSnapshot("Abigail", "Abigail", 0, 0, 10, 10, 2, 2.0, true, false, false),
            new NearbyCharacterSnapshot("FarNpc", "FarNpc", 0, 0, 50, 50, 2, 20.0, true, false, false),
        };

        var visOnly = WorldQueryProjection.FilterAndSortCharacters(list, radiusTiles: 10, maxCount: 2, includeInvisible: false);
        Assert.Equal(new[] { "Abigail", "Lewis" }, visOnly.Select(c => c.Name).ToArray());

        var withInv = WorldQueryProjection.FilterAndSortCharacters(list, radiusTiles: 10, maxCount: 2, includeInvisible: true);
        Assert.Equal(new[] { "Ghost", "Abigail" }, withInv.Select(c => c.Name).ToArray());
    }

    [Fact]
    public void RouterValidatesWorldQueryBoundsAndAllowsMoveArmWhileRejectingScroll()
    {
        var session = new SessionState("i", "t", 1, "2027-01-01T00:00:00Z", "0.1.0", "d.dll", "abc");
        session.OnSaveLoaded();
        var lease = new InputLeaseManager();
        var exec = new FakeInputExec();
        var router = new BridgeRouter("i", "t", "0.1.0", "tok", new FakeRead(worldReady: true), session, new EventRingBuffer(), lease, null, null, null, exec);
        var conn = new ConnectionSessionState { Authenticated = true };
        lease.Grant(conn.ConnectionId, 1);

        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"n1","op":"world.nearby","args":{"radiusTiles":99}}"""), out var badR, out _));
        Assert.Equal(BridgeErrorCodes.InvalidField, router.Route(badR!, conn).ImmediateResponse!.Error!.Code);

        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"n2","op":"world.nearby","args":{"maxCount":99}}"""), out var badC, out _));
        Assert.Equal(BridgeErrorCodes.InvalidField, router.Route(badC!, conn).ImmediateResponse!.Error!.Code);

        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"t1","op":"world.tile","args":{"x":1,"y":2,"layers":["a","b","c","d","e","f","g","h","i"]}}"""), out var badL, out _));
        Assert.Equal(BridgeErrorCodes.InvalidField, router.Route(badL!, conn).ImmediateResponse!.Error!.Code);

        // Valid world.nearby and world.tile succeed.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"n3","op":"world.nearby","load":1,"args":{"radiusTiles":12,"maxCount":10}}"""), out var okN, out _));
        Assert.Equal("ok", router.Route(okN!, conn).MainThreadHandler!().Status);

        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"t2","op":"world.tile","load":1,"args":{"x":1,"y":2}}"""), out var okT, out _));
        Assert.Equal("ok", router.Route(okT!, conn).MainThreadHandler!().Status);

        // Scroll stays rejected; input.arm(move) dispatches to executor.
        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"s1","op":"input.scroll","args":{}}"""), out var scrollReq, out _));
        Assert.Equal(BridgeErrorCodes.UnsupportedAction, router.Route(scrollReq!, conn).ImmediateResponse!.Error!.Code);

        Assert.True(BridgeProtocol.TryParseRequest(Encoding.UTF8.GetBytes("""{"v":1,"id":"m1","op":"input.arm","load":1,"args":{"opId":"mv1","action":"move","button":"D"}}"""), out var mvReq, out _));
        Assert.Equal("ok", router.Route(mvReq!, conn).MainThreadHandler!().Status);
        Assert.Equal(1, exec.Calls);

        // World not ready -> preflight_failed.
        var roNotReady = new BridgeRouter("i", "t", "0.1.0", "tok", new FakeRead(worldReady: false), session);
        Assert.Equal(BridgeErrorCodes.PreflightFailed, roNotReady.Route(okN!, conn).MainThreadHandler!().Error!.Code);
    }
}
