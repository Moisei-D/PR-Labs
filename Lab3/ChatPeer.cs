using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;

namespace Lab3;

// One peer of the local network chat. There is no server: every running copy runs this class.
// Uses two UDP sockets directly:
//   1. sharedSocket (bound to 0.0.0.0:chatPort with ReuseAddress) receives broadcast datagrams.
//   2. peerSocket   (bound to 0.0.0.0:0 with Broadcast) sends all datagrams and receives unicast datagrams.
public sealed class ChatPeer
{
    private const int HeartbeatSeconds = 5;    // tell everybody we are still online every 5 s
    private const int TimeoutSeconds = 15;     // a peer silent for 15 s is considered gone
    private const int DiscoveryWaitMs = 200;   // sent twice on startup (~400 ms < 1 s)

    private sealed record PeerInfo(IPEndPoint EndPoint, DateTime LastSeen);

    private readonly string myName;
    private readonly int chatPort;
    private readonly int privatePort;
    private readonly string broadcastOption;
    private readonly string logOption;
    private readonly Crypto crypto;

    private readonly object gate = new object();       // protects peers, joined and nameTaken
    private readonly object sendGate = new object();   // serializes SendTo calls on peerSocket
    private readonly Dictionary<string, PeerInfo> peers = new Dictionary<string, PeerInfo>();
    private readonly ManualResetEventSlim conflictEvent = new ManualResetEventSlim(false);
    private readonly ManualResetEventSlim stopEvent = new ManualResetEventSlim(false);

    private Socket sharedSocket = null!;
    private Socket peerSocket = null!;
    private IPEndPoint broadcastEndPoint = null!;
    private IPEndPoint myEndPoint = null!;
    private DatagramLog log = null!;

    private bool joined;
    private bool nameTaken;
    private volatile bool stopping;

    public ChatPeer(string name, int port, string passphrase, string broadcastOption, string logOption, int privatePort)
    {
        myName = name;
        chatPort = port;
        this.broadcastOption = broadcastOption;
        this.logOption = logOption;
        this.privatePort = privatePort;
        crypto = new Crypto(passphrase);
    }

    public int Run()
    {
        try
        {
            OpenSockets();
        }
        catch (Exception e) when (e is SocketException or FormatException)
        {
            Console.WriteLine($"Cannot open UDP sockets on port {chatPort}: {e.Message}");
            CloseAll();
            return 1;
        }

        string logPath = logOption != "" ? logOption : Path.Combine("data", $"{myName}_{myEndPoint.Port}.log");
        log = new DatagramLog(logPath);

        StartBackgroundThread(() => ReceiveLoop(sharedSocket));
        StartBackgroundThread(() => ReceiveLoop(peerSocket));

        if (!JoinChat())
        {
            CloseAll();
            return 1;
        }

        StartBackgroundThread(HeartbeatLoop);
        ReadKeyboard();

        CloseAll();
        return 0;
    }

    private void OpenSockets()
    {
        IPAddress broadcastIp = FindBroadcastAddress(broadcastOption);
        broadcastEndPoint = new IPEndPoint(broadcastIp, chatPort);

        // Shared socket: bound to 0.0.0.0:chatPort so all peers on the computer receive broadcasts.
        sharedSocket = new Socket(AddressFamily.InterNetwork, SocketType.Dgram, ProtocolType.Udp);
        sharedSocket.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
        if (OperatingSystem.IsMacOS())
            sharedSocket.SetSocketOption(SocketOptionLevel.Socket, (SocketOptionName)0x0200, 1); // SO_REUSEPORT on macOS
        sharedSocket.Bind(new IPEndPoint(IPAddress.Any, chatPort));

        // Personal socket: OS gives each peer on this computer its own unique port for private messages.
        peerSocket = new Socket(AddressFamily.InterNetwork, SocketType.Dgram, ProtocolType.Udp);
        peerSocket.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.Broadcast, true);
        peerSocket.Bind(new IPEndPoint(IPAddress.Any, privatePort));

        int assignedPort = ((IPEndPoint)peerSocket.LocalEndPoint!).Port;
        IPAddress myIp = FindLocalAddressFor(broadcastEndPoint);
        myEndPoint = new IPEndPoint(myIp, assignedPort);
    }

    private bool JoinChat()
    {
        // Ask who is online (twice to survive a single lost Wi-Fi datagram) and check if our name is free.
        for (int attempt = 0; attempt < 2; attempt++)
        {
            SendBroadcast(new Packet { Type = "WHO", From = myName });
            if (conflictEvent.Wait(DiscoveryWaitMs))
                break;
        }

        lock (gate)
        {
            if (nameTaken)
            {
                Console.WriteLine($"Error: the name '{myName}' is already in use.");
                return false;
            }
            joined = true;
        }

        SendBroadcast(new Packet { Type = "JOIN", From = myName });
        Console.WriteLine($"Joined chat as {myName} (endpoint {myEndPoint}, broadcast {broadcastEndPoint}, log {log.FilePath}).");
        Console.WriteLine("Commands: <text> | /msg <name> <text> | /users | /quit");
        return true;
    }

    private void ReadKeyboard()
    {
        string? line;
        while (!stopping && (line = Console.ReadLine()) != null)
        {
            if (!HandleUserLine(line))
                break;
        }

        // Polite exit (/quit or EOF): tell everybody right away so they do not wait 15 seconds.
        if (!stopping)
        {
            stopping = true;
            stopEvent.Set();
            SendBroadcast(new Packet { Type = "LEAVE", From = myName });
        }
    }

    // Returns false when the user wants to leave (/quit).
    private bool HandleUserLine(string rawLine)
    {
        string line = rawLine.TrimEnd('\r');
        if (string.IsNullOrWhiteSpace(line))
            return true;

        if (!line.StartsWith('/'))
        {
            if (line.Length > Packet.MaxMessageChars)
            {
                Console.WriteLine($"Error: message is too long ({line.Length} characters, maximum is {Packet.MaxMessageChars}).");
                return true;
            }

            SendBroadcast(new Packet { Type = "CHAT", From = myName, Text = line });
            Console.WriteLine($"[general] {myName}: {line}");
            return true;
        }

        if (line == "/quit")
        {
            stopping = true;
            stopEvent.Set();
            SendBroadcast(new Packet { Type = "LEAVE", From = myName });
            return false;
        }

        if (line == "/users")
        {
            PrintUsers();
            return true;
        }

        if (line == "/msg" || line.StartsWith("/msg "))
        {
            SendPrivateMessage(line);
            return true;
        }
        if (line.StartsWith("/self"))
        {
            SendPrivateMessage($"/msg {myName} {line[6..]}");
            return true;
        }

        Console.WriteLine("Error: unknown command. Use /msg <name> <text>, /users, or /quit.");
        return true;
    }

    private void SendPrivateMessage(string line)
    {
        // Format: /msg <name> <text>
        string rest = line.Length > 4 ? line[4..].TrimStart(' ') : "";
        int space = rest.IndexOf(' ');
        if (space <= 0 || space + 1 >= rest.Length)
        {
            Console.WriteLine("Usage: /msg <name> <text>");
            return;
        }

        string targetName = rest[..space];
        string text = rest[(space + 1)..];
        if (text.Length == 0)
        {
            Console.WriteLine("Usage: /msg <name> <text>");
            return;
        }

        if (text.Length > Packet.MaxMessageChars)
        {
            Console.WriteLine($"Error: message is too long ({text.Length} characters, maximum is {Packet.MaxMessageChars}).");
            return;
        }
        IPEndPoint? targetEndPoint;
        if (targetName == myName)
        {
            targetEndPoint = myEndPoint;
            // Console.WriteLine("Error: cannot send a private message to yourself.");
            // return;
        }
        else
        {
            lock (gate)
            {
                targetEndPoint = peers.TryGetValue(targetName, out PeerInfo? info) ? info.EndPoint : null;
            }
        }

        if (targetEndPoint == null)
        {
            Console.WriteLine($"Error: '{targetName}' is not online.");
            return;
        }

        (string nonce, string cipher, string tag) = crypto.Encrypt(myName, text);
        SendUnicast(targetEndPoint, new Packet
        {
            Type = "DM",
            From = myName,
            Nonce = nonce,
            Cipher = cipher,
            Tag = tag
        });
        Console.WriteLine($"[private -> {targetName}] {text}");
    }

    private void PrintUsers()
    {
        List<string> entries = new List<string> { $"{myName} ({myEndPoint}, you)" };
        lock (gate)
        {
            foreach (var pair in peers.OrderBy(p => p.Key, StringComparer.Ordinal))
                entries.Add($"{pair.Key} ({pair.Value.EndPoint})");
        }
        Console.WriteLine($"Online ({entries.Count}): {string.Join(", ", entries)}");
    }

    private void HeartbeatLoop()
    {
        DateTime nextHeartbeat = DateTime.UtcNow.AddSeconds(HeartbeatSeconds);

        while (!stopEvent.Wait(1000))
        {
            DateTime now = DateTime.UtcNow;
            if (now >= nextHeartbeat)
            {
                SendBroadcast(new Packet { Type = "ALIVE", From = myName });
                nextHeartbeat = now.AddSeconds(HeartbeatSeconds);
            }

            List<string> expired = new List<string>();
            lock (gate)
            {
                foreach (var pair in peers)
                {
                    if ((now - pair.Value.LastSeen).TotalSeconds >= TimeoutSeconds)
                        expired.Add(pair.Key);
                }

                foreach (string name in expired)
                    peers.Remove(name);
            }

            foreach (string name in expired)
                Console.WriteLine($"* {name} left the chat");
        }
    }

    private void ReceiveLoop(Socket socket)
    {
        // 65536 bytes holds any possible IPv4 UDP datagram (max payload is 65507 bytes),
        // so oversized chat messages are read completely, dropped and logged with their exact size.
        byte[] buffer = new byte[65536];

        while (!stopping)
        {
            EndPoint remote = new IPEndPoint(IPAddress.Any, 0);
            int count;
            try
            {
                count = socket.ReceiveFrom(buffer, ref remote);
            }
            catch (SocketException)
            {
                if (stopping)
                    break;
                // On Windows, an ICMP "port unreachable" from a peer that just left can surface here;
                // ignore it and keep receiving.
                continue;
            }
            catch (ObjectDisposedException)
            {
                break;
            }

            try
            {
                HandleDatagram(buffer, count, (IPEndPoint)remote);
            }
            catch (Exception e)
            {
                // Never crash because of an unexpected datagram.
                log.Write("DROP", remote, "unexpected-" + e.GetType().Name, count);
            }
        }
    }

    private void HandleDatagram(byte[] buffer, int count, IPEndPoint sender)
    {
        if (!Packet.TryDecode(buffer, count, out Packet packet, out string dropReason))
        {
            log.Write("DROP", sender, dropReason, count);
            return;
        }

        // Our own broadcast datagram comes back to sharedSocket: recognise it by our unique endpoint.
        if (sender.Equals(myEndPoint) && packet.Type != "DM")
        {
            log.Write("RECV", sender, packet.Type + "-self", count);
            return;
        }

        if (packet.Type == "DM")
        {
            if (!crypto.TryDecrypt(packet.From, packet.Nonce!, packet.Cipher!, packet.Tag!,
                                   out string plainText, out string error))
            {
                log.Write("DROP", sender, error, count);
                return;
            }

            if (plainText.Length == 0 || plainText.Length > Packet.MaxMessageChars)
            {
                log.Write("DROP", sender, "too-long", count);
                return;
            }

            log.Write("RECV", sender, "DM", count);
            if (packet.From == myName)
            {
                Console.WriteLine($"[private] {packet.From}: {plainText}");
                return;
            }



            bool showMessage = UpdatePeer(packet.From, sender);
            if (showMessage)
                Console.WriteLine($"[private] {packet.From}: {plainText}");
            return;
        }

        log.Write("RECV", sender, packet.Type, count);

        switch (packet.Type)
        {
            case "WHO":
                HandleWho(packet.From, sender);
                break;

            case "TAKEN":
                if (packet.From == myName)
                    MarkNameTaken();
                break;

            case "HERE":
                if (packet.From == myName)
                    MarkNameTaken();
                else
                    UpdatePeer(packet.From, sender);
                break;

            case "JOIN":
                if (packet.From == myName)
                {
                    DefendOrYieldName(sender);
                }
                else
                {
                    UpdatePeer(packet.From, sender);
                    if (IsJoined())
                        SendUnicast(sender, new Packet { Type = "HERE", From = myName });
                }
                break;

            case "ALIVE":
                if (packet.From == myName)
                    DefendOrYieldName(sender);
                else
                    UpdatePeer(packet.From, sender);
                break;

            case "LEAVE":
                if (packet.From != myName)
                    RemovePeer(packet.From);
                break;

            case "CHAT":
                if (packet.From != myName && UpdatePeer(packet.From, sender))
                    Console.WriteLine($"[general] {packet.From}: {packet.Text}");
                break;
        }
    }

    private void HandleWho(string fromName, IPEndPoint sender)
    {
        if (fromName == myName)
        {
            DefendOrYieldName(sender);
            return;
        }

        if (IsJoined())
            SendUnicast(sender, new Packet { Type = "HERE", From = myName });
    }

    // Handles both an existing peer defending its name and two peers starting at the exact same moment.
    private void DefendOrYieldName(IPEndPoint other)
    {
        bool alreadyJoined;
        lock (gate)
        {
            alreadyJoined = joined;
        }

        if (alreadyJoined || string.CompareOrdinal(myEndPoint.ToString(), other.ToString()) < 0)
        {
            SendUnicast(other, new Packet { Type = "TAKEN", From = myName });
        }
        else
        {
            MarkNameTaken();
        }
    }

    private void MarkNameTaken()
    {
        lock (gate)
        {
            if (!joined)
            {
                nameTaken = true;
                conflictEvent.Set();
            }
        }
    }

    private bool IsJoined()
    {
        lock (gate)
        {
            return joined;
        }
    }

    // Updates (or inserts) a peer and prints "* Name joined the chat" if we are already in the chat.
    // Returns true when we have already joined and may display chat messages.
    private bool UpdatePeer(string name, IPEndPoint sender)
    {
        bool announceJoin = false;
        bool active;
        lock (gate)
        {
            bool existed = peers.ContainsKey(name);
            peers[name] = new PeerInfo(sender, DateTime.UtcNow);
            active = joined;
            announceJoin = joined && !existed;
        }

        if (announceJoin)
            Console.WriteLine($"* {name} joined the chat");

        return active;
    }

    private void RemovePeer(string name)
    {
        bool announceLeave = false;
        lock (gate)
        {
            if (peers.Remove(name) && joined)
                announceLeave = true;
        }

        if (announceLeave)
            Console.WriteLine($"* {name} left the chat");
    }

    private void SendBroadcast(Packet packet)
    {
        SendDatagram(broadcastEndPoint, packet);
    }

    private void SendUnicast(IPEndPoint target, Packet packet)
    {
        SendDatagram(target, packet);
    }

    private void SendDatagram(IPEndPoint target, Packet packet)
    {
        byte[] bytes = packet.Encode();
        lock (sendGate)
        {
            try
            {
                peerSocket.SendTo(bytes, target);
                log.Write("SEND", target, packet.Type, bytes.Length);
            }
            catch (Exception e) when (e is SocketException or ObjectDisposedException)
            {
                if (!stopping)
                    log.Write("DROP", target, "send-failed", bytes.Length);
            }
        }
    }

    private static void StartBackgroundThread(ThreadStart start)
    {
        Thread thread = new Thread(start) { IsBackground = true };
        thread.Start();
    }

    private void CloseAll()
    {
        stopping = true;
        stopEvent.Set();
        try { sharedSocket?.Close(); } catch { }
        try { peerSocket?.Close(); } catch { }
        try { log?.Dispose(); } catch { }
    }

    // Finds the directed broadcast address (ip | ~mask) of the active local network,
    // or 127.255.255.255 when no external network interface is up.
    private static IPAddress FindBroadcastAddress(string overrideBroadcast)
    {
        if (!string.IsNullOrEmpty(overrideBroadcast))
            return IPAddress.Parse(overrideBroadcast);

        IPAddress? fallback = null;
        foreach (NetworkInterface nic in NetworkInterface.GetAllNetworkInterfaces())
        {
            if (nic.OperationalStatus != OperationalStatus.Up ||
                nic.NetworkInterfaceType == NetworkInterfaceType.Loopback ||
                nic.NetworkInterfaceType == NetworkInterfaceType.Tunnel)
            {
                continue;
            }

            IPInterfaceProperties props = nic.GetIPProperties();
            bool hasGateway = props.GatewayAddresses.Any(g => g.Address.AddressFamily == AddressFamily.InterNetwork);

            foreach (UnicastIPAddressInformation uni in props.UnicastAddresses)
            {
                if (uni.Address.AddressFamily != AddressFamily.InterNetwork || uni.IPv4Mask == null)
                    continue;

                byte[] ip = uni.Address.GetAddressBytes();
                byte[] mask = uni.IPv4Mask.GetAddressBytes();
                byte[] broadcast = new byte[4];
                for (int i = 0; i < 4; i++)
                    broadcast[i] = (byte)(ip[i] | ~mask[i]);

                IPAddress candidate = new IPAddress(broadcast);
                if (hasGateway)
                    return candidate;   // prefer the real Wi-Fi / Ethernet interface over virtual bridges
                fallback ??= candidate;
            }
        }

        return fallback ?? IPAddress.Parse("127.255.255.255");
    }

    // Asks the OS routing table which local IPv4 address sends to target (sends no packet on the network).
    private static IPAddress FindLocalAddressFor(IPEndPoint target)
    {
        using Socket probe = new Socket(AddressFamily.InterNetwork, SocketType.Dgram, ProtocolType.Udp);
        probe.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.Broadcast, true);
        probe.Connect(target);
        return ((IPEndPoint)probe.LocalEndPoint!).Address;
    }
}
