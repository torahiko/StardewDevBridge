using System.Diagnostics;
using StardewDevBridge.Mod.Protocol;

namespace StardewDevBridge.Mod.Runtime;

public sealed record WaitRequestSpec(
    string RequestId,
    int ExpectedLoadGeneration,
    string Mode, // "state" | "event"
    bool? PlayerControl,
    int StableTicks,
    long AfterSeq,
    IReadOnlyList<string> Kinds,
    long DeadlineTimestamp,
    string? ExpectedMenuType = null);

/// <summary>
/// Non-blocking main-thread waiter list ticked on UpdateTicked.
/// Supports immediate cancellation without stalling the main thread.
/// </summary>
public sealed class WaitCoordinator
{
    private readonly object _sync = new();
    private readonly List<PendingWait> _pending = new();
    private readonly EventRingBuffer _ring;

    public WaitCoordinator(EventRingBuffer ring)
    {
        _ring = ring;
    }

    public int PendingCount
    {
        get { lock (_sync) return _pending.Count; }
    }

    public Task<BridgeResponse> Register(WaitRequestSpec spec, ControlReadinessInput? currentReadiness = null)
    {
        var tcs = new TaskCompletionSource<BridgeResponse>(TaskCreationOptions.RunContinuationsAsynchronously);

        // For event mode, immediately inspect events after the supplied cursor first.
        if (string.Equals(spec.Mode, "event", StringComparison.Ordinal))
        {
            var slice = _ring.GetSince(spec.AfterSeq, 200);
            var matched = slice.Events.FirstOrDefault(e => spec.Kinds.Count == 0 || spec.Kinds.Contains(e.Kind, StringComparer.Ordinal));
            if (matched != null)
            {
                tcs.TrySetResult(BridgeResponse.Ok(spec.RequestId, new
                {
                    mode = "event",
                    matched = true,
                    gap = slice.Gap,
                    @event = matched
                }, tick: matched.SmapiTick, load: spec.ExpectedLoadGeneration));
                return tcs.Task;
            }
            if (slice.Gap)
            {
                tcs.TrySetResult(BridgeResponse.Ok(spec.RequestId, new
                {
                    mode = "event",
                    matched = false,
                    gap = true,
                    oldestRetainedSeq = slice.OldestRetainedSeq,
                    latestSeq = slice.LatestSeq
                }, load: spec.ExpectedLoadGeneration));
                return tcs.Task;
            }
        }

        var tracker = string.Equals(spec.Mode, "state", StringComparison.Ordinal) && spec.ExpectedMenuType == null
            ? new StableConditionTracker(spec.ExpectedLoadGeneration, spec.StableTicks)
            : null;
        var menuTracker = string.Equals(spec.Mode, "state", StringComparison.Ordinal) && spec.ExpectedMenuType != null
            ? new StableMenuTracker(spec.ExpectedLoadGeneration, spec.ExpectedMenuType == "" ? null : spec.ExpectedMenuType, spec.StableTicks)
            : null;

        if (tracker != null && currentReadiness != null)
        {
            bool satisfied = tracker.Update(currentReadiness, out var eval);
            if (satisfied)
            {
                tcs.TrySetResult(BridgeResponse.Ok(spec.RequestId, new
                {
                    mode = "state",
                    playerControl = true,
                    stableTicks = tracker.ConsecutiveTicks,
                    cursor = _ring.LatestSeq,
                    blockers = eval.Blockers
                }, load: spec.ExpectedLoadGeneration));
                return tcs.Task;
            }
        }

        if (menuTracker != null && currentReadiness != null)
        {
            if (menuTracker.Update(currentReadiness))
            {
                tcs.TrySetResult(BridgeResponse.Ok(spec.RequestId, new
                {
                    mode = "state",
                    menuType = currentReadiness.ActiveMenuType,
                    stableTicks = menuTracker.ConsecutiveTicks,
                    cursor = _ring.LatestSeq
                }, load: spec.ExpectedLoadGeneration));
                return tcs.Task;
            }
        }

        lock (_sync)
        {
            _pending.Add(new PendingWait(spec, tracker, menuTracker, tcs));
        }
        return tcs.Task;
    }

    public void Tick(long smapiTick, ControlReadinessInput readiness)
    {
        List<PendingWait> snapshot;
        lock (_sync)
        {
            if (_pending.Count == 0)
                return;
            snapshot = new List<PendingWait>(_pending);
        }

        long now = Stopwatch.GetTimestamp();
        var completed = new List<PendingWait>();

        foreach (var item in snapshot)
        {
            if (now >= item.Spec.DeadlineTimestamp)
            {
                if (string.Equals(item.Spec.Mode, "state", StringComparison.Ordinal))
                {
                    var lastEval = ControlHandbackEvaluator.Evaluate(readiness);
                    int stable = item.Tracker?.ConsecutiveTicks ?? item.MenuTracker?.ConsecutiveTicks ?? 0;
                    var lastFacts = new
                    {
                        mode = "state",
                        blockers = lastEval.Blockers,
                        stableTicks = stable,
                        expectedMenuType = item.Spec.ExpectedMenuType,
                        activeMenuType = readiness.ActiveMenuType,
                        isActiveWindow = readiness.IsActiveWindow,
                        hasKeyboardFocus = readiness.HasKeyboardFocus,
                        isPlayerFree = readiness.IsPlayerFree,
                        paused = readiness.Paused,
                        gameTicks = readiness.GameTicks,
                        smapiTick,
                        latestSeq = _ring.LatestSeq
                    };
                    item.Completion.TrySetResult(BridgeResponse.Fail(
                        item.Spec.RequestId,
                        BridgeErrorCodes.DeadlineExceeded,
                        $"Wait timed out; blockers=[{string.Join(",", lastEval.Blockers)}]; stableTicks={stable}; activeMenu={readiness.ActiveMenuType ?? "none"}.",
                        tick: smapiTick,
                        load: readiness.LoadGeneration,
                        data: lastFacts));
                }
                else
                {
                    var tail = _ring.GetSince(item.Spec.AfterSeq, 200);
                    var recentKinds = tail.Events.TakeLast(10).Select(e => e.Kind).ToArray();
                    var lastFacts = new
                    {
                        mode = "event",
                        expectedKinds = item.Spec.Kinds,
                        afterSeq = item.Spec.AfterSeq,
                        latestSeq = tail.LatestSeq,
                        oldestRetainedSeq = tail.OldestRetainedSeq,
                        gap = tail.Gap,
                        recentKinds,
                        activeMenuType = readiness.ActiveMenuType,
                        isActiveWindow = readiness.IsActiveWindow,
                        hasKeyboardFocus = readiness.HasKeyboardFocus,
                        gameTicks = readiness.GameTicks,
                        smapiTick
                    };
                    item.Completion.TrySetResult(BridgeResponse.Fail(
                        item.Spec.RequestId,
                        BridgeErrorCodes.DeadlineExceeded,
                        $"Event wait timed out; expectedKinds=[{string.Join(",", item.Spec.Kinds)}]; latestSeq={tail.LatestSeq}; gap={tail.Gap}.",
                        tick: smapiTick,
                        load: readiness.LoadGeneration,
                        data: lastFacts));
                }
                completed.Add(item);
                continue;
            }

            if (readiness.LoadGeneration != item.Spec.ExpectedLoadGeneration || readiness.WorldInvalidated)
            {
                item.Completion.TrySetResult(BridgeResponse.Fail(
                    item.Spec.RequestId,
                    BridgeErrorCodes.LoadGenerationMismatch,
                    "Wait aborted because world/load generation changed.",
                    tick: smapiTick,
                    load: readiness.LoadGeneration));
                completed.Add(item);
                continue;
            }

            if (item.Tracker != null)
            {
                if (item.Tracker.Update(readiness, out var eval))
                {
                    item.Completion.TrySetResult(BridgeResponse.Ok(item.Spec.RequestId, new
                    {
                        mode = "state",
                        playerControl = true,
                        stableTicks = item.Tracker.ConsecutiveTicks,
                        cursor = _ring.LatestSeq,
                        blockers = eval.Blockers
                    }, tick: smapiTick, load: readiness.LoadGeneration));
                    completed.Add(item);
                }
            }
            else if (item.MenuTracker != null)
            {
                if (item.MenuTracker.Update(readiness))
                {
                    item.Completion.TrySetResult(BridgeResponse.Ok(item.Spec.RequestId, new
                    {
                        mode = "state",
                        menuType = readiness.ActiveMenuType,
                        stableTicks = item.MenuTracker.ConsecutiveTicks,
                        cursor = _ring.LatestSeq
                    }, tick: smapiTick, load: readiness.LoadGeneration));
                    completed.Add(item);
                }
            }
            else if (string.Equals(item.Spec.Mode, "event", StringComparison.Ordinal))
            {
                var slice = _ring.GetSince(item.Spec.AfterSeq, 200);
                var matched = slice.Events.FirstOrDefault(e => item.Spec.Kinds.Count == 0 || item.Spec.Kinds.Contains(e.Kind, StringComparer.Ordinal));
                if (matched != null)
                {
                    item.Completion.TrySetResult(BridgeResponse.Ok(item.Spec.RequestId, new
                    {
                        mode = "event",
                        matched = true,
                        gap = slice.Gap,
                        @event = matched
                    }, tick: smapiTick, load: readiness.LoadGeneration));
                    completed.Add(item);
                }
                else if (slice.Gap)
                {
                    item.Completion.TrySetResult(BridgeResponse.Ok(item.Spec.RequestId, new
                    {
                        mode = "event",
                        matched = false,
                        gap = true,
                        oldestRetainedSeq = slice.OldestRetainedSeq,
                        latestSeq = slice.LatestSeq
                    }, tick: smapiTick, load: readiness.LoadGeneration));
                    completed.Add(item);
                }
            }
        }

        if (completed.Count > 0)
        {
            lock (_sync)
            {
                foreach (var c in completed)
                    _pending.Remove(c);
            }
        }
    }

    public bool Cancel(string requestId, string reason = "Wait cancelled.")
    {
        PendingWait? target = null;
        lock (_sync)
        {
            target = _pending.FirstOrDefault(w => string.Equals(w.Spec.RequestId, requestId, StringComparison.Ordinal));
            if (target != null)
                _pending.Remove(target);
        }

        if (target == null)
            return false;

        target.Completion.TrySetResult(BridgeResponse.Fail(
            target.Spec.RequestId,
            "cancelled",
            reason));
        return true;
    }

    public void CancelAll(string reason)
    {
        List<PendingWait> all;
        lock (_sync)
        {
            all = new List<PendingWait>(_pending);
            _pending.Clear();
        }
        foreach (var item in all)
        {
            item.Completion.TrySetResult(BridgeResponse.Fail(item.Spec.RequestId, "cancelled", reason));
        }
    }

    private sealed record PendingWait(
        WaitRequestSpec Spec,
        StableConditionTracker? Tracker,
        StableMenuTracker? MenuTracker,
        TaskCompletionSource<BridgeResponse> Completion);

    private sealed class StableMenuTracker
    {
        private readonly int _expectedLoadGeneration;
        private readonly string? _expectedMenuType;
        private readonly int _requiredStableTicks;
        private int _lastGameTicks = -1;
        public int ConsecutiveTicks { get; private set; }

        public StableMenuTracker(int expectedLoadGeneration, string? expectedMenuType, int requiredStableTicks)
        {
            _expectedLoadGeneration = expectedLoadGeneration;
            _expectedMenuType = expectedMenuType;
            _requiredStableTicks = Math.Max(1, requiredStableTicks);
        }

        public bool Update(ControlReadinessInput input)
        {
            if (input.LoadGeneration != _expectedLoadGeneration
                || input.WorldInvalidated
                || !input.IsActiveWindow
                || !input.HasKeyboardFocus
                || input.Paused)
            {
                ConsecutiveTicks = 0;
                return false;
            }

            if (input.GameTicks == _lastGameTicks)
                return ConsecutiveTicks >= _requiredStableTicks;
            _lastGameTicks = input.GameTicks;

            bool matches = string.Equals(input.ActiveMenuType, _expectedMenuType, StringComparison.Ordinal);
            if (!matches)
            {
                ConsecutiveTicks = 0;
                return false;
            }

            ConsecutiveTicks++;
            return ConsecutiveTicks >= _requiredStableTicks;
        }
    }
}
