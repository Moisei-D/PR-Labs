# Lab 3 – A local network chat

C# (.NET 10), peer-to-peer UDP chat using the `Socket` class directly with `SocketType.Dgram` (no `UdpClient`, no `socketserver`, no chat or discovery library).
There is no server: every running copy is a peer.
Run everything from this folder (`Lab3/`).

```bash
dotnet build -c Release
```

| File | What it does |
|------|--------------|
| `Program.cs` | reads `<name> <port> <passphrase>` and starts `ChatPeer` |
| `ChatPeer.cs` | the two UDP sockets, peer discovery, heartbeats, timeouts, user commands and message handling |
| `Packet.cs` | the JSON format of every datagram and safe validation (`<= 500` characters, `<= 4096` bytes) |
| `Crypto.cs` | PBKDF2-HMAC-SHA256 key derivation and AES-256-GCM authenticated encryption for private messages |
| `Log.cs` | writes one line (`SEND`, `RECV` or `DROP`) for every datagram to the peer's log file |
| `Args.cs` | reads optional `--broadcast`, `--log` and `--private-port` parameters |
| `python/chat.py` | the same peer in Python using only `socket` + `cryptography` (bonus: two languages) |
| `tests/scenarios.py` | checks every task and edge case against real C# and Python peer processes |

## Running

```bash
dotnet run -c Release -- Ana 5000 mysecret     # first terminal
dotnet run -c Release -- Ion 5000 mysecret     # second terminal
python3 python/chat.py Maria 5000 mysecret     # third terminal (Python peer, or C# on a second laptop)
```

| Parameter / Option | Meaning |
|--------------------|---------|
| `<name>` | unique user name in the chat (1–32 characters, no spaces) |
| `<port>` | shared UDP port of the chat (every peer of the chat uses the same port) |
| `<passphrase>` | shared passphrase from which PBKDF2 derives the 256-bit AES-GCM key for private messages |
| `--broadcast 192.168.43.255` | optional override for the broadcast address (detected automatically from the active network interface, or `127.255.255.255` offline) |
| `--log data/ana.log` | optional path of the datagram log file (default: `data/<name>_<privatePort>.log`) |
| `--private-port N` | optional fixed local UDP port for private messages (default `0`: chosen by the OS) |

## Connecting two laptops at the defense (with your friend)

1. Connect both laptops to the **same phone hotspot** (many university Wi-Fi networks block client-to-client broadcast).
2. Check that both laptops are on the same subnet (for example `192.168.43.x/24` with `ip -4 addr` on Linux or `ipconfig` on Windows).
3. If a firewall is enabled, allow UDP on the chat port and ephemeral/private ports:
   - **Linux (`ufw`)**: `sudo ufw allow 5000:5010/udp` (and optionally pass `--private-port 5001`, `5002`, ...)
   - **Linux (`firewalld`)**: `sudo firewall-cmd --add-port=5000-5010/udp`
   - **Windows PowerShell (Admin)**: `New-NetFirewallRule -DisplayName "PR Lab3 Chat" -Direction Inbound -Protocol UDP -LocalPort 5000-65535 -Action Allow`
4. Start two peers on one laptop and at least one peer on the second laptop with the same `<port>` and `<passphrase>`.
   At startup each peer prints its chosen broadcast address (for example `broadcast 192.168.43.255:5000`); if a laptop has several active adapters (Docker, WSL, VirtualBox), pass `--broadcast 192.168.43.255` explicitly so both laptops use the hotspot subnet.

## Commands inside the chat

```
hello everyone              sends a message to everybody ([general])
/msg Ion see you at five    sends an encrypted private message to Ion only ([private])
/users                      lists every online peer with its name and private UDP endpoint
/quit                       says goodbye (LEAVE) and exits
```

Every datagram sent, received or dropped is written to `data/<name>_<privatePort>.log` with its timestamp, direction (`SEND`, `RECV`, `DROP`), endpoint, kind and size in bytes.

## Protocol

One message = one UTF-8 JSON object in a single UDP datagram (at most 4096 bytes; chat text at most 500 characters).
Broadcast messages go to `<broadcastIP>:<chatPort>`; unicast messages go directly to the target peer's personal socket `<peerIP>:<privatePort>`.

| `type` | Sent how | Fields | Purpose |
|--------|----------|--------|---------|
| `WHO` | broadcast | `type`, `from` | startup check: asks who is online and whether `from` is already taken |
| `HERE` | unicast | `type`, `from` | immediate reply to `WHO` / `JOIN` from an online peer |
| `TAKEN` | unicast | `type`, `from` | tells a starting peer that its name is already in use |
| `JOIN` | broadcast | `type`, `from` | announces that `from` has joined the chat |
| `ALIVE` | broadcast | `type`, `from` | sent every 5 seconds so others know `from` is still online |
| `LEAVE` | broadcast | `type`, `from` | sent on `/quit` so others remove `from` at once |
| `CHAT` | broadcast | `type`, `from`, `text` | unencrypted message for `[general]` |
| `DM` | unicast | `type`, `from`, `nonce`, `cipher`, `tag` | AES-256-GCM encrypted private message (Base64 fields, `from` authenticated as AAD) |

## Showing each task at the defense

- **Task 1 (General channel)**: run 3 peers across 2 laptops (`Ana`, `Ion`, `Maria`). Type a line in `Ana` (even while `Ion` is mid-typing): everyone sees `[general] Ana: ...` once, and `Ana`'s log shows a single `SEND` `CHAT` datagram.
- **Task 2 (Who is online)**: start a new peer (`* Maria joined the chat`, `/users` lists all names and endpoints within `< 1 s`). Try starting another peer named `Ana` (`Error: the name 'Ana' is already in use.`). Type `/quit` in `Maria` (instant `* Maria left the chat`). Kill `Ion` with `Ctrl+C` or `kill -9` (`* Ion left the chat` appears after 15 s).
- **Task 3 (Private messages)**: run `/msg Ion secret plan` while `Maria` runs on the same laptop as `Ion`: only `Ion` receives `[private] Ana: secret plan`, and `Maria`'s log file has zero `DM` lines. Try `/msg Nobody hi` (`Error: 'Nobody' is not online.`).
- **Task 4 (Secure private messages)**: inspect `Ion`'s log or capture with Wireshark (`udp.port == <IonPrivatePort>`): only Base64 `nonce`, `cipher` and `tag` travel on the wire. Send garbage with `echo -n "garbage" | nc -u -w1 127.0.0.1 5000` and see `DROP ... invalid-json` in the log without crashing.
- **Bonus**: run `python3 python/chat.py PyPeer 5000 mysecret` alongside the C# peers and exchange general + `/msg` messages in both directions.

## Automatic scenarios and report generation

```bash
python3 tests/scenarios.py
cp data/*.txt data/*.log data/*.csv "../Reports/Lab3 Report/data/"
../Reports/.venv/bin/python "../Reports/Lab3 Report/plots/make_figures.py"
cd "../Reports/Lab3 Report" && tectonic Lab3_Moisei_Daniel_Report.tex
```
