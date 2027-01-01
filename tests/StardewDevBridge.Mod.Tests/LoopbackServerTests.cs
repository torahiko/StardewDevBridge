using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using StardewDevBridge.Mod.Protocol;
using StardewDevBridge.Mod.Runtime;
using StardewDevBridge.Mod.Transport;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class LoopbackServerTests
{
    private sealed class FakeReadProvider : IBridgeReadProvider
    {
        public int? LastHandlerThreadId { get; private set; }
        public long CurrentSmapiTick => 42;

        public BridgeStatusSnapshot GetStatus()
        {
            LastHandlerThreadId = Environment.CurrentManagedThreadId;
            return new BridgeStatusSnapshot(
                InstanceId: "inst-1",
                LogTag: "tag-1",
                Pid: 9999,
                ProcessStartTimeUtc: "2027-01-01T00:00:00.0000000Z",
                LoadGeneration: 0,
                Phase: BridgePhases.Title,
                IsWorldReady: false,
                IsActiveWindow: true,
                IsSinglePlayer: true,
                ReadOnly: true,
                InputAuthorized: false,
                GameVersion: "1.6.15",
                SmapiVersion: "4.5.2",
                BridgeVersion: "0.1.0",
                ReadyMarkerEmitted: true,
                ReadyTick: 1,
                SmapiTick: CurrentSmapiTick,
                GameTicks: 100);
        }

        public ModsListSnapshot GetModsList() =>
            new("inst-1", 0, CurrentSmapiTick, Array.Empty<ModRegistryEntry>());

        public ObserveSnapshot ObserveMinimal(IReadOnlyList<int>? slotIndices) =>
            new(
                Phase: BridgePhases.Title,
                IsWorldReady: false,
                WorldInvalidated: false,
                LoadGeneration: 0,
                SmapiTick: CurrentSmapiTick,
                GameTicks: 100,
                IsActiveWindow: true,
                HasKeyboardFocus: true,
                Location: null,
                Player: null,
                ActionReadiness: null,
                Menu: new MenuShellSnapshot(null, Array.Empty<string>(), 0, null),
                InputOccupancy: new InputOccupancySnapshot(false, false, false, false));
    }

    [Fact]
    public async Task EnforcesAuthAndRunsHandlersOnMainThreadPump()
    {
        const string token = "tok-test-0123456789abcdef";
        var provider = new FakeReadProvider();
        var dispatcher = new MainThreadDispatcher(maxQueueDepth: 8, secretToRedact: token);
        var router = new BridgeRouter("inst-1", "tag-1", "0.1.0", token, provider);
        var logs = new List<string>();
        using var server = new LoopbackJsonlServer(router, dispatcher, token, logs.Add);
        int port = server.Start();

        using var pumpCts = new CancellationTokenSource();
        int pumpThreadId = -1;
        var pumpTask = Task.Factory.StartNew(() =>
        {
            pumpThreadId = Environment.CurrentManagedThreadId;
            while (!pumpCts.IsCancellationRequested)
            {
                dispatcher.DrainOnMainThread();
                Thread.Sleep(5);
            }
        }, CancellationToken.None, TaskCreationOptions.LongRunning, TaskScheduler.Default);

        try
        {
            using var client = new TcpClient();
            await client.ConnectAsync("127.0.0.1", port);
            using var stream = client.GetStream();

            // 1. Unauthenticated call rejected
            var unauth = await SendAndReadAsync(stream, """{"v":1,"id":"u1","op":"status"}""");
            Assert.Equal("error", unauth.GetProperty("status").GetString());
            Assert.Equal(BridgeErrorCodes.AuthRequired, unauth.GetProperty("error").GetProperty("code").GetString());

            // 2. Authenticate with hello
            var hello = await SendAndReadAsync(stream, JsonSerializer.Serialize(new { v = 1, id = "h1", op = "hello", args = new { instanceId = "inst-1", token, clientName = "xunit" } }));
            Assert.Equal("ok", hello.GetProperty("status").GetString());
            Assert.DoesNotContain(token, hello.GetRawText());

            // 3. Status runs on pump thread, not socket thread
            var status = await SendAndReadAsync(stream, """{"v":1,"id":"s1","op":"status"}""");
            Assert.Equal("ok", status.GetProperty("status").GetString());
            Assert.Equal(42, status.GetProperty("tick").GetInt64());
            Assert.Equal(pumpThreadId, provider.LastHandlerThreadId);

            // 4. Mutating op rejected in read-only mode
            var mutate = await SendAndReadAsync(stream, """{"v":1,"id":"m1","op":"input.press","args":{}}""");
            Assert.Equal(BridgeErrorCodes.ReadOnlyRejected, mutate.GetProperty("error").GetProperty("code").GetString());

            // 5. Unknown op rejected
            var unknown = await SendAndReadAsync(stream, """{"v":1,"id":"k1","op":"nonexistent.op"}""");
            Assert.Equal(BridgeErrorCodes.UnknownOp, unknown.GetProperty("error").GetProperty("code").GetString());

            Assert.All(logs, line => Assert.DoesNotContain(token, line));
        }
        finally
        {
            pumpCts.Cancel();
            await pumpTask;
        }
    }

    [Theory]
    [InlineData("inst-wrong", "tok-test-0123456789abcdef", BridgeErrorCodes.InstanceMismatch)]
    [InlineData("inst-1", "wrong-token", BridgeErrorCodes.AuthFailed)]
    public async Task RejectsWrongInstanceOrTokenAndClosesConnection(string instanceId, string suppliedToken, string expectedCode)
    {
        const string token = "tok-test-0123456789abcdef";
        var provider = new FakeReadProvider();
        var dispatcher = new MainThreadDispatcher(maxQueueDepth: 8, secretToRedact: token);
        var router = new BridgeRouter("inst-1", "tag-1", "0.1.0", token, provider);
        using var server = new LoopbackJsonlServer(router, dispatcher, token);
        int port = server.Start();

        using var client = new TcpClient();
        await client.ConnectAsync("127.0.0.1", port);
        using var stream = client.GetStream();

        var resp = await SendAndReadAsync(stream, JsonSerializer.Serialize(new { v = 1, id = "h1", op = "hello", args = new { instanceId, token = suppliedToken } }));
        Assert.Equal(expectedCode, resp.GetProperty("error").GetProperty("code").GetString());
        Assert.DoesNotContain(token, resp.GetRawText());
        Assert.DoesNotContain(suppliedToken, resp.GetRawText());

        // Connection should now be closed by server
        var buf = new byte[16];
        int read = await stream.ReadAsync(buf);
        Assert.Equal(0, read);
    }

    [Fact]
    public async Task ReturnsDeadlineExceededWhenMainThreadDoesNotDrain()
    {
        const string token = "tok-test-0123456789abcdef";
        var provider = new FakeReadProvider();
        var dispatcher = new MainThreadDispatcher(maxQueueDepth: 8, secretToRedact: token);
        var router = new BridgeRouter("inst-1", "tag-1", "0.1.0", token, provider);
        using var server = new LoopbackJsonlServer(router, dispatcher, token);
        int port = server.Start();

        using var client = new TcpClient();
        await client.ConnectAsync("127.0.0.1", port);
        using var stream = client.GetStream();

        _ = await SendAndReadAsync(stream, JsonSerializer.Serialize(new { v = 1, id = "h1", op = "hello", args = new { instanceId = "inst-1", token } }));
        var status = await SendAndReadAsync(stream, """{"v":1,"id":"s1","op":"status","timeoutMs":80}""");
        Assert.Equal(BridgeErrorCodes.DeadlineExceeded, status.GetProperty("error").GetProperty("code").GetString());
    }

    [Fact]
    public async Task RejectsOversizedWireLineAndClosesConnection()
    {
        const string token = "tok-test-0123456789abcdef";
        var provider = new FakeReadProvider();
        var dispatcher = new MainThreadDispatcher(maxQueueDepth: 8, secretToRedact: token);
        var router = new BridgeRouter("inst-1", "tag-1", "0.1.0", token, provider);
        using var server = new LoopbackJsonlServer(router, dispatcher, token);
        int port = server.Start();

        using var client = new TcpClient();
        await client.ConnectAsync("127.0.0.1", port);
        using var stream = client.GetStream();

        var huge = new byte[BridgeProtocol.MaxLineBytes + 32];
        Array.Fill(huge, (byte)'x');
        huge[^1] = (byte)'\n';
        await stream.WriteAsync(huge);
        await stream.FlushAsync();

        var resp = await ReadJsonLineAsync(stream);
        Assert.Equal(BridgeErrorCodes.MessageTooLarge, resp.GetProperty("error").GetProperty("code").GetString());
    }

    private static async Task<JsonElement> SendAndReadAsync(NetworkStream stream, string jsonLine)
    {
        byte[] outBytes = Encoding.UTF8.GetBytes(jsonLine + "\n");
        await stream.WriteAsync(outBytes);
        await stream.FlushAsync();
        return await ReadJsonLineAsync(stream);
    }

    private static async Task<JsonElement> ReadJsonLineAsync(NetworkStream stream)
    {
        using var ms = new MemoryStream();
        var buf = new byte[1];
        while (true)
        {
            int n = await stream.ReadAsync(buf);
            if (n == 0)
                throw new EndOfStreamException("Server closed connection before sending a full line.");
            if (buf[0] == (byte)'\n')
                break;
            ms.WriteByte(buf[0]);
        }

        using var doc = JsonDocument.Parse(ms.ToArray());
        return doc.RootElement.Clone();
    }
}
