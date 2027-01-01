using System.Text;
using StardewDevBridge.Mod.Protocol;
using Xunit;

namespace StardewDevBridge.Mod.Tests;

public sealed class ProtocolValidationTests
{
    [Fact]
    public void RejectsProtocolVersionMismatch()
    {
        var bytes = Encoding.UTF8.GetBytes("""{"v":2,"id":"r1","op":"ping","args":{}}""");
        bool ok = BridgeProtocol.TryParseRequest(bytes, out var req, out var err);

        Assert.False(ok);
        Assert.Null(req);
        Assert.NotNull(err);
        Assert.Equal("r1", err!.Id);
        Assert.Equal(BridgeErrorCodes.ProtocolMismatch, err.Error!.Code);
    }

    [Theory]
    [InlineData("""{"v":1,"op":"ping","args":{}}""")]
    [InlineData("""{"v":1,"id":"","op":"ping","args":{}}""")]
    [InlineData("""{"v":1,"id":"bad id!","op":"ping","args":{}}""")]
    public void RejectsMissingOrInvalidRequestId(string json)
    {
        var bytes = Encoding.UTF8.GetBytes(json);
        bool ok = BridgeProtocol.TryParseRequest(bytes, out _, out var err);

        Assert.False(ok);
        Assert.NotNull(err);
        Assert.Contains(err!.Error!.Code, new[] { BridgeErrorCodes.InvalidRequest, BridgeErrorCodes.InvalidField });
    }

    [Theory]
    [InlineData("""{"v":1,"id":"r1","op":"ping","timeoutMs":0}""")]
    [InlineData("""{"v":1,"id":"r1","op":"ping","timeoutMs":-5}""")]
    [InlineData("""{"v":1,"id":"r1","op":"ping","timeoutMs":30001}""")]
    [InlineData("""{"v":1,"id":"r1","op":"ping","timeoutMs":"abc"}""")]
    public void RejectsInvalidTimeout(string json)
    {
        var bytes = Encoding.UTF8.GetBytes(json);
        bool ok = BridgeProtocol.TryParseRequest(bytes, out _, out var err);

        Assert.False(ok);
        Assert.Equal(BridgeErrorCodes.InvalidField, err!.Error!.Code);
    }

    [Fact]
    public void RejectsOversizedLine()
    {
        var payload = new byte[BridgeProtocol.MaxLineBytes + 1];
        Array.Fill(payload, (byte)'a');

        bool ok = BridgeProtocol.TryParseRequest(payload, out _, out var err);
        Assert.False(ok);
        Assert.Equal(BridgeErrorCodes.MessageTooLarge, err!.Error!.Code);
    }

    [Theory]
    [InlineData("""{"v":1,"id":"r1","op":"ping","extra":1}""")]
    [InlineData("""{"v":1,"id":"r1","op":"ping","args":{"unexpected":true}}""")]
    [InlineData("""{"v":1,"id":"r1","op":"hello","args":{"instanceId":"a","token":"b","evil":"c"}}""")]
    public void RejectsIllegalExtraFields(string json)
    {
        var bytes = Encoding.UTF8.GetBytes(json);
        bool ok = BridgeProtocol.TryParseRequest(bytes, out _, out var err);

        Assert.False(ok);
        Assert.Equal(BridgeErrorCodes.InvalidField, err!.Error!.Code);
    }

    [Fact]
    public void RejectsExplicitWriteFlagInReadOnlyMode()
    {
        var bytes = Encoding.UTF8.GetBytes("""{"v":1,"id":"r1","op":"status","args":{"write":true}}""");
        bool ok = BridgeProtocol.TryParseRequest(bytes, out _, out var err);

        Assert.False(ok);
        Assert.Equal(BridgeErrorCodes.ReadOnlyRejected, err!.Error!.Code);
    }

    [Fact]
    public void RedactsSecretInErrorMessage()
    {
        const string secret = "super-secret-token-value-1234";
        var resp = BridgeResponse.Fail("r1", BridgeErrorCodes.AuthFailed, $"bad token {secret}");
        string line = Encoding.UTF8.GetString(BridgeProtocol.SerializeResponseLine(resp, secret));

        Assert.DoesNotContain(secret, line);
        Assert.Contains("[REDACTED]", line);
    }

    [Fact]
    public void ConnectionInfoFileCleansUpOnlyOwnFile()
    {
        string tempDir = Path.Combine(Path.GetTempPath(), "sdb-test-" + Guid.NewGuid().ToString("N"));
        try
        {
            var infoA = new BridgeConnectionInfo(1, "instA", "logA", 1111, "2027-01-01T00:00:00Z", "127.0.0.1", 50001, "secretA", "0.1.0", "2027-01-01T00:00:00Z");
            var infoB = new BridgeConnectionInfo(1, "instB", "logB", 2222, "2027-01-01T00:00:00Z", "127.0.0.1", 50002, "secretB", "0.1.0", "2027-01-01T00:00:00Z");

            var fileA = new ConnectionInfoFile();
            var fileB = new ConnectionInfoFile();
            string pathA = fileA.Write(infoA, tempDir);
            string pathB = fileB.Write(infoB, tempDir);

            Assert.DoesNotContain("secretA", infoA.ToRedactedSummary());
            Assert.True(File.Exists(pathA));
            Assert.True(File.Exists(pathB));

            Assert.True(fileA.CleanupOwnFile());
            Assert.False(fileA.CleanupOwnFile()); // idempotent
            Assert.False(File.Exists(pathA));
            Assert.True(File.Exists(pathB));
        }
        finally
        {
            if (Directory.Exists(tempDir))
                Directory.Delete(tempDir, recursive: true);
        }
    }
}
