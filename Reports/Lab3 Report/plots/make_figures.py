#!/usr/bin/env python3
"""Makes the charts, tables, macros and log excerpts of the Lab 3 report from ../data.

    ../../.venv/bin/python make_figures.py
"""
import csv
import re
import textwrap
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch

ROOT = Path(__file__).resolve().parent.parent
DATA, FIG, TAB = ROOT / "data", ROOT / "figures", ROOT / "tables"
FIG.mkdir(exist_ok=True)
TAB.mkdir(exist_ok=True)

BLUE, ORANGE, GREEN, RED, GREY = "#2b6cb0", "#dd6b20", "#2f855a", "#c53030", "#718096"
SILENT = "#fed7d7"
plt.rcParams.update({
    "font.size": 7.5,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "figure.dpi": 150,
})

WIDTH = 106
macros = {}


def macro(name, value):
    assert re.fullmatch(r"[A-Za-z]+", name), name
    macros[name] = str(value)


def tex(text):
    for a, b in (
        ("\\", r"\textbackslash{}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("_", r"\_"),
        ("#", r"\#"),
        ("$", r"\$"),
        ("{", r"\{"),
        ("}", r"\}"),
    ):
        text = text.replace(a, b)
    return text


def save(fig, name):
    fig.tight_layout()
    fig.savefig(FIG / f"{name}.pdf")
    fig.savefig(FIG / f"{name}.png")
    plt.close(fig)
    print("figure", name)


def write_table(name, header, lines, align):
    body = "\n".join(" & ".join(map(str, line)) + r" \\" for line in lines)
    (TAB / f"{name}.tex").write_text(
        "\\begin{tabular}{" + align + "}\n\\toprule\n"
        + " & ".join(header) + " \\\\\n\\midrule\n"
        + body + "\n\\bottomrule\n\\end{tabular}\n"
    )
    print("table", name)


def read_lines(name):
    return (DATA / name).read_text(errors="replace").splitlines()


def clean_line(line):
    line = re.sub(r"[^\x20-\x7e]", "?", line.rstrip())
    line = re.sub(r"log \S*/(data/\S+\.log)", r"log \1", line)
    return line


def excerpt(name, lines):
    out = []
    for raw in lines:
        line = clean_line(raw)
        out += textwrap.wrap(line, WIDTH, subsequent_indent=" " * 18, break_long_words=True) or [""]
    (TAB / f"excerpt_{name}.txt").write_text("\n".join(out) + "\n")
    print("excerpt", name, len(out), "lines")


def seconds(clock):
    h, m, s = clock.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def make_presence_figure():
    """Plots the Task 2 timeline from task2_transcript.txt and each peer's ALIVE log lines."""
    tr = read_lines("task2_transcript.txt")

    joins, leaves, kill_time = {}, {}, None
    for line in tr:
        m = re.match(r"\s*([\d.]+)\s+(\w+)\s+<\s+Joined chat as (\w+)", line)
        if m:
            joins[m[3]] = float(m[1])
        m2 = re.match(r"\s*([\d.]+)\s+Ana\s+<\s+\* (\w+) left the chat", line)
        if m2:
            leaves[m2[2]] = float(m2[1])
        m3 = re.match(r"\s*([\d.]+)\s+# Ion killed", line)
        if m3:
            kill_time = float(m3[1])
        m4 = re.match(r"\s*([\d.]+)\s+Ana\s+>\s+/quit", line)
        if m4:
            leaves["Ana"] = float(m4[1])

    # Extract SEND ALIVE times relative to Ana's join clock
    ana_log = read_lines("task2_Ana.log")
    t0_clock = None
    for ln in ana_log:
        if "  SEND  " in ln and "  JOIN  " in ln:
            t0_clock = seconds(ln.split()[0]) - joins["Ana"]
            break

    beats = {}
    for peer in ("Ana", "Ion", "Maria"):
        pts = []
        for ln in read_lines(f"task2_{peer}.log"):
            if "  SEND  " in ln and "  ALIVE  " in ln:
                pts.append(seconds(ln.split()[0]) - t0_clock)
        beats[peer] = pts

    peers = ["Ana", "Ion", "Maria"]
    colors = {"Ana": BLUE, "Ion": ORANGE, "Maria": GREEN}
    fig, ax = plt.subplots(figsize=(7.6, 2.55))

    for row, p in enumerate(peers):
        j = joins[p]
        end_alive = kill_time if p == "Ion" else leaves[p]
        ax.barh(row, end_alive - j, left=j, height=0.45, color=colors[p], alpha=0.85, edgecolor="white", lw=1)

        if p == "Ion" and kill_time is not None:
            timeout_end = leaves["Ion"]
            ax.barh(row, timeout_end - kill_time, left=kill_time, height=0.45,
                    color=SILENT, edgecolor=RED, lw=0.9, hatch="///")
            ax.plot([kill_time], [row], marker="x", color=RED, ms=7, mew=2, zorder=6)
            ax.text(kill_time + 0.35, row - 0.28, "kill -9 (no LEAVE)", fontsize=6.5, color=RED)
            ax.plot([timeout_end], [row], marker="o", color=RED, ms=5, zorder=6)
            ax.text(timeout_end + 0.35, row, f"gone after {timeout_end - kill_time:.1f} s", va="center", fontsize=6.5)
        elif p == "Maria":
            ax.plot([end_alive], [row], marker=">", color=GREEN, ms=6, zorder=6)
            ax.text(end_alive + 0.35, row, "/quit -> LEAVE (noticed in 1 ms)", va="center", fontsize=6.5)

        for bt in beats[p]:
            ax.plot([bt], [row], marker="|", color="white", ms=9, mew=1.8, zorder=5)

    ax.set_yticks(range(len(peers)), [f"peer {p}" for p in peers])
    ax.invert_yaxis()
    ax.set_xlabel("Seconds from scenario start")
    ax.set_xlim(0, max(leaves.values()) + 5.8)
    ax.grid(axis="y", visible=False)
    handles = [
        Patch(color=BLUE, label="online (white ticks = ALIVE every 5 s)"),
        Patch(facecolor=SILENT, edgecolor=RED, hatch="///", label="dead process, silent until 15 s timeout"),
    ]
    ax.legend(handles=handles, fontsize=6.5, loc="upper center", bbox_to_anchor=(0.5, -0.24), ncol=2, frameon=False)
    ax.set_title("Task 2: discovery, 5 s ALIVE heartbeats, instant /quit and 15 s timeout after kill -9", fontsize=8.8)
    save(fig, "presence")


def make_datagram_figure(sizes):
    """Left: wire datagram size vs message characters. Right: private isolation in Task 3."""
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.6, 2.65))

    xs = [int(r["chars"]) for r in sizes]
    raw = [int(r["raw_utf8"]) for r in sizes]
    chat = [int(r["chat_bytes"]) for r in sizes]
    dm = [int(r["dm_bytes"]) for r in sizes]

    ax1.plot(xs, dm, marker="o", ms=4, color=ORANGE, lw=1.6, label="DM (AES-256-GCM + Base64 JSON)")
    ax1.plot(xs, chat, marker="s", ms=3.8, color=BLUE, lw=1.5, label="CHAT (unencrypted JSON)")
    ax1.plot(xs, raw, linestyle="--", color=GREY, lw=1.1, label="raw UTF-8 text")
    ax1.axhline(1400, linestyle=":", color=RED, lw=1.1, label="1400 B safe unfragmented MTU target")
    ax1.set_xlabel("Characters in chat message (limit = 500)")
    ax1.set_ylabel("UDP payload size (bytes)")
    ax1.set_ylim(0, 1550)
    ax1.set_title("Wire size of one message", fontsize=8.8)
    ax1.legend(fontsize=6.2, loc="upper left", frameon=True)

    # Right panel: received datagrams by category in task3 on Ana, Ion, Maria
    peers = ["Ana\n(sender)", "Ion\n(receiver)", "Maria\n(same PC)"]
    bcast_counts, dm_counts = [], []
    for name in ("Ana", "Ion", "Maria"):
        lines = read_lines(f"task3_{name}.log")
        bcast = sum(1 for ln in lines if "  RECV  " in ln and "-self" not in ln and "  DM  " not in ln)
        dms = sum(1 for ln in lines if "  RECV  " in ln and "  DM  " in ln)
        bcast_counts.append(bcast)
        dm_counts.append(dms)

    pos = range(len(peers))
    w = 0.34
    b1 = ax2.bar([p - w / 2 for p in pos], bcast_counts, width=w, color=BLUE, label="broadcast / discovery RECV")
    b2 = ax2.bar([p + w / 2 for p in pos], dm_counts, width=w, color=ORANGE, label="private DM RECV")
    for bar in list(b1) + list(b2):
        h = int(bar.get_height())
        ax2.text(bar.get_x() + bar.get_width() / 2, h + 0.18, str(h), ha="center", fontsize=6.8)
    ax2.set_xticks(list(pos), peers)
    ax2.set_ylabel("Datagrams received from other peers")
    ax2.set_ylim(0, max(bcast_counts) + 3.4)
    ax2.set_title("Task 3: private message reaches Ion only", fontsize=8.8)
    ax2.legend(fontsize=6.3, loc="upper left", frameon=True)

    save(fig, "datagrams")


def main():
    env = dict(line.split("=", 1) for line in read_lines("environment.txt") if "=" in line)
    macro("envProcessor", tex(env["processor"]))
    macro("envLogical", env["logical_processors"])
    macro("envThreadsPerCore", env["threads_per_core"])
    macro("envMemory", env["memory_gib"])
    macro("envOs", tex(env["os"]))
    macro("envKernel", tex(env["kernel"]))
    macro("envDotnet", env["dotnet"])
    macro("envPython", env["python"])
    macro("envDate", env["date"])

    fact_map = {
        "general_delivery_ms": "generalDeliveryMs",
        "join_discovery_ms": "joinDiscoveryMs",
        "quit_notice_ms": "quitNoticeMs",
        "kill_timeout_s": "killTimeoutS",
        "dup_reject_ms": "dupRejectMs",
        "twin_rounds": "twinRounds",
        "private_delivery_ms": "privateDeliveryMs",
        "nonce_trials": "nonceTrials",
        "invalid_dropped": "invalidDropped",
        "chat_bytes_one": "chatBytesOne",
        "dm_bytes_one": "dmBytesOne",
        "chat_bytes_max": "chatBytesMax",
        "dm_bytes_max": "dmBytesMax",
        "udp_max_payload": "udpMaxPayload",
    }
    facts = {r["name"]: r["value"] for r in csv.DictReader(open(DATA / "facts.csv"))}
    for k, mname in fact_map.items():
        macro(mname, tex(facts[k]))

    checks = list(csv.DictReader(open(DATA / "checks.csv")))
    about = [
        ("task1", "Task 1", "general broadcast, single copy at author, mid-line arrival, 500-char limit"),
        ("task2", "Task 2", "discovery < 1 s, /users, 5 s ALIVE heartbeats, /quit, 15 s crash timeout"),
        ("unique_name", "Task 2", "duplicate name refused; simultaneous same-name race (4 rounds)"),
        ("task3", "Task 3", "unicast /msg to personal port, 0 B on third local peer, offline error"),
        ("task4", "Task 4", "PBKDF2 + AES-256-GCM wire check, 30 nonces, wrong key, 4 tampering attacks"),
        ("invalid", "Req. 6", "36 malformed, random, > 500-char and 10,000 B datagrams dropped"),
        ("interop_py", "Bonus", "C\\# and Python peers chatting on general and encrypted /msg"),
        ("measurements", "Questions", "wire sizes (1..500 chars) and 65,507 B UDP kernel limit"),
    ]
    rows = []
    for key, task, desc in about:
        sub = [c for c in checks if c["scenario"] == key]
        passed = sum(c["result"] == "PASS" for c in sub)
        rows.append((f"\\texttt{{{tex(key)}}}", task, desc, f"{passed} of {len(sub)}"))
    write_table("checks", ["Scenario", "For", "What it checks", "Passed"], rows, "llp{0.48\\textwidth}r")

    macro("checksTotal", len(checks))
    macro("checksPassed", sum(c["result"] == "PASS" for c in checks))
    assert all(c["result"] == "PASS" for c in checks), "All checks must pass!"

    sizes = list(csv.DictReader(open(DATA / "sizes.csv")))
    size_rows = [
        (r["chars"], f"{r['raw_utf8']} B", f"{r['chat_bytes']} B", f"{r['dm_bytes']} B",
         f"+{int(r['dm_bytes']) - int(r['raw_utf8'])} B")
        for r in sizes if int(r["chars"]) in (1, 50, 100, 300, 500)
    ]
    write_table(
        "sizes",
        ["Characters", "Raw UTF-8", "\\texttt{CHAT} datagram", "\\texttt{DM} datagram (AES-GCM)", "Encryption + JSON overhead"],
        size_rows,
        "rrrrr",
    )

    make_presence_figure()
    make_datagram_figure(sizes)

    # Excerpts for each section of the report
    t1_tr = [ln for ln in read_lines("task1_transcript.txt") if "Commands:" not in ln]
    excerpt("task1_transcript", t1_tr[:18])
    excerpt("task1_log", read_lines("task1_Ana.log")[18:])

    t2_tr = [ln for ln in read_lines("task2_transcript.txt") if "Commands:" not in ln]
    excerpt("task2_transcript", t2_tr)
    excerpt("task2_log", read_lines("task2_Ana.log")[12:34])

    uniq_tr = [ln for ln in read_lines("unique_name_transcript.txt") if "Commands:" not in ln]
    excerpt("unique", uniq_tr[:14])

    t3_tr = [ln for ln in read_lines("task3_transcript.txt") if "Commands:" not in ln]
    excerpt("task3_transcript", t3_tr)
    t3_logs = (
        ["--- Ana (sender) ---"]
        + [ln for ln in read_lines("task3_Ana.log") if "DM" in ln or "CHAT" in ln]
        + ["--- Ion (receiver) ---"]
        + [ln for ln in read_lines("task3_Ion.log") if "DM" in ln or "CHAT" in ln]
        + ["--- Maria (third peer on the same computer and chat port) ---"]
        + ([ln for ln in read_lines("task3_Maria.log") if "DM" in ln or "CHAT" in ln] or ["(0 DM lines)"])
    )
    excerpt("task3_logs", t3_logs)

    t4_logs = (
        ["--- Eve (wrong passphrase: drops Ana's private message) ---"]
        + [ln for ln in read_lines("task4_Eve.log") if "DROP" in ln]
        + ["--- Ion (4 tampered datagrams dropped, then authentic DM accepted) ---"]
        + read_lines("task4_Ion.log")[18:24]
    )
    excerpt("task4_log", t4_logs)

    inv_lines = read_lines("invalid_Ana.log")[12:26] + ["...", read_lines("invalid_Ana.log")[48], read_lines("invalid_Ana.log")[49]]
    excerpt("invalid_log", inv_lines)

    interop_tr = [ln for ln in read_lines("interop_py_transcript.txt") if "Commands:" not in ln]
    excerpt("interop", interop_tr)

    numbers_tex = "".join(f"\\newcommand{{\\{k}}}{{{v}}}\n" for k, v in sorted(macros.items()))
    (TAB / "numbers.tex").write_text(numbers_tex)
    print("macros", len(macros))


if __name__ == "__main__":
    main()
