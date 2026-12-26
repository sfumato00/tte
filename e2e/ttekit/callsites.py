"""Callback call-site fixture for tests/callback_call_sites.test.tin (task 10-07-unit-test-dedup, R5).

`callback {room} {on_arrive} [{on_fail}]` and `task_travel {room} {on_arrive} [{on_fail}]` take
alias NAMES (pkg/pkg_callback.tin, pkg/pkg_task.tin). `tte unit` calls `write_fixture` on the
sandbox tree when `callback_call_sites` is among the selected tests. This module owns text only:
it lists the call sites, the literal `loadm` statements of each site file and the task modules that
set `Task[DEPENDENCY]` at top level. It never splits arguments, expands variables or reads a
dependency list: every site statement is copied verbatim with only its command word renamed to a
test recorder, so tt++ parses and expands it exactly as at runtime (docs/e2e-testing.md,
"Callback call-site sweep").

Generated files (sandbox only, `tests/generated/` is gitignored):
- tests/generated/callback_call_sites.fixture.tin: `CS[...]` data (site files, modules, counts).
- tests/generated/callback_call_sites/f<N>.tin: per site file, alias `_cs_loads` (its literal
  `loadm` statements, renamed to `_cs_loadm`) and alias `_cs_sites` (its call sites, command word
  renamed to the recorder).
"""

from __future__ import annotations

import bisect
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .actions import GeneratorError, _next_arg, _read_group, _skip_statement, read_tin, tt_escape

SCOPE_DIRS = ("pkg", "tasks", "core", "missions", "api")
FIXTURE_REL = "tests/generated/callback_call_sites.fixture.tin"
REPLICA_DIR_REL = "tests/generated/callback_call_sites"
# Call command word -> test recorder alias (defined in tests/callback_call_sites.test.tin).
RECORDERS = {"callback": "_cs_callback", "task_travel": "_cs_task_travel"}

_CMD_RE = re.compile(r"#([A-Za-z]+)")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TEXT_CMDS = ("nop", "showme", "echo")
_CALLER_ARG_RE = re.compile(r"%\d")
_RUNTIME_RE = re.compile(r"[$@%]")


@dataclass
class Site:
    file: str
    line: int
    word: str  # callback | task_travel
    args: str  # verbatim argument text after the command word

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass
class Scan:
    sites: list[Site] = field(default_factory=list)
    loads: list[str] = field(default_factory=list)  # literal `loadm NAME` statements, word renamed
    module: bool = False  # sets Task[DEPENDENCY] at top level


def _is_variable_cmd(word: str) -> bool:
    return (len(word) >= 3 and "variable".startswith(word)) or (len(word) >= 3 and "list".startswith(word))


def _first_arg(text: str, i: int, nested: bool, where: str) -> str:
    j = _next_arg(text, i, nested)
    if j < len(text) and text[j] == "{":
        return _read_group(text, j, where)[0].strip()
    m = re.compile(r"[^\s;{}]*").match(text, j)
    return m.group(0)


def scan(text: str, file: str) -> Scan:
    """Call sites, literal loadm statements and the top-level Task[DEPENDENCY] flag of one source.

    A statement starts at the beginning of the text, after `;` or `{`, after a newline at top level,
    or after a newline that follows a `}` inside a body (tt++ warns MISSING SEMICOLON there but the
    next line is still meant as a statement; counting it errs towards a check, not a miss). A call is the command word `callback` / `task_travel` at a statement start followed
    by an argument, so `#ALIAS {callback}`, `#CLASS {callback} {READ}` and a `{3} {callback}` list
    item are not calls. #NOP/#SHOWME/#ECHO text is skipped like actions.parse_actions does.
    """
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line_of(pos: int) -> int:
        return bisect.bisect_right(line_starts, pos)

    out = Scan()
    depth, i, n = 0, 0, len(text)
    at_start = True
    after_close = False  # last non-blank character was `}`
    while i < n:
        c = text[i]
        if c == "{":
            depth += 1
            at_start = True
            after_close = False
            i += 1
            continue
        if c == "}":
            if depth == 0:
                raise GeneratorError(f"{file}:{line_of(i)}: unbalanced braces")
            depth -= 1
            at_start = False
            after_close = True
            i += 1
            continue
        if c == ";" or (c == "\n" and (depth == 0 or after_close)):
            at_start = True
            after_close = False
            i += 1
            continue
        if c in " \t\r\n":
            i += 1
            continue
        after_close = False
        if c == "#":
            m = _CMD_RE.match(text, i)
            word = m.group(1).lower() if m else ""
            if word in _TEXT_CMDS:
                i = _skip_statement(text, m.end(), depth)
                at_start = True
                continue
            if at_start and depth == 0 and _is_variable_cmd(word):
                if _first_arg(text, m.end(), False, f"{file}:{line_of(i)}") == "Task[DEPENDENCY]":
                    out.module = True
            at_start = False
            i = m.end() if m else i + 1
            continue
        if at_start:
            m = _WORD_RE.match(text, i)
            word = m.group(0) if m else ""
            end = m.end() if m else i
            j = _next_arg(text, end, depth > 0)
            has_arg = end < n and text[end] in " \t\r\n" and j < n and text[j] not in ";}\n"
            if word in RECORDERS and has_arg:
                stop = _skip_statement(text, end, depth)
                args = text[end:stop].rstrip().rstrip(";").strip()
                out.sites.append(Site(file, line_of(i), word, args))
                i = stop
                at_start = True
                continue
            if word == "loadm" and has_arg:
                stop = _skip_statement(text, end, depth)
                stmt = "_cs_loadm" + text[end:stop].rstrip().rstrip(";")
                if not _RUNTIME_RE.search(stmt) and stmt not in out.loads:
                    out.loads.append(stmt)
                i = stop
                at_start = True
                continue
        at_start = False
        i += 1
    if depth != 0:
        raise GeneratorError(f"{file}: unbalanced braces")
    return out


@dataclass
class Fixture:
    files: list[tuple[str, Scan]]  # site files in path order
    modules: list[str]  # files setting Task[DEPENDENCY] at top level
    problems: list[str]

    @property
    def n_sites(self) -> int:
        return sum(len(s.sites) for _, s in self.files)


def build(root: Path) -> Fixture:
    files, modules, problems = [], [], []
    for d in SCOPE_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.tin")):
            rel = path.relative_to(root).as_posix()
            sc = scan(read_tin(path), rel)
            if sc.module:
                modules.append(rel)
            if sc.sites:
                files.append((rel, sc))
            for s in sc.sites:
                if _CALLER_ARG_RE.search(s.args):
                    problems.append(f"{s.where}: {s.word} arguments depend on the caller's %N; "
                                    "the sweep cannot resolve them (e2e/ttekit/callsites.py)")
    return Fixture(files, modules, problems)


def render(fx: Fixture) -> tuple[str, dict[str, str]]:
    """Return (fixture text, {replica file name: content})."""
    lines = [
        "#NOP {Generated by e2e/ttekit/callsites.py for tests/callback_call_sites.test.tin. Do not edit or commit.};",
        "#VARIABLE {CS[ok]} {1};",
        "#VARIABLE {CS[error]} {};",
        f"#VARIABLE {{CS[n][sites]}} {{{fx.n_sites}}};",
        f"#VARIABLE {{CS[n][files]}} {{{len(fx.files)}}};",
        f"#VARIABLE {{CS[n][modules]}} {{{len(fx.modules)}}};",
        f"#VARIABLE {{CS[n][problems]}} {{{len(fx.problems)}}};",
        f"#VARIABLE {{CS[dir]}} {{./{REPLICA_DIR_REL}}};",
    ]
    replicas = {}
    for k, (rel, sc) in enumerate(fx.files, start=1):
        lines.append(f"#VARIABLE {{CS[file][{k}]}} {{./{tt_escape(rel)}}};")
        body = [f"#NOP {{Generated from {rel}: its literal loadm statements and call sites.}};",
                "#ALIAS {_cs_loads} {"]
        # An #ALIAS with an empty body is a query, not a definition: keep the body non-empty.
        body += [f"    {stmt};" for stmt in sc.loads] or ["    #NOP {no literal loadm};"]
        body += ["};", "#ALIAS {_cs_sites} {"]
        for s in sc.sites:
            body.append(f"    #VARIABLE {{CS[at]}} {{{tt_escape(s.where)}}};")
            body.append(f"    {RECORDERS[s.word]} {s.args};")
        body.append("};")
        replicas[f"f{k}.tin"] = "\n".join(body) + "\n"
    for k, rel in enumerate(fx.modules, start=1):
        lines.append(f"#VARIABLE {{CS[mod][{k}]}} {{./{tt_escape(rel)}}};")
    for k, msg in enumerate(fx.problems, start=1):
        lines.append(f"#VARIABLE {{CS[problem][{k}]}} {{{tt_escape(msg)}}};")
    return "\n".join(lines) + "\n", replicas


def render_error(message: str) -> str:
    return ("#NOP {Generated by e2e/ttekit/callsites.py: the generator failed.};\n"
            "#VARIABLE {CS[ok]} {0};\n"
            f"#VARIABLE {{CS[error]}} {{{tt_escape(message)}}};\n")


def write_fixture(root: Path) -> Path:
    """Write the fixture into a sandbox tree. Never raises for generator problems: an error becomes
    a fixture that makes callback_call_sites FAIL with the error text."""
    root = Path(root)
    try:
        text, replicas = render(build(root))
    except Exception as exc:  # noqa: BLE001 - any failure must reach the test, not break tte unit
        text, replicas = render_error(f"callback call-site generator: {type(exc).__name__}: {exc}"), {}
    fixture = root / FIXTURE_REL
    rdir = root / REPLICA_DIR_REL
    if rdir.exists():
        shutil.rmtree(rdir)
    rdir.mkdir(parents=True)
    for name, content in replicas.items():
        (rdir / name).write_bytes(content.encode("utf-8", "surrogateescape"))
    fixture.write_bytes(text.encode("utf-8", "surrogateescape"))
    return fixture
