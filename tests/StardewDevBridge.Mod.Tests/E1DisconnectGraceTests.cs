using StardewDevBridge.Mod.Runtime;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class E1DisconnectGraceTests
{
    [Fact]
    public void OwnerDisconnectPreservesWatchedButtonsDuringGraceWindowAndNonOwnerIsIgnored()
    {
        var ring = new EventRingBuffer(64);
        var lease = new InputLeaseManager();
        var obs = new TargetInputObserver(ring, lease);

        lease.Grant("owner-conn", 1);
        Assert.True(lease.TryRegisterOp("mv-disc", out _));
        obs.StartTrace("mv-disc", 1, new[] { "D" }, 10, 100);
        obs.OnButtonPressed("D", suppressed: false, smapiDown: true, 11, 101, menuType: null);

        // Non-owner disconnect leaves owner lease and watched buttons untouched.
        Assert.False(lease.OnConnectionClosed("observer-conn", preserveWatchedButtons: true));
        Assert.True(lease.IsAuthorizedFor("owner-conn", 1));
        Assert.True(lease.IsWatchedButton("D"));

        // Owner disconnect revokes authorization immediately, yet preserves watched buttons for grace trace.
        Assert.True(lease.OnConnectionClosed("owner-conn", preserveWatchedButtons: true));
        Assert.False(lease.IsAuthorizedFor("owner-conn", 1));
        var snap = lease.GetSnapshot();
        Assert.Null(snap.ActiveOpId);
        Assert.Equal("owner_disconnected", snap.LastRevokeReason);
        Assert.True(lease.IsWatchedButton("D"));

        // Game-side release edge is still captured during the disconnect grace window.
        obs.OnButtonReleased("D", suppressed: false, smapiDown: false, 15, 105, menuType: null);
        var audit = obs.StopTrace("mv-disc", "owner_disconnected_settled", 20, 110)!;
        Assert.Contains(audit.Samples, s => s.Stage == "button_released" && s.Button == "D");
        Assert.False(lease.IsWatchedButton("D"));
    }
}
