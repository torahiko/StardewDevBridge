namespace StardewDevBridge.Mod.Runtime;

public sealed record BridgeEventRecord(
    long Seq,
    long SmapiTick,
    int GameTicks,
    string Kind,
    string? OpId,
    object? Data);

public sealed record EventsSliceResult(
    IReadOnlyList<BridgeEventRecord> Events,
    bool Gap,
    long OldestRetainedSeq,
    long LatestSeq);

/// <summary>
/// Bounded thread-safe ring buffer of bridge observation events with monotonic sequence numbers.
/// </summary>
public sealed class EventRingBuffer
{
    private readonly object _sync = new();
    private readonly int _capacity;
    private readonly Queue<BridgeEventRecord> _items;
    private long _nextSeq = 1;
    private long _latestSeq;

    public EventRingBuffer(int capacity = 512)
    {
        if (capacity <= 0)
            throw new ArgumentOutOfRangeException(nameof(capacity));
        _capacity = capacity;
        _items = new Queue<BridgeEventRecord>(capacity);
    }

    public long LatestSeq
    {
        get { lock (_sync) return _latestSeq; }
    }

    public BridgeEventRecord Append(long smapiTick, int gameTicks, string kind, string? opId = null, object? data = null)
    {
        lock (_sync)
        {
            long seq = _nextSeq++;
            _latestSeq = seq;
            var record = new BridgeEventRecord(seq, smapiTick, gameTicks, kind, opId, data);
            if (_items.Count >= _capacity)
                _items.Dequeue();
            _items.Enqueue(record);
            return record;
        }
    }

    public EventsSliceResult GetSince(long afterSeq, int maxCount = 200)
    {
        int clampedMax = Math.Clamp(maxCount, 1, _capacity);
        lock (_sync)
        {
            if (_items.Count == 0)
                return new EventsSliceResult(Array.Empty<BridgeEventRecord>(), Gap: false, OldestRetainedSeq: 0, LatestSeq: _latestSeq);

            long oldest = _items.Peek().Seq;
            bool gap = oldest > 1 && afterSeq < oldest - 1;
            var results = new List<BridgeEventRecord>();
            foreach (var item in _items)
            {
                if (item.Seq > afterSeq)
                {
                    results.Add(item);
                    if (results.Count >= clampedMax)
                        break;
                }
            }

            return new EventsSliceResult(results, gap, oldest, _latestSeq);
        }
    }

    public void Clear()
    {
        lock (_sync)
        {
            _items.Clear();
            _latestSeq = 0;
            _nextSeq = 1;
        }
    }
}
