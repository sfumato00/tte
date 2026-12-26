"""#ACTION overlap fixture for tests/action_overlap.test.tin (task 10-07-event-bus-action-overlap).

tt++ fires only one #ACTION per line, so an action whose pattern overlaps another one can be
silently shadowed. `tte unit` calls `write_fixture` on the sandbox tree when `action_overlap` is
among the selected tests. This module owns text only: the action inventory, duplicate patterns
(text equality), one synthetic sample line per pattern, the server text of e2e/scenarios, the
allow-list and sample overrides. It never decides whether a pattern matches a line: the test
replays every sample against verbatim replicas of the real #ACTIONs and tt++ decides matchers
and winners (docs/e2e-testing.md, "#ACTION overlap detector").

Generated files (sandbox only, `tests/generated/` is gitignored):
- tests/generated/action_overlap.fixture.tin: `AO[...]` data, pattern variables, replica loads.
- tests/generated/action_overlap/r<N>.tin: one verbatim replica `#ACTION` per distinct pattern,
  read into class `ao_<N>` so the test can KILL and re-READ it.
"""

from __future__ import annotations

import bisect
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

SCOPE_DIRS = ("pkg", "tasks", "core", "missions")
ALLOW_REL = "tests/fixtures/action_overlap.allow.tsv"
SAMPLES_REL = "tests/fixtures/action_overlap.samples.tsv"
FIXTURE_REL = "tests/generated/action_overlap.fixture.tin"
REPLICA_DIR_REL = "tests/generated/action_overlap"
DEFAULT_PRIO = "5"


class GeneratorError(Exception):
    pass


# ---------------------------------------------------------------- pattern variables
# Patterns expand variables at match time. The test sets each referenced variable to this value
# before replaying, and synthetic samples use the same value. Variables with a bot default use
# that default, so a broad or dead expansion stays visible; runtime-only ones get a sample value.
# An unmapped variable is a generator error, so a new variable pattern forces a decision.

@dataclass(frozen=True)
class ListDefault:
    """A `#LIST NAME ADD {item}` sequence in `file`, collapsed with `sep` (the bot's default)."""
    file: str
    name: str
    sep: str

    def resolve(self, root: Path) -> str:
        path = root / self.file
        if not path.is_file():
            raise GeneratorError(f"variable {self.name}: {self.file} not found")
        rx = re.compile(r"#LIST\s+\{?" + re.escape(self.name) + r"\}?\s+\{?ADD\}?\s+\{(.*)\}\s*;")
        items = [m.group(1) for m in map(rx.search, read_tin(path).splitlines()) if m]
        if not items:
            raise GeneratorError(f"variable {self.name}: no '#LIST {self.name} ADD' in {self.file}")
        return self.sep.join(items)


# Sample values of pattern variables: the engine's own here (none yet), the game's in the adapter
# (`VARIABLE_SAMPLES` of e2e/ttekit/adapter.py, read through ext.py).
VARIABLE_SAMPLES: dict[str, str | ListDefault] = {}


def variable_samples() -> dict[str, str | ListDefault]:
    from . import ext
    return {**VARIABLE_SAMPLES, **ext.value("VARIABLE_SAMPLES", {})}


_VAR_RE = re.compile(r"\$(?:\{([^}]*)\}|([A-Za-z_][A-Za-z0-9_]*))((?:\[[^\]]*\])*)")
_FUN_RE = re.compile(r"@[A-Za-z_][A-Za-z0-9_]*\{")


def pattern_variables(pattern: str) -> list[str]:
    """Variable keys (`NAME` or `NAME[k1][k2]`) referenced by a pattern, in order."""
    keys = []
    for m in _iter_unescaped(_VAR_RE, pattern):
        key = (m.group(1) or m.group(2)) + m.group(3)
        if key not in keys:
            keys.append(key)
    return keys


def _iter_unescaped(rx: re.Pattern, text: str):
    for m in rx.finditer(text):
        if m.start() > 0 and text[m.start() - 1] == "\\":
            continue
        yield m


def expand_variables(pattern: str, values: dict[str, str]) -> str:
    if any(True for _ in _iter_unescaped(_FUN_RE, pattern)):
        raise GeneratorError(f"function call in pattern {pattern!r}: add a sample value to VARIABLE_SAMPLES")
    out, pos = [], 0
    for m in _iter_unescaped(_VAR_RE, pattern):
        key = (m.group(1) or m.group(2)) + m.group(3)
        if key not in values:
            raise GeneratorError(f"unmapped variable ${key} in pattern {pattern!r}: "
                                 "add it to VARIABLE_SAMPLES (e2e/ttekit/actions.py or the adapter)")
        out.append(pattern[pos:m.start()])
        out.append(values[key])
        pos = m.end()
    out.append(pattern[pos:])
    return "".join(out)


def resolve_variables(root: Path, keys: list[str]) -> dict[str, str]:
    values = {}
    samples = variable_samples()
    for key in keys:
        spec = samples.get(key)
        if spec is None:
            raise GeneratorError(f"unmapped variable ${key}: add it to VARIABLE_SAMPLES (e2e/ttekit/actions.py or the adapter)")
        values[key] = spec.resolve(root) if isinstance(spec, ListDefault) else spec
    return values


# ---------------------------------------------------------------- inventory (R1)

@dataclass
class Action:
    file: str
    line: int
    pattern: str  # verbatim text between the outer braces
    prio: str = DEFAULT_PRIO
    nested: bool = False  # defined inside another block (alias/action body), i.e. at runtime

    @property
    def site(self) -> str:
        return f"{self.file}:{self.line}"

    @property
    def nested_args(self) -> bool:
        """Nested pattern with %N: the outer alias/action substitutes it before definition."""
        return self.nested and re.search(r"%\d", self.pattern) is not None


def read_tin(path: Path) -> str:
    return path.read_bytes().decode("utf-8", "surrogateescape")


_CMD_RE = re.compile(r"#([A-Za-z]+)")
_PRIO_RE = re.compile(r"\d+(?:\.\d+)?")
# Statements whose argument is text tt++ never runs: an #ACTION inside one is not defined.
_TEXT_CMDS = ("nop", "showme", "echo")


def _next_arg(text: str, i: int, nested: bool) -> int:
    """Index of a command's next argument, the previous one having ended at i.

    tt++ joins the lines of a braced block, so inside braces a newline is plain whitespace. At top
    level a command continues on a later line only if that line starts with `{` (indentation and
    blank lines allowed); otherwise the newline ends it. Probed with tt++ 2.02.61, runs
    unit-20261007-155833-e8f945, -155851-1637d6, -155908-df6da0, -155919-e86f83.
    """
    j = i
    while j < len(text) and text[j] in " \t\r\n":
        j += 1
    if nested or (j < len(text) and text[j] == "{"):
        return j
    while i < len(text) and text[i] in " \t":
        i += 1
    return i


def _read_group(text: str, i: int, where: str) -> tuple[str, int]:
    """text[i] == '{': return (contents, index after the matching '}')."""
    depth = 0
    for j in range(i, len(text)):
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[i + 1:j], j + 1
    raise GeneratorError(f"{where}: unbalanced braces in #ACTION")


def _skip_statement(text: str, i: int, outer_depth: int) -> int:
    """Index after a text statement (`#NOP …`) starting before i (braces inside it count)."""
    depth = 0
    while i < len(text):
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            if depth == 0:
                return i  # closes the enclosing block
            depth -= 1
        elif c == ";" and depth == 0:
            return i + 1
        elif c == "\n" and depth == 0 and outer_depth == 0:
            nxt = _next_arg(text, i, False)
            if nxt == i:
                return i + 1
            i = nxt  # the statement continues on a line starting with `{`
            continue
        i += 1
    return i


# Definition commands the scanner reports (docs/e2e-testing.md "Coverage"). A command word of 3+
# letters that is a prefix of one of them is that command (`#act`, `#ali`, `#func`, `#eve`, `#tic`).
DEF_KINDS = ("ACTION", "ALIAS", "FUNCTION", "EVENT", "TICKER")


@dataclass
class Definition:
    """One #ACTION/#ALIAS/#FUNCTION/#EVENT/#TICKER statement in a source text.

    `name` is the first argument verbatim (pattern for #ACTION, event name for #EVENT). `body` is
    the (start, end) span of the body text between its braces, None when no braced body follows
    (a listing command such as `#ALIAS {x}`, or an unbraced body). `third` is the third argument
    (priority, ticker interval), None when absent.
    """
    kind: str
    file: str
    line: int
    name: str
    nested: bool
    braced_name: bool
    body: tuple[int, int] | None
    third: str | None
    has_body_arg: bool = False  # some non-braced argument follows the name


def _kind_of(word: str, kinds: tuple[str, ...]) -> str | None:
    if len(word) < 3:
        return None
    for k in kinds:
        if k.lower().startswith(word):
            return k
    return None


def _read_word(text: str, i: int) -> int:
    """End of an unbraced argument: tt++ stops at whitespace or `;` (and the enclosing `}`)."""
    while i < len(text) and text[i] not in " \t\r\n;{}":
        i += 1
    return i


def scan_definitions(text: str, file: str, kinds: tuple[str, ...] = DEF_KINDS) -> list[Definition]:
    """Every definition of `kinds` in a .tin source, top-level and nested (inside another body),
    skipping #NOP/#SHOWME/#ECHO text. A first argument may be braced or a bare word
    (`#FUNCTION Name {…}`); the caller decides what to do with a missing or unbraced body."""
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line_of(pos: int) -> int:
        return bisect.bisect_right(line_starts, pos)

    defs: list[Definition] = []
    depth, i, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
        elif c == "#":
            m = _CMD_RE.match(text, i)
            word = m.group(1).lower() if m else ""
            if word in _TEXT_CMDS:
                i = _skip_statement(text, m.end(), depth)
                continue
            kind = _kind_of(word, kinds)
            if kind is not None:
                where = f"{file}:{line_of(i)}"
                nested = depth > 0
                j = _next_arg(text, m.end(), nested)
                if j < n and text[j] == "{":
                    name, after_name = _read_group(text, j, where)
                    braced = True
                else:
                    after_name = _read_word(text, j)
                    name, braced = text[j:after_name], False
                    if not name:  # bare `#ALIAS`: a listing, not a definition
                        i = m.end()
                        continue
                k = _next_arg(text, after_name, nested)
                body, third, other = None, None, False
                if k < n and text[k] == "{":
                    _, k_end = _read_group(text, k, where)
                    body = (k + 1, k_end - 1)
                    p = _next_arg(text, k_end, nested)
                    if p < n and text[p] == "{":
                        third = _read_group(text, p, where)[0].strip()
                    elif mnum := _PRIO_RE.match(text, p):
                        third = mnum.group(0)
                elif k < n and text[k] not in ";}\n":
                    other = True
                defs.append(Definition(kind, file, line_of(i), name, nested, braced, body, third, other))
                i = after_name  # keep scanning into the body: nested definitions count too
                continue
        i += 1
    return defs


def parse_actions(text: str, file: str) -> list[Action]:
    """Every #ACTION in a .tin source, top-level and nested, skipping #NOP/#SHOWME/#ECHO text."""
    actions: list[Action] = []
    for d in scan_definitions(text, file, ("ACTION",)):
        where = f"{file}:{d.line}"
        if not d.braced_name:
            raise GeneratorError(f"{where}: #ACTION pattern is not braced")
        prio = DEFAULT_PRIO
        if d.body is not None:
            prio = d.third if d.third is not None else DEFAULT_PRIO
            if not _PRIO_RE.fullmatch(prio):
                raise GeneratorError(f"{where}: unreadable #ACTION priority {prio!r}")
        actions.append(Action(file, d.line, d.name, prio, d.nested))
    return actions


def inventory(root: Path) -> list[Action]:
    actions: list[Action] = []
    for d in SCOPE_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.tin")):
            actions += parse_actions(read_tin(path), path.relative_to(root).as_posix())
    return actions


def duplicates(actions: list[Action]) -> dict[str, list[Action]]:
    """Same verbatim pattern at 2+ source sites (R2). The later definition replaces the earlier."""
    groups: dict[str, list[Action]] = {}
    for a in actions:
        groups.setdefault(a.pattern, []).append(a)
    return {p: g for p, g in groups.items() if len(g) > 1}


# ---------------------------------------------------------------- synthetic samples (D2a)

# One fixed token per wildcard (probe-verified, research/probes.md P1): %w is ASCII word chars,
# %. is one byte, %d/%s may be empty, %+ needs one char.
_WILD = {"*": "甲乙", "+": "甲乙", "a": "甲乙", "S": "甲乙", "u": "12", "s": " ", "w": "abc", "d": "12",
         ".": "x", "?": "", "i": "", "I": ""}


def _brace_end(text: str, i: int) -> int:
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return j
    raise GeneratorError(f"unbalanced regex group in {text!r}")


def synthesize(pattern: str, values: dict[str, str]) -> str:
    """One line the pattern should match. The test's self-check verifies it with tt++."""
    p = pattern
    if p.startswith("~"):
        p = p[1:]
    if p.startswith("^"):
        p = p[1:]
    if p.endswith("$") and not p.endswith("\\$"):
        p = p[:-1]
    p = expand_variables(p, values)
    out: list[str] = []
    i = 0
    while i < len(p):
        c = p[i]
        if c == "%":
            j = i + 1
            if p[j:j + 1] == "%":
                out.append("%")
                i = j + 1
                continue
            if p[j:j + 1] == "!":
                j += 1
            if p[j:j + 1] == "{":
                end = _brace_end(p, j)
                out.append(sample_regex(p[j + 1:end]))
                i = end + 1
                continue
            mdig = re.match(r"\d{1,2}", p[j:])
            if mdig:
                out.append("甲乙")
                i = j + len(mdig.group(0))
                continue
            tok = p[j:j + 1]
            if tok in _WILD:
                out.append(_WILD[tok])
                i = j + 1
                continue
            out.append(c)  # unknown: keep literal, the self-check reports the pattern
            i += 1
        elif c == "{":
            end = _brace_end(p, i)
            out.append(sample_regex(p[i + 1:end]))
            i = end + 1
        elif c == "\\" and i + 1 < len(p):
            nxt = p[i + 1]
            mhex = re.match(r"x([0-9A-Fa-f]{2})", p[i + 1:])
            if nxt == "e":
                out.append("\x1b")
                i += 2
            elif mhex:
                out.append(chr(int(mhex.group(1), 16)))
                i += 2 + len(mhex.group(1))
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def sample_regex(src: str) -> str:
    """A short string matching a PCRE group (first alternative, minimum repeats).

    Unsupported syntax yields "" and leaves the decision to the test's self-check.
    """
    try:
        from re import _parser as sre  # Python >= 3.11
        tree = sre.parse(src)
    except Exception:  # noqa: BLE001 - unparseable group: hand sample needed
        return ""
    try:
        return _gen(tree, sre)
    except Exception:  # noqa: BLE001
        return ""


_CANDIDATES = "ax1 甲_-(.Z"


def _in_set(ch: str, items, sre) -> bool:
    neg = False
    hit = False
    for op, av in items:
        if op is sre.NEGATE:
            neg = True
        elif op is sre.LITERAL:
            hit |= ord(ch) == av
        elif op is sre.RANGE:
            hit |= av[0] <= ord(ch) <= av[1]
        elif op is sre.CATEGORY:
            hit |= bool(re.fullmatch({sre.CATEGORY_DIGIT: r"\d", sre.CATEGORY_NOT_DIGIT: r"\D",
                                      sre.CATEGORY_SPACE: r"\s", sre.CATEGORY_NOT_SPACE: r"\S",
                                      sre.CATEGORY_WORD: r"\w", sre.CATEGORY_NOT_WORD: r"\W"}[av], ch))
    return hit != neg


def _gen(items, sre) -> str:
    out = []
    for op, av in items:
        if op is sre.LITERAL:
            out.append(chr(av))
        elif op is sre.NOT_LITERAL:
            out.append("x" if av != ord("x") else "a")
        elif op is sre.ANY:
            out.append("x")
        elif op is sre.IN:
            first = [chr(a if o is sre.LITERAL else a[0]) for o, a in av if o in (sre.LITERAL, sre.RANGE)]
            out.append(next(ch for ch in first[:1] + list(_CANDIDATES) if _in_set(ch, av, sre)))
        elif op in (sre.MAX_REPEAT, sre.MIN_REPEAT, getattr(sre, "POSSESSIVE_REPEAT", None)):
            lo, _hi, sub = av
            out.append(_gen(sub, sre) * lo)
        elif op is sre.SUBPATTERN:
            out.append(_gen(av[-1], sre))
        elif op is sre.BRANCH:
            out.append(_gen(av[1][0], sre))
        elif op is sre.AT:
            continue
        elif op is sre.CATEGORY:
            out.append({sre.CATEGORY_DIGIT: "1", sre.CATEGORY_SPACE: " ", sre.CATEGORY_WORD: "a"}.get(av, "x"))
        else:
            raise ValueError(f"unsupported regex op {op}")
    return "".join(out)


# ---------------------------------------------------------------- scenario samples (D2b)

def wire_lines(text: str) -> list[str]:
    """Scenario text → the non-empty lines tt++ would receive (IAC dropped, ANSI kept)."""
    from .scenario import _IAC_SEQ, encode_text
    data = _IAC_SEQ.sub(b"", encode_text(text))
    decoded = data.decode("gbk", "replace")
    return [ln for ln in re.split(r"\r\n|\n|\r", decoded) if ln.strip()]


def scenario_texts() -> dict[str, list[str]]:
    """Server text per scenario: step and rule `send` chunks and `[world]` room text."""
    from . import scenario as sc
    out: dict[str, list[str]] = {}
    for name in sc.discover():
        s = sc.load(name)
        texts = [ch.text for step in s.steps for ch in step.send]
        texts += [ch.text for rule in s.rules for ch in rule.send]
        if s.world is not None:
            texts += [node["text"] for node in s.world.rooms["nodes"].values()]
        out[name] = texts
    return out


# ---------------------------------------------------------------- allow-list / sample overrides

@dataclass
class AllowEntry:
    winner: str
    loser: str
    reason: str
    lineno: int


def _tsv_rows(path: Path, fields: int, what: str) -> list[tuple[int, list[str]]]:
    if not path.is_file():
        return []
    rows = []
    for n, raw in enumerate(read_tin(path).splitlines(), start=1):
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = raw.split("\t")
        if len(cols) != fields or not all(c.strip() for c in cols):
            raise GeneratorError(f"{what}:{n}: expected {fields} non-empty tab-separated fields")
        rows.append((n, cols))
    return rows


def parse_allow(path: Path) -> list[AllowEntry]:
    entries, seen = [], {}
    for n, (w, lo, reason) in _tsv_rows(path, 3, ALLOW_REL):
        if w == lo:
            raise GeneratorError(f"{ALLOW_REL}:{n}: winner and loser are the same pattern")
        if (w, lo) in seen:
            raise GeneratorError(f"{ALLOW_REL}:{n}: same pair as line {seen[(w, lo)]}")
        seen[(w, lo)] = n
        entries.append(AllowEntry(w, lo, reason, n))
    return entries


def parse_samples(path: Path) -> dict[str, tuple[int, str]]:
    out: dict[str, tuple[int, str]] = {}
    for n, (pat, line) in _tsv_rows(path, 2, SAMPLES_REL):
        if pat in out:
            raise GeneratorError(f"{SAMPLES_REL}:{n}: second sample for the same pattern (line {out[pat][0]})")
        out[pat] = (n, line)
    return out


# ---------------------------------------------------------------- fixture

@dataclass
class Sample:
    text: str
    sources: list[str] = field(default_factory=list)


@dataclass
class Fixture:
    actions: list[Action]
    patterns: list[str]  # distinct, first-seen order; replica id = index + 1
    sites: dict[str, list[Action]]
    prio: dict[str, str]
    samples: list[Sample]
    own: dict[str, int]  # pattern → sample id (1-based)
    dups: list[str]
    allow: list[AllowEntry]
    problems: list[str]  # text-level failures (stale allow/sample rows)
    variables: dict[str, str]


def build(root: Path, scenarios: dict[str, list[str]] | None = None) -> Fixture:
    actions = inventory(root)
    if not actions:
        raise GeneratorError(f"no #ACTION found under {', '.join(SCOPE_DIRS)} in {root}")
    sites: dict[str, list[Action]] = {}
    for a in actions:
        sites.setdefault(a.pattern, []).append(a)
    patterns = list(sites)
    keys = [k for p in patterns for k in pattern_variables(p)]
    values = resolve_variables(root, list(dict.fromkeys(keys)))
    overrides = parse_samples(root / SAMPLES_REL)
    allow = parse_allow(root / ALLOW_REL)

    problems = []
    for pat, (n, _line) in overrides.items():
        if pat not in sites:
            problems.append(f"stale sample {SAMPLES_REL}:{n}: pattern {{{pat}}} is not an #ACTION in scope")
    for e in allow:
        missing = [p for p in (e.winner, e.loser) if p not in sites]
        if missing:
            problems.append(f"stale allow entry {ALLOW_REL}:{e.lineno}: pattern "
                            + " and ".join(f"{{{p}}}" for p in missing) + " is not an #ACTION in scope")

    samples: list[Sample] = []
    index: dict[str, int] = {}

    def add(text: str, source: str) -> int:
        if text not in index:
            samples.append(Sample(text))
            index[text] = len(samples)
        sid = index[text]
        if source not in samples[sid - 1].sources:
            samples[sid - 1].sources.append(source)
        return sid

    own = {}
    for pat in patterns:
        first = sites[pat][0]
        if pat in overrides:
            n, line = overrides[pat]
            own[pat] = add(line, f"{SAMPLES_REL}:{n}")
        else:
            own[pat] = add(synthesize(pat, values), f"synthetic:{first.site}")
    for name, texts in (scenario_texts() if scenarios is None else scenarios).items():
        for text in texts:
            for line in wire_lines(text):
                add(line, f"scenario:{name}")

    dups = [f"duplicate pattern {{{p}}} at " + ", ".join(f"{a.site} {{{a.prio}}}" for a in g)
            + ": the later definition replaces the earlier one"
            for p, g in duplicates(actions).items()]
    return Fixture(actions, patterns, sites, {p: sites[p][0].prio for p in patterns}, samples, own, dups,
                   allow, problems, values)


_TT_SPECIAL = set("\\$@<>{}%*&;~^")


def tt_escape(text: str) -> str:
    """Escape text for a braced tt++ argument so #VARIABLE stores it byte-exactly (probe P2)."""
    out = []
    for ch in text:
        code = ord(ch)
        if 0xDC80 <= code <= 0xDCFF:  # undecodable source byte (surrogateescape)
            out.append(f"\\x{code - 0xDC00:02X}")
        elif ch in _TT_SPECIAL or code < 0x20 or code == 0x7F:
            out.append(f"\\x{code:02X}")
        else:
            out.append(ch)
    return "".join(out)


def _var(name: str, value: str) -> str:
    return f"#VARIABLE {{{name}}} {{{tt_escape(value)}}};"


def _where(fx: Fixture, pat: str) -> str:
    out = []
    for a in fx.sites[pat]:
        tags = [t for t, on in (("nested", a.nested), ("pattern depends on caller arguments", a.nested_args)) if on]
        out.append(a.site + (f" ({', '.join(tags)})" if tags else ""))
    return ", ".join(out)


def render(fx: Fixture) -> tuple[str, dict[str, str]]:
    """Return (fixture text, {replica file name: content})."""
    ids = {p: i for i, p in enumerate(fx.patterns, start=1)}
    lines = [
        "#NOP {Generated by e2e/ttekit/actions.py for tests/action_overlap.test.tin. Do not edit or commit.};",
        "#VARIABLE {AO[ok]} {1};",
        "#VARIABLE {AO[error]} {};",
        f"#VARIABLE {{AO[n][actions]}} {{{len(fx.actions)}}};",
        f"#VARIABLE {{AO[n][patterns]}} {{{len(fx.patterns)}}};",
        f"#VARIABLE {{AO[n][samples]}} {{{len(fx.samples)}}};",
        f"#VARIABLE {{AO[n][allow]}} {{{len(fx.allow)}}};",
        f"#VARIABLE {{AO[n][dups]}} {{{len(fx.dups)}}};",
        f"#VARIABLE {{AO[n][problems]}} {{{len(fx.problems)}}};",
        f"#VARIABLE {{AO[dir]}} {{./{REPLICA_DIR_REL}}};",
        "#NOP {Pattern variables (e2e/ttekit/actions.py VARIABLE_SAMPLES).};",
    ]
    lines += [_var(k, v) for k, v in fx.variables.items()]
    for pat, pid in ids.items():
        lines.append(_var(f"AO[pat][{pid}][where]", _where(fx, pat)))
        lines.append(_var(f"AO[pat][{pid}][text]", pat))
        lines.append(f"#VARIABLE {{AO[pat][{pid}][own]}} {{{fx.own[pat]}}};")
    for sid, s in enumerate(fx.samples, start=1):
        src = s.sources[0] + (f" +{len(s.sources) - 1} more" if len(s.sources) > 1 else "")
        lines.append(_var(f"AO[line][{sid}]", s.text))
        lines.append(_var(f"AO[src][{sid}]", src))
    for k, msg in enumerate(fx.dups, start=1):
        lines.append(_var(f"AO[dup][{k}]", msg))
    for k, msg in enumerate(fx.problems, start=1):
        lines.append(_var(f"AO[problem][{k}]", msg))
    for k, e in enumerate(fx.allow, start=1):
        if e.winner in ids and e.loser in ids:
            lines.append(f"#VARIABLE {{AO[allow][{ids[e.winner]}][{ids[e.loser]}]}} {{{e.lineno}}};")
        lines.append(f"#VARIABLE {{AO[allowline][{k}]}} {{{e.lineno}}};")
        lines.append(_var(f"AO[allowtxt][{e.lineno}]",
                          f"{ALLOW_REL}:{e.lineno} {{{e.winner}}} beats {{{e.loser}}} ({e.reason})"))
    replicas = {}
    for pat, pid in ids.items():
        name = f"r{pid}.tin"
        replicas[name] = f"#ACTION {{{pat}}} {{_ao_hit {pid}}} {{{fx.prio[pat]}}};\n"
        lines.append(f"#CLASS {{ao_{pid}}} {{READ}} {{./{REPLICA_DIR_REL}/{name}}};")
    return "\n".join(lines) + "\n", replicas


def render_error(message: str) -> str:
    return ("#NOP {Generated by e2e/ttekit/actions.py: the generator failed.};\n"
            "#VARIABLE {AO[ok]} {0};\n"
            + _var("AO[error]", message) + "\n")


def write_fixture(root: Path, scenarios: dict[str, list[str]] | None = None) -> Path:
    """Write the fixture into a sandbox tree. Never raises for generator problems (design §2.8):
    an error becomes a fixture that makes action_overlap FAIL with the error text."""
    root = Path(root)
    try:
        text, replicas = render(build(root, scenarios))
    except Exception as exc:  # noqa: BLE001 - any failure must reach the test, not break tte unit
        text, replicas = render_error(f"action overlap generator: {type(exc).__name__}: {exc}"), {}
    fixture = root / FIXTURE_REL
    rdir = root / REPLICA_DIR_REL
    if rdir.exists():
        shutil.rmtree(rdir)
    rdir.mkdir(parents=True)
    for name, content in replicas.items():
        (rdir / name).write_bytes(content.encode("utf-8", "surrogateescape"))
    fixture.write_bytes(text.encode("utf-8", "surrogateescape"))
    return fixture
