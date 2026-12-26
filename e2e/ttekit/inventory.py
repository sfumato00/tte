"""Definition inventory for `tte coverage` (task 10-10-cov-c1-measure, docs/e2e-testing.md "Coverage").

- R1 `inventory`: every #ACTION/#ALIAS/#FUNCTION/#EVENT/#TICKER in core/ pkg/ tasks/ missions/
  (abbreviations, nested definitions, bare-word first arguments), one stable ID each:
  `<KIND>|<file>|<name>`, `#<n>` appended to the n-th (n >= 2) repeat of the same kind and name in
  one file. Line numbers are display only. The scanner is `actions.scan_definitions`.
- Instrumentation (`instrument_text`): the sandbox copy of a file gets `#LINE LOG {../cov.log} {<n>};`
  as the first statement of every definition body (same line, so line numbers stay the same).
- R8 `dead_candidates`: ALIAS/FUNCTION/EVENT with no static referrer.
- R2 `parse_dump` / `match_name`: map the definitions of a tt++ `#CLASS … WRITE` dump back to IDs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .actions import DEF_KINDS, SCOPE_DIRS, GeneratorError, _skip_statement, read_tin, scan_definitions

ScanError = GeneratorError
MARKER_FILE = "cov.log"
# The marker's log path. tt++ runs with CWD = <run_dir>/tree (ttpp.run_ttpp; tt++ never changes
# directory), so this is <run_dir>/cov.log in every run and an instrumented tree can be cloned into
# any run directory (task 11-08-verify-instrument-cache).
MARKER_LOG = "../" + MARKER_FILE


@dataclass
class Entry:
    id: str
    kind: str
    file: str
    line: int
    name: str
    nested: bool
    body: tuple[int, int]  # span in the original text, used by instrument_text only
    span: tuple[int, int]  # from the name to the end of the body (self-references)

    def record(self) -> dict:
        return {"id": self.id, "kind": self.kind, "file": self.file, "line": self.line,
                "name": self.name, "nested": self.nested}


def module_of(file: str) -> str:
    """Top-level module: `pkg/map` for files in a sub-directory, else the file without `.tin`."""
    parts = file.split("/")
    if len(parts) > 2:
        return "/".join(parts[:2])
    return file[:-4] if file.endswith(".tin") else file


def entries_of(text: str, file: str) -> list[Entry]:
    """Definitions of one file in source order, IDs assigned. Every definition must have a braced
    body (none in scope has another form; instrumentation needs the braces)."""
    out: list[Entry] = []
    seen: dict[tuple[str, str], int] = {}
    for d in scan_definitions(text, file):
        if d.body is None:
            if d.has_body_arg:
                raise ScanError(f"{file}:{d.line}: #{d.kind} body is not braced")
            continue  # `#ALIAS {x}` alone lists aliases; it defines nothing
        if "|" in file:
            raise ScanError(f"{file}: '|' in a file name; IDs use it as the separator")
        if "\n" in d.name:
            raise ScanError(f"{file}:{d.line}: #{d.kind} name spans lines; IDs need one-line names")
        key = (d.kind, d.name)
        seen[key] = seen.get(key, 0) + 1
        suffix = f"#{seen[key]}" if seen[key] > 1 else ""
        start = text.rfind(d.name, 0, d.body[0]) if d.name else d.body[0]
        out.append(Entry(f"{d.kind}|{file}|{d.name}{suffix}", d.kind, file, d.line, d.name, d.nested,
                         d.body, (max(start, 0), d.body[1])))
    return out


def scope_files(root: Path) -> list[str]:
    """Repo-relative .tin files under the scope directories of `root`, sorted.

    In a sandbox tree every file is a non-ignored worktree (or ref) file; for the repository
    itself the git file list is used so ignored scratch files never count."""
    root = Path(root)
    if (root / ".git").exists():
        from .sandbox import worktree_files
        files = [f for f in worktree_files() if f.endswith(".tin") and f.split("/")[0] in SCOPE_DIRS
                 and (root / f).is_file()]
    else:
        files = [p.relative_to(root).as_posix() for d in SCOPE_DIRS if (root / d).is_dir()
                 for p in (root / d).rglob("*.tin")]
    return sorted(files)


def inventory(root: Path) -> list[Entry]:
    entries: list[Entry] = []
    for rel in scope_files(root):
        entries += entries_of(read_tin(Path(root) / rel), rel)
    return entries


# ---------------------------------------------------------------- instrumentation

_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./+-]+$")


def marker(log_path: str, index: int) -> str:
    return f"#LINE LOG {{{log_path}}} {{{index}}};"


def instrument_text(text: str, inserts: list[tuple[int, int]], log_path: str = MARKER_LOG) -> str:
    """Insert the marker for (body_start, index) pairs. The log path is literal: no `$`/`%` that
    an outer body could substitute when it defines a nested one."""
    if not _SAFE_PATH.match(log_path):
        raise ScanError(f"coverage log path has characters tt++ would interpret: {log_path!r}")
    out = text
    for pos, index in sorted(inserts, reverse=True):
        out = out[:pos] + marker(log_path, index) + out[pos:]
    return out


# ---------------------------------------------------------------- dead-code candidates (R8)

_NOP_RE = re.compile(r"#(nop)\b", re.I)


def code_only(text: str) -> str:
    """`text` with every #NOP statement blanked (same length, so offsets stay valid)."""
    chars = list(text)
    depth, i = 0, 0
    while i < len(text):
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
        elif c == "#":
            m = _NOP_RE.match(text, i)
            if m:
                end = _skip_statement(text, m.end(), depth)
                for j in range(i, end):
                    if chars[j] != "\n":
                        chars[j] = " "
                i = end
                continue
        i += 1
    return "".join(chars)


_DYN_RE = re.compile(r"[A-Za-z0-9_\[\]]*(?:(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(?:\[[^\]\s{};]*\])*|%\d+|"
                     r"@[A-Za-z_][A-Za-z0-9_]*\{[^{}\s]*\})[A-Za-z0-9_\[\]]*)+")
_VAR_PART = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(?:\[[^\]\s{};]*\])*|%\d+|@[A-Za-z_][A-Za-z0-9_]*\{[^{}\s]*\}")


def name_template(token: str) -> re.Pattern | None:
    """`task_$x` → ^task_.+$ : a runtime-built name. None if it has fewer than 3 literal chars."""
    parts, pos, literal = [], 0, 0
    for m in _VAR_PART.finditer(token):
        parts.append(re.escape(token[pos:m.start()]))
        literal += m.start() - pos
        parts.append(".+")
        pos = m.end()
    if pos == 0 and not parts:
        return None
    parts.append(re.escape(token[pos:]))
    literal += len(token) - pos
    if literal < 3:
        return None
    return re.compile("".join(parts))


def _token_re(name: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")


def _event_var(name: str) -> str | None:
    m = re.match(r"VARIABLE UPDATED? (.+)$", name)
    return m.group(1).strip() if m else None


def _templates(code_texts) -> set[str]:
    """Patterns of the runtime-built names (`name_template`) in #NOP-free texts."""
    out = set()
    for t in code_texts:
        for m in _DYN_RE.finditer(t):
            tpl = name_template(m.group(0))
            if tpl is not None:
                out.add(tpl.pattern)
    return out


def unreferenced(entries: list[Entry], corpus: dict[str, str]) -> tuple[list[dict], list[str]]:
    """First half of `dead_candidates`: the ALIAS / FUNCTION / EVENT definitions with no reference
    in `corpus` ([{id, kind, target}] in entry order) and the name templates of `corpus` (sorted
    patterns). `classify` finishes it, optionally with more referrer files."""
    code = {f: code_only(t) for f, t in corpus.items()}
    out = []
    for e in entries:
        if e.kind not in ("ALIAS", "FUNCTION", "EVENT"):
            continue
        if "$" in e.name or "%" in e.name or "@" in e.name:
            continue
        target = e.name
        if e.kind == "EVENT":
            target = _event_var(e.name)
            if target is None:
                continue
        rx = _token_re(target)
        referenced = False
        for f, t in code.items():
            if target not in t:  # cheap prefilter; the regex adds the token boundaries
                continue
            for m in rx.finditer(t):
                if f == e.file and e.span[0] <= m.start() < e.span[1]:
                    continue
                referenced = True
                break
            if referenced:
                break
        if not referenced:
            out.append({"id": e.id, "kind": e.kind, "target": target})
    return out, sorted(_templates(code.values()))


def classify(unref: list[dict], templates: list[str], extra: dict[str, str] | None = None
             ) -> tuple[list[dict], list[str]]:
    """Second half of `dead_candidates`. `extra`: more referrer files (path → text) that define
    none of the entries (a run's profile, coverage.finish): a reference there removes a definition,
    a name template there can make one dynamic, exactly as if they had been in the corpus."""
    code = [code_only(t) for t in (extra or {}).values()]
    compiled = [re.compile(p) for p in sorted(set(templates) | _templates(code))]
    cands, dynamic = [], []
    for u in unref:
        target = u["target"]
        if code:
            rx = _token_re(target)
            if any(target in t and rx.search(t) for t in code):
                continue
        if any(tpl.fullmatch(target) for tpl in compiled):
            dynamic.append(u["id"])
            continue
        reason = {"ALIAS": "no reference to the alias name (operator command?)",
                  "FUNCTION": "no reference to the function name",
                  "EVENT": f"variable {target} is never named elsewhere"}[u["kind"]]
        cands.append({"id": u["id"], "reason": reason})
    return sorted(cands, key=lambda c: c["id"]), sorted(dynamic)


def dead_candidates(entries: list[Entry], corpus: dict[str, str]) -> tuple[list[dict], list[str]]:
    """ALIAS / FUNCTION / EVENT definitions nothing refers to (parent decision D3).

    `corpus`: path → source text of every file that can refer to a definition (bot code outside
    tests/ and e2e/, runs/ read-only). A reference is the name as a token outside #NOP text and
    outside the definition itself; a #FUNCTION also counts as a token, not only as `@Name{`.
    #EVENT: only `VARIABLE UPDATED <path>` is checked (engine events always fire); the path must
    occur elsewhere. A name with `$`/`%` (defined at runtime) is never a candidate; a name that a
    runtime-built token (`task_$x`, `Hooks[$p][x]`) could produce is listed as dynamic instead.
    Returns (candidates [{id, reason}], dynamic [id]); = `classify(*unreferenced(...))`.
    """
    return classify(*unreferenced(entries, corpus))


# ---------------------------------------------------------------- dump reconciliation (R2)

_MARK_RE = re.compile(r"^\s*#line\s+log\s+\{([^{}]*)\}\s+\{(\d+)\}", re.I)


@dataclass
class DumpDef:
    kind: str
    name: str
    index: int | None  # injected marker index, None if the body has none


def parse_dump(text: str, where: str) -> list[DumpDef]:
    """Top-level definitions of a `#CLASS … WRITE` / `#WRITE` file with their marker index."""
    out = []
    for d in scan_definitions(text, where):
        if d.nested or d.body is None:
            continue
        m = _MARK_RE.match(text[d.body[0]:d.body[1]])
        out.append(DumpDef(d.kind, d.name, int(m.group(2)) if m and m.group(1).endswith(MARKER_FILE) else None))
    return out


def match_name(defined: str, runtime: str) -> bool:
    """Is `runtime` (as tt++ stored it) the name of a source definition `defined`?"""
    if defined == runtime:
        return True
    if "$" in defined or "%" in defined or "@" in defined:
        tpl = name_template(defined)
        return tpl is not None and tpl.fullmatch(runtime) is not None
    return False
