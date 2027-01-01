using System.Diagnostics;
using StardewDevBridge.Mod.Protocol;

namespace StardewDevBridge.Mod.Runtime;

public sealed record CursorReadbackValues(
    int MouseRawX,
    int MouseRawY,
    int MouseUiX,
    int MouseUiY,
    string LayoutId,
    object MenuChain,
    bool IsActiveWindow,
    bool HasKeyboardFocus,
    long SmapiTick,
    int GameTicks,
    string? OverlayMenuType = null,
    int? ActiveTab = null);

/// <summary>
/// Pure .NET 6 coordinator for the formalized Windows-foreground C1 input flow:
/// - independent next-tick cursor readback after Game1.setMousePosition*,
/// - bounded explicit submit-window sample tracking for focus-loss causality,
/// - bounded disconnect trace grace window so button_released edges are still observed.
/// Contains NO SMAPI synthetic press/hold state machine (eliminated at Decision Gate G).
/// </summary>
public sealed class InputSessionCoordinator
{
    public const int MaxSubmitWindowForceTicks = 15;
    public const int DefaultDisconnectGraceTicks = 10;

    private readonly object _sync = new();
    private PendingCursorReadback? _pendingCursor;
    private bool _trackingSubmitWindow;
    private int _sampleCyclesAfterSubmit;
    private string? _lastSubmittedOpId;
    private string? _disconnectGraceOpId;
    private int _disconnectGraceRemaining;

    public bool IsTrackingSubmitWindow
    {
        get { lock (_sync) return _trackingSubmitWindow && _sampleCyclesAfterSubmit < MaxSubmitWindowForceTicks; }
    }

    public string? DisconnectGraceOpId
    {
        get { lock (_sync) return _disconnectGraceOpId; }
    }

    public void MarkSubmitWindow(string opId)
    {
        lock (_sync)
        {
            _trackingSubmitWindow = true;
            _sampleCyclesAfterSubmit = 0;
            _lastSubmittedOpId = opId;
        }
    }

    public void ClearSubmitWindow()
    {
        lock (_sync)
            _trackingSubmitWindow = false;
    }

    public void RecordSampleCycle()
    {
        lock (_sync)
        {
            if (_trackingSubmitWindow)
                _sampleCyclesAfterSubmit++;
        }
    }

    public (string? OpId, int SamplesBetweenSubmitAndDeactivate) CaptureDeactivateWindow()
    {
        lock (_sync)
        {
            var result = (_lastSubmittedOpId, _sampleCyclesAfterSubmit);
            _trackingSubmitWindow = false;
            return result;
        }
    }

    public void ArmDisconnectTraceGrace(string opId, int graceTicks = DefaultDisconnectGraceTicks)
    {
        if (string.IsNullOrWhiteSpace(opId))
            return;
        lock (_sync)
        {
            _disconnectGraceOpId = opId;
            _disconnectGraceRemaining = Math.Max(1, graceTicks);
            _trackingSubmitWindow = false;
        }
    }

    public string? TickDisconnectTraceGrace()
    {
        lock (_sync)
        {
            if (_disconnectGraceOpId == null)
                return null;
            _disconnectGraceRemaining--;
            if (_disconnectGraceRemaining > 0)
                return null;
            string expired = _disconnectGraceOpId;
            _disconnectGraceOpId = null;
            _disconnectGraceRemaining = 0;
            return expired;
        }
    }

    public void ClearDisconnectTraceGrace(string? opId = null)
    {
        lock (_sync)
        {
            if (opId == null || string.Equals(_disconnectGraceOpId, opId, StringComparison.Ordinal))
            {
                _disconnectGraceOpId = null;
                _disconnectGraceRemaining = 0;
            }
        }
    }

    public Task<BridgeResponse> RegisterCursorReadback(
        string requestId,
        string opId,
        int targetX,
        int targetY,
        string space,
        int moveGameTicks,
        int loadGeneration,
        long deadlineTimestamp)
    {
        var tcs = new TaskCompletionSource<BridgeResponse>(TaskCreationOptions.RunContinuationsAsynchronously);
        lock (_sync)
        {
            _pendingCursor?.Completion.TrySetResult(
                BridgeResponse.Fail(requestId, BridgeErrorCodes.Cancelled, "Superseded by newer cursor positioning request."));
            _pendingCursor = new PendingCursorReadback(
                requestId, opId, targetX, targetY, space, moveGameTicks, loadGeneration, deadlineTimestamp, tcs);
        }
        return tcs.Task;
    }

    public void CompletePendingCursorReadbackIfReady(CursorReadbackValues readback)
    {
        PendingCursorReadback? pending;
        lock (_sync)
        {
            if (_pendingCursor == null)
                return;
            long now = Stopwatch.GetTimestamp();
            if (now >= _pendingCursor.DeadlineTimestamp)
            {
                pending = _pendingCursor;
                _pendingCursor = null;
                pending.Completion.TrySetResult(BridgeResponse.Fail(
                    pending.RequestId,
                    BridgeErrorCodes.DeadlineExceeded,
                    "Timed out waiting for independent cursor readback tick."));
                return;
            }
            if (readback.GameTicks <= _pendingCursor.MoveGameTicks)
                return;
            pending = _pendingCursor;
            _pendingCursor = null;
        }

        pending.Completion.TrySetResult(BridgeResponse.Ok(pending.RequestId, new
        {
            opId = pending.OpId,
            targetX = pending.TargetX,
            targetY = pending.TargetY,
            space = pending.Space,
            moveGameTicks = pending.MoveGameTicks,
            readbackGameTicks = readback.GameTicks,
            mouseRawX = readback.MouseRawX,
            mouseRawY = readback.MouseRawY,
            mouseUiX = readback.MouseUiX,
            mouseUiY = readback.MouseUiY,
            layoutId = readback.LayoutId,
            menuChain = readback.MenuChain,
            overlayMenuType = readback.OverlayMenuType,
            activeTab = readback.ActiveTab,
            isActiveWindow = readback.IsActiveWindow,
            hasKeyboardFocus = readback.HasKeyboardFocus
        }, tick: readback.SmapiTick, load: pending.LoadGeneration));
    }

    public void CancelAll(string reason)
    {
        lock (_sync)
        {
            _trackingSubmitWindow = false;
            _disconnectGraceOpId = null;
            _disconnectGraceRemaining = 0;
            if (_pendingCursor != null)
            {
                _pendingCursor.Completion.TrySetResult(BridgeResponse.Fail(
                    _pendingCursor.RequestId, BridgeErrorCodes.Cancelled, reason));
                _pendingCursor = null;
            }
        }
    }

    private sealed record PendingCursorReadback(
        string RequestId,
        string OpId,
        int TargetX,
        int TargetY,
        string Space,
        int MoveGameTicks,
        int LoadGeneration,
        long DeadlineTimestamp,
        TaskCompletionSource<BridgeResponse> Completion);
}
