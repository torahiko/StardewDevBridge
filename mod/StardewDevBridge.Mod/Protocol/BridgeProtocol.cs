using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace StardewDevBridge.Mod.Protocol;

public static class BridgeErrorCodes
{
    public const string ProtocolMismatch = "protocol_mismatch";
    public const string InvalidRequest = "invalid_request";
    public const string InvalidField = "invalid_field";
    public const string MessageTooLarge = "message_too_large";
    public const string AuthRequired = "auth_required";
    public const string AuthFailed = "auth_failed";
    public const string InstanceMismatch = "instance_mismatch";
    public const string UnknownOp = "unknown_op";
    public const string ReadOnlyRejected = "read_only_rejected";
    public const string UnsupportedAction = "unsupported_action";
    public const string OutOfBounds = "out_of_bounds";
    public const string LoadGenerationMismatch = "load_generation_mismatch";
    public const string DuplicateRequest = "duplicate_request";
    public const string StaleTarget = "stale_target";
    public const string LeaseRequired = "lease_required";
    public const string PreflightFailed = "preflight_failed";
    public const string Cancelled = "cancelled";
    public const string DeadlineExceeded = "deadline_exceeded";
    public const string Busy = "busy";
    public const string InternalError = "internal_error";
}

public sealed record BridgeError(
    [property: JsonPropertyName("code")] string Code,
    [property: JsonPropertyName("message")] string Message);

public sealed record BridgeRequest(
    int Version,
    string Id,
    string Op,
    int? Load,
    JsonElement Args,
    int TimeoutMs);

public sealed record BridgeResponse(
    [property: JsonPropertyName("id")] string Id,
    [property: JsonPropertyName("status")] string Status,
    [property: JsonPropertyName("tick")] long? Tick = null,
    [property: JsonPropertyName("load")] int? Load = null,
    [property: JsonPropertyName("data")] object? Data = null,
    [property: JsonPropertyName("error")] BridgeError? Error = null)
{
    public static BridgeResponse Ok(string id, object? data, long? tick = null, int? load = null) =>
        new(id, "ok", tick, load, data, null);

    public static BridgeResponse Fail(string id, string code, string message, long? tick = null, int? load = null, object? data = null) =>
        new(id, "error", tick, load, data, new BridgeError(code, message));
}

public static class BridgeProtocol
{
    public const int ProtocolVersion = 1;
    public const int MaxLineBytes = 65536;
    public const int DefaultTimeoutMs = 3000;
    public const int MaxTimeoutMs = 30000;
    public const int MaxIdLength = 128;

    private static readonly HashSet<string> AllowedTopLevelKeys = new(StringComparer.Ordinal)
    {
        "v",
        "id",
        "op",
        "load",
        "args",
        "timeoutMs"
    };

    private static readonly Dictionary<string, HashSet<string>> AllowedArgKeys = new(StringComparer.Ordinal)
    {
        ["hello"] = new(StringComparer.Ordinal) { "instanceId", "token", "clientName" },
        ["ping"] = new(StringComparer.Ordinal),
        ["status"] = new(StringComparer.Ordinal),
        ["mods.list"] = new(StringComparer.Ordinal),
        ["observe"] = new(StringComparer.Ordinal) { "slotIndices" },
        ["world.nearby"] = new(StringComparer.Ordinal) { "radiusTiles", "maxCount", "includeInvisible" },
        ["world.tile"] = new(StringComparer.Ordinal) { "x", "y", "layers" },
        ["ui.inspect"] = new(StringComparer.Ordinal),
        ["events.since"] = new(StringComparer.Ordinal) { "after", "maxCount" },
        ["wait"] = new(StringComparer.Ordinal) { "mode", "playerControl", "menuType", "stableTicks", "after", "kinds" },
        ["trace.start"] = new(StringComparer.Ordinal) { "opId", "buttons" },
        ["trace.stop"] = new(StringComparer.Ordinal) { "opId", "reason" },
        ["op.audit"] = new(StringComparer.Ordinal) { "opId" },
        ["op.cancel"] = new(StringComparer.Ordinal) { "opId", "requestId" },
        ["auth.status"] = new(StringComparer.Ordinal),
        ["auth.revoke"] = new(StringComparer.Ordinal) { "reason" },
        ["input.cursor_move"] = new(StringComparer.Ordinal)
        {
            "opId", "x", "y", "space", "expectedLayoutId", "expectedMenuType", "expectedMenuChain", "expectedActiveTab"
        },
        ["input.arm"] = new(StringComparer.Ordinal)
        {
            "opId", "action", "button", "expectedLayoutId", "expectedMenuType", "expectedMenuChain", "expectedActiveTab"
        },
        ["input.finish"] = new(StringComparer.Ordinal) { "opId", "submitted", "reason" }
    };

    private static readonly HashSet<string> KnownMutatingOps = new(StringComparer.Ordinal)
    {
        "input.press",
        "input.move",
        "input.click",
        "input.scroll"
    };

    public static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        WriteIndented = false
    };

    public static bool IsFormalInputOp(string op) =>
        op is "input.cursor_move" or "input.arm" or "input.finish";

    public static bool IsMutatingOp(string op)
    {
        if (IsFormalInputOp(op))
            return false;
        if (KnownMutatingOps.Contains(op))
            return true;
        return op.StartsWith("scenario.", StringComparison.Ordinal)
            || op.StartsWith("input.", StringComparison.Ordinal);
    }

    public static bool TryParseRequest(
        ReadOnlySpan<byte> utf8Line,
        out BridgeRequest? request,
        out BridgeResponse? errorResponse,
        string? secretToRedact = null)
    {
        request = null;
        errorResponse = null;

        if (utf8Line.Length == 0)
        {
            errorResponse = BridgeResponse.Fail("", BridgeErrorCodes.InvalidRequest, "Empty request line.");
            return false;
        }

        if (utf8Line.Length > MaxLineBytes)
        {
            errorResponse = BridgeResponse.Fail("", BridgeErrorCodes.MessageTooLarge, $"Request exceeds {MaxLineBytes} bytes.");
            return false;
        }

        JsonDocument doc;
        try
        {
            doc = JsonDocument.Parse(utf8Line.ToArray(), new JsonDocumentOptions
            {
                AllowTrailingCommas = false,
                CommentHandling = JsonCommentHandling.Disallow,
                MaxDepth = 16
            });
        }
        catch (JsonException)
        {
            errorResponse = BridgeResponse.Fail("", BridgeErrorCodes.InvalidRequest, "Malformed JSON payload.");
            return false;
        }

        using (doc)
        {
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object)
            {
                errorResponse = BridgeResponse.Fail("", BridgeErrorCodes.InvalidRequest, "Request root must be a JSON object.");
                return false;
            }

            string id = TryExtractSafeId(root);

            foreach (var prop in root.EnumerateObject())
            {
                if (!AllowedTopLevelKeys.Contains(prop.Name))
                {
                    errorResponse = BridgeResponse.Fail(
                        id,
                        BridgeErrorCodes.InvalidField,
                        RedactText($"Unexpected top-level field '{prop.Name}'.", secretToRedact));
                    return false;
                }
            }

            if (!root.TryGetProperty("v", out var vElem) || vElem.ValueKind != JsonValueKind.Number || !vElem.TryGetInt32(out int version))
            {
                errorResponse = BridgeResponse.Fail(id, BridgeErrorCodes.InvalidRequest, "Missing or invalid integer field 'v'.");
                return false;
            }

            if (version != ProtocolVersion)
            {
                errorResponse = BridgeResponse.Fail(
                    id,
                    BridgeErrorCodes.ProtocolMismatch,
                    $"Unsupported protocol version {version}; expected {ProtocolVersion}.");
                return false;
            }

            if (!root.TryGetProperty("id", out var idElem) || idElem.ValueKind != JsonValueKind.String)
            {
                errorResponse = BridgeResponse.Fail("", BridgeErrorCodes.InvalidRequest, "Missing or invalid string field 'id'.");
                return false;
            }

            string parsedId = idElem.GetString() ?? "";
            if (!IsValidRequestId(parsedId))
            {
                errorResponse = BridgeResponse.Fail("", BridgeErrorCodes.InvalidField, "Request 'id' must be 1..128 ASCII [A-Za-z0-9_.:-].");
                return false;
            }

            if (!root.TryGetProperty("op", out var opElem) || opElem.ValueKind != JsonValueKind.String)
            {
                errorResponse = BridgeResponse.Fail(parsedId, BridgeErrorCodes.InvalidRequest, "Missing or invalid string field 'op'.");
                return false;
            }

            string op = opElem.GetString() ?? "";
            if (string.IsNullOrWhiteSpace(op) || op.Length > 64)
            {
                errorResponse = BridgeResponse.Fail(parsedId, BridgeErrorCodes.InvalidField, "Invalid operation name.");
                return false;
            }

            int? load = null;
            if (root.TryGetProperty("load", out var loadElem) && loadElem.ValueKind != JsonValueKind.Null)
            {
                if (loadElem.ValueKind != JsonValueKind.Number || !loadElem.TryGetInt32(out int parsedLoad) || parsedLoad < 0)
                {
                    errorResponse = BridgeResponse.Fail(parsedId, BridgeErrorCodes.InvalidField, "Field 'load' must be a non-negative integer.");
                    return false;
                }
                load = parsedLoad;
            }

            int timeoutMs = DefaultTimeoutMs;
            if (root.TryGetProperty("timeoutMs", out var timeoutElem))
            {
                if (timeoutElem.ValueKind != JsonValueKind.Number || !timeoutElem.TryGetInt32(out int parsedTimeout))
                {
                    errorResponse = BridgeResponse.Fail(parsedId, BridgeErrorCodes.InvalidField, "Field 'timeoutMs' must be an integer.");
                    return false;
                }
                if (parsedTimeout <= 0 || parsedTimeout > MaxTimeoutMs)
                {
                    errorResponse = BridgeResponse.Fail(
                        parsedId,
                        BridgeErrorCodes.InvalidField,
                        $"Field 'timeoutMs' must be between 1 and {MaxTimeoutMs}.");
                    return false;
                }
                timeoutMs = parsedTimeout;
            }

            JsonElement argsClone;
            if (root.TryGetProperty("args", out var argsElem))
            {
                if (argsElem.ValueKind != JsonValueKind.Object)
                {
                    errorResponse = BridgeResponse.Fail(parsedId, BridgeErrorCodes.InvalidField, "Field 'args' must be a JSON object.");
                    return false;
                }

                // Explicit write flag is always rejected in read-only mode.
                if (argsElem.TryGetProperty("write", out var writeElem) && writeElem.ValueKind == JsonValueKind.True)
                {
                    errorResponse = BridgeResponse.Fail(parsedId, BridgeErrorCodes.ReadOnlyRejected, "Write operations are rejected in read-only mode.");
                    return false;
                }

                if (AllowedArgKeys.TryGetValue(op, out var allowedKeys))
                {
                    foreach (var prop in argsElem.EnumerateObject())
                    {
                        if (!allowedKeys.Contains(prop.Name))
                        {
                            errorResponse = BridgeResponse.Fail(
                                parsedId,
                                BridgeErrorCodes.InvalidField,
                                RedactText($"Unexpected argument field '{prop.Name}' for op '{op}'.", secretToRedact));
                            return false;
                        }
                    }
                }

                argsClone = argsElem.Clone();
            }
            else
            {
                using var emptyDoc = JsonDocument.Parse("{}");
                argsClone = emptyDoc.RootElement.Clone();
            }

            request = new BridgeRequest(version, parsedId, op, load, argsClone, timeoutMs);
            return true;
        }
    }

    public static byte[] SerializeResponseLine(BridgeResponse response, string? secretToRedact = null)
    {
        var safeResponse = secretToRedact is { Length: > 0 } && response.Error != null
            ? response with
            {
                Error = response.Error with
                {
                    Message = RedactText(response.Error.Message, secretToRedact)
                }
            }
            : response;

        var json = JsonSerializer.Serialize(safeResponse, JsonOptions);
        return Encoding.UTF8.GetBytes(json + "\n");
    }

    public static string RedactText(string text, string? secret)
    {
        if (string.IsNullOrEmpty(text) || string.IsNullOrEmpty(secret))
            return text;
        return text.Replace(secret, "[REDACTED]", StringComparison.Ordinal);
    }

    private static string TryExtractSafeId(JsonElement root)
    {
        if (root.TryGetProperty("id", out var elem) && elem.ValueKind == JsonValueKind.String)
        {
            string candidate = elem.GetString() ?? "";
            if (IsValidRequestId(candidate))
                return candidate;
        }
        return "";
    }

    private static bool IsValidRequestId(string id)
    {
        if (id.Length is < 1 or > MaxIdLength)
            return false;
        foreach (char c in id)
        {
            bool ok = (c >= 'a' && c <= 'z')
                || (c >= 'A' && c <= 'Z')
                || (c >= '0' && c <= '9')
                || c is '_' or '-' or '.' or ':';
            if (!ok)
                return false;
        }
        return true;
    }
}
