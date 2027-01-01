using System.Collections.Concurrent;
using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;

namespace StardewDevBridge.Mod.Transport;

public sealed class LoopbackJsonlServer : IDisposable
{
    private readonly BridgeRouter _router;
    private readonly MainThreadDispatcher _dispatcher;
    private readonly string _secretToRedact;
    private readonly Action<string>? _log;
    private readonly Action<string>? _onConnectionClosed;
    private readonly ConcurrentDictionary<string, ClientWriter> _writers = new(StringComparer.Ordinal);
    private readonly CancellationTokenSource _shutdownCts = new();
    private TcpListener? _listener;
    private Task? _acceptLoop;
    private int _disposed;

    public int Port { get; private set; }

    public LoopbackJsonlServer(
        BridgeRouter router,
        MainThreadDispatcher dispatcher,
        string secretToRedact,
        Action<string>? log = null,
        Action<string>? onConnectionClosed = null)
    {
        _router = router;
        _dispatcher = dispatcher;
        _secretToRedact = secretToRedact;
        _log = log;
        _onConnectionClosed = onConnectionClosed;
    }

    public int Start()
    {
        if (_listener != null)
            throw new InvalidOperationException("Server is already started.");

        _listener = new TcpListener(IPAddress.Loopback, 0);
        _listener.Start(backlog: 8);
        Port = ((IPEndPoint)_listener.LocalEndpoint).Port;
        _acceptLoop = Task.Run(() => AcceptLoopAsync(_shutdownCts.Token));
        return Port;
    }

    /// <summary>
    /// Broadcasts a server-pushed event JSONL line to authenticated connected clients without interleaving.
    /// </summary>
    public void BroadcastEvent(object eventPayload)
    {
        string json = BridgeProtocol.RedactText(
            JsonSerializer.Serialize(eventPayload, BridgeProtocol.JsonOptions),
            _secretToRedact);
        byte[] bytes = Encoding.UTF8.GetBytes(json + "\n");

        foreach (var kv in _writers)
        {
            if (kv.Value.Session.Authenticated)
                _ = kv.Value.WriteRawSafeAsync(bytes, _shutdownCts.Token);
        }
    }

    private async Task AcceptLoopAsync(CancellationToken ct)
    {
        while (!ct.IsCancellationRequested && _listener != null)
        {
            TcpClient client;
            try
            {
                client = await _listener.AcceptTcpClientAsync(ct).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                break;
            }
            catch (ObjectDisposedException)
            {
                break;
            }
            catch (Exception ex)
            {
                SafeLog($"Accept error: {ex.GetType().Name}");
                continue;
            }

            _ = Task.Run(() => HandleClientAsync(client, ct), CancellationToken.None);
        }
    }

    private async Task HandleClientAsync(TcpClient client, CancellationToken serverCt)
    {
        var session = new ConnectionSessionState();
        var pendingTasks = new ConcurrentBag<Task>();

        using (client)
        {
            client.NoDelay = true;
            using var clientCts = CancellationTokenSource.CreateLinkedTokenSource(serverCt);
            using var stream = client.GetStream();
            var writer = new ClientWriter(stream, session, _secretToRedact);
            _writers[session.ConnectionId] = writer;

            try
            {
                while (!clientCts.IsCancellationRequested)
                {
                    var lineResult = await ReadLineBoundedAsync(stream, BridgeProtocol.MaxLineBytes, clientCts.Token)
                        .ConfigureAwait(false);

                    if (lineResult.EndOfStream)
                        break;

                    if (lineResult.TooLarge)
                    {
                        var err = BridgeResponse.Fail(
                            "",
                            BridgeErrorCodes.MessageTooLarge,
                            $"Request line exceeded {BridgeProtocol.MaxLineBytes} bytes.");
                        await writer.WriteResponseAsync(err, clientCts.Token).ConfigureAwait(false);
                        try
                        {
                            client.Client.Shutdown(SocketShutdown.Send);
                            using var drainCts = new CancellationTokenSource(TimeSpan.FromMilliseconds(50));
                            var discard = new byte[1024];
                            int drained = 0;
                            while (drained < 65536)
                            {
                                int n = await stream.ReadAsync(discard, drainCts.Token).ConfigureAwait(false);
                                if (n == 0)
                                    break;
                                drained += n;
                            }
                        }
                        catch
                        {
                            // Best-effort graceful close.
                        }
                        break;
                    }

                    if (!BridgeProtocol.TryParseRequest(lineResult.Bytes, out var request, out var parseError, _secretToRedact))
                    {
                        await writer.WriteResponseAsync(parseError!, clientCts.Token).ConfigureAwait(false);
                        continue;
                    }

                    var decision = _router.Route(request!, session);

                    if (decision.CloseConnectionAfterResponse)
                    {
                        await writer.WriteResponseAsync(decision.ImmediateResponse!, clientCts.Token).ConfigureAwait(false);
                        break;
                    }

                    if (!decision.DispatchToMainThread && decision.AsyncHandler == null)
                    {
                        await writer.WriteResponseAsync(decision.ImmediateResponse!, clientCts.Token).ConfigureAwait(false);
                        continue;
                    }

                    // Run async wait or main-thread request concurrently so op.cancel on the same connection is never blocked.
                    if (decision.AsyncHandler != null)
                    {
                        var asyncHandler = decision.AsyncHandler;
                        var reqCopy = request!;
                        var task = Task.Run(async () =>
                        {
                            try
                            {
                                var resp = await asyncHandler().ConfigureAwait(false);
                                if (!clientCts.IsCancellationRequested)
                                    await writer.WriteResponseAsync(resp, clientCts.Token).ConfigureAwait(false);
                            }
                            catch (OperationCanceledException) { }
                            catch (IOException) { }
                            catch (Exception ex)
                            {
                                SafeLog($"Async op error ({reqCopy.Op}): {ex.GetType().Name}");
                            }
                        });
                        pendingTasks.Add(task);
                    }
                    else
                    {
                        long deadlineTicks = Stopwatch.GetTimestamp()
                            + (long)(request!.TimeoutMs * (Stopwatch.Frequency / 1000.0));
                        var reqCopy = request;
                        var handler = decision.MainThreadHandler!;
                        var task = Task.Run(async () =>
                        {
                            using var reqCts = CancellationTokenSource.CreateLinkedTokenSource(clientCts.Token);
                            reqCts.CancelAfter(reqCopy.TimeoutMs);
                            BridgeResponse response;
                            var workTask = _dispatcher.EnqueueAsync(reqCopy, deadlineTicks, handler, reqCts.Token);
                            try
                            {
                                response = await workTask.WaitAsync(reqCts.Token).ConfigureAwait(false);
                            }
                            catch (OperationCanceledException)
                            {
                                response = BridgeResponse.Fail(
                                    reqCopy.Id,
                                    BridgeErrorCodes.DeadlineExceeded,
                                    "Request timed out waiting for main thread.");
                            }

                            try
                            {
                                if (!clientCts.IsCancellationRequested)
                                    await writer.WriteResponseAsync(response, clientCts.Token).ConfigureAwait(false);
                            }
                            catch (OperationCanceledException) { }
                            catch (IOException) { }
                        });
                        pendingTasks.Add(task);
                    }
                }
            }
            catch (OperationCanceledException) { }
            catch (IOException) { }
            catch (Exception ex)
            {
                SafeLog($"Client error: {ex.GetType().Name}");
            }
            finally
            {
                clientCts.Cancel();
                _writers.TryRemove(session.ConnectionId, out _);
                writer.Dispose();
                _onConnectionClosed?.Invoke(session.ConnectionId);
            }
        }
    }

    private static async Task<LineReadResult> ReadLineBoundedAsync(
        NetworkStream stream,
        int maxLineBytes,
        CancellationToken ct)
    {
        using var ms = new MemoryStream(capacity: Math.Min(256, maxLineBytes));
        var single = new byte[1];
        while (true)
        {
            int read = await stream.ReadAsync(single.AsMemory(0, 1), ct).ConfigureAwait(false);
            if (read == 0)
            {
                if (ms.Length == 0)
                    return new LineReadResult(EndOfStream: true, TooLarge: false, Array.Empty<byte>());
                return new LineReadResult(EndOfStream: false, TooLarge: false, TrimTrailingCr(ms.ToArray()));
            }

            byte b = single[0];
            if (b == (byte)'\n')
                return new LineReadResult(EndOfStream: false, TooLarge: false, TrimTrailingCr(ms.ToArray()));

            if (ms.Length >= maxLineBytes)
                return new LineReadResult(EndOfStream: false, TooLarge: true, Array.Empty<byte>());

            ms.WriteByte(b);
        }
    }

    private static byte[] TrimTrailingCr(byte[] raw)
    {
        if (raw.Length > 0 && raw[^1] == (byte)'\r')
            return raw[..^1];
        return raw;
    }

    private void SafeLog(string message)
    {
        if (_log == null)
            return;
        _log(BridgeProtocol.RedactText(message, _secretToRedact));
    }

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0)
            return;

        _shutdownCts.Cancel();
        try { _listener?.Stop(); } catch { /* ignore */ }
        _dispatcher.CancelAll("Bridge server shutting down.");
        try { _acceptLoop?.Wait(TimeSpan.FromSeconds(1)); } catch { /* ignore */ }
        _shutdownCts.Dispose();
    }

    private readonly record struct LineReadResult(bool EndOfStream, bool TooLarge, byte[] Bytes);

    private sealed class ClientWriter : IDisposable
    {
        private readonly NetworkStream _stream;
        private readonly string _secretToRedact;
        private readonly SemaphoreSlim _lock = new(1, 1);
        private int _disposed;

        public ConnectionSessionState Session { get; }

        public ClientWriter(NetworkStream stream, ConnectionSessionState session, string secretToRedact)
        {
            _stream = stream;
            Session = session;
            _secretToRedact = secretToRedact;
        }

        public async Task WriteResponseAsync(BridgeResponse response, CancellationToken ct)
        {
            byte[] bytes = BridgeProtocol.SerializeResponseLine(response, _secretToRedact);
            await WriteRawAsync(bytes, ct).ConfigureAwait(false);
        }

        public async Task WriteRawSafeAsync(byte[] bytes, CancellationToken ct)
        {
            try
            {
                await WriteRawAsync(bytes, ct).ConfigureAwait(false);
            }
            catch
            {
                // Ignore push failures on closing sockets.
            }
        }

        private async Task WriteRawAsync(byte[] bytes, CancellationToken ct)
        {
            if (Volatile.Read(ref _disposed) != 0)
                return;
            await _lock.WaitAsync(ct).ConfigureAwait(false);
            try
            {
                if (Volatile.Read(ref _disposed) != 0)
                    return;
                await _stream.WriteAsync(bytes, ct).ConfigureAwait(false);
                await _stream.FlushAsync(ct).ConfigureAwait(false);
            }
            finally
            {
                _lock.Release();
            }
        }

        public void Dispose()
        {
            if (Interlocked.Exchange(ref _disposed, 1) != 0)
                return;
            _lock.Dispose();
        }
    }
}
