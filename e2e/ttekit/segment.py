"""`tte segment`: one row range of a capture, readable or as scenario fragments (task
10-04-e2e-response-library R2).

The AI reads capture text only where `tte digest --where` points (parent decision D4); this module
is that window. Rows are the capture's 1-based JSONL line numbers (META included), as printed by
`digest --where`. Two outputs:

- transcript: `>> r<row> <command>`, server lines (ANSI stripped, request noise dropped), `+N.Ns`
  before server text that arrived more than PACKET PATCH (0.75 s) after the previous row, capped at
  `max_lines` with the truncation announced;
- fragments: per client command, its response as fragment files (scenario text format, bytes kept),
  one file per chunk group, a new group after every gap > 0.75 s; prints the `send = [...]` lists.

Names are substituted in both (capture character → scenario character), so own-name triggers match.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .importer import PACKET_PATCH
from .logimport import WIRE_CODEC
from .scenario import _IAC_SEQ, decode_bytes
from .util import clean_terminal

_PROMPT = re.compile(r"^(?:> ?)+")


@dataclass
class Response:
    command: str          # '' for server text before the first command of the range
    row: int              # row of the command (or of the first server row when command == '')
    t: float | None       # time of the command row
    chunks: list[tuple[str, float]] = field(default_factory=list)  # (scenario text, delay before it)


def load_rows(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()]


def parse_rows(spec: str, total: int) -> tuple[int, int]:
    """'A:B' (inclusive, 1-based), 'A:' or ':B'. Raises ValueError."""
    m = re.fullmatch(r"r?(\d*):r?(\d*)", spec.strip())
    if not m:
        raise ValueError(f"--rows must look like A:B, got {spec!r}")
    a = int(m.group(1)) if m.group(1) else 1
    b = int(m.group(2)) if m.group(2) else total
    if not 1 <= a <= b <= total:
        raise ValueError(f"--rows {spec}: need 1 <= A <= B <= {total}")
    return a, b


def parse_subs(pairs: list[str]) -> list[tuple[str, str]]:
    """['<cn>=测试员', '<id>=e2etest'] → substitutions; an ASCII id also maps its Capitalised form."""
    subs: list[tuple[str, str]] = []
    for p in pairs:
        if "=" not in p:
            raise ValueError(f"substitution must be OLD=NEW, got {p!r}")
        old, new = p.split("=", 1)
        if not old:
            raise ValueError(f"substitution with empty OLD: {p!r}")
        subs.append((old, new))
        if old.isascii() and old.capitalize() != old:
            subs.append((old.capitalize(), new.capitalize()))
    return subs


def substitute(text: str, subs: list[tuple[str, str]]) -> str:
    for old, new in subs:
        text = text.replace(old, new)
    return text


def responses(rows: list[dict], a: int, b: int, subs: list[tuple[str, str]]) -> list[Response]:
    """Command → response groups for rows a..b (1-based, inclusive)."""
    out: list[Response] = []
    prev_t: float | None = None
    for i in range(a, b + 1):
        r = rows[i - 1]
        if not r.get("hex"):
            continue
        data = bytes.fromhex(r["hex"])
        t = r.get("t")
        if r.get("dir") == "C->S":
            for ln in data.split(b"\n")[:-1] or [data]:
                cmd = ln.rstrip(b"\r").decode(WIRE_CODEC, "replace")
                out.append(Response(substitute(cmd, subs), i, t))
            prev_t = t
        elif r.get("dir") == "S->C":
            if not out:
                out.append(Response("", i, None))
            delay = 0.0
            if prev_t is not None and t is not None and t - prev_t > PACKET_PATCH:
                delay = round(t - prev_t, 2)
            text = substitute(decode_bytes(data), subs)
            cur = out[-1]
            if cur.chunks and delay == 0.0:
                cur.chunks[-1] = (cur.chunks[-1][0] + text, cur.chunks[-1][1])
            else:
                cur.chunks.append((text, delay))
            prev_t = t
    return out


_PROMPT_END = re.compile(rb"> (?:\r\n)?$")


def prompt_pieces(rows: list[dict], a: int, b: int, subs: list[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """(commands, pieces) for rows a..b: server text cut after every prompt (`> ` ending a row, the
    real server's response end; a following CRLF starts the next piece). In a command burst the
    k-th piece answers the k-th command (the server answers queued commands in order). Text after
    the last prompt is a final piece. Pieces are scenario text with names substituted."""
    commands: list[str] = []
    pieces: list[bytes] = []
    cur = b""
    for i in range(a, b + 1):
        r = rows[i - 1]
        if not r.get("hex"):
            continue
        data = bytes.fromhex(r["hex"])
        if r.get("dir") == "C->S":
            commands += [ln.rstrip(b"\r").decode(WIRE_CODEC, "replace") for ln in data.split(b"\n")[:-1] or [data]]
        elif r.get("dir") == "S->C":
            m = _PROMPT_END.search(data)
            if m:
                cut = m.start() + 2
                pieces.append(cur + data[:cut])
                cur = data[cut:]
            else:
                cur += data
    if cur.strip():
        pieces.append(cur)
    return ([substitute(c, subs) for c in commands],
            [substitute(decode_bytes(pc), subs) for pc in pieces])


def _server_lines(data: bytes, noise: list[re.Pattern], subs: list[tuple[str, str]]) -> list[str]:
    text = clean_terminal(_IAC_SEQ.sub(b"", data).decode(WIRE_CODEC, "replace"))
    out = []
    for ln in text.split("\n"):
        ln = _PROMPT.sub("", ln).rstrip()
        if ln.strip() and not any(p.search(ln) for p in noise):
            out.append(substitute(ln, subs))
    return out


def transcript(rows: list[dict], a: int, b: int, subs: list[tuple[str, str]],
               noise: list[re.Pattern], max_lines: int = 200) -> list[str]:
    lines: list[str] = []
    cut = 0
    prev_t: float | None = None

    def add(s: str):
        nonlocal cut
        if len(lines) < max_lines:
            lines.append(s)
        else:
            cut += 1

    for i in range(a, b + 1):
        r = rows[i - 1]
        t = r.get("t")
        if r.get("dir") == "EVENT":
            add(f"## r{i} event {r.get('event', '')} {r.get('text', '')}".rstrip())
            continue
        if not r.get("hex"):
            continue
        data = bytes.fromhex(r["hex"])
        if r.get("dir") == "C->S":
            for ln in data.split(b"\n")[:-1] or [data]:
                cmd = ln.rstrip(b"\r").decode(WIRE_CODEC, "replace")
                add(f">> r{i} {substitute(cmd, subs)}")
        elif r.get("dir") == "S->C":
            server = _server_lines(data, noise, subs)
            if server and prev_t is not None and t is not None and t - prev_t > PACKET_PATCH:
                add(f"+{t - prev_t:.1f}s")
            for ln in server:
                add(ln)
        if t is not None:
            prev_t = t
    if cut:
        lines.append(f"(truncated: {cut} line(s) not shown; narrow --rows or raise --max-lines)")
    return lines


def toml_send(chunks: list[tuple[str, str, float]]) -> str:
    """[(fragment ref, _, delay)] → a TOML `send = [...]` value (fragment refs as `@file` keys)."""
    items = [f"{{ file = '{ref}', delay = {delay} }}" if delay else f"'@{ref}'" for ref, _, delay in chunks]
    return "[" + ", ".join(items) + "]"


def write_fragments(resps: list[Response], out_dir: Path, prefix: str, force: bool = False) -> list[str]:
    """Writes `<prefix>_NN.txt` per chunk group; returns printable `# r<row> >> cmd` + `send = …` lines."""
    out_dir.mkdir(parents=True, exist_ok=True)
    report: list[str] = []
    n = 0
    for resp in resps:
        refs: list[tuple[str, str, float]] = []
        for text, delay in resp.chunks:
            n += 1
            name = f"{prefix}_{n:02d}.txt"
            path = out_dir / name
            if path.exists() and not force:
                raise FileExistsError(f"{path} exists (use --force)")
            path.write_text(text, encoding="utf-8")
            refs.append((name, text, delay))
        report.append(f"# r{resp.row} >> {resp.command or '(server text before the first command)'}")
        report.append(f"send = {toml_send(refs)}" if refs else "# (no response)")
    return report


def run_segment(capture: str, rows_spec: str, names: list[str], max_lines: int, out_dir: str,
                prefix: str, force: bool) -> int:
    from .digest import request_noise
    path = Path(capture)
    rows = load_rows(path)
    try:
        a, b = parse_rows(rows_spec, len(rows))
        subs = parse_subs(names)
    except ValueError as exc:
        print(f"tte segment: {exc}")
        return 2
    if out_dir:
        try:
            report = write_fragments(responses(rows, a, b, subs), Path(out_dir), prefix, force)
        except FileExistsError as exc:
            print(f"tte segment: {exc}")
            return 2
        print(f"# tte segment: {path.name} r{a}:r{b} → {out_dir}/{prefix}_NN.txt")
        print("\n".join(report))
        return 0
    print(f"# tte segment: {path.name} r{a}:r{b}")
    print("\n".join(transcript(rows, a, b, subs, request_noise([path]), max_lines)))
    return 0
