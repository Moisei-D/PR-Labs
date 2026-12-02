using Lab3;

// Usage: dotnet run -c Release -- <name> <port> <passphrase> [--broadcast <ip>] [--log <file>] [--private-port <port>]
if (args.Length < 3 || args[0].StartsWith('-'))
{
    Console.WriteLine("usage: dotnet run -c Release -- <name> <port> <passphrase> [--broadcast <ip>] [--log <file>]");
    return 1;
}

string name = args[0];
if (!Packet.IsValidName(name))
{
    Console.WriteLine($"Invalid name '{name}': 1..{Packet.MaxNameChars} characters, without spaces.");
    return 1;
}

if (!int.TryParse(args[1], out int port) || port < 1 || port > 65535)
{
    Console.WriteLine($"Port must be a number from 1 to 65535, not '{args[1]}'.");
    return 1;
}

string passphrase = args[2];
if (string.IsNullOrEmpty(passphrase))
{
    Console.WriteLine("Passphrase must not be empty.");
    return 1;
}

string[] options = args[3..];
string broadcastIp = Args.Get(options, "broadcast", "");
string logFile = Args.Get(options, "log", "");
int privatePort = Args.GetInt(options, "private-port", 0, 0, 65535);

return new ChatPeer(name, port, passphrase, broadcastIp, logFile, privatePort).Run();
