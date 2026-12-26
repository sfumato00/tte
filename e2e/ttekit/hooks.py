"""Hook registry: declared fan-out leaves, generated leaf blocks of pkg/hooks/hooks.tin (task 10-23-fh-hook-registry).

A fan-out is a top-level `#EVENT {VARIABLE UPDATED <source>}` of pkg/hooks/hooks.tin (`<source>` an `Events[...]` or
`Exception[...]` variable) whose body writes `Hooks[...]` leaves. A module that subscribes a leaf declares it in its
own file, next to its `#EVENT`, with an inert comment line:

    #NOP {hook-leaf <source> <key> <order>[ first][ last][ after:<ref>,...][ before:<ref>,...][ -- <reason>]};

and the line directly above each fan-out `#EVENT` in hooks.tin is its marker:

    #NOP {hook-fanout <source> <value>};

`e2e/tte hooks` writes the one contiguous `#VARIABLE Hooks[...]` block of every marked body: the declared keys of the
source sorted by order, each written with the marker's value. Guards, `#SWITCH` / `#CASE` and comments stay
hand-written. Constraints (`first` / `last` / `after:` / `before:`) are assertions on the orders, never a sort; each
needs a reason. Framework keys (bare keys, `[task]` slots, dynamic owner leaves, public leaves) are declared in
hooks.tin itself. Guide: docs/e2e-testing.md, "Hook registry".

Fan-out files: pkg/hooks/hooks.tin (required, the engine's) and every other pkg/hooks/*.tin, in name order (a game
adapter's own sources, task 10-09-oss-c1-decouple S5). A source has one fan-out across all of them; framework keys
may be declared in any of them. A constraint ref ending in `?` (`after:travel?`) is optional: it asserts the order
when that key is declared and is skipped when it is not (a tree without the module that subscribes it).

Before the first marker exists the file is in extract mode: every body's writes are read in text order (the golden
tool, `--extract`). `tte unit` calls `write_fixture` when `hook_registry` is selected: the generator verdict
(errors, stale blocks) and one runtime row per fan-out for tests/hook_registry.test.tin.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path

from .actions import read_tin, scan_definitions, tt_escape

HOOKS_REL = "pkg/hooks/hooks.tin"
FANOUT_DIR = "pkg/hooks"
SCAN_DIRS = ("pkg", "core", "tasks", "missions", "plans", "api")
SCAN_FILES = ("main.tin", "config.tin")
FIXTURE_REL = "tests/generated/hook_registry.fixture.tin"
ORDER_MAX = 9999
DECL_SYNTAX = "hook-leaf <source> <key> <order> [first] [last] [after:<ref>,..] [before:<ref>,..] [-- <reason>]"
FIX_STALE = "declare hook-leaf in the subscriber's file and run e2e/tte hooks (never edit the block)"

# Hand-written prologues that gate a body: the runtime rows trigger these values (fire, then fire nothing).
GUARDED = {
    "Events[INITIATION][COMPLETE]": (("1", True), ("0", False)),
    "Events[PROCESSING][MODE]": (("INVENTORY", True), ("OTHER", False)),
}

_SOURCE_RE = re.compile(r"^VARIABLE UPDATED ((?:Events|Exception)\[.*\])$")
# The *_ANY detectors are loose (tt++ commands are case-insensitive and abbreviable: `#nop`, `#NOP { hook-leaf`,
# `#var`), the *_RE parsers canonical: a detected line that is not canonical is an error, never silently skipped
# (a skipped declaration publishes no leaf; a skipped write is an undeclared leaf the stale check cannot see).
_MARKER_ANY = re.compile(r"^[ \t]*#[a-z]+[ \t]*\{[ \t]*hook-fanout\b", re.IGNORECASE)
_MARKER_RE = re.compile(r"^[ \t]*#NOP[ \t]+\{hook-fanout[ \t]+(\S+)[ \t]+(.+)\};[ \t]*$")
_DECL_ANY = re.compile(r"^[ \t]*#[a-z]+[ \t]*\{[ \t]*hook-leaf\b", re.IGNORECASE)
_DECL_RE = re.compile(r"^[ \t]*#NOP[ \t]+\{hook-leaf[ \t]+(.*)\};[ \t]*$")
_WRITE_ANY = re.compile(r"^[ \t]*#v[a-z]*[ \t]+\{?[ \t]*Hooks\[", re.IGNORECASE)
_WRITE_RE = re.compile(r"^([ \t]*)#VARIABLE[ \t]+(\{Hooks\[[^{}]*\]\}|Hooks\[\S*\])[ \t]+(.*?);[ \t]*$")
_CLOSE_RE = re.compile(r"^[ \t]*\};?[ \t]*$")
_STMT_RE = re.compile(r"^[ \t]*#[A-Za-z]")
_VALUE_REF_RE = re.compile(r"^\{?\$((?:Events|Exception)(?:\[[^\[\]{}$]*\])+)\}?$")


class HookError(Exception):
    pass


@dataclass
class Write:
    key: str
    value: str
    line: int  # 1-based line in its fan-out file
    indent: str


@dataclass
class Marker:
    source: str
    value: str
    line: int


@dataclass
class Fanout:
    source: str
    line: int  # the #EVENT line
    file: str  # the fan-out file (repo-relative)
    first: int  # first body line (1-based)
    last: int  # last body line
    writes: list[Write] = field(default_factory=list)
    runs: list[tuple[int, int]] = field(default_factory=list)  # contiguous write blocks (first, last line)
    marker: Marker | None = None
    statements: int = 0


@dataclass
class Decl:
    source: str
    key: str
    order: int
    file: str
    line: int
    first: bool = False
    last: bool = False
    after: list[str] = field(default_factory=list)
    before: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def site(self) -> str:
        return f"{self.file}:{self.line}"

    def constraints(self) -> str:
        out = (["first"] if self.first else []) + (["last"] if self.last else [])
        out += [f"after:{','.join(self.after)}"] if self.after else []
        out += [f"before:{','.join(self.before)}"] if self.before else []
        return " ".join(out)


@dataclass
class Registry:
    texts: dict[str, list[str]]  # fan-out file -> its lines, without line ends (HOOKS_REL first)
    fanouts: dict[str, Fanout] = field(default_factory=dict)  # file order
    decls: dict[str, list[Decl]] = field(default_factory=dict)  # source -> declarations, scan order
    errors: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    files: int = 0
    marked: bool = False
    new_texts: dict[str, list[str]] = field(default_factory=dict)

    @property
    def lines(self) -> list[str]:
        return self.texts.get(HOOKS_REL, [])

    @property
    def new_lines(self) -> list[str]:
        return self.new_texts.get(HOOKS_REL, self.lines)

    @property
    def problems(self) -> list[str]:
        """Validation errors, then one message per stale block (the fixture verdict, `--check`)."""
        return self.errors + [f"{self.fanouts[s].file} block of {s} differs from the declarations: {FIX_STALE}"
                              for s in self.stale]

    @property
    def mode(self) -> str:
        return "declared" if self.marked else "extract"

    def ordered(self, source: str) -> list[tuple[str, str]]:
        """(key, value) of a fan-out in dispatch order: declarations by order, or the body's writes."""
        fo = self.fanouts[source]
        if not self.marked:
            return [(w.key, w.value) for w in fo.writes]
        value = fo.marker.value if fo.marker else ""
        return [(d.key, value) for d in sorted(self.decls.get(source, []), key=lambda d: d.order)]


def scan_files(root: Path) -> list[Path]:
    out = []
    for d in SCAN_DIRS:
        base = root / d
        if base.is_dir():
            out += sorted(base.rglob("*.tin"))
    out += [root / f for f in SCAN_FILES if (root / f).is_file()]
    return out


def fanout_files(root: Path) -> list[str]:
    """HOOKS_REL, then every other FANOUT_DIR/*.tin in name order (repo-relative)."""
    others = sorted(p.relative_to(root).as_posix() for p in (root / FANOUT_DIR).glob("*.tin")
                    if p.relative_to(root).as_posix() != HOOKS_REL)
    return [HOOKS_REL] + others


def last_segment(key: str) -> str:
    """`Hooks[A][B][c]` -> `c`; brackets inside a dynamic segment stay (`$X[y][OWNER]`)."""
    if not key.endswith("]"):
        return key
    depth = 0
    for i in range(len(key) - 1, -1, -1):
        if key[i] == "]":
            depth += 1
        elif key[i] == "[":
            depth -= 1
            if depth == 0:
                return key[i + 1:-1]
    return key


def _balanced(text: str) -> bool:
    depth = 0
    for c in text:
        depth += (c == "{") - (c == "}")
        if depth < 0:
            return False
    return depth == 0


# ---------------------------------------------------------------- hooks.tin

def parse_hooks(text: str, reg: Registry, rel: str = HOOKS_REL) -> None:
    """One fan-out file; call check_marked once every file is parsed."""
    lines = text.split("\n")
    reg.texts[rel] = lines
    starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos)

    reg.marked = reg.marked or any(_MARKER_ANY.match(ln) for ln in lines)
    used_markers: set[int] = set()
    for d in scan_definitions(text, rel, ("EVENT",)):
        m = _SOURCE_RE.match(d.name.strip())
        if d.nested or not m:
            continue
        source = m.group(1)
        if source in reg.fanouts:
            first = reg.fanouts[source]
            where = f"line {first.line}" if first.file == rel else f"{first.file}:{first.line}"
            reg.errors.append(f"{rel}:{d.line}: fan-out #EVENT {source} defined twice "
                              f"(first at {where}): one #EVENT per source")
            continue
        if d.body is None:
            reg.errors.append(f"{rel}:{d.line}: fan-out #EVENT {source} has no braced body")
            continue
        open_line, close_line = line_of(d.body[0]), line_of(d.body[1])
        head = text[d.body[0]:starts[open_line]] if open_line < len(starts) else text[d.body[0]:]
        tail = text[starts[close_line - 1]:d.body[1]]
        if close_line <= open_line or head.strip() or tail.strip():
            reg.errors.append(f"{rel}:{d.line}: fan-out #EVENT {source}: write the body on its own lines")
            continue
        first, last = open_line + 1, close_line - 1
        fo = Fanout(source, d.line, rel, first, last)
        for n in range(first, last + 1):
            ln = lines[n - 1]
            if _STMT_RE.match(ln):
                fo.statements += 1
            if not _WRITE_ANY.match(ln):
                continue
            w = _WRITE_RE.match(ln)
            if not w:
                reg.errors.append(f"{rel}:{n}: {source}: a leaf write is one '#VARIABLE <key> <value>;' line")
                continue
            key = w.group(2)[1:-1] if w.group(2).startswith("{") else w.group(2)
            fo.writes.append(Write(key, w.group(3), n, w.group(1)))
            if fo.runs and fo.runs[-1][1] == n - 1:
                fo.runs[-1] = (fo.runs[-1][0], n)
            else:
                fo.runs.append((n, n))
        above = d.line - 1
        if above >= 1 and _MARKER_ANY.match(lines[above - 1]):
            used_markers.add(above)
            mk = _MARKER_RE.match(lines[above - 1])
            if not mk:
                reg.errors.append(f"{rel}:{above}: marker syntax: #NOP {{hook-fanout <source> <value>}};")
            elif mk.group(1) != source:
                reg.errors.append(f"{rel}:{above}: hook-fanout {mk.group(1)} sits above the fan-out #EVENT "
                                  f"{source}: the marker names the #EVENT directly below it")
            else:
                fo.marker = Marker(source, mk.group(2).strip(), above)
        reg.fanouts[source] = fo

    for n, ln in enumerate(lines, start=1):
        if _MARKER_ANY.match(ln) and n not in used_markers:
            reg.errors.append(f"{rel}:{n}: hook-fanout marker is not directly above a fan-out #EVENT")


def check_marked(reg: Registry) -> None:
    """Declared mode: every fan-out of every file has its marker and a well-formed body."""
    if not reg.marked:
        return
    for fo in reg.fanouts.values():
        if fo.marker is None:
            reg.errors.append(f"{fo.file}:{fo.line}: fan-out #EVENT {fo.source} has no hook-fanout marker on the "
                              f"line above (#NOP {{hook-fanout {fo.source} <value>}};)")
            continue
        _check_body(reg, fo)


def _check_body(reg: Registry, fo: Fanout) -> None:
    lines = reg.texts[fo.file]
    if len(fo.runs) > 1:
        where = ", ".join(f"{a}-{b}" for a, b in fo.runs)
        reg.errors.append(f"{fo.file}:{fo.line}: {fo.source}: the leaf writes form {len(fo.runs)} blocks "
                          f"(lines {where}): one contiguous block, comments above the marker")
        return
    for n in range(fo.first, fo.last + 1):
        ln = lines[n - 1]
        if not ln.strip():
            reg.errors.append(f"{fo.file}:{n}: {fo.source}: blank line in the fan-out body")
        elif re.match(r"^[ \t]*#NOP\b", ln):
            reg.errors.append(f"{fo.file}:{n}: {fo.source}: #NOP in the fan-out body runs on every dispatch: "
                              "move it above the marker")
    if fo.runs:
        for n in range(fo.runs[0][1] + 1, fo.last + 1):
            if not _CLOSE_RE.match(lines[n - 1]):
                reg.errors.append(f"{fo.file}:{n}: {fo.source}: only closing braces may follow the leaf block")
                break


# ---------------------------------------------------------------- declarations

def parse_decl(text: str, file: str, line: int) -> Decl:
    """One `#NOP {hook-leaf ...};` line; raises HookError with the syntax."""
    m = _DECL_RE.match(text)
    if not m:
        raise HookError(f"{file}:{line}: malformed: #NOP {{{DECL_SYNTAX}}};")
    inner = m.group(1)
    reason = ""
    head = inner
    if " --" in inner:
        head, _, reason = inner.partition(" --")
        reason = reason.strip()
        if not reason:
            raise HookError(f"{file}:{line}: '--' without a reason")
    tokens = head.split()
    if len(tokens) < 3:
        raise HookError(f"{file}:{line}: malformed: #NOP {{{DECL_SYNTAX}}};")
    source, key, order = tokens[0], tokens[1], tokens[2]
    if not re.match(r"^(?:Events|Exception)\[.+\]$", source):
        raise HookError(f"{file}:{line}: source {source!r} is not an Events[...] / Exception[...] variable")
    if not re.match(r"^Hooks\[.+\]$", key):
        raise HookError(f"{file}:{line}: key {key!r} is not a Hooks[...] key")
    if not order.isdigit() or not 1 <= int(order) <= ORDER_MAX:
        raise HookError(f"{file}:{line}: order {order!r}: an integer 1-{ORDER_MAX}")
    d = Decl(source, key, int(order), file, line, reason=reason)
    for tok in tokens[3:]:
        if tok == "first":
            d.first = True
        elif tok == "last":
            d.last = True
        elif tok.startswith(("after:", "before:")):
            kind, _, refs = tok.partition(":")
            items = [r for r in refs.split(",") if r]
            if not items:
                raise HookError(f"{file}:{line}: {kind}: needs at least one ref")
            getattr(d, kind).extend(items)
        else:
            raise HookError(f"{file}:{line}: unknown word {tok!r}: #NOP {{{DECL_SYNTAX}}};")
    if (d.first or d.last or d.after or d.before) and not d.reason:
        raise HookError(f"{key} at {file}:{line}: a constraint needs '-- <reason>'")
    if ";" in d.reason or not _balanced(d.reason):
        raise HookError(f"{key} at {file}:{line}: the reason may hold no ';' and only balanced braces")
    if not _balanced(inner):
        raise HookError(f"{file}:{line}: unbalanced braces")
    return d


def _subscribes(text: str, key: str) -> bool:
    return re.search(r"#EVENT\s+\{\s*VARIABLE UPDATED " + re.escape(key) + r"\s*\}", text) is not None


def _line_depths(lines: list[str]) -> list[int]:
    """Brace depth at the start of each line (backslash-escaped characters skipped, as lint.pl depth())."""
    out, d = [], 0
    for ln in lines:
        out.append(d)
        i = 0
        while i < len(ln):
            if ln[i] == "\\":
                i += 2
                continue
            d += (ln[i] == "{") - (ln[i] == "}")
            i += 1
    return out


def collect_decls(root: Path, reg: Registry, texts: dict[str, str]) -> None:
    for rel, text in texts.items():
        lines = text.split("\n")
        depths = None
        for n, ln in enumerate(lines, start=1):
            if not _DECL_ANY.match(ln):
                continue
            depths = depths or _line_depths(lines)
            if depths[n - 1] != 0:
                reg.errors.append(f"{rel}:{n}: hook-leaf inside a body runs on every call: write it at top level, "
                                  "above the definition that holds the subscriber")
                continue
            try:
                d = parse_decl(ln, rel, n)
            except HookError as exc:
                reg.errors.append(str(exc))
                continue
            if rel not in reg.texts and not _subscribes(text, d.key):
                reg.errors.append(f"{d.key} declared at {d.site}, which has no #EVENT {{VARIABLE UPDATED {d.key}}}: "
                                  f"declare it next to its subscriber (framework keys: {FANOUT_DIR}/)")
            reg.decls.setdefault(d.source, []).append(d)


# ---------------------------------------------------------------- validation and rendering

def _resolve(reg: Registry, source: str, decls: list[Decl], ref: str, who: Decl) -> Decl | None:
    optional = ref.endswith("?")
    ref = ref[:-1] if optional else ref
    if ref.startswith("Hooks["):
        hits = [d for d in decls if d.key == ref]
    else:
        hits = [d for d in decls if last_segment(d.key) == ref]
    hits = [d for d in hits if d is not who]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        if optional:
            return None
        reg.errors.append(f"{source}: {who.key} at {who.site}: ref {ref!r} names no other key of the source")
    else:
        reg.errors.append(f"{source}: ref {ref} matches {', '.join(d.key for d in hits)}: use the full key")
    return None


def validate(reg: Registry) -> None:
    for source, decls in reg.decls.items():
        if source not in reg.fanouts or reg.fanouts[source].marker is None:
            for d in decls:
                reg.errors.append(f"hook-leaf {d.key} at {d.site}: no hook-fanout {source} in {FANOUT_DIR}/")
    for source, fo in reg.fanouts.items():
        if fo.marker is None:
            continue
        decls = reg.decls.get(source, [])
        if not decls:
            reg.errors.append(f"{source}: no hook-leaf (declare its keys, or remove the fan-out)")
            continue
        seen: dict[str, Decl] = {}
        orders: dict[int, Decl] = {}
        for d in decls:
            if d.key in seen:
                reg.errors.append(f"{d.key} declared twice: {seen[d.key].site}, {d.site}")
            seen.setdefault(d.key, d)
            if d.order in orders and orders[d.order].key != d.key:
                reg.errors.append(f"{source}: order {d.order} used by {orders[d.order].key}, {d.key}")
            orders.setdefault(d.order, d)
        for flag in ("first", "last"):
            claim = [d for d in decls if getattr(d, flag)]
            if len(claim) > 1:
                reg.errors.append(f"{source}: {flag} claimed by {', '.join(d.key for d in claim)}")
        for d in decls:
            after = [r for r in (_resolve(reg, source, decls, x, d) for x in d.after) if r]
            before = [r for r in (_resolve(reg, source, decls, x, d) for x in d.before) if r]
            for r in after:
                if not d.order > r.order:
                    reg.errors.append(f"{source}: {d.key} ({d.order}) must be after {r.key} ({r.order}): {d.reason}")
            for r in before:
                if not d.order < r.order:
                    reg.errors.append(f"{source}: {d.key} ({d.order}) must be before {r.key} ({r.order}): {d.reason}")
            if d.first:
                for o in decls:
                    if o is not d and o not in after and not d.order < o.order:
                        reg.errors.append(f"{source}: {d.key} ({d.order}) must be first, {o.key} ({o.order}) "
                                          f"comes before it: {d.reason}")
            if d.last:
                for o in decls:
                    if o is not d and o not in before and not d.order > o.order:
                        reg.errors.append(f"{source}: {d.key} ({d.order}) must be last, {o.key} ({o.order}) "
                                          f"comes after it: {d.reason}")


def render(reg: Registry) -> dict[str, list[str]]:
    """Every fan-out file with its marked blocks regenerated; records stale sources in fan-out order."""
    outs = {rel: list(lines) for rel, lines in reg.texts.items()}
    # bottom-up per file, so earlier line numbers stay valid
    for fo in sorted(reg.fanouts.values(), key=lambda f: (f.file, f.line), reverse=True):
        out = outs[fo.file]
        if fo.marker is None or len(fo.runs) > 1:
            continue
        indent = fo.writes[0].indent if fo.writes else "    "
        new = [f"{indent}#VARIABLE {k} {v};" for k, v in reg.ordered(fo.source)]
        if fo.runs:
            a, b = fo.runs[0]
        else:  # an empty body: the block goes before the closing brace
            a, b = fo.last + 1, fo.last
        if out[a - 1:b] != new:
            reg.stale.append(fo.source)
            out[a - 1:b] = new
    order = list(reg.fanouts)
    reg.stale.sort(key=order.index)
    return outs


def build(root: Path) -> Registry:
    root = Path(root)
    path = root / HOOKS_REL
    if not path.is_file():
        raise HookError(f"{HOOKS_REL} not found under {root}")
    reg = Registry({})
    for rel in fanout_files(root):
        parse_hooks(read_tin(root / rel), reg, rel)
    check_marked(reg)
    files = scan_files(root)
    reg.files = len(files)
    texts = {p.relative_to(root).as_posix(): read_tin(p) for p in files}
    collect_decls(root, reg, texts)
    if reg.marked:
        validate(reg)
    elif reg.decls:
        for decls in reg.decls.values():
            for d in decls:
                reg.errors.append(f"hook-leaf {d.key} at {d.site}: no hook-fanout {d.source} in {FANOUT_DIR}/")
    reg.new_texts = render(reg) if reg.marked and not reg.errors else {r: list(ls) for r, ls in reg.texts.items()}
    return reg


# ---------------------------------------------------------------- golden / extract / show

def read_golden(path: Path) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for n, ln in enumerate(Path(path).read_text(encoding="utf-8").split("\n"), start=1):
        if not ln.strip() or ln.startswith("#"):
            continue
        cols = ln.split("\t")
        if len(cols) < 4:
            raise HookError(f"{path}:{n}: expected source, idx, key, value[, line]")
        out.setdefault(cols[0], []).append((cols[2], cols[3]))
    return out


def compare_golden(reg: Registry, golden: dict[str, list[tuple[str, str]]]) -> list[str]:
    diffs = []
    for source in golden:
        if source not in reg.fanouts:
            diffs.append(f"{source}: in the golden, not a fan-out of {FANOUT_DIR}/")
    for source in reg.fanouts:
        if source not in golden:
            diffs.append(f"{source}: fan-out not in the golden")
            continue
        got, want = reg.ordered(source), golden[source]
        for i in range(max(len(got), len(want))):
            g = got[i] if i < len(got) else ("<none>", "")
            w = want[i] if i < len(want) else ("<none>", "")
            if g != w:
                diffs.append(f"{source} #{i + 1}: golden {w[0]} {w[1]}, now {g[0]} {g[1]}")
                break
    return diffs


def extract_rows(reg: Registry) -> list[str]:
    rows = ["# source\tidx\tkey\tvalue\tline"]
    for fo in reg.fanouts.values():
        for i, w in enumerate(fo.writes, start=1):
            rows.append(f"{fo.source}\t{i}\t{w.key}\t{w.value}\t{w.line}")
    return rows


def show(reg: Registry, source: str) -> list[str]:
    sources = list(reg.fanouts) if source in ("all", "*") else [source]
    out = []
    for s in sources:
        fo = reg.fanouts.get(s)
        if fo is None:
            out.append(f"{s}: not a fan-out of {FANOUT_DIR}/")
            continue
        value = fo.marker.value if fo.marker else "(extract mode)"
        out.append(f"{s}  value={value}  #EVENT {fo.file}:{fo.line}  statements={fo.statements}  "
                   f"keys={len(reg.ordered(s))}")
        if reg.marked:
            for d in sorted(reg.decls.get(s, []), key=lambda d: d.order):
                extra = "  ".join(x for x in (d.constraints(), f"-- {d.reason}" if d.reason else "") if x)
                out.append(f"  {d.order:>5}  {d.key}  {d.site}" + (f"  {extra}" if extra else ""))
        else:
            for i, w in enumerate(fo.writes, start=1):
                out.append(f"  {i:>5}  {w.key}  {fo.file}:{w.line}")
    return out


# ---------------------------------------------------------------- runtime fixture (tests/hook_registry.test.tin)

@dataclass
class Row:
    source: str
    prep: list[str]
    trigger: str
    expect: str  # |key=value|key=value ... in dispatch order
    keys: list[str]  # resolved keys (recorders)


def _rows_of(reg: Registry, source: str) -> list[Row]:
    ordered = reg.ordered(source)
    dynamic = any("$" in k for k, _ in ordered)
    refs_source = any(f"${source}" in k for k, _ in ordered)
    trig = "hr1" if refs_source else "7"
    prep: list[str] = []
    trigger_value = trig
    expect_parts, keys = [], []
    for key, value in ordered:
        rkey = key.replace(f"${source}", trig) if dynamic else key
        if "$" in rkey:
            seg = last_segment(rkey)
            if not seg.startswith("$"):
                raise HookError(f"{source}: dynamic key {key}: only the last segment may be dynamic")
            stmt = f"#VARIABLE {{{seg[1:]}}} {{hr_owner}};"
            if stmt not in prep:
                prep.append(stmt)
            rkey = rkey[:len(rkey) - len(seg) - 2] + "[hr_owner]"
        m = _VALUE_REF_RE.match(value)
        if m is None:
            got = value[1:-1] if value.startswith("{") and value.endswith("}") else value
        elif m.group(1) == source:
            got = trig
        elif m.group(1).startswith(source + "["):
            child = m.group(1)[len(source):]
            if not re.match(r"^\[[^\[\]]+\]$", child):
                raise HookError(f"{source}: value {value}: only a direct child of the source is supported")
            trigger_value = "{{" + child[1:-1] + "}{seq7}}"
            got = "seq7"
        else:
            stmt = f"#VARIABLE {{{m.group(1)}}} {{seq7}};"
            if stmt not in prep:
                prep.append(stmt)
            got = "seq7"
        expect_parts.append(f"|{rkey}={got}")
        keys.append(rkey)
    if source in GUARDED:
        return [Row(source, prep, f"#VARIABLE {{{source}}} {{{v}}};", "".join(expect_parts) if fires else "", keys)
                for v, fires in GUARDED[source]]
    tv = trigger_value if trigger_value.startswith("{") else "{" + trigger_value + "}"
    return [Row(source, prep, f"#VARIABLE {{{source}}} {tv};", "".join(expect_parts), keys)]


def _var(name: str, value) -> str:
    return f"#VARIABLE {{{name}}} {{{tt_escape(str(value))}}};"


def render_fixture(reg: Registry) -> list[str]:
    ok = not reg.problems
    lines = [_var("HR[ok]", 1 if ok else 0), _var("HR[error]", " | ".join(reg.problems)),
             _var("HR[stale]", len(reg.stale)), _var("HR[mode]", reg.mode),
             _var("HR[fanouts]", len(reg.fanouts)), _var("HR[keys]", sum(len(reg.ordered(s)) for s in reg.fanouts)),
             _var("HR[files]", reg.files)]
    rows: list[Row] = []
    if ok:
        for source in reg.fanouts:
            rows += _rows_of(reg, source)
    lines.append(_var("HR[n]", len(rows)))
    recorders: list[str] = []
    body = []
    for i, r in enumerate(rows, start=1):
        lines.append(_var(f"HR[row][{i}][source]", r.source))
        lines.append(_var(f"HR[row][{i}][trigger]", r.trigger))
        lines.append(_var(f"HR[row][{i}][expect]", r.expect))
        for k in r.keys:
            if k not in recorders:
                recorders.append(k)
        body += [f"    {p}" for p in r.prep]
        body += [f"    _hr_begin {{{i}}};", f"    {r.trigger}", f"    _hr_end {{{i}}};"]
    lines.append(_var("HR[recorders]", len(recorders)))
    lines += [f"#EVENT {{VARIABLE UPDATED {k}}} {{_hr_hit {{{k}}} {{%1}}}};" for k in recorders]
    lines += ["#ALIAS {_hr_rows} {"] + body + ["};"]
    return lines


def write_fixture(root: Path) -> Path:
    """Write the fixture into a sandbox tree. Never raises for generator problems: an error becomes a fixture that
    makes hook_registry FAIL with the error text."""
    root = Path(root)
    head = ["#NOP {Generated by e2e/ttekit/hooks.py for tests/hook_registry.test.tin. Do not edit or commit.};"]
    try:
        body = render_fixture(build(root))
    except Exception as exc:  # noqa: BLE001 - any failure must reach the test, not break tte unit
        body = [_var("HR[ok]", 0), _var("HR[error]", f"hook registry generator: {type(exc).__name__}: {exc}"),
                _var("HR[n]", 0)]
    fixture = root / FIXTURE_REL
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_bytes(("\n".join(head + body) + "\n").encode("utf-8", "surrogateescape"))
    return fixture


# ---------------------------------------------------------------- CLI (e2e/tte hooks)

def run_hooks(root: Path, check: bool = False, golden: str | None = None, show_source: str | None = None,
              extract: str | None = None) -> int:
    root = Path(root)
    if extract is not None:
        rel = extract or HOOKS_REL
        if rel != HOOKS_REL:
            # any file: parse it as if it were hooks.tin (fan-out bodies, write order)
            reg = Registry({})
            parse_hooks(read_tin(root / rel), reg, rel)
        else:
            reg = build(root)
        print("\n".join(extract_rows(reg)))
        return 0
    reg = build(root)
    if show_source is not None:
        print("\n".join(show(reg, show_source)))
        return 0
    code = 0
    if golden is not None:
        diffs = compare_golden(reg, read_golden(Path(golden)))
        for d in diffs:
            print(f"tte hooks --golden: {d}")
        keys = sum(len(reg.ordered(s)) for s in reg.fanouts)
        print(f"tte hooks --golden: {len(diffs)} difference(s); fanouts={len(reg.fanouts)} keys={keys} "
              f"mode={reg.mode}")
        code = 1 if diffs else 0
    for e in reg.errors:
        print(f"tte hooks: {e}")
    if reg.errors:
        print(f"tte hooks: {len(reg.errors)} error(s); {FANOUT_DIR}/ untouched")
        return 1
    if check:
        for e in reg.problems[len(reg.errors):]:
            print(f"tte hooks --check: {e}")
        if reg.stale:
            print(f"tte hooks --check: {len(reg.stale)} stale block(s)")
            return 1
        print(f"tte hooks --check: ok; fanouts={len(reg.fanouts)} mode={reg.mode} files={reg.files}")
        return code
    if golden is not None:
        return code
    if reg.marked:
        for rel, new in reg.new_texts.items():
            if new != reg.texts[rel]:
                (root / rel).write_bytes("\n".join(new).encode("utf-8", "surrogateescape"))
    keys = sum(len(reg.ordered(s)) for s in reg.fanouts)
    print(f"tte hooks: fanouts={len(reg.fanouts)} keys={keys} files={reg.files} mode={reg.mode}")
    return code
