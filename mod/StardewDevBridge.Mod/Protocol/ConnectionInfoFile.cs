using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace StardewDevBridge.Mod.Protocol;

public sealed record BridgeConnectionInfo(
    [property: JsonPropertyName("protocolVersion")] int ProtocolVersion,
    [property: JsonPropertyName("instanceId")] string InstanceId,
    [property: JsonPropertyName("logTag")] string LogTag,
    [property: JsonPropertyName("pid")] int Pid,
    [property: JsonPropertyName("processStartTimeUtc")] string ProcessStartTimeUtc,
    [property: JsonPropertyName("host")] string Host,
    [property: JsonPropertyName("port")] int Port,
    [property: JsonPropertyName("token")] string Token,
    [property: JsonPropertyName("bridgeVersion")] string BridgeVersion,
    [property: JsonPropertyName("createdAtUtc")] string CreatedAtUtc)
{
    public string ToRedactedSummary() =>
        $"instanceId={InstanceId}, logTag={LogTag}, pid={Pid}, endpoint={Host}:{Port}, protocolVersion={ProtocolVersion}, bridgeVersion={BridgeVersion}";
}

public sealed class ConnectionInfoFile
{
    public const string RuntimeDirEnvVar = "STARDEW_DEVBRIDGE_RUNTIME_DIR";

    private readonly object _sync = new();
    private string? _ownedFilePath;
    private bool _cleaned;

    public string? OwnedFilePath
    {
        get
        {
            lock (_sync)
                return _ownedFilePath;
        }
    }

    public static string ResolveRuntimeDirectory()
    {
        string? envDir = Environment.GetEnvironmentVariable(RuntimeDirEnvVar);
        if (!string.IsNullOrWhiteSpace(envDir))
            return Path.GetFullPath(envDir);

        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        return Path.Combine(localAppData, "StardewDevBridge", "instances");
    }

    public string Write(BridgeConnectionInfo info, string? directoryOverride = null)
    {
        string dir = string.IsNullOrWhiteSpace(directoryOverride)
            ? ResolveRuntimeDirectory()
            : Path.GetFullPath(directoryOverride);

        Directory.CreateDirectory(dir);
        TryRestrictDirectoryToCurrentUser(dir);

        string safeInstanceId = SanitizeFileSegment(info.InstanceId);
        string filePath = Path.Combine(dir, $"instance-{info.Pid}-{safeInstanceId}.json");
        string tempPath = filePath + "." + Guid.NewGuid().ToString("N") + ".tmp";

        byte[] payload = Encoding.UTF8.GetBytes(JsonSerializer.Serialize(info, BridgeProtocol.JsonOptions));
        bool tempCreated = false;
        try
        {
            using (var stream = new FileStream(tempPath, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                tempCreated = true;
                stream.Write(payload);
                stream.Flush(true);
            }

            TryRestrictFileToCurrentUser(tempPath);
            File.Move(tempPath, filePath, overwrite: true);
            tempCreated = false;
            TryRestrictFileToCurrentUser(filePath);

            lock (_sync)
            {
                _ownedFilePath = filePath;
                _cleaned = false;
            }

            return filePath;
        }
        finally
        {
            if (tempCreated)
            {
                try { File.Delete(tempPath); } catch { /* best-effort temp cleanup */ }
            }
        }
    }

    public bool CleanupOwnFile()
    {
        string? path;
        lock (_sync)
        {
            if (_cleaned || string.IsNullOrEmpty(_ownedFilePath))
                return false;
            path = _ownedFilePath;
            _cleaned = true;
        }

        try
        {
            if (File.Exists(path))
            {
                File.Delete(path);
                return true;
            }
            return false;
        }
        catch
        {
            return false;
        }
    }

    private static string SanitizeFileSegment(string raw)
    {
        var sb = new StringBuilder(raw.Length);
        foreach (char c in raw)
        {
            if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c is '-' or '_')
                sb.Append(c);
        }
        return sb.Length > 0 ? sb.ToString() : "unknown";
    }

    private static void TryRestrictDirectoryToCurrentUser(string path)
    {
        if (!OperatingSystem.IsWindows())
            return;

        try
        {
            var user = WindowsIdentity.GetCurrent().User;
            if (user == null)
                return;

            var info = new DirectoryInfo(path);
            var security = info.GetAccessControl();
            security.SetAccessRuleProtection(isProtected: true, preserveInheritance: false);
            foreach (FileSystemAccessRule rule in security.GetAccessRules(true, true, typeof(SecurityIdentifier)))
                security.RemoveAccessRule(rule);

            security.AddAccessRule(new FileSystemAccessRule(
                user,
                FileSystemRights.FullControl,
                InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
                PropagationFlags.None,
                AccessControlType.Allow));
            info.SetAccessControl(security);
        }
        catch
        {
            // Non-NTFS or restricted FS may disallow ACL changes; keep file operational.
        }
    }

    private static void TryRestrictFileToCurrentUser(string path)
    {
        if (!OperatingSystem.IsWindows())
            return;

        try
        {
            var user = WindowsIdentity.GetCurrent().User;
            if (user == null)
                return;

            var info = new FileInfo(path);
            var security = info.GetAccessControl();
            security.SetAccessRuleProtection(isProtected: true, preserveInheritance: false);
            foreach (FileSystemAccessRule rule in security.GetAccessRules(true, true, typeof(SecurityIdentifier)))
                security.RemoveAccessRule(rule);

            security.AddAccessRule(new FileSystemAccessRule(
                user,
                FileSystemRights.FullControl,
                AccessControlType.Allow));
            info.SetAccessControl(security);
        }
        catch
        {
            // Non-NTFS or restricted FS may disallow ACL changes; keep file operational.
        }
    }
}
