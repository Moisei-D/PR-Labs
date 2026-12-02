using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Lab3;

// One chat datagram serialized as UTF-8 JSON.
// Valid types: WHO, HERE, TAKEN, JOIN, ALIVE, LEAVE, CHAT, DM.
public sealed class Packet
{
    public const int MaxMessageChars = 500;
    public const int MaxNameChars = 32;
    public const int MaxDatagramBytes = 4096;

    private static readonly JsonSerializerOptions JsonOptions = new JsonSerializerOptions
    {
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull
    };

    [JsonPropertyName("type")]
    public string Type { get; init; } = "";

    [JsonPropertyName("from")]
    public string From { get; init; } = "";

    [JsonPropertyName("text")]
    public string? Text { get; init; }

    [JsonPropertyName("nonce")]
    public string? Nonce { get; init; }

    [JsonPropertyName("cipher")]
    public string? Cipher { get; init; }

    [JsonPropertyName("tag")]
    public string? Tag { get; init; }

    public byte[] Encode()
    {
        return JsonSerializer.SerializeToUtf8Bytes(this, JsonOptions);
    }

    public static bool IsValidName(string? name)
    {
        if (string.IsNullOrEmpty(name) || name.Length > MaxNameChars)
            return false;

        foreach (char c in name)
        {
            if (char.IsWhiteSpace(c) || char.IsControl(c))
                return false;
        }
        return true;
    }

    // Parses and validates a received UDP datagram without ever throwing on malformed input.
    public static bool TryDecode(byte[] buffer, int count, out Packet packet, out string dropReason)
    {
        packet = null!;
        dropReason = "";

        if (count <= 0 || count > MaxDatagramBytes)
        {
            dropReason = "too-long";
            return false;
        }

        string json;
        try
        {
            UTF8Encoding strictUtf8 = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);
            json = strictUtf8.GetString(buffer, 0, count);
        }
        catch (DecoderFallbackException)
        {
            dropReason = "invalid-utf8";
            return false;
        }

        Packet? parsed;
        try
        {
            parsed = JsonSerializer.Deserialize<Packet>(json, JsonOptions);
        }
        catch (JsonException)
        {
            dropReason = "invalid-json";
            return false;
        }

        if (parsed == null || !IsValidName(parsed.From) || string.IsNullOrEmpty(parsed.Type))
        {
            dropReason = "bad-fields";
            return false;
        }

        switch (parsed.Type)
        {
            case "WHO":
            case "HERE":
            case "TAKEN":
            case "JOIN":
            case "ALIVE":
            case "LEAVE":
                packet = parsed;
                return true;

            case "CHAT":
                if (string.IsNullOrEmpty(parsed.Text))
                {
                    dropReason = "empty-text";
                    return false;
                }
                if (parsed.Text.Length > MaxMessageChars)
                {
                    dropReason = "too-long";
                    return false;
                }
                packet = parsed;
                return true;

            case "DM":
                if (string.IsNullOrEmpty(parsed.Nonce) ||
                    string.IsNullOrEmpty(parsed.Cipher) ||
                    string.IsNullOrEmpty(parsed.Tag))
                {
                    dropReason = "bad-fields";
                    return false;
                }
                packet = parsed;
                return true;

            default:
                dropReason = "unknown-type";
                return false;
        }
    }
}
