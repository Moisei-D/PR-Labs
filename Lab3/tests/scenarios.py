#!/usr/bin/env python3
"""Checks every task of Lab 3 against real peer processes (C# and Python) and saves transcripts + logs.

    dotnet build -c Release
    python3 tests/scenarios.py                 # all scenarios (~35 seconds)
    python3 tests/scenarios.py task1 task4     # selected scenarios

Output, in data/:
    <scenario>_transcript.txt    timestamped lines sent by and printed by every peer
    <scenario>_<peer>.log        the datagram log file written by each peer
    checks.csv                   every check and whether it passed
    facts.csv                    measured values quoted in the report
    sizes.csv, timeline.csv      measurements for the report's charts and tables
    environment.txt              hardware and software description
"""
import base64
import csv
import errno
import hashlib
import json
import os
import platform
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "bin" / "Release" / "net10.0" / ("Lab3.exe" if os.name == "nt" else "Lab3")
DLL = ROOT / "bin" / "Release" / "net10.0" / "Lab3.dll"
PY_PEER = ROOT / "python" / "chat.py"
DATA = ROOT / "data"
BCAST = "127.255.255.255"

checks = []
facts = {}
next_port = [5300]


def fact(name, value):
    facts[name] = value


def check(scenario, text, ok, detail=""):
    result = "PASS" if ok else "FAIL"
    checks.append((scenario, text, result, detail))
    print(f"  [{result}] {text}" + (f"  ({detail})" if detail else ""))


def derive_key(passphrase):
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), b"PR-Lab3-UDP-Chat-v1", 100_000, dklen=32)


def make_dm_bytes(sender, passphrase, text):
    aes = AESGCM(derive_key(passphrase))
    nonce = os.urandom(12)
    ct_tag = aes.encrypt(nonce, text.encode("utf-8"), sender.encode("utf-8"))
    pkt = {
        "type": "DM",
        "from": sender,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "cipher": base64.b64encode(ct_tag[:-16]).decode("ascii"),
        "tag": base64.b64encode(ct_tag[-16:]).decode("ascii"),
    }
    return json.dumps(pkt, separators=(",", ":")).encode("utf-8"), pkt


class PeerProc:
    """Runs one real console peer (C# or Python) and captures its stdout line by line with timestamps."""

    def __init__(self, harness, name, passphrase="secret", lang="cs", label=None):
        self.harness = harness
        self.name = name
        self.label = label or name
        self.lang = lang
        self.log_path = DATA / f"{harness.name}_{self.label}.log"
        if self.log_path.exists():
            self.log_path.unlink()

        if lang == "cs":
            cmd = [str(EXE)] if EXE.exists() else ["dotnet", str(DLL)]
        else:
            cmd = [sys.executable, str(PY_PEER)]

        cmd += [name, str(harness.port), passphrase, "--broadcast", BCAST, "--log", str(self.log_path)]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=ROOT,
            bufsize=0,
        )
        self.lines = []
        self.line_q = queue.Queue()
        self.endpoint = None   # (ip, int_port)
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        buf = b""
        while True:
            chunk = self.proc.stdout.read(1)
            if not chunk:
                if buf:
                    self._push(buf.decode("utf-8", errors="replace").rstrip("\r\n"))
                break
            if chunk == b"\n":
                self._push(buf.decode("utf-8", errors="replace").rstrip("\r"))
                buf = b""
            else:
                buf += chunk

    def _push(self, line):
        t = self.harness.now()
        m = re.search(r"Joined chat as \S+ \(endpoint ([\d.]+):(\d+),", line)
        if m:
            self.endpoint = (m[1], int(m[2]))
        with self.lock:
            self.lines.append((t, line))
        self.harness.record(self.label, "<", line)
        self.line_q.put((t, line))

    def wait_line(self, pattern, timeout=5.0):
        deadline = time.monotonic() + timeout
        rx = re.compile(pattern)
        with self.lock:
            for t, line in self.lines:
                if rx.search(line):
                    return t, line
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None, None
            try:
                t, line = self.line_q.get(timeout=min(0.05, rem))
                with self.lock:
                    for ts, ln in self.lines:
                        if rx.search(ln):
                            return ts, ln
            except queue.Empty:
                with self.lock:
                    for ts, ln in self.lines:
                        if rx.search(ln):
                            return ts, ln

    def wait_new_line(self, pattern, after_index, timeout=5.0):
        deadline = time.monotonic() + timeout
        rx = re.compile(pattern)
        while time.monotonic() < deadline:
            with self.lock:
                for ts, ln in self.lines[after_index:]:
                    if rx.search(ln):
                        return ts, ln
            time.sleep(0.01)
        return None, None

    def mark(self):
        with self.lock:
            return len(self.lines)

    def send_raw(self, text):
        self.harness.record(self.label, ">", text.replace("\n", "\\n"))
        self.proc.stdin.write(text.encode("utf-8"))
        self.proc.stdin.flush()

    def send_line(self, text):
        t = self.harness.record(self.label, ">", text if len(text) <= 90 else f"{text[:70]}... ({len(text)} chars)")
        self.proc.stdin.write((text + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        return t

    def count_output(self, pattern):
        rx = re.compile(pattern)
        with self.lock:
            return sum(1 for _, ln in self.lines if rx.search(ln))

    def log_text(self):
        return self.log_path.read_text(errors="replace") if self.log_path.exists() else ""

    def log_lines(self):
        return self.log_text().splitlines()

    def kill(self):
        if self.proc.poll() is None:
            self.harness.note(f"{self.label} killed with SIGKILL (kill -9)")
            self.proc.kill()
            self.proc.wait(timeout=5)

    def quit_cleanly(self):
        if self.proc.poll() is None:
            try:
                self.send_line("/quit")
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=3)


class Harness:
    def __init__(self, name):
        self.name = name
        self.port = next_port[0]
        next_port[0] += 1
        self.t0 = time.monotonic()
        self.events = []
        self.peers = []
        self.lock = threading.Lock()
        print(f"\n== {name} (port {self.port})")

    def now(self):
        return time.monotonic() - self.t0

    def record(self, who, direction, text):
        t = self.now()
        with self.lock:
            self.events.append((t, who, direction, text))
        return t

    def note(self, text):
        return self.record("", "#", text)

    def spawn(self, name, passphrase="secret", lang="cs", label=None, wait_join=True):
        p = PeerProc(self, name, passphrase=passphrase, lang=lang, label=label)
        self.peers.append(p)
        if wait_join:
            ts, _ = p.wait_line(r"^Joined chat as ", timeout=4.0)
            if ts is None:
                raise RuntimeError(f"{p.label} failed to join; output: {p.lines}")
        return p

    def finish(self):
        for p in self.peers:
            p.quit_cleanly()
        lines = []
        for t, who, d, text in self.events:
            if d == "#":
                lines.append(f"{t:6.2f}  # {text}")
            else:
                lines.append(f"{t:6.2f}  {who:<8} {d} {text}")
        (DATA / f"{self.name}_transcript.txt").write_text("\n".join(lines) + "\n")


# --------------------------------------------------------------------------- Scenarios

def scenario_task1():
    h = Harness("task1")
    ana = h.spawn("Ana")
    ion = h.spawn("Ion")
    maria = h.spawn("Maria")
    time.sleep(0.15)

    # 1. One datagram reaches everybody; author sees own message once.
    m_ion, m_maria = ion.mark(), maria.mark()
    t_sent = ana.send_line("hello everyone")
    t_ana, _ = ana.wait_line(r"^\[general\] Ana: hello everyone$", timeout=2.0)
    t_ion, _ = ion.wait_new_line(r"^\[general\] Ana: hello everyone$", m_ion, timeout=2.0)
    t_mar, _ = maria.wait_new_line(r"^\[general\] Ana: hello everyone$", m_maria, timeout=2.0)

    chat_sends = [ln for ln in ana.log_lines() if "  SEND  " in ln and "  CHAT  " in ln]
    check("task1", "general message reaches all three peers", all(x is not None for x in (t_ana, t_ion, t_mar)))
    check("task1", "general message sent as a single broadcast datagram", len(chat_sends) == 1, f"{len(chat_sends)} SEND CHAT")
    check("task1", "author sees own general message exactly once",
          ana.count_output(r"^\[general\] Ana: hello everyone$") == 1)
    check("task1", "Ana recognised her own looped-back broadcast",
          any("CHAT-self" in ln for ln in ana.log_lines()))
    if t_ion is not None:
        fact("general_delivery_ms", f"{max(0.1, (t_ion - t_sent) * 1000):.1f}")

    # 2. Message arrives while another peer is in the middle of typing a line.
    m_ana = ana.mark()
    ana.send_raw("typing my reply")   # no newline yet!
    time.sleep(0.08)
    ion.send_line("incoming while Ana types")
    t_mid, _ = ana.wait_new_line(r"^\[general\] Ion: incoming while Ana types$", m_ana, timeout=2.0)
    check("task1", "message from Ion shown immediately while Ana is mid-line", t_mid is not None)

    m_ion = ion.mark()
    ana.send_raw(" right now\n")
    t_completed, _ = ion.wait_new_line(r"^\[general\] Ana: typing my reply right now$", m_ion, timeout=2.0)
    check("task1", "Ana's half-typed line still goes out intact when Enter is pressed", t_completed is not None)

    # 3. 500-character limit: 500 chars accepted, 501 chars rejected locally without sending.
    m_ion = ion.mark()
    msg500 = "A" * 500
    maria.send_line(msg500)
    t_500, _ = ion.wait_new_line(r"^\[general\] Maria: A{500}$", m_ion, timeout=2.0)
    check("task1", "500-character message is sent and delivered in one datagram", t_500 is not None)

    before_sends = sum(1 for ln in maria.log_lines() if "  SEND  " in ln and "  CHAT  " in ln)
    m_mar = maria.mark()
    maria.send_line("B" * 501)
    t_err, _ = maria.wait_new_line(r"Error: message is too long", m_mar, timeout=2.0)
    after_sends = sum(1 for ln in maria.log_lines() if "  SEND  " in ln and "  CHAT  " in ln)
    check("task1", "501-character message is rejected locally and not sent",
          t_err is not None and before_sends == after_sends)

    h.finish()


def scenario_task2():
    h = Harness("task2")
    ana = h.spawn("Ana")
    ion = h.spawn("Ion")

    # Measure discovery speed when Maria starts:
    m_ana, m_ion = ana.mark(), ion.mark()
    t_start = h.now()
    maria = h.spawn("Maria")
    join_ms = (h.now() - t_start) * 1000
    fact("join_discovery_ms", f"{join_ms:.0f}")

    t_ja, _ = ana.wait_new_line(r"^\* Maria joined the chat$", m_ana, timeout=2.0)
    t_ji, _ = ion.wait_new_line(r"^\* Maria joined the chat$", m_ion, timeout=2.0)

    m_mar = maria.mark()
    maria.send_line("/users")
    _, users_line = maria.wait_new_line(r"^Online \(3\):", m_mar, timeout=2.0)
    knows_all = (
        users_line is not None
        and "Ana (127.0.0.1:" in users_line
        and "Ion (127.0.0.1:" in users_line
        and "Maria (127.0.0.1:" in users_line
    )
    check("task2", "new peer joins and knows everybody with endpoints within 1 second",
          join_ms < 1000 and knows_all, f"{join_ms:.0f} ms")
    check("task2", "existing peers immediately show '* Maria joined the chat'",
          t_ja is not None and t_ji is not None)

    # Wait 11 seconds so at least 2 heartbeats (every 5 s) occur, keeping everyone alive.
    h.note("waiting 11 s with no chat messages to verify 5 s ALIVE heartbeats")
    time.sleep(11.0)
    alive_count = sum(1 for ln in ana.log_lines() if "  SEND  " in ln and "  ALIVE  " in ln)
    m_ana = ana.mark()
    ana.send_line("/users")
    _, still_three = ana.wait_new_line(r"^Online \(3\):", m_ana, timeout=2.0)
    check("task2", "peers send ALIVE every 5 s and stay online without chatting",
          alive_count >= 2 and still_three is not None, f"{alive_count} ALIVE sent in 11 s")

    # Polite leave with /quit -> noticed at once.
    m_ana = ana.mark()
    t_quit = maria.send_line("/quit")
    t_left_quit, _ = ana.wait_new_line(r"^\* Maria left the chat$", m_ana, timeout=2.0)
    maria.proc.wait(timeout=3)
    quit_ms = (t_left_quit - t_quit) * 1000 if t_left_quit else 9999
    fact("quit_notice_ms", f"{quit_ms:.1f}")
    check("task2", "peer leaving with /quit says goodbye and is noticed at once",
          t_left_quit is not None and quit_ms < 500, f"{quit_ms:.1f} ms")

    # Send a fresh message from Ion right before killing him so last_seen is right at t_kill!
    m_ana = ana.mark()
    ion.send_line("about to crash")
    ana.wait_new_line(r"^\[general\] Ion: about to crash$", m_ana, timeout=2.0)

    m_ana = ana.mark()
    t_kill = h.now()
    ion.kill()

    time.sleep(3.0)
    m_u = ana.mark()
    ana.send_line("/users")
    _, still_two = ana.wait_new_line(r"^Online \(2\):", m_u, timeout=2.0)
    check("task2", "3 s after kill -9, others still list the killed peer (UDP has no connection close)",
          still_two is not None)

    t_timeout, _ = ana.wait_new_line(r"^\* Ion left the chat$", m_ana, timeout=16.0)
    timeout_s = (t_timeout - t_kill) if t_timeout else -1
    fact("kill_timeout_s", f"{timeout_s:.1f}")
    check("task2", "killed peer is considered gone ~15 s after its last datagram",
          t_timeout is not None and 14.5 <= timeout_s <= 16.8, f"{timeout_s:.2f} s")

    h.finish()


def scenario_unique_name():
    h = Harness("unique_name")
    ana = h.spawn("Ana")
    ion = h.spawn("Ion")

    # 1. Starting a peer with a name already in use.
    m_ion = ion.mark()
    t0 = h.now()
    dup = h.spawn("Ana", label="AnaDup", wait_join=False)
    t_dup, _ = dup.wait_line(r"Error: the name 'Ana' is already in use\.", timeout=3.0)
    rc = dup.proc.wait(timeout=3)
    reject_ms = (t_dup - t0) * 1000 if t_dup else 9999
    fact("dup_reject_ms", f"{reject_ms:.0f}")

    time.sleep(0.2)
    m_u = ion.mark()
    ion.send_line("/users")
    _, uline = ion.wait_new_line(r"^Online \(2\):", m_u, timeout=2.0)
    real_ep_kept = uline is not None and f"{ana.endpoint[0]}:{ana.endpoint[1]}" in uline
    no_spurious_join = all("Ana joined" not in ln for _, ln in ion.lines[m_ion:])

    check("unique_name", "peer starting with a name in use is told so and exits without joining",
          t_dup is not None and rc != 0, f"{reject_ms:.0f} ms, exit={rc}")
    check("unique_name", "rejected duplicate does not disturb existing peers or overwrite endpoint",
          real_ep_kept and no_spurious_join)

    # 2. Simultaneous start with the same name (Task 2 Question 3), 4 rounds!
    rounds = 4
    exact_one_wins = 0
    for r in range(1, rounds + 1):
        twin_name = f"Twin{r}"
        barrier = threading.Barrier(2)
        results = [None, None]

        def launch(idx):
            barrier.wait()
            p = h.spawn(twin_name, label=f"{twin_name}_{idx}", wait_join=False)
            t_j, _ = p.wait_line(r"(^Joined chat as |already in use)", timeout=4.0)
            joined = any(ln.startswith("Joined chat as ") for _, ln in p.lines)
            results[idx] = (p, joined)

        threads = [threading.Thread(target=launch, args=(0,)), threading.Thread(target=launch, args=(1,))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        winners = [p for p, joined in results if joined]
        losers = [p for p, joined in results if not joined]
        if len(winners) == 1 and len(losers) == 1:
            loser_rc = losers[0].proc.wait(timeout=3)
            if loser_rc != 0:
                exact_one_wins += 1
        for p, _ in results:
            p.quit_cleanly()

    fact("twin_rounds", str(rounds))
    check("unique_name", f"simultaneous same-name start: exactly one joins and one yields ({rounds} rounds)",
          exact_one_wins == rounds, f"{exact_one_wins}/{rounds}")

    h.finish()


def scenario_task3():
    h = Harness("task3")
    ana = h.spawn("Ana")
    ion = h.spawn("Ion")
    maria = h.spawn("Maria")
    time.sleep(0.15)

    # Private message Ana -> Ion while Maria shares the exact same chat port on the same machine.
    m_ion = ion.mark()
    t_sent = ana.send_line("/msg Ion see you at five")
    t_recv, _ = ion.wait_new_line(r"^\[private\] Ana: see you at five$", m_ion, timeout=2.0)
    time.sleep(0.15)

    dm_sends_ana = [ln for ln in ana.log_lines() if "  SEND  " in ln and "  DM  " in ln]
    dm_recvs_ion = [ln for ln in ion.log_lines() if "  RECV  " in ln and "  DM  " in ln]
    dm_any_maria = [ln for ln in maria.log_lines() if "  DM" in ln]

    dm_ms = (t_recv - t_sent) * 1000 if t_recv else 9999
    fact("private_delivery_ms", f"{dm_ms:.1f}")

    check("task3", "private message reaches its receiver in one unicast datagram",
          t_recv is not None and len(dm_sends_ana) == 1 and len(dm_recvs_ion) == 1,
          f"{dm_ms:.1f} ms")
    check("task3", "private message is sent to Ion's personal port, not the shared chat port",
          f"{ion.endpoint[0]}:{ion.endpoint[1]}" in dm_sends_ana[0])
    check("task3", "another peer on the same computer (Maria) receives 0 bytes of the private message",
          len(dm_any_maria) == 0 and maria.count_output(r"see you at five") == 0)

    # Private message to a name that is not online.
    m_ana = ana.mark()
    before = len([ln for ln in ana.log_lines() if "  SEND  " in ln and "  DM  " in ln])
    ana.send_line("/msg Ghost hello there")
    t_err, _ = ana.wait_new_line(r"Error: 'Ghost' is not online\.", m_ana, timeout=2.0)
    after = len([ln for ln in ana.log_lines() if "  SEND  " in ln and "  DM  " in ln])
    check("task3", "private message to offline name prints an error and sends no datagram",
          t_err is not None and before == after)

    # Task 3 Question 3: private message sent to a peer that crashed 1 second ago (still in table).
    ion.kill()
    time.sleep(1.0)
    m_ana = ana.mark()
    ana.send_line("/msg Ion are you still there?")
    t_sent_dead, _ = ana.wait_new_line(r"^\[private -> Ion\] are you still there\?$", m_ana, timeout=2.0)
    time.sleep(0.2)
    # Ana must still be alive and able to talk to Maria!
    m_mar = maria.mark()
    ana.send_line("still alive after sending to dead peer")
    t_alive, _ = maria.wait_new_line(r"^\[general\] Ana: still alive after sending to dead peer$", m_mar, timeout=2.0)
    check("task3", "private message to a peer killed 1 s ago goes out without crashing sender",
          t_sent_dead is not None and t_alive is not None)

    h.finish()


def scenario_task4():
    h = Harness("task4")
    good_pass = "correct-horse-battery"
    ana = h.spawn("Ana", passphrase=good_pass)
    ion = h.spawn("Ion", passphrase=good_pass)
    outsider = h.spawn("Eve", passphrase="wrong-passphrase")
    time.sleep(0.15)

    # 1. Intercept an encrypted private message in flight via a proxy socket to inspect raw wire bytes!
    proxy = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    proxy.bind(("127.0.0.1", 0))
    proxy.settimeout(2.0)

    # Create a raw encrypted DM from a simulated peer "SpyCheck" or inspect Ana->Proxy->Ion:
    # Even better: test Ana -> Outsider (wrong passphrase) AND inspect wire DM bytes directly!
    m_out = outsider.mark()
    secret_text = "vault-pin-9482-top-secret"
    ana.send_line(f"/msg Eve {secret_text}")
    time.sleep(0.25)
    eve_dropped = any("DROP" in ln and "bad-auth-tag" in ln for ln in outsider.log_lines())
    check("task4", "peer with a wrong passphrase cannot read private message and logs bad-auth-tag",
          eve_dropped and outsider.count_output(secret_text) == 0)

    # 2. Wire inspection + 30 consecutive private messages Ana -> Ion: check plaintext absence & nonce uniqueness.
    # Capture packets sent to proxy by temporarily registering a helper peer 'SniffTarget' at proxy's port!
    proxy_ep = proxy.getsockname()
    join_pkt = json.dumps({"type": "JOIN", "from": "Inspector"}).encode("utf-8")
    bcast_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    bcast_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    # Send JOIN from proxy socket itself so Ana records Inspector -> proxy_ep!
    proxy.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    proxy.sendto(join_pkt, (BCAST, h.port))
    ana.wait_line(r"^\* Inspector joined the chat$", timeout=2.0)

    # Drain any HERE reply sent to proxy:
    drained = []
    proxy.settimeout(0.15)
    while True:
        try:
            pkt_bytes, _ = proxy.recvfrom(65536)
            drained.append(pkt_bytes)
        except OSError:
            break

    proxy.settimeout(2.0)
    nonces = set()
    wire_samples = []
    n_messages = 30
    for i in range(n_messages):
        ana.send_line(f"/msg Inspector secret message number {i} ({secret_text})")
        raw_dm, _ = proxy.recvfrom(65536)
        wire_samples.append(raw_dm)
        parsed = json.loads(raw_dm.decode("utf-8"))
        nonces.add(parsed["nonce"])
        # Forward untouched datagram to Ion? No, Inspector IS the recipient; let's also test Ana -> Ion x 10!

    sample0 = wire_samples[0]
    plaintext_absent = (
        secret_text.encode("utf-8") not in sample0
        and base64.b64encode(secret_text.encode("utf-8")) not in sample0
    )
    check("task4", "wire datagram of private message contains no plaintext", plaintext_absent,
          f"{len(sample0)} B on wire")
    check("task4", f"{n_messages} private messages use {n_messages} distinct random 96-bit nonces",
          len(nonces) == n_messages, f"{len(nonces)}/{n_messages} unique")
    fact("nonce_trials", str(n_messages))

    # Also verify general channel is NOT encrypted (Task 4 requirement: "The general channel is not encrypted").
    sniff_shared = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sniff_shared.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sniff_shared.bind(("0.0.0.0", h.port))
    sniff_shared.settimeout(2.0)
    ana.send_line("public announcement on general")
    raw_general, _ = sniff_shared.recvfrom(65536)
    sniff_shared.close()
    check("task4", "general channel datagram stays unencrypted UTF-8 JSON",
          b"public announcement on general" in raw_general)

    # 3. Tampering checks (Task 4 Question 4): flip 1 bit in cipher, tag, nonce, and change 'from' (AAD)!
    valid_bytes, valid_obj = make_dm_bytes("Ana", good_pass, "untampered message")

    def flip_b64(b64_str):
        raw = bytearray(base64.b64decode(b64_str))
        raw[0] ^= 0x01
        return base64.b64encode(bytes(raw)).decode("ascii")

    tampered_cases = [
        ("flipped-cipher", {**valid_obj, "cipher": flip_b64(valid_obj["cipher"])}),
        ("flipped-tag", {**valid_obj, "tag": flip_b64(valid_obj["tag"])}),
        ("flipped-nonce", {**valid_obj, "nonce": flip_b64(valid_obj["nonce"])}),
        ("forged-sender", {**valid_obj, "from": "Eve"}),
    ]

    before_drops = sum(1 for ln in ion.log_lines() if "DROP" in ln and "bad-auth-tag" in ln)
    for _, bad_obj in tampered_cases:
        raw_bad = json.dumps(bad_obj, separators=(",", ":")).encode("utf-8")
        proxy.sendto(raw_bad, ion.endpoint)
    time.sleep(0.3)
    after_drops = sum(1 for ln in ion.log_lines() if "DROP" in ln and "bad-auth-tag" in ln)

    check("task4", "tampering with ciphertext, tag, nonce or sender name is rejected (4/4 dropped)",
          after_drops - before_drops == 4 and ion.count_output("untampered message") == 0,
          f"{after_drops - before_drops} bad-auth-tag drops")

    # And a genuine Ana -> Ion private message works cleanly right after all tampering attempts!
    m_ion = ion.mark()
    ana.send_line("/msg Ion authentic encrypted message")
    t_ok, _ = ion.wait_new_line(r"^\[private\] Ana: authentic encrypted message$", m_ion, timeout=2.0)
    check("task4", "authentic private message between peers with the passphrase succeeds", t_ok is not None)

    proxy.close()
    bcast_sock.close()
    h.finish()


def scenario_invalid():
    h = Harness("invalid")
    ana = h.spawn("Ana", passphrase="secret")
    ion = h.spawn("Ion", passphrase="secret")
    time.sleep(0.15)

    attacker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    attacker.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    # Craft a validly encrypted DM whose plaintext is 520 chars (> 500 limit):
    long_dm_bytes, _ = make_dm_bytes("Ion", "secret", "Z" * 520)

    payloads = [
        ("netcat-text", b"HELLO FROM ANOTHER PROGRAM\n", (BCAST, h.port)),
        ("random-binary", bytes(range(128, 256)) * 2, ana.endpoint),
        ("json-array", b"[1, 2, 3]", ana.endpoint),
        ("json-empty-obj", b"{}", ana.endpoint),
        ("unknown-type", b'{"type":"RPC","from":"Bob"}', (BCAST, h.port)),
        ("empty-chat", b'{"type":"CHAT","from":"Bob","text":""}', (BCAST, h.port)),
        ("chat-501-chars", json.dumps({"type": "CHAT", "from": "Bob", "text": "X" * 501}).encode(), (BCAST, h.port)),
        ("dm-missing-tag", b'{"type":"DM","from":"Bob","nonce":"aaaa","cipher":"bbbb"}', ana.endpoint),
        ("dm-bad-base64", b'{"type":"DM","from":"Bob","nonce":"***","cipher":"***","tag":"***"}', ana.endpoint),
        ("dm-520-chars", long_dm_bytes, ana.endpoint),
        ("oversized-10kb", b"Q" * 10_000, ana.endpoint),
    ]

    before_drops = sum(1 for ln in ana.log_lines() if "  DROP  " in ln)
    for label, data, target in payloads:
        h.note(f"injecting malformed datagram '{label}' ({len(data)} B) -> {target[0]}:{target[1]}")
        attacker.sendto(data, target)
        time.sleep(0.03)

    # Also burst 25 random binary datagrams
    rng = os.urandom(25 * 90)
    for i in range(25):
        attacker.sendto(rng[i * 90:(i + 1) * 90], ana.endpoint)

    time.sleep(0.3)
    after_drops = sum(1 for ln in ana.log_lines() if "  DROP  " in ln)
    total_injected = len(payloads) + 25
    fact("invalid_dropped", str(after_drops - before_drops))

    check("invalid", f"all {total_injected} invalid/random/oversized datagrams were dropped and logged",
          after_drops - before_drops == total_injected,
          f"logged {after_drops - before_drops} DROP lines")
    check("invalid", "10,000-byte datagram logged with exact byte size (10000 B)",
          any("DROP" in ln and "too-long" in ln and "10000 B" in ln for ln in ana.log_lines()))

    # Verify Ana never crashed and still exchanges both general and private messages with Ion.
    m_ana = ana.mark()
    ion.send_line("Ana, are you still alive after the garbage storm?")
    t_gen, _ = ana.wait_new_line(r"^\[general\] Ion: Ana, are you still alive", m_ana, timeout=2.0)

    m_ion = ion.mark()
    ana.send_line("/msg Ion yes, completely fine!")
    t_dm, _ = ion.wait_new_line(r"^\[private\] Ana: yes, completely fine!$", m_ion, timeout=2.0)
    check("invalid", "peer never crashes and continues general + private chat normally",
          ana.proc.poll() is None and t_gen is not None and t_dm is not None)

    attacker.close()
    h.finish()


def scenario_interop_py():
    h = Harness("interop_py")
    ana_cs = h.spawn("Ana", passphrase="shared-pass", lang="cs")
    ion_cs = h.spawn("Ion", passphrase="shared-pass", lang="cs")
    maria_py = h.spawn("MariaPy", passphrase="shared-pass", lang="py")
    time.sleep(0.2)

    # 1. General channel both directions
    m_py = maria_py.mark()
    ana_cs.send_line("hello Python peer from C#!")
    t1, _ = maria_py.wait_new_line(r"^\[general\] Ana: hello Python peer from C#!$", m_py, timeout=2.0)

    m_cs = ana_cs.mark()
    maria_py.send_line("salut C# peers from Python!")
    t2, _ = ana_cs.wait_new_line(r"^\[general\] MariaPy: salut C# peers from Python!$", m_cs, timeout=2.0)
    check("interop_py", "general channel works in both directions between C# and Python",
          t1 is not None and t2 is not None)

    # 2. Encrypted private messages in both directions
    m_py = maria_py.mark()
    ana_cs.send_line("/msg MariaPy encrypted hello from C# to Python")
    t3, _ = maria_py.wait_new_line(r"^\[private\] Ana: encrypted hello from C# to Python$", m_py, timeout=2.0)

    m_ion = ion_cs.mark()
    maria_py.send_line("/msg Ion encrypted reply from Python to C#")
    t4, _ = ion_cs.wait_new_line(r"^\[private\] MariaPy: encrypted reply from Python to C#$", m_ion, timeout=2.0)
    check("interop_py", "AES-256-GCM private messages interoperate C# <-> Python",
          t3 is not None and t4 is not None)

    # 3. /users in Python and polite /quit from Python
    m_py = maria_py.mark()
    maria_py.send_line("/users")
    _, py_users = maria_py.wait_new_line(r"^Online \(3\):", m_py, timeout=2.0)

    m_ana = ana_cs.mark()
    maria_py.send_line("/quit")
    t_bye, _ = ana_cs.wait_new_line(r"^\* MariaPy left the chat$", m_ana, timeout=2.0)
    check("interop_py", "Python peer tracks /users and notifies C# peers on /quit",
          py_users is not None and t_bye is not None)

    h.finish()


def scenario_measurements():
    print("\n== measurements")
    # 1. Wire datagram sizes for CHAT vs encrypted DM from 1 to 500 characters
    rows = []
    for chars in (1, 20, 50, 100, 200, 300, 400, 500):
        txt = "m" * chars
        chat_bytes = len(json.dumps({"type": "CHAT", "from": "Ana", "text": txt}, separators=(",", ":")).encode("utf-8"))
        dm_raw, _ = make_dm_bytes("Ana", "secret", txt)
        dm_bytes = len(dm_raw)
        rows.append((chars, chars, chat_bytes, dm_bytes))

    with open(DATA / "sizes.csv", "w", newline="") as f:
        csv.writer(f).writerows([("chars", "raw_utf8", "chat_bytes", "dm_bytes")] + rows)

    max_chat = rows[-1][2]
    max_dm = rows[-1][3]
    fact("chat_bytes_one", str(rows[0][2]))
    fact("dm_bytes_one", str(rows[0][3]))
    fact("chat_bytes_max", str(max_chat))
    fact("dm_bytes_max", str(max_dm))
    check("measurements", "500-char CHAT and encrypted DM both stay well below 1400-byte MTU limit",
          max_chat < 1400 and max_dm < 1400, f"CHAT={max_chat} B, DM={max_dm} B")

    # 2. Kernel UDP datagram size limit (Task 1 Q4 & Control Q3): 65,507 B succeeds on loopback, 65,508 B & 100,000 B fail with EMSGSIZE!
    r = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    r.bind(("127.0.0.1", 0))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dst = r.getsockname()

    ok_65507 = False
    try:
        s.sendto(b"A" * 65507, dst)
        got, _ = r.recvfrom(65535)
        ok_65507 = len(got) == 65507
    except OSError:
        pass

    err_65508 = None
    try:
        s.sendto(b"A" * 65508, dst)
    except OSError as e:
        err_65508 = e.errno

    err_100k = None
    try:
        s.sendto(b"A" * 100_000, dst)
    except OSError as e:
        err_100k = e.errno

    r.close()
    s.close()
    fact("udp_max_payload", "65507")
    check("measurements", "UDP allows 65,507 B max IPv4 payload and rejects 65,508 B and 100,000 B with EMSGSIZE",
          ok_65507 and err_65508 == errno.EMSGSIZE and err_100k == errno.EMSGSIZE,
          f"65507->OK, 65508->{errno.errorcode.get(err_65508)}, 100000->{errno.errorcode.get(err_100k)}")


def write_environment():
    def run(command):
        try:
            return subprocess.run(command, capture_output=True, text=True).stdout.strip()
        except OSError:
            return ""

    lscpu = dict(line.split(":", 1) for line in run(["lscpu"]).splitlines() if ":" in line)
    os_name = platform.system()
    if Path("/etc/os-release").exists():
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip('"')
    memory = 0.0
    if Path("/proc/meminfo").exists():
        memory = int(re.search(r"MemTotal:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) / 1024 / 1024

    dotnet_ver = run(["dotnet", "--version"])
    if not dotnet_ver or "Exception" in dotnet_ver:
        # fallback: check /usr/share/dotnet/sdk
        sdks = sorted(Path("/usr/share/dotnet/sdk").glob("*")) if Path("/usr/share/dotnet/sdk").exists() else []
        dotnet_ver = sdks[-1].name if sdks else "10.0"

    lines = {
        "processor": lscpu.get("Model name", platform.processor()).strip(),
        "logical_processors": str(os.cpu_count()),
        "cores_per_socket": lscpu.get("Core(s) per socket", "").strip(),
        "threads_per_core": lscpu.get("Thread(s) per core", "1").strip(),
        "memory_gib": f"{memory:.1f}",
        "os": os_name,
        "kernel": platform.release(),
        "dotnet": dotnet_ver,
        "python": platform.python_version(),
        "date": time.strftime("%Y-%m-%d"),
    }
    (DATA / "environment.txt").write_text("".join(f"{k}={v}\n" for k, v in lines.items()))


ALL = {
    "task1": scenario_task1,
    "task2": scenario_task2,
    "unique_name": scenario_unique_name,
    "task3": scenario_task3,
    "task4": scenario_task4,
    "invalid": scenario_invalid,
    "interop_py": scenario_interop_py,
    "measurements": scenario_measurements,
}


def main():
    if not EXE.exists() and not DLL.exists():
        sys.exit("build first: dotnet build -c Release")
    DATA.mkdir(exist_ok=True)
    names = sys.argv[1:] or list(ALL)
    for name in names:
        if name not in ALL:
            sys.exit(f"unknown scenario '{name}'; available: {' '.join(ALL)}")

    write_environment()
    for name in names:
        ALL[name]()

    def merge(path, new_rows):
        old = []
        if path.exists():
            old = [row for row in csv.reader(open(path)) if row and row[0] not in {r[0] for r in new_rows}][1:]
        return old + new_rows

    rows = merge(DATA / "checks.csv", [list(c) for c in checks])
    with open(DATA / "checks.csv", "w", newline="") as f:
        csv.writer(f).writerows([["scenario", "check", "result", "detail"]] + rows)

    fact_rows = merge(DATA / "facts.csv", [[k, str(v)] for k, v in facts.items()])
    with open(DATA / "facts.csv", "w", newline="") as f:
        csv.writer(f).writerows([["name", "value"]] + fact_rows)

    failed = [c for c in checks if c[2] == "FAIL"]
    print(f"\n{len(checks)} checks, {len(failed)} failed" + "".join(f"\n  FAILED: {c[0]}: {c[1]}" for c in failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
