#!/usr/bin/env python3
"""A peer of the local network chat, in Python (bonus: two languages talking to each other).

    python3 python/chat.py <name> <port> <passphrase> [--broadcast <ip>] [--log <file>]

It speaks the exact same UDP JSON protocol and AES-256-GCM private-message encryption as Lab3 in C#.
Only the socket module is used for networking (no socketserver or frameworks).
"""
import argparse
import base64
import hashlib
import json
import os
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAX_MESSAGE_CHARS = 500
MAX_NAME_CHARS = 32
MAX_DATAGRAM_BYTES = 4096
HEARTBEAT_SECONDS = 5.0
TIMEOUT_SECONDS = 15.0
DISCOVERY_WAIT_SECONDS = 0.2

SALT = b"PR-Lab3-UDP-Chat-v1"
ITERATIONS = 100_000
NONCE_BYTES = 12
TAG_BYTES = 16


def valid_name(name):
    return (
        isinstance(name, str)
        and 1 <= len(name) <= MAX_NAME_CHARS
        and not any(c.isspace() or ord(c) < 32 for c in name)
    )


def derive_key(passphrase):
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), SALT, ITERATIONS, dklen=32)


def encrypt_dm(aesgcm, sender_name, plain_text):
    nonce = os.urandom(NONCE_BYTES)
    ct_and_tag = aesgcm.encrypt(nonce, plain_text.encode("utf-8"), sender_name.encode("utf-8"))
    cipher, tag = ct_and_tag[:-TAG_BYTES], ct_and_tag[-TAG_BYTES:]
    return (
        base64.b64encode(nonce).decode("ascii"),
        base64.b64encode(cipher).decode("ascii"),
        base64.b64encode(tag).decode("ascii"),
    )


def decrypt_dm(aesgcm, sender_name, nonce_b64, cipher_b64, tag_b64):
    try:
        nonce = base64.b64decode(nonce_b64, validate=True)
        cipher = base64.b64decode(cipher_b64, validate=True)
        tag = base64.b64decode(tag_b64, validate=True)
    except Exception:
        return None, "bad-base64"

    if len(nonce) != NONCE_BYTES or len(tag) != TAG_BYTES or len(cipher) == 0:
        return None, "bad-crypto-size"

    try:
        plain = aesgcm.decrypt(nonce, cipher + tag, sender_name.encode("utf-8"))
        return plain.decode("utf-8"), ""
    except (InvalidTag, UnicodeDecodeError):
        return None, "bad-auth-tag"


def decode_packet(raw):
    if len(raw) == 0 or len(raw) > MAX_DATAGRAM_BYTES:
        return None, "too-long"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "invalid-utf8"
    try:
        obj = json.loads(text)
    except ValueError:
        return None, "invalid-json"

    if not isinstance(obj, dict):
        return None, "bad-fields"

    kind = obj.get("type")
    sender = obj.get("from")
    if not isinstance(kind, str) or not valid_name(sender):
        return None, "bad-fields"

    if kind in ("WHO", "HERE", "TAKEN", "JOIN", "ALIVE", "LEAVE"):
        return obj, ""
    if kind == "CHAT":
        msg = obj.get("text")
        if not isinstance(msg, str) or len(msg) == 0:
            return None, "empty-text"
        if len(msg) > MAX_MESSAGE_CHARS:
            return None, "too-long"
        return obj, ""
    if kind == "DM":
        if not all(isinstance(obj.get(k), str) and len(obj[k]) > 0 for k in ("nonce", "cipher", "tag")):
            return None, "bad-fields"
        return obj, ""
    return None, "unknown-type"


def detect_broadcast_and_local_ip(override_broadcast, port):
    if override_broadcast:
        bcast = override_broadcast
    else:
        # Try routing to the public internet (sends 0 packets) to find our LAN IPv4 address.
        lan_ip = None
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 80))
            candidate = probe.getsockname()[0]
            if not candidate.startswith("127."):
                lan_ip = candidate
        except OSError:
            pass
        finally:
            probe.close()

        bcast = "255.255.255.255" if lan_ip else "127.255.255.255"

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        probe.connect((bcast, port))
        local_ip = probe.getsockname()[0]
    finally:
        probe.close()
    return bcast, local_ip


class ChatPeer:
    def __init__(self, name, port, passphrase, broadcast_opt, log_opt, private_port):
        self.my_name = name
        self.chat_port = port
        self.private_port = private_port
        self.broadcast_opt = broadcast_opt
        self.log_opt = log_opt
        self.aesgcm = AESGCM(derive_key(passphrase))

        self.gate = threading.Lock()
        self.send_gate = threading.Lock()
        self.log_gate = threading.Lock()
        self.peers = {}   # name -> ((ip, port), last_seen_monotonic)
        self.conflict_event = threading.Event()
        self.stop_event = threading.Event()

        self.joined = False
        self.name_taken = False
        self.stopping = False

    def write_log(self, action, endpoint, kind, size):
        ep_str = f"{endpoint[0]}:{endpoint[1]}"
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        with self.log_gate:
            self.log_file.write(f"{stamp}  {action:<4}  {ep_str:<21}  {kind:<16}  {size:5d} B\n")
            self.log_file.flush()

    def run(self):
        try:
            bcast_ip, local_ip = detect_broadcast_and_local_ip(self.broadcast_opt, self.chat_port)
            self.broadcast_ep = (bcast_ip, self.chat_port)

            self.shared_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.shared_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if sys.platform == "darwin" and hasattr(socket, "SO_REUSEPORT"):
                self.shared_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            self.shared_sock.bind(("0.0.0.0", self.chat_port))

            self.peer_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.peer_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self.peer_sock.bind(("0.0.0.0", self.private_port))

            assigned_port = self.peer_sock.getsockname()[1]
            self.my_ep = (local_ip, assigned_port)
        except OSError as e:
            print(f"Cannot open UDP sockets on port {self.chat_port}: {e}", flush=True)
            return 1

        log_path = Path(self.log_opt) if self.log_opt else Path("data") / f"{self.my_name}_{self.my_ep[1]}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = open(log_path, "w", encoding="utf-8")

        threading.Thread(target=self.receive_loop, args=(self.shared_sock,), daemon=True).start()
        threading.Thread(target=self.receive_loop, args=(self.peer_sock,), daemon=True).start()

        for _ in range(2):
            self.send_datagram(self.broadcast_ep, {"type": "WHO", "from": self.my_name})
            if self.conflict_event.wait(DISCOVERY_WAIT_SECONDS):
                break

        with self.gate:
            if self.name_taken:
                print(f"Error: the name '{self.my_name}' is already in use.", flush=True)
                self.close_all()
                return 1
            self.joined = True

        self.send_datagram(self.broadcast_ep, {"type": "JOIN", "from": self.my_name})
        print(
            f"Joined chat as {self.my_name} (endpoint {self.my_ep[0]}:{self.my_ep[1]}, "
            f"broadcast {self.broadcast_ep[0]}:{self.broadcast_ep[1]}, log {log_path}).",
            flush=True,
        )
        print("Commands: <text> | /msg <name> <text> | /users | /quit", flush=True)

        threading.Thread(target=self.heartbeat_loop, daemon=True).start()

        try:
            for raw in sys.stdin:
                if self.stopping or not self.handle_user_line(raw):
                    break
        except KeyboardInterrupt:
            pass

        if not self.stopping:
            self.stopping = True
            self.stop_event.set()
            self.send_datagram(self.broadcast_ep, {"type": "LEAVE", "from": self.my_name})

        self.close_all()
        return 0

    def handle_user_line(self, raw):
        line = raw.rstrip("\r\n")
        if not line.strip():
            return True

        if not line.startswith("/"):
            if len(line) > MAX_MESSAGE_CHARS:
                print(f"Error: message is too long ({len(line)} characters, maximum is {MAX_MESSAGE_CHARS}).", flush=True)
                return True
            self.send_datagram(self.broadcast_ep, {"type": "CHAT", "from": self.my_name, "text": line})
            print(f"[general] {self.my_name}: {line}", flush=True)
            return True

        if line == "/quit":
            self.stopping = True
            self.stop_event.set()
            self.send_datagram(self.broadcast_ep, {"type": "LEAVE", "from": self.my_name})
            return False

        if line == "/users":
            entries = [f"{self.my_name} ({self.my_ep[0]}:{self.my_ep[1]}, you)"]
            with self.gate:
                for name in sorted(self.peers):
                    ep, _ = self.peers[name]
                    entries.append(f"{name} ({ep[0]}:{ep[1]})")
            print(f"Online ({len(entries)}): {', '.join(entries)}", flush=True)
            return True

        if line == "/msg" or line.startswith("/msg "):
            rest = line[4:].lstrip(" ")
            parts = rest.split(" ", 1)
            if len(parts) < 2 or not parts[0] or not parts[1]:
                print("Usage: /msg <name> <text>", flush=True)
                return True
            target_name, text = parts
            if len(text) > MAX_MESSAGE_CHARS:
                print(f"Error: message is too long ({len(text)} characters, maximum is {MAX_MESSAGE_CHARS}).", flush=True)
                return True
            if target_name == self.my_name:
                print("Error: cannot send a private message to yourself.", flush=True)
                return True
            with self.gate:
                info = self.peers.get(target_name)
            if not info:
                print(f"Error: '{target_name}' is not online.", flush=True)
                return True
            nonce, cipher, tag = encrypt_dm(self.aesgcm, self.my_name, text)
            self.send_datagram(info[0], {
                "type": "DM",
                "from": self.my_name,
                "nonce": nonce,
                "cipher": cipher,
                "tag": tag,
            })
            print(f"[private -> {target_name}] {text}", flush=True)
            return True

        print("Error: unknown command. Use /msg <name> <text>, /users, or /quit.", flush=True)
        return True

    def heartbeat_loop(self):
        next_beat = time.monotonic() + HEARTBEAT_SECONDS
        while not self.stop_event.wait(1.0):
            now = time.monotonic()
            if now >= next_beat:
                self.send_datagram(self.broadcast_ep, {"type": "ALIVE", "from": self.my_name})
                next_beat = now + HEARTBEAT_SECONDS

            expired = []
            with self.gate:
                for name, (_, seen) in list(self.peers.items()):
                    if now - seen >= TIMEOUT_SECONDS:
                        expired.append(name)
                        del self.peers[name]
            for name in expired:
                print(f"* {name} left the chat", flush=True)

    def receive_loop(self, sock):
        while not self.stopping:
            try:
                data, sender = sock.recvfrom(65536)
            except OSError:
                if self.stopping:
                    break
                continue
            try:
                self.handle_datagram(data, sender)
            except Exception as e:
                self.write_log("DROP", sender, f"unexpected-{type(e).__name__}", len(data))

    def handle_datagram(self, data, sender):
        pkt, reason = decode_packet(data)
        if pkt is None:
            self.write_log("DROP", sender, reason, len(data))
            return

        kind, author = pkt["type"], pkt["from"]
        if sender == self.my_ep:
            self.write_log("RECV", sender, f"{kind}-self", len(data))
            return

        if kind == "DM":
            plain, err = decrypt_dm(self.aesgcm, author, pkt["nonce"], pkt["cipher"], pkt["tag"])
            if plain is None:
                self.write_log("DROP", sender, err, len(data))
                return
            if len(plain) == 0 or len(plain) > MAX_MESSAGE_CHARS:
                self.write_log("DROP", sender, "too-long", len(data))
                return
            self.write_log("RECV", sender, "DM", len(data))
            if author != self.my_name and self.update_peer(author, sender):
                print(f"[private] {author}: {plain}", flush=True)
            return

        self.write_log("RECV", sender, kind, len(data))

        if kind == "WHO":
            if author == self.my_name:
                self.defend_or_yield(sender)
            elif self.is_joined():
                self.send_datagram(sender, {"type": "HERE", "from": self.my_name})
        elif kind == "TAKEN":
            if author == self.my_name:
                self.mark_taken()
        elif kind == "HERE":
            if author == self.my_name:
                self.mark_taken()
            else:
                self.update_peer(author, sender)
        elif kind == "JOIN":
            if author == self.my_name:
                self.defend_or_yield(sender)
            else:
                self.update_peer(author, sender)
                if self.is_joined():
                    self.send_datagram(sender, {"type": "HERE", "from": self.my_name})
        elif kind == "ALIVE":
            if author == self.my_name:
                self.defend_or_yield(sender)
            else:
                self.update_peer(author, sender)
        elif kind == "LEAVE":
            if author != self.my_name:
                self.remove_peer(author)
        elif kind == "CHAT":
            if author != self.my_name and self.update_peer(author, sender):
                print(f"[general] {author}: {pkt['text']}", flush=True)

    def defend_or_yield(self, other):
        my_str = f"{self.my_ep[0]}:{self.my_ep[1]}"
        other_str = f"{other[0]}:{other[1]}"
        if self.is_joined() or my_str < other_str:
            self.send_datagram(other, {"type": "TAKEN", "from": self.my_name})
        else:
            self.mark_taken()

    def mark_taken(self):
        with self.gate:
            if not self.joined:
                self.name_taken = True
                self.conflict_event.set()

    def is_joined(self):
        with self.gate:
            return self.joined

    def update_peer(self, name, sender):
        with self.gate:
            existed = name in self.peers
            self.peers[name] = (sender, time.monotonic())
            active = self.joined
            announce = self.joined and not existed
        if announce:
            print(f"* {name} joined the chat", flush=True)
        return active

    def remove_peer(self, name):
        with self.gate:
            removed = self.peers.pop(name, None) is not None
            announce = self.joined and removed
        if announce:
            print(f"* {name} left the chat", flush=True)

    def send_datagram(self, target, obj):
        raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        with self.send_gate:
            try:
                self.peer_sock.sendto(raw, target)
                self.write_log("SEND", target, obj["type"], len(raw))
            except OSError:
                if not self.stopping:
                    self.write_log("DROP", target, "send-failed", len(raw))

    def close_all(self):
        self.stopping = True
        self.stop_event.set()
        for s in (getattr(self, "shared_sock", None), getattr(self, "peer_sock", None)):
            if s:
                try:
                    s.close()
                except OSError:
                    pass
        if getattr(self, "log_file", None):
            try:
                self.log_file.close()
            except OSError:
                pass


def main():
    parser = argparse.ArgumentParser(description="UDP peer-to-peer local network chat (Python)")
    parser.add_argument("name")
    parser.add_argument("port", type=int)
    parser.add_argument("passphrase")
    parser.add_argument("--broadcast", default="")
    parser.add_argument("--log", default="")
    parser.add_argument("--private-port", type=int, default=0)
    args = parser.parse_args()

    if not valid_name(args.name):
        print(f"Invalid name '{args.name}': 1..{MAX_NAME_CHARS} characters, without spaces.")
        sys.exit(1)
    if not (1 <= args.port <= 65535):
        print(f"Port must be a number from 1 to 65535, not '{args.port}'.")
        sys.exit(1)
    if not args.passphrase:
        print("Passphrase must not be empty.")
        sys.exit(1)

    sys.exit(ChatPeer(args.name, args.port, args.passphrase, args.broadcast, args.log, args.private_port).run())


if __name__ == "__main__":
    main()
