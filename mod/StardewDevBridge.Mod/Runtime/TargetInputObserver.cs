namespace StardewDevBridge.Mod.Runtime;

public sealed record ObservedSampleEntry(
    long Seq,
    string Stage,
    string Button,
    long SmapiTick,
    int GameTicks,
    bool? SmapiDown,
    bool? Suppressed,
    bool? GameVisibleDown,
    string? MenuType,
    float? PlayerX,
    float? PlayerY,
    string? Note);

public sealed record ObservedWheelEntry(
    long Seq,
    long SmapiTick,
    int GameTicks,
    int OldValue,
    int NewValue,
    int Delta,
    string? MenuType);

public sealed class OpAuditRecord
{
    public const int MaxAuditSamples = 256;

    public OpAuditRecord(string opId, int loadGeneration, IReadOnlyList<string> targetButtons, long startCursorSeq)
    {
        OpId = opId;
        LoadGeneration = loadGeneration;
        TargetButtons = targetButtons;
        StartCursorSeq = startCursorSeq;
    }

    public string OpId { get; }
    public int LoadGeneration { get; }
    public IReadOnlyList<string> TargetButtons { get; }
    public long StartCursorSeq { get; }
    public bool Active { get; set; } = true;
    public bool FirstPressPushed { get; set; }
    public int HeldGameTicks { get; set; }
    public string? EndReason { get; set; }
    public bool SamplesTruncated { get; set; }
    public List<ObservedSampleEntry> Samples { get; } = new();
    public List<ObservedWheelEntry> WheelSamples { get; } = new();
    public List<string> FocusEvents { get; } = new();
    internal Dictionary<string, ButtonWatchState> ButtonStates { get; } = new(StringComparer.OrdinalIgnoreCase);

    internal ButtonWatchState GetOrCreateButtonState(string button)
    {
        if (!ButtonStates.TryGetValue(button, out var state))
        {
            state = new ButtonWatchState();
            ButtonStates[button] = state;
        }
        return state;
    }

    internal void AppendSample(ObservedSampleEntry entry)
    {
        if (Samples.Count >= MaxAuditSamples)
        {
            SamplesTruncated = true;
            return;
        }
        Samples.Add(entry);
    }

    public object ToDto() => new
    {
        opId = OpId,
        loadGeneration = LoadGeneration,
        targetButtons = TargetButtons,
        startCursorSeq = StartCursorSeq,
        active = Active,
        firstPressPushed = FirstPressPushed,
        heldGameTicks = HeldGameTicks,
        endReason = EndReason,
        samplesTruncated = SamplesTruncated,
        samples = Samples.ToArray(),
        wheelSamples = WheelSamples.ToArray(),
        focusEvents = FocusEvents.ToArray()
    };

    internal sealed class ButtonWatchState
    {
        public bool LastSmapiDown { get; set; }
        public bool LastSuppressed { get; set; }
        public bool LastGameVisibleDown { get; set; }
        public int PostEdgeTicksRemaining { get; set; }
    }
}

/// <summary>
/// Layered target-key observer capturing ButtonPressed/Released, active/transition UpdateTicking,
/// UpdateTicked game-visible state, and focus transitions. Does NOT spam idle ticks or record non-target typing.
/// </summary>
public sealed class TargetInputObserver
{
    private const int PostEdgeWatchTicks = 3;

    private readonly object _sync = new();
    private readonly EventRingBuffer _ring;
    private readonly InputLeaseManager _lease;
    private readonly int _maxAudits;
    private readonly Queue<string> _auditOrder = new();
    private readonly Dictionary<string, OpAuditRecord> _audits = new(StringComparer.Ordinal);
    private OpAuditRecord? _current;
    private readonly Action<object>? _pushEvent;
    private int _lastHeldCheckGameTicks = -1;

    public TargetInputObserver(
        EventRingBuffer ring,
        InputLeaseManager lease,
        Action<object>? pushEvent = null,
        int maxAudits = 32)
    {
        _ring = ring;
        _lease = lease;
        _pushEvent = pushEvent;
        _maxAudits = Math.Max(8, maxAudits);
    }

    public string? ActiveOpId
    {
        get { lock (_sync) return _current?.Active == true ? _current.OpId : null; }
    }

    public OpAuditRecord StartTrace(string opId, int loadGeneration, IReadOnlyList<string> targetButtons, long smapiTick, int gameTicks)
    {
        lock (_sync)
        {
            if (_current != null && _current.Active)
                _current.Active = false;

            long cursor = _ring.LatestSeq;
            var rec = new OpAuditRecord(opId, loadGeneration, targetButtons.ToArray(), cursor);
            _audits[opId] = rec;
            _auditOrder.Enqueue(opId);
            while (_auditOrder.Count > _maxAudits)
            {
                string old = _auditOrder.Dequeue();
                _audits.Remove(old);
            }

            _current = rec;
            _lastHeldCheckGameTicks = -1;
            _lease.SetWatchedButtons(targetButtons);
            _ring.Append(smapiTick, gameTicks, "trace.started", opId, new { targetButtons });
            return rec;
        }
    }

    public OpAuditRecord? StopTrace(string? opId, string reason, long smapiTick, int gameTicks)
    {
        lock (_sync)
        {
            if (_current == null)
                return null;
            if (opId != null && !string.Equals(_current.OpId, opId, StringComparison.Ordinal))
                return null;
            _current.Active = false;
            _current.EndReason = reason;
            var stopped = _current;
            _current = null;
            _lease.SetWatchedButtons(Array.Empty<string>());
            _ring.Append(smapiTick, gameTicks, "trace.stopped", stopped.OpId, new { reason });
            return stopped;
        }
    }

    public void OnButtonPressed(string button, bool suppressed, bool smapiDown, long smapiTick, int gameTicks, string? menuType)
    {
        object? pushPayload = null;
        lock (_sync)
        {
            bool activeWatch = _current?.Active == true;
            if (_lease.RecordObservedButtonPress(button, activeWatch))
            {
                // Intentionally omit the pressed non-target button name to avoid recording user typing.
                _ring.Append(smapiTick, gameTicks, "user_takeover", _current?.OpId, new { reason = "non_target_input" });
                return;
            }

            if (_current == null || !_current.Active || !_lease.IsWatchedButton(button))
                return;

            var ev = _ring.Append(smapiTick, gameTicks, "button.pressed", _current.OpId, new
            {
                button,
                suppressed,
                smapiDown,
                menuType
            });

            var st = _current.GetOrCreateButtonState(button);
            st.LastSmapiDown = smapiDown;
            st.LastSuppressed = suppressed;
            st.PostEdgeTicksRemaining = PostEdgeWatchTicks;

            _current.AppendSample(new ObservedSampleEntry(
                ev.Seq, "button_pressed", button, smapiTick, gameTicks, smapiDown, suppressed, null, menuType, null, null, null));

            if (!_current.FirstPressPushed)
            {
                _current.FirstPressPushed = true;
                pushPayload = new
                {
                    @event = "target_press_observed",
                    opId = _current.OpId,
                    button,
                    smapiTick,
                    gameTicks,
                    suppressed,
                    seq = ev.Seq
                };
            }
        }

        if (pushPayload != null)
            _pushEvent?.Invoke(pushPayload);
    }

    public void OnButtonReleased(string button, bool suppressed, bool smapiDown, long smapiTick, int gameTicks, string? menuType)
    {
        lock (_sync)
        {
            if (_current == null || !_current.Active || !_lease.IsWatchedButton(button))
                return;

            var ev = _ring.Append(smapiTick, gameTicks, "button.released", _current.OpId, new
            {
                button,
                suppressed,
                smapiDown,
                menuType
            });

            var st = _current.GetOrCreateButtonState(button);
            st.LastSmapiDown = smapiDown;
            st.LastSuppressed = suppressed;
            st.PostEdgeTicksRemaining = PostEdgeWatchTicks;

            _current.AppendSample(new ObservedSampleEntry(
                ev.Seq, "button_released", button, smapiTick, gameTicks, smapiDown, suppressed, null, menuType, null, null, null));
        }
    }

    public void OnLateUpdateTicking(
        string button,
        bool smapiDown,
        bool suppressed,
        long smapiTick,
        int gameTicks,
        string? menuType,
        string? note = null,
        bool forceRecord = false)
    {
        lock (_sync)
        {
            if (_current == null || !_current.Active || !_lease.IsWatchedButton(button))
                return;

            var st = _current.GetOrCreateButtonState(button);
            bool stateChanged = smapiDown != st.LastSmapiDown || suppressed != st.LastSuppressed;
            bool shouldLog = forceRecord || smapiDown || suppressed || stateChanged || st.PostEdgeTicksRemaining > 0;

            st.LastSmapiDown = smapiDown;
            st.LastSuppressed = suppressed;

            if (!shouldLog)
                return;

            var ev = _ring.Append(smapiTick, gameTicks, "ticking.recheck", _current.OpId, new
            {
                button,
                smapiDown,
                suppressed,
                menuType
            });
            _current.AppendSample(new ObservedSampleEntry(
                ev.Seq, "update_ticking_recheck", button, smapiTick, gameTicks, smapiDown, suppressed, null, menuType, null, null, note));
        }
    }

    public void OnLateUpdateTicked(
        string button,
        bool smapiDown,
        bool gameVisibleDown,
        long smapiTick,
        int gameTicks,
        string? menuType,
        float? playerX,
        float? playerY,
        bool forceRecord = false)
    {
        lock (_sync)
        {
            if (_current == null || !_current.Active || !_lease.IsWatchedButton(button))
                return;

            if ((smapiDown || gameVisibleDown) && gameTicks != _lastHeldCheckGameTicks)
            {
                _lastHeldCheckGameTicks = gameTicks;
                _current.HeldGameTicks++;
            }

            var st = _current.GetOrCreateButtonState(button);
            bool stateChanged = smapiDown != st.LastSmapiDown || gameVisibleDown != st.LastGameVisibleDown;
            bool shouldLog = forceRecord || smapiDown || gameVisibleDown || stateChanged || st.PostEdgeTicksRemaining > 0;

            st.LastSmapiDown = smapiDown;
            st.LastGameVisibleDown = gameVisibleDown;

            if (!shouldLog)
                return;

            if (!smapiDown && !gameVisibleDown && st.PostEdgeTicksRemaining > 0)
                st.PostEdgeTicksRemaining--;

            var ev = _ring.Append(smapiTick, gameTicks, "ticked.visible", _current.OpId, new
            {
                button,
                smapiDown,
                gameVisibleDown,
                menuType,
                playerX,
                playerY
            });
            _current.AppendSample(new ObservedSampleEntry(
                ev.Seq, "update_ticked_visible", button, smapiTick, gameTicks, smapiDown, null, gameVisibleDown, menuType, playerX, playerY, null));
        }
    }

    public void OnMouseWheelScrolled(
        int oldValue,
        int newValue,
        int delta,
        long smapiTick,
        int gameTicks,
        string? menuType)
    {
        lock (_sync)
        {
            if (_current == null || !_current.Active || !_lease.IsWatchedButton("MouseWheel"))
                return;

            var ev = _ring.Append(smapiTick, gameTicks, "mouse.wheel", _current.OpId, new
            {
                oldValue,
                newValue,
                delta,
                menuType
            });

            if (_current.WheelSamples.Count >= OpAuditRecord.MaxAuditSamples)
            {
                _current.SamplesTruncated = true;
                return;
            }

            _current.WheelSamples.Add(new ObservedWheelEntry(
                ev.Seq,
                smapiTick,
                gameTicks,
                oldValue,
                newValue,
                delta,
                menuType));
        }
    }

    public void OnFocusChanged(
        bool active,
        long smapiTick,
        int gameTicks,
        int? samplesBetweenSubmitAndDeactivate = null,
        string? fallbackOpId = null)
    {
        string kind = active ? "focus.activated" : "focus.deactivated";
        lock (_sync)
        {
            string? opId = _current?.Active == true ? _current.OpId : fallbackOpId;
            object data = samplesBetweenSubmitAndDeactivate.HasValue
                ? new { active, samplesBetweenSubmitAndDeactivate = samplesBetweenSubmitAndDeactivate.Value }
                : new { active };
            var ev = _ring.Append(smapiTick, gameTicks, kind, opId, data);
            if (_current != null && _current.Active)
                _current.FocusEvents.Add($"{ev.Seq}:{kind}:smapi={smapiTick}:game={gameTicks}");
        }
    }

    public object? GetAudit(string? opId = null)
    {
        lock (_sync)
        {
            if (opId != null)
                return _audits.TryGetValue(opId, out var rec) ? rec.ToDto() : null;
            return _auditOrder.Reverse().Where(_audits.ContainsKey).Select(id => _audits[id].ToDto()).ToArray();
        }
    }

    public void ResetForLoadChange(string reason)
    {
        lock (_sync)
        {
            if (_current != null)
            {
                _current.Active = false;
                _current.EndReason = reason;
                _current = null;
            }
            _audits.Clear();
            _auditOrder.Clear();
            _lastHeldCheckGameTicks = -1;
            _lease.SetWatchedButtons(Array.Empty<string>());
        }
    }
}
