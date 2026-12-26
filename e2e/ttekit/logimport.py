"""Bot capture log (pkg/pkg_capture.tin) → capture JSONL, and log-vs-wire comparison.

Log rows: `<micro-epoch> <kind> <text>`, kind S = server line (RECEIVED LINE, before
triggers), P = newline-less prompt (RECEIVED PROMPT; tt++ fires it right after an S row
with the same text), C = sent line, M = marker. Text is verbatim UTF-8 (colours kept).

`tte import-log` is run by the user, never by the AI (parent task decision D11): the raw
log may contain real names and, in unknown shapes, passwords. Secrets are removed by value
(TTE_SECRET / TTE_REDACT, UTF-8 + GBK) and by structural patterns; the written capture is
re-scanned and deleted on any surviving hit (capture.Capture).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .scenario import _IAC_SEQ
from .util import clean_terminal

_ROW = re.compile(r"^(\d{10,19}) ([SPCM])(?: (.*))?$", re.S)
NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

# Fail-closed structural masks: shapes known to carry secrets in bot output.
STRUCTURAL = [
    ("profile_password", re.compile(r"\{password\}\s*\{[^}]*\}", re.I)),
    ("proxyauth", re.compile(r"proxyauth=[^,\s}]*")),
    ("notify_key_var", re.compile(r"\{KEY\}\s*\{[^}]*\}")),
    ("notify_key_url", re.compile(r"sctapi\.ftqq\.com/[^/\s.]+")),
]
MASK = "<REDACTED>"


@dataclass
class Row:
    t_us: int
    kind: str
    text: str


@dataclass
class Parsed:
    rows: list[Row] = field(default_factory=list)
    unparsed: int = 0


def parse_log(text: str) -> Parsed:
    out = Parsed()
    for line in text.split("\n"):
        if line == "":
            continue
        m = _ROW.match(line)
        if not m:
            out.unparsed += 1
            continue
        text = m.group(3) or ""
        if m.group(2) == "C":
            text = text.rstrip("\r")  # tt++ SEND OUTPUT carries the line's CR
        out.rows.append(Row(int(m.group(1)), m.group(2), text))
    return out


def server_lines(rows: list[Row]) -> list[tuple[int, str, bool]]:
    """(t_us, text, has_newline) for server text; a P row echoing the S row before it marks
    that line as newline-less instead of repeating it."""
    out: list[tuple[int, str, bool]] = []
    prev: Row | None = None
    for r in rows:
        if r.kind == "S":
            out.append((r.t_us, r.text, True))
        elif r.kind == "P":
            if prev is not None and prev.kind == "S" and prev.text == r.text and out and out[-1][2]:
                out[-1] = (out[-1][0], out[-1][1], False)
            else:
                out.append((r.t_us, r.text, False))
        prev = r
    return out


def mask_structural(text: str, counts: dict[str, int]) -> str:
    for name, pat in STRUCTURAL:
        text, n = pat.subn(MASK, text)
        if n:
            counts[name] = counts.get(name, 0) + n
    return text


# tt++ decodes the server's GBK like GB18030 (user-defined GBK areas → private-use code
# points), so GB18030 round-trips the original bytes; verified against wire.jsonl.
WIRE_CODEC = "gb18030"


def _gbk(text: str) -> tuple[bytes, int]:
    """Text → server bytes; undecodable log bytes (surrogates) become '?' and are counted."""
    bad = sum(1 for ch in text if 0xDC80 <= ord(ch) <= 0xDCFF)
    if bad:
        text = "".join("?" if 0xDC80 <= ord(ch) <= 0xDCFF else ch for ch in text)
    return text.encode(WIRE_CODEC, "replace"), bad


def is_telnet(text: str) -> bool:
    """tt++ telnet negotiation replies pass SEND OUTPUT too; they start with IAC (0xff)."""
    return text.startswith("\udcff")


def read_log(path: Path) -> str:
    return path.read_bytes().decode("utf-8", "surrogateescape")


def to_wire_rows(parsed: Parsed, request: str) -> tuple[list[dict], dict]:
    """Capture rows ({"t","dir","hex"} plus EVENT rows) and a summary."""
    summary = {"server_lines": 0, "prompts": 0, "commands": 0, "markers": 0, "masked": {},
               "unparsed": parsed.unparsed, "gbk_replaced": 0, "connects": 0, "telnet": 0}
    items: list[tuple[int, dict]] = []
    for t_us, text, newline in server_lines(parsed.rows):
        text = mask_structural(text, summary["masked"])
        data, bad = _gbk(text)
        summary["gbk_replaced"] += bad
        summary["server_lines" if newline else "prompts"] += 1
        items.append((t_us, {"dir": "S->C", "bytes": data + (b"\r\n" if newline else b"")}))
    for r in parsed.rows:
        if r.kind == "C" and is_telnet(r.text):
            summary["telnet"] += 1
        elif r.kind == "C":
            text = mask_structural(r.text, summary["masked"])
            data, bad = _gbk(text)
            summary["gbk_replaced"] += bad
            summary["commands"] += 1
            items.append((r.t_us, {"dir": "C->S", "bytes": data + b"\r\n"}))
        elif r.kind == "M":
            summary["markers"] += 1
            if r.text == "connect":
                summary["connects"] += 1
                items.append((r.t_us, {"dir": "EVENT", "event": "connect"}))
            else:
                items.append((r.t_us, {"dir": "EVENT", "event": "mark",
                                       "text": mask_structural(r.text, summary["masked"])}))
    items.sort(key=lambda it: it[0])  # stable sort: equal stamps keep their order
    rows = [{"dir": "META", "request": request, "source": "capture_log"}]
    for t_us, item in items:
        row = {"t": round(t_us / 1e6, 6)}
        row.update(item)
        rows.append(row)
    if parsed.rows:
        summary["first"] = parsed.rows[0].t_us / 1e6
        summary["last"] = parsed.rows[-1].t_us / 1e6
    return rows, summary


def import_log(log: Path, request: str, out: Path, secrets: list[str], force: bool = False) -> dict:
    from .capture import Capture
    if not NAME_RE.match(request):
        raise ValueError(f"request name must match {NAME_RE.pattern}: {request!r}")
    if out.exists() and not force:
        raise FileExistsError(f"{out} exists (use --force)")
    parsed = parse_log(read_log(log))
    rows, summary = to_wire_rows(parsed, request)
    cap = Capture(out, secrets)
    redacted = 0
    for row in rows:
        data = row.pop("bytes", None)
        if data is not None:
            clean = cap.redact(data)
            redacted += clean.count(b"<REDACTED>") - data.count(b"<REDACTED>")
            row["hex"] = clean.hex()
        cap.rows.append(row)
    summary["value_redactions"] = redacted
    cap.save()  # re-scan; deletes `out` and raises on any surviving secret
    summary["out"] = str(out)
    summary["rows"] = len(rows)
    return summary


def print_summary(s: dict) -> None:
    span = f"{s['last'] - s['first']:.1f}s" if "first" in s else "-"
    print(f"tte import-log: wrote {s['out']} ({s['rows']} rows, secret scan clean)")
    print(f"  server lines {s['server_lines']}, prompts {s['prompts']}, commands {s['commands']}, "
          f"markers {s['markers']} (connects {s['connects']}), span {span}")
    masked = ", ".join(f"{k} {v}" for k, v in sorted(s["masked"].items())) or "none"
    print(f"  redactions: by value {s['value_redactions']}; structural {masked}")
    print(f"  dropped: unparseable lines {s['unparsed']}, telnet replies {s['telnet']}; "
          f"undecodable bytes {s['gbk_replaced']}")


# ---------------------------------------------------------------- comparison (scenario assert)

def _flat(text: str) -> str:
    return clean_terminal(text).replace("\n", "").replace("\r", "").replace("�", "")


def wire_server_text(wire_rows: list[dict]) -> tuple[str, list[int]]:
    """Flattened server text of a fake-MUD wire.jsonl and, per C->S line, its text offset."""
    text, cmd_offsets, _ = _wire_text(wire_rows)
    return text, cmd_offsets


def _wire_text(wire_rows: list[dict]) -> tuple[str, list[int], list[tuple[int, list[str]]]]:
    """wire_server_text plus the connection ends: (text offset, flattened first lines of the server
    writes since the last C->S row), the lines tt++ may replay there (`_drop_eof_replays`)."""
    parts: list[str] = []
    size = 0
    cmd_offsets: list[int] = []
    ends: list[tuple[int, list[str]]] = []
    burst: list[str] = []  # first lines of the server writes since the last C->S row
    for r in wire_rows:
        if r.get("dir") == "S->C" and r.get("hex"):
            raw = _IAC_SEQ.sub(b"", bytes.fromhex(r["hex"])).decode(WIRE_CODEC, "replace")
            s = _flat(raw)
            parts.append(s)
            size += len(s)
            burst.append(_flat(raw.split("\n", 1)[0]))
        elif r.get("dir") == "C->S" and r.get("hex"):
            n = sum(1 for ln in bytes.fromhex(r["hex"]).split(b"\n")[:-1])
            cmd_offsets.extend([size] * n)
            burst = []
        elif r.get("dir") == "EVENT" and r.get("event") == "disconnect":
            ends.append((size, [b for b in burst if b]))
            burst = []
    return "".join(parts), cmd_offsets, ends


def _common(a: str, i: int, b: str, j: int) -> int:
    n = 0
    while i + n < len(a) and j + n < len(b) and a[i + n] == b[j + n]:
        n += 1
    return n


def _drop_eof_replays(log_srv: str, wire_srv: str, ends: list[tuple[int, list[str]]]) -> tuple[str, int]:
    """tt++ 2.02.61 replays the first line of its previous read when the server's close arrives in a
    later pulse than the last data (update.c:415 calls readmud on EOF with a stale buffer; task
    10-21-capture-log-eof-dup research/ttpp-eof-replay.md). The bot's triggers and the capture log
    see that line twice; the wire has it once. Patch 0003 (third_party/tintin, task
    10-21-ttpp-eof-replay) removes the replay in the harness build; production capture logs from stock
    binaries still have it. At each connection end drop at most one log line equal to the first line
    of a server write since the last command, and only where dropping it makes the log agree with the
    wire for longer. Returns (log text, lines dropped)."""
    out: list[str] = []
    li = wi = dropped = 0
    for off, firsts in ends:
        if off > len(wire_srv) or log_srv[li:li + off - wi] != wire_srv[wi:off]:
            break  # a difference before this end is not a replay: the caller reports it
        out.append(log_srv[li:li + off - wi])
        li, wi = li + off - wi, off
        keep = _common(log_srv, li, wire_srv, wi)
        for first in firsts:
            if not log_srv.startswith(first, li):
                continue
            after = _common(log_srv, li + len(first), wire_srv, wi)
            if after > keep or (li + len(first) + after == len(log_srv) and wi + after == len(wire_srv)):
                li += len(first)
                dropped += 1
                break
    out.append(log_srv[li:])
    return "".join(out), dropped


def compare_with_wire(log_text: str, wire_rows: list[dict], commands: list[str],
                      until: str | None = None) -> tuple[bool, str]:
    """AC2 rule: server text equal after stripping IAC/ANSI/line breaks (tt++ glues prompts,
    so line splits are ignored), up to and including the first `until`; sent commands equal
    to the fake MUD's prefix, and every command sent before `until` present. A line tt++ replays at
    a connection end (`_drop_eof_replays`) is tolerated once per end and named in the result."""
    parsed = parse_log(log_text)
    if parsed.unparsed:
        return False, f"{parsed.unparsed} unparseable log line(s)"
    log_srv = "".join(_flat(t) for _, t, _ in server_lines(parsed.rows))
    wire_srv, cmd_offsets, ends = _wire_text(wire_rows)
    if until:
        i = wire_srv.find(until)
        if i < 0:
            return False, f"until {until!r} not in wire text"
        wire_srv = wire_srv[:i + len(until)]
    replays = 0
    if log_srv != wire_srv:
        log_srv, replays = _drop_eof_replays(log_srv, wire_srv, ends)
    if log_srv != wire_srv:
        k = next((i for i, (a, b) in enumerate(zip(log_srv, wire_srv)) if a != b), min(len(log_srv), len(wire_srv)))
        return False, (f"server text differs at {k}: log …{log_srv[max(0, k - 30):k + 30]!r} "
                       f"vs wire …{wire_srv[max(0, k - 30):k + 30]!r} (len {len(log_srv)} vs {len(wire_srv)})")
    sent = ["<SECRET>" if r.text == "<REDACTED>" else r.text
            for r in parsed.rows if r.kind == "C" and not is_telnet(r.text)]
    if sent != commands[:len(sent)]:
        k = next((i for i, (a, b) in enumerate(zip(sent, commands)) if a != b), len(sent))
        return False, f"command {k} differs: log {sent[k:k + 3]} vs wire {commands[k:k + 3]}"
    before = sum(1 for off in cmd_offsets if off < len(wire_srv))
    if len(sent) < before:
        return False, f"log has {len(sent)} commands, {before} were sent before the stop point"
    return True, (f"{len(parsed.rows)} rows, {len(sent)} commands, {len(log_srv)} chars match"
                  + (f", {replays} tt++ EOF replay(s) tolerated" if replays else ""))


def load_wire(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
