namespace StardewDevBridge.Mod.Runtime;

public sealed record LeaseStatusSnapshot(
    bool Authorized,
    string? OwnerConnectionId,
    int? BoundLoadGeneration,
    string? ActiveOpId,
    bool UserTakeoverDetected,
    string? LastRevokeReason,
    IReadOnlyList<string> WatchedButtons);

public enum CancelResultKind
{
    NotFound,
    CancelledBeforeSubmit,
    CancelledAfterSubmit
}

/// <summary>
/// Single-owner input lease, single active op guard, duplicate opId rejection,
/// pre-submit cancel tracking, and approved target button watch set.
/// </summary>
public sealed class InputLeaseManager
{
    private readonly object _sync = new();
    private readonly HashSet<string> _watchedButtons = new(StringComparer.OrdinalIgnoreCase);
    private readonly Queue<string> _recentOpOrder = new();
    private readonly HashSet<string> _recentOpIds = new(StringComparer.Ordinal);
    private readonly Dictionary<string, bool> _opSubmitted = new(StringComparer.Ordinal);
    private readonly HashSet<string> _cancelledBeforeSubmit = new(StringComparer.Ordinal);
    private readonly int _maxRecentOps;

    private string? _ownerConnectionId;
    private int? _boundLoadGeneration;
    private string? _activeOpId;
    private bool _userTakeoverDetected;
    private string? _lastRevokeReason;

    public InputLeaseManager(int maxRecentOps = 128)
    {
        _maxRecentOps = Math.Max(16, maxRecentOps);
    }

    public bool Grant(string connectionId, int loadGeneration)
    {
        if (string.IsNullOrWhiteSpace(connectionId))
            return false;
        lock (_sync)
        {
            _ownerConnectionId = connectionId;
            _boundLoadGeneration = loadGeneration;
            _userTakeoverDetected = false;
            _lastRevokeReason = null;
            return true;
        }
    }

    public void Revoke(string reason)
    {
        lock (_sync)
        {
            _ownerConnectionId = null;
            _boundLoadGeneration = null;
            _activeOpId = null;
            _watchedButtons.Clear();
            _lastRevokeReason = reason;
        }
    }

    public bool OnConnectionClosed(string connectionId, bool preserveWatchedButtons = false)
    {
        lock (_sync)
        {
            if (!string.Equals(_ownerConnectionId, connectionId, StringComparison.Ordinal))
                return false;
            _ownerConnectionId = null;
            _boundLoadGeneration = null;
            _activeOpId = null;
            if (!preserveWatchedButtons)
                _watchedButtons.Clear();
            _lastRevokeReason = "owner_disconnected";
            return true;
        }
    }

    public void OnLoadGenerationChanged(int newLoadGeneration)
    {
        lock (_sync)
        {
            _ownerConnectionId = null;
            _boundLoadGeneration = null;
            _activeOpId = null;
            _watchedButtons.Clear();
            _userTakeoverDetected = false;
            _lastRevokeReason = $"load_generation_changed:{newLoadGeneration}";
        }
    }

    public void OnWorldInvalidated()
    {
        lock (_sync)
        {
            _ownerConnectionId = null;
            _boundLoadGeneration = null;
            _activeOpId = null;
            _watchedButtons.Clear();
            _lastRevokeReason = "world_invalidated";
        }
    }

    public bool IsAuthorizedFor(string connectionId, int currentLoadGeneration)
    {
        lock (_sync)
        {
            return _ownerConnectionId != null
                && string.Equals(_ownerConnectionId, connectionId, StringComparison.Ordinal)
                && _boundLoadGeneration == currentLoadGeneration;
        }
    }

    public void SetWatchedButtons(IEnumerable<string> buttons)
    {
        lock (_sync)
        {
            _watchedButtons.Clear();
            foreach (string b in buttons)
            {
                if (!string.IsNullOrWhiteSpace(b))
                    _watchedButtons.Add(b.Trim());
            }
        }
    }

    public bool IsWatchedButton(string buttonName)
    {
        lock (_sync)
            return _watchedButtons.Contains(buttonName);
    }

    /// <summary>
    /// Marks non-target input as user takeover without storing which key was pressed.
    /// </summary>
    public bool RecordObservedButtonPress(string buttonName, bool hasActiveWatch)
    {
        lock (_sync)
        {
            if (!hasActiveWatch || _watchedButtons.Count == 0)
                return false;
            if (_watchedButtons.Contains(buttonName))
                return false;
            _userTakeoverDetected = true;
            return true;
        }
    }

    public void ClearUserTakeover()
    {
        lock (_sync)
            _userTakeoverDetected = false;
    }

    public bool TryRegisterOp(string opId, out string? rejectCode)
    {
        lock (_sync)
        {
            if (_recentOpIds.Contains(opId))
            {
                rejectCode = "duplicate_request";
                return false;
            }
            if (_activeOpId != null)
            {
                rejectCode = "busy";
                return false;
            }
            RememberOpLocked(opId);
            _activeOpId = opId;
            _opSubmitted[opId] = false;
            rejectCode = null;
            return true;
        }
    }

    public void MarkOpSubmitted(string opId)
    {
        lock (_sync)
        {
            if (_opSubmitted.ContainsKey(opId))
                _opSubmitted[opId] = true;
        }
    }

    public void EndOp(string opId)
    {
        lock (_sync)
        {
            if (string.Equals(_activeOpId, opId, StringComparison.Ordinal))
                _activeOpId = null;
        }
    }

    public CancelResultKind CancelOp(string opId)
    {
        lock (_sync)
        {
            if (!_opSubmitted.TryGetValue(opId, out bool submitted))
                return CancelResultKind.NotFound;
            if (submitted)
                return CancelResultKind.CancelledAfterSubmit;
            _cancelledBeforeSubmit.Add(opId);
            if (string.Equals(_activeOpId, opId, StringComparison.Ordinal))
                _activeOpId = null;
            return CancelResultKind.CancelledBeforeSubmit;
        }
    }

    public bool WasCancelledBeforeSubmit(string opId)
    {
        lock (_sync)
            return _cancelledBeforeSubmit.Contains(opId);
    }

    public LeaseStatusSnapshot GetSnapshot()
    {
        lock (_sync)
        {
            return new LeaseStatusSnapshot(
                Authorized: _ownerConnectionId != null,
                OwnerConnectionId: _ownerConnectionId,
                BoundLoadGeneration: _boundLoadGeneration,
                ActiveOpId: _activeOpId,
                UserTakeoverDetected: _userTakeoverDetected,
                LastRevokeReason: _lastRevokeReason,
                WatchedButtons: _watchedButtons.OrderBy(x => x, StringComparer.OrdinalIgnoreCase).ToArray());
        }
    }

    private void RememberOpLocked(string opId)
    {
        _recentOpIds.Add(opId);
        _recentOpOrder.Enqueue(opId);
        while (_recentOpOrder.Count > _maxRecentOps)
        {
            string evicted = _recentOpOrder.Dequeue();
            _recentOpIds.Remove(evicted);
            _opSubmitted.Remove(evicted);
            _cancelledBeforeSubmit.Remove(evicted);
        }
    }
}
