using System.Security.Cryptography;

namespace StardewDevBridge.Mod.Runtime;

public static class BridgePhases
{
    public const string Title = "title";
    public const string Loading = "loading";
    public const string InWorld = "in_world";
    public const string ReturningToTitle = "returning_to_title";
    public const string Saving = "saving";
}

/// <summary>
/// Tracks launch identity, ready marker emission, save load generations, and world-validity
/// with pure .NET state so lifecycle rules can be unit-tested offline.
/// </summary>
public sealed class SessionState
{
    private readonly object _sync = new();
    private bool _gameLaunched;
    private bool _readyMarkerEmitted;
    private long? _readyTick;
    private int _loadGeneration;
    private string _phase = BridgePhases.Title;
    private bool _worldInvalidated;
    private bool _wasWorldReady;
    private bool _inputAuthorized;

    public SessionState(
        string instanceId,
        string logTag,
        int pid,
        string processStartTimeUtc,
        string bridgeVersion,
        string bridgeEntryPath,
        string bridgeEntrySha256)
    {
        InstanceId = instanceId;
        LogTag = logTag;
        ReadyMarker = $"SDB-READY:{logTag}";
        Pid = pid;
        ProcessStartTimeUtc = processStartTimeUtc;
        BridgeVersion = bridgeVersion;
        BridgeEntryPath = bridgeEntryPath;
        BridgeEntrySha256 = bridgeEntrySha256;
    }

    public string InstanceId { get; }
    public string LogTag { get; }
    public string ReadyMarker { get; }
    public int Pid { get; }
    public string ProcessStartTimeUtc { get; }
    public string BridgeVersion { get; }
    public string BridgeEntryPath { get; }
    public string BridgeEntrySha256 { get; }

    public int LoadGeneration
    {
        get { lock (_sync) return _loadGeneration; }
    }

    public string Phase
    {
        get { lock (_sync) return _phase; }
    }

    public bool ReadyMarkerEmitted
    {
        get { lock (_sync) return _readyMarkerEmitted; }
    }

    public long? ReadyTick
    {
        get { lock (_sync) return _readyTick; }
    }

    public bool WorldInvalidated
    {
        get { lock (_sync) return _worldInvalidated; }
    }

    public bool InputAuthorized
    {
        get { lock (_sync) return _inputAuthorized; }
    }

    public void OnGameLaunched()
    {
        lock (_sync)
        {
            _gameLaunched = true;
        }
    }

    /// <summary>
    /// Returns the ready marker string exactly once on the first normal tick after GameLaunched.
    /// </summary>
    public string? TryEmitReadyMarker(long smapiTick)
    {
        lock (_sync)
        {
            if (!_gameLaunched || _readyMarkerEmitted)
                return null;
            _readyMarkerEmitted = true;
            _readyTick = smapiTick;
            return ReadyMarker;
        }
    }

    public int OnSaveLoaded()
    {
        lock (_sync)
        {
            _loadGeneration++;
            _phase = BridgePhases.InWorld;
            _worldInvalidated = false;
            _wasWorldReady = true;
            _inputAuthorized = false; // Always start read-only on every load generation.
            return _loadGeneration;
        }
    }

    public void OnSaving()
    {
        lock (_sync)
        {
            _phase = BridgePhases.Saving;
            _inputAuthorized = false;
        }
    }

    public void OnSaved()
    {
        lock (_sync)
        {
            if (_wasWorldReady && !_worldInvalidated)
                _phase = BridgePhases.InWorld;
        }
    }

    /// <summary>
    /// Detects world invalidation even before ReturnedToTitle fires.
    /// </summary>
    public bool UpdateWorldReadyObservation(bool isWorldReady)
    {
        lock (_sync)
        {
            if (_wasWorldReady && !isWorldReady)
            {
                InvalidateWorldLocked(BridgePhases.ReturningToTitle);
                return true;
            }
            return false;
        }
    }

    public void OnReturnedToTitle()
    {
        lock (_sync)
        {
            InvalidateWorldLocked(BridgePhases.Title);
        }
    }

    public void OnWorldInvalidated()
    {
        lock (_sync)
        {
            InvalidateWorldLocked(BridgePhases.ReturningToTitle);
        }
    }

    public bool ValidateLoadGeneration(int? requestedLoad)
    {
        if (requestedLoad == null)
            return true;
        lock (_sync)
            return requestedLoad.Value == _loadGeneration;
    }

    public bool CanReadWorldObjects(bool isWorldReadyNow)
    {
        lock (_sync)
            return isWorldReadyNow && !_worldInvalidated && _phase != BridgePhases.Title && _phase != BridgePhases.ReturningToTitle;
    }

    public bool CanExecuteWorldActions(bool isWorldReadyNow)
    {
        lock (_sync)
            return isWorldReadyNow && !_worldInvalidated && _phase == BridgePhases.InWorld && _inputAuthorized;
    }

    public static string ComputeFileSha256OrEmpty(string filePath)
    {
        try
        {
            if (string.IsNullOrWhiteSpace(filePath) || !File.Exists(filePath))
                return "";
            using var stream = File.OpenRead(filePath);
            using var sha = SHA256.Create();
            return Convert.ToHexString(sha.ComputeHash(stream)).ToLowerInvariant();
        }
        catch
        {
            return "";
        }
    }

    private void InvalidateWorldLocked(string nextPhase)
    {
        _worldInvalidated = true;
        _wasWorldReady = false;
        _phase = nextPhase;
        _inputAuthorized = false;
    }
}
