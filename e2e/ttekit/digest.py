"""`tte digest`: what a capture contains that earlier captures do not (task 10-04-e2e-capture-infra R6).

The AI reads digests instead of raw captures (parent decision D4). A capture's server text is
segmented into command → response, each response line is normalised (ANSI, request noise,
names, digits, whitespace), and only patterns absent from the `--seen` captures are printed,
grouped by command verb, within a line budget. A coverage section compares the verbs in the
capture with the verbs the bot sends (static scan of `CE {…}` / `cmd_transient {…}`).
With `where=True` each pattern ends in ` @r<row>`: the JSONL line (1-based) of the command whose
response first contained it, the start for `tte segment --rows` (this task's R1).
Movement verbs are summarised on one line unless `travel=True`: every room is new text, travel is
judged by `tte route --check`, and room text would fill the budget (parent PRD AC6/AC8).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .logimport import WIRE_CODEC
from .scenario import _IAC_SEQ
from .util import E2E_DIR, REPO_ROOT, clean_terminal

CAPTURES_DIR = E2E_DIR / "captures"
SCAN_DIRS = ("pkg", "tasks", "missions", "api")
_DIGITS = re.compile(r"\d+")
_SPACES = re.compile(r"\s+")
_PROMPT = re.compile(r"^(?:> ?)+")
_SECRET_CMDS = {"<REDACTED>", "<SECRET>"}
_DIRS = ("north", "south", "east", "west", "northeast", "northwest", "southeast", "southwest",
         "northup", "northdown", "southup", "southdown", "eastup", "eastdown", "westup", "westdown",
         "up", "down")
TRAVEL_VERBS = frozenset(_DIRS) | {"n", "s", "e", "w", "ne", "nw", "se", "sw", "nu", "nd", "su", "sd",
                                   "eu", "ed", "wu", "wd", "u", "d"}


@dataclass
class VerbStats:
    commands: int = 0
    patterns: Counter = field(default_factory=Counter)
    first: dict = field(default_factory=dict)  # pattern -> "r<row>" or "<file>:r<row>" of its first command


def _load(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def segments(rows: list[dict]) -> list[tuple[str, list[str]]]:
    """[(command, response lines)]; text before the first command belongs to '<connect>'."""
    return [(cmd, lines) for cmd, lines, _ in located_segments(rows)]


def located_segments(rows: list[dict]) -> list[tuple[str, list[str], int]]:
    """Like `segments`, plus each command's capture row: its 1-based line number in the JSONL
    (`rows` as `_load` returns them, META included). '<connect>' gets row 1."""
    out: list[tuple[str, list[str], int]] = [("<connect>", [], 1)]
    buf = b""  # bytes, decoded at flush: a GBK character may be split across two reads

    def flush():
        nonlocal buf
        text = clean_terminal(_IAC_SEQ.sub(b"", buf).decode(WIRE_CODEC, "replace"))
        out[-1][1].extend(ln for ln in text.split("\n"))
        buf = b""

    for i, r in enumerate(rows, start=1):
        if not r.get("hex"):
            continue
        data = bytes.fromhex(r["hex"])
        if r.get("dir") == "S->C":
            buf += data
        elif r.get("dir") == "C->S":
            flush()
            for ln in data.split(b"\n")[:-1] or [data]:
                cmd = ln.rstrip(b"\r").decode(WIRE_CODEC, "replace")
                out.append((cmd, [], i))
    flush()
    return out


def verb_of(command: str) -> str:
    if command in _SECRET_CMDS or command == "<connect>":
        return command
    tokens = command.split()
    return tokens[0] if tokens else "<empty>"


def normalise(line: str, noise: list[re.Pattern], names: list[str]) -> str | None:
    line = _PROMPT.sub("", line.strip())
    if not line or any(p.search(line) for p in noise):
        return None
    for n in names:
        line = line.replace(n, "<ME>")
    return _SPACES.sub(" ", _DIGITS.sub("<N>", line)).strip() or None


def collect(paths: list[Path], noise: list[re.Pattern], names: list[str]) -> dict[str, VerbStats]:
    stats: dict[str, VerbStats] = {}
    for p in paths:
        prefix = f"{p.name}:" if len(paths) > 1 else ""
        for cmd, lines, row in located_segments(_load(p)):
            v = stats.setdefault(verb_of(cmd), VerbStats())
            v.commands += 1
            for ln in lines:
                pat = normalise(ln, noise, names)
                if pat is not None:
                    v.patterns[pat] += 1
                    v.first.setdefault(pat, f"{prefix}r{row}")
    return stats


def bot_verbs(root: Path = REPO_ROOT) -> set[str]:
    """First tokens of every command inside `CE {…}` / `cmd_transient {…}` calls (braces matched).

    Skips the alias definitions themselves, tt++ commands (`#LOCAL …`) and capitalised tokens
    (bot aliases such as `Warn`); keeps repeat prefixes' commands (`#3 w`, `#$n get x`)."""
    verbs: set[str] = set()
    for d in SCAN_DIRS:
        for f in sorted((root / d).rglob("*.tin")):
            text = f.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"(?<![{\w])(?:CE|cmd_transient) \{", text):
                if re.search(r"#ALIAS\s+\{?$", text[max(0, m.start() - 12):m.start()]):
                    continue
                depth, i = 1, m.end()
                while i < len(text) and depth:
                    depth += {"{": 1, "}": -1}.get(text[i], 0)
                    i += 1
                for cmd in re.split(r"[;\n]", text[m.end():i - 1]):
                    tokens = cmd.split()
                    if tokens and re.fullmatch(r"#(?:\d+|\$\S+)", tokens[0]):  # `#3 w`, `#$n get x`
                        tokens = tokens[1:]
                    if tokens and re.fullmatch(r"[a-z][A-Za-z_-]*", tokens[0]):
                        verbs.add(tokens[0])
    return verbs


def default_seen(inputs: list[Path]) -> list[Path]:
    skip = {p.resolve() for p in inputs}
    return [p for p in sorted(CAPTURES_DIR.glob("*.jsonl")) if p.resolve() not in skip]


def request_noise(paths: list[Path]) -> list[re.Pattern]:
    noise: list[re.Pattern] = []
    for p in paths:
        meta = next((r for r in _load(p) if r.get("dir") == "META"), None)
        if meta and meta.get("request"):
            from .request import RequestError, load  # adapter module: only a capture recorded from a request names one
            try:
                noise += load(meta["request"]).noise
            except RequestError:
                pass
    return noise


def render(inputs: list[Path], seen: list[Path], names: list[str], max_lines: int = 400,
           travel: bool = False, where: bool = False) -> list[str]:
    noise = request_noise(inputs)
    cur = collect(inputs, noise, names)
    old = collect(seen, noise, names) if seen else {}
    old_patterns = {pat for v in old.values() for pat in v.patterns}

    blocks: list[tuple[int, str, list[str]]] = []
    total_new = 0
    moves: list[tuple[str, int]] = []
    for verb, v in cur.items():
        new = [(pat, n) for pat, n in v.patterns.items() if pat not in old_patterns]
        total_new += len(new)
        if not travel and verb in TRAVEL_VERBS:
            moves.append((verb, len(new)))
            continue
        if not new:
            continue
        head = f"### `{verb}` — {v.commands} command(s), {len(new)} new of {len(v.patterns)} pattern(s)"
        blocks.append((len(new), head, [f"- {n}× {pat}" + (f" @{v.first[pat]}" if where else "")
                                         for pat, n in new]))
    blocks.sort(key=lambda b: (-b[0], b[1]))

    sent = {verb for verb in cur if verb not in ("<connect>", "<empty>") and verb not in _SECRET_CMDS}
    bot = bot_verbs()
    covered = sorted(bot & sent)
    missing = sorted(bot - sent)
    lines = [
        f"# tte digest: {', '.join(p.name for p in inputs)}",
        f"- seen captures: {len(seen)}; verbs: {len(cur)}; new patterns: {total_new}",
        f"- bot verb coverage: {len(covered)}/{len(bot)} sent in this capture: {', '.join(covered) or '-'}",
        f"- not sent here: {', '.join(missing)}",
    ]
    if moves:
        moves.sort(key=lambda m: (-m[1], m[0]))
        lines.append(f"- travel verbs not detailed (--travel shows them; judged by tte route --check): "
                     f"{sum(n for _, n in moves)} new pattern(s): " + ", ".join(f"{v} {n}" for v, n in moves))
    lines.append("")
    cut = 0
    for _, head, body in blocks:
        room = max_lines - len(lines) - 2
        if room <= 1:
            cut += len(body)
            continue
        lines.append(head)
        lines.extend(body[:room - 1])
        cut += max(0, len(body) - (room - 1))
    if cut:
        lines.append("")
        lines.append(f"(truncated: {cut} new pattern line(s) not shown; raise --max-lines or digest fewer captures)")
    return lines


def run_digest(captures: list[str], seen: list[str] | None, names: list[str], max_lines: int,
               out: str = "", travel: bool = False, where: bool = False) -> int:
    inputs = [Path(c) for c in captures]
    seen_paths = [Path(s) for s in seen] if seen is not None else default_seen(inputs)
    text = "\n".join(render(inputs, seen_paths, names, max_lines, travel, where)) + "\n"
    if out:
        Path(out).write_text(text, encoding="utf-8")
        print(f"tte digest: wrote {out}")
    else:
        print(text, end="")
    return 0
