using System.Collections.Concurrent;
using System.Diagnostics;
using StardewDevBridge.Mod.Protocol;

namespace StardewDevBridge.Mod.Runtime;

public sealed class MainThreadDispatcher
{
    private readonly int _maxQueueDepth;
    private readonly ConcurrentQueue<WorkItem> _queue = new();
    private readonly string? _secretToRedact;
    private int _pendingCount;

    public MainThreadDispatcher(int maxQueueDepth = 32, string? secretToRedact = null)
    {
        if (maxQueueDepth <= 0)
            throw new ArgumentOutOfRangeException(nameof(maxQueueDepth));
        _maxQueueDepth = maxQueueDepth;
        _secretToRedact = secretToRedact;
    }

    public int PendingCount => Volatile.Read(ref _pendingCount);

    public Task<BridgeResponse> EnqueueAsync(
        BridgeRequest request,
        long deadlineTimestamp,
        Func<BridgeResponse> handler,
        CancellationToken cancellationToken)
    {
        if (Stopwatch.GetTimestamp() >= deadlineTimestamp || cancellationToken.IsCancellationRequested)
        {
            return Task.FromResult(BridgeResponse.Fail(
                request.Id,
                BridgeErrorCodes.DeadlineExceeded,
                "Request expired before enqueue."));
        }

        int newCount = Interlocked.Increment(ref _pendingCount);
        if (newCount > _maxQueueDepth)
        {
            Interlocked.Decrement(ref _pendingCount);
            return Task.FromResult(BridgeResponse.Fail(
                request.Id,
                BridgeErrorCodes.Busy,
                "Bridge main-thread queue is full."));
        }

        var tcs = new TaskCompletionSource<BridgeResponse>(TaskCreationOptions.RunContinuationsAsynchronously);
        var item = new WorkItem(request.Id, deadlineTimestamp, handler, cancellationToken, tcs);
        _queue.Enqueue(item);
        return tcs.Task;
    }

    public int DrainOnMainThread(int maxItemsPerTick = 8)
    {
        int processed = 0;
        while (processed < maxItemsPerTick && _queue.TryDequeue(out var item))
        {
            Interlocked.Decrement(ref _pendingCount);
            processed++;

            if (item.CancellationToken.IsCancellationRequested || Stopwatch.GetTimestamp() >= item.DeadlineTimestamp)
            {
                item.Completion.TrySetResult(BridgeResponse.Fail(
                    item.RequestId,
                    BridgeErrorCodes.DeadlineExceeded,
                    "Request expired before main-thread execution."));
                continue;
            }

            try
            {
                var response = item.Handler();
                item.Completion.TrySetResult(response);
            }
            catch (Exception ex)
            {
                string safeMessage = BridgeProtocol.RedactText(ex.Message, _secretToRedact);
                item.Completion.TrySetResult(BridgeResponse.Fail(
                    item.RequestId,
                    BridgeErrorCodes.InternalError,
                    $"Handler error ({ex.GetType().Name}): {safeMessage}"));
            }
        }

        return processed;
    }

    public void CancelAll(string reason)
    {
        while (_queue.TryDequeue(out var item))
        {
            Interlocked.Decrement(ref _pendingCount);
            item.Completion.TrySetResult(BridgeResponse.Fail(
                item.RequestId,
                BridgeErrorCodes.DeadlineExceeded,
                reason));
        }
    }

    private sealed record WorkItem(
        string RequestId,
        long DeadlineTimestamp,
        Func<BridgeResponse> Handler,
        CancellationToken CancellationToken,
        TaskCompletionSource<BridgeResponse> Completion);
}
