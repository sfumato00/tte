"""Artifact collectors and scenario assertions (design.md §7).

- `parse_write`: tt++ `#WRITE` output → {variable: value}, nested tables → dicts.
- `parse_defs`: the same dumps → {KIND|name: body hash} (`tte diff` facet `defs`).
- `dump_db`: sorted `sqlite3 .dump` lines.
- `manifest` / `files_changed`: what the run created, modified or deleted in the tree.
- `evaluate`: scenario [[assert]] entries against the collected artifacts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

MASKED = "<MASKED>"
MANIFEST_SKIP_PREFIXES = ("e2e/", "profiles/", ".state/state.db", "db/game.db", "db/monitor.db")


# ---------------------------------------------------------------- #WRITE parser

def _group(s: str, i: int) -> tuple[str, int]:
    """Parse a brace group starting at s[i] == '{'; return (content, index after '}')."""
    if i >= len(s) or s[i] != "{":
        raise ValueError(f"expected '{{' at {i}")
    depth = 0
    for j in range(i, len(s)):
        c = s[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1:j], j + 1
    raise ValueError("unbalanced braces")


def _skip_ws(s: str, i: int) -> int:
    while i < len(s) and s[i] in " \t\r\n":
        i += 1
    return i


def _value(content: str):
    stripped = content.strip()
    if not stripped.startswith("{"):
        return content
    table: dict = {}
    i = 0
    try:
        while True:
            i = _skip_ws(stripped, i)
            if i >= len(stripped):
                return table
            key, i = _group(stripped, i)
            i = _skip_ws(stripped, i)
            val, i = _group(stripped, i)
            table[key] = _value(val)
    except ValueError:
        return content


def _copy_tree(v):
    return {k: _copy_tree(val) for k, val in v.items()} if isinstance(v, dict) else v


@lru_cache(maxsize=512)
def _parse_write_memo(text: str) -> dict:
    variables: dict = {}
    for m in re.finditer(r"^#VARIABLE ", text, re.M):
        i = _skip_ws(text, m.end())
        try:
            name, i = _group(text, i)
        except ValueError:
            continue
        j = _skip_ws(text, i)
        value = ""
        if j < len(text) and text[j] == "{":
            try:
                raw, _ = _group(text, j)
                value = _value(raw)
            except ValueError:
                value = ""
        variables[name] = value
    return variables


def parse_write(text: str) -> dict:
    """Parse `#VARIABLE` dumps; memoised per process (code/static classes repeat across runs),
    returning fresh dicts so callers like `mask_state` never mutate cached values."""
    return {k: _copy_tree(v) for k, v in _parse_write_memo(text).items()}


# Harness definitions written by e2e/harness/entry.tin (identical in every run): into `_noclass.tin` before the hot
# reload engine, into `class_entry.tin` since (the entry file opens class entry, task 12-10-hot-reload-engine).
HARNESS_DUMPS = ("_noclass.tin", "class_entry.tin")
_HARNESS_DEFS = {("ACTION", "^@@TTE:DUMP@@$"), ("EVENT", "SESSION CREATED")}
# The coverage marker (`inventory.marker`, file `inventory.MARKER_FILE`) as a dump writes it
# (`#line LOG {../cov.log} {949};`): its index is global, so one definition added earlier renumbers
# every later one. The index is masked before hashing; the bot's own `#LINE LOG` is left alone.
# The relative log path (`inventory.MARKER_LOG`, relative to <run>/tree) is written as the run
# directory, `<RUN>/cov.log`: the text a marker with the absolute path hashed as before
# (task 11-08-verify-instrument-cache), so the hashes did not change with the marker's form.
_COV_INDEX = re.compile(r"(#line\s+log\s+\{)((?:[^{}]*/)?cov\.log)(\}\s*\{)\d+(\})", re.I)


def _mask_marker(m: re.Match) -> str:
    from .inventory import MARKER_FILE, MARKER_LOG
    path = f"<RUN>/{MARKER_FILE}" if m.group(2) == MARKER_LOG else m.group(2)
    return f"{m.group(1)}{path}{m.group(3)}<N>{m.group(4)}"


@lru_cache(maxsize=512)
def _definitions(text: str, where: str) -> tuple:
    """`actions.scan_definitions`, memoised per process (task 12-10-verify-speedup-2): a worker runs
    scenario after scenario of one template, and ~94% of their class dumps are the same text (the
    code classes), so only a run's own state is scanned again. A scan error is raised, never cached."""
    from .actions import scan_definitions
    return tuple(scan_definitions(text, where))


@lru_cache(maxsize=512)
def _parse_defs_static(text: str, where: str, harness: bool) -> tuple[tuple[str, str], ...]:
    """`parse_defs` memoised for `Normalizer` calls whose run_dir/repo_root/port are absent from `text`."""
    from .diff import Normalizer
    norm_fn = Normalizer(Path("\x00_STATIC_\x00"), None, None).text
    out: list[tuple[str, str]] = []
    for d in _definitions(text, where):
        if d.nested:
            continue
        if harness and (d.name.startswith("tte_") or (d.kind, d.name) in _HARNESS_DEFS):
            continue
        body = _COV_INDEX.sub(_mask_marker, text[d.body[0]:d.body[1]]) if d.body else ""
        out.append((f"{d.kind}|{d.name}", hashlib.sha1(
            (norm_fn(body) + "\x00" + (d.third or "")).encode("utf-8", "surrogateescape")).hexdigest()))
    return tuple(out)


def parse_defs(text: str, where: str, norm=lambda s: s, harness: bool = False) -> dict[str, str]:
    """Top-level #ACTION/#ALIAS/#FUNCTION/#EVENT/#TICKER of a `#CLASS … WRITE` dump →
    {'KIND|name': sha1(normalised body + third argument)} (`tte diff` facet `defs`).

    `harness`: the file is one of HARNESS_DUMPS, so the harness entry definitions (`tte_*` aliases, the
    DUMP action, the session-log event) are dropped. A coverage marker's index never counts
    (`_COV_INDEX`): only a real body change changes a hash."""
    norm_self = getattr(norm, "__self__", None)
    if (norm_self is not None and getattr(norm_self, "text", None) == norm
            and len(norm_self.run_dir) > 1 and norm_self.run_dir not in text
            and (not norm_self.repo_root or (len(norm_self.repo_root) > 1 and norm_self.repo_root not in text))
            and (not norm_self.port or norm_self.port not in text)):
        return dict(_parse_defs_static(text, where, harness))
    out: dict[str, str] = {}
    for d in _definitions(text, where):
        if d.nested:
            continue
        if harness and (d.name.startswith("tte_") or (d.kind, d.name) in _HARNESS_DEFS):
            continue
        body = _COV_INDEX.sub(_mask_marker, text[d.body[0]:d.body[1]]) if d.body else ""
        out[f"{d.kind}|{d.name}"] = hashlib.sha1(
            (norm(body) + "\x00" + (d.third or "")).encode("utf-8", "surrogateescape")).hexdigest()
    return out


def mask_state(variables: dict) -> dict:
    for harness_var in ("TTE", "info", "_tte_i"):
        variables.pop(harness_var, None)
    prof = variables.get("Profile")
    if isinstance(prof, dict) and "password" in prof:
        prof["password"] = MASKED
    return variables


def lookup(state: dict, path: str):
    """`Char[State][hp]` → state['Char']['State']['hp']; raises KeyError if absent."""
    m = re.match(r"^([^\[]+)((?:\[[^\]]*\])*)$", path.strip())
    if not m:
        raise KeyError(path)
    cur = state[m.group(1)]
    for key in re.findall(r"\[([^\]]*)\]", m.group(2)):
        if not isinstance(cur, dict):
            raise KeyError(path)
        cur = cur[key]
    return cur


# ---------------------------------------------------------------- DB / files

def dump_db(path: Path) -> list[str]:
    """A value that is not UTF-8 (a room key cut inside a GBK character, task 12-12-title-head-cut) is dumped
    with its bad bytes as \\xHH instead of failing the run."""
    if not path.exists():
        return []
    kw = dict(capture_output=True, text=True, encoding="utf-8", errors="backslashreplace")
    res = subprocess.run(["sqlite3", f"file:{path}?mode=ro", ".dump"], **kw)
    if res.returncode != 0:  # older sqlite3 without URI support on the CLI
        res = subprocess.run(["sqlite3", str(path), ".dump"], **kw)
    lines = [ln for ln in res.stdout.splitlines() if ln and ln not in ("BEGIN TRANSACTION;", "COMMIT;")]
    return sorted(lines)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(tree: Path):
    """(rel, path, lstat) of every regular file of `tree` outside MANIFEST_SKIP_PREFIXES, as
    `tree.rglob("*")` + `is_file() and not is_symlink()` found them: no symlink, no symlinked
    directory entered. A directory every path under which is skipped is not entered at all (`e2e/`
    holds most of the tree; task 12-10-verify-speedup-2)."""
    stack = [(str(tree), "")]
    while stack:
        path, rel = stack.pop()
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError:
            continue
        for e in entries:
            r = rel + e.name
            if e.is_dir(follow_symlinks=False):
                if not (r + "/").startswith(MANIFEST_SKIP_PREFIXES):
                    stack.append((e.path, r + "/"))
            elif e.is_file(follow_symlinks=False) and not r.startswith(MANIFEST_SKIP_PREFIXES):
                yield r, e.path, e.stat(follow_symlinks=False)


def manifest(tree: Path, stats: dict | None = None, reuse: dict | None = None,
             seed: dict | None = None) -> dict[str, dict]:
    """{rel: {size, sha256}} of the tree's files. `stats` (out): rel → (stat key, sha256);
    `reuse` (in, an earlier `stats` of the same tree): a file whose size, mtime, ctime and inode
    are unchanged keeps its earlier hash instead of being read again (ctime moves on every write
    and every utime, so a rewrite is always hashed). `seed` (in, `template_seed` of the tree this
    one is an APFS clone of; clonefile keeps size and mtime): a file with the template file's size
    and mtime keeps the template's hash; one the run wrote since has a new mtime and is read."""
    out = {}
    for rel, path, st in _files(Path(tree)):
        key = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
        old = reuse.get(rel) if reuse else None
        if old is not None and old[0] == key:
            sha = old[1]
        elif seed is not None and (s := seed.get(rel)) is not None and s[0] == key[:2]:
            sha = s[1]
        else:
            sha = _sha(Path(path))
        if stats is not None:
            stats[rel] = (key, sha)
        out[rel] = {"size": st.st_size, "sha256": sha}
    return out


_SEEDS: dict[str, dict] = {}


def template_seed(tree: Path) -> dict:
    """rel → ((size, mtime_ns), sha256) of a finished template tree (`sandbox.Templates`, never
    written once its runs start), hashed once per process and tree (task 12-10-verify-speedup-2)."""
    k = str(tree)
    if k not in _SEEDS:
        stats: dict = {}
        manifest(tree, stats)
        _SEEDS[k] = {rel: (key[:2], sha) for rel, (key, sha) in stats.items()}
    return _SEEDS[k]


def files_changed(tree: Path, before: dict[str, dict], stats: dict | None = None) -> list[dict]:
    """`stats`: the `stats` of the manifest `before` (its unchanged files are not read again)."""
    after = manifest(tree, reuse=stats)
    changes = []
    for rel in sorted(set(before) | set(after)):
        a, b = before.get(rel), after.get(rel)
        if a == b:
            continue
        kind = "created" if a is None else "deleted" if b is None else "modified"
        entry = {"path": rel, "change": kind}
        if b is not None:
            entry.update(b)
            data = (tree / rel).read_bytes()[:4000]
            try:
                entry["head"] = data.decode("utf-8")
            except UnicodeDecodeError:
                entry["head"] = None
        changes.append(entry)
    return changes


# ---------------------------------------------------------------- asserts

def _num(v):
    return float(str(v).strip())


def _check_state(a: dict, art: dict):
    session = a.get("session", "s1")
    path, op, want = a["path"], a.get("op", "nonempty"), a.get("value")
    try:
        actual = lookup(art["state"].get(session, {}), path)
    except KeyError:
        return op == "missing", "<missing>"
    text = actual if isinstance(actual, str) else json.dumps(actual, ensure_ascii=False)
    ops = {
        "exists": lambda: True,
        "missing": lambda: False,
        "nonempty": lambda: text not in ("", "{}"),
        "empty": lambda: text in ("", "{}"),
        "eq": lambda: text == str(want),
        "ne": lambda: text != str(want),
        "contains": lambda: str(want) in text,
        "matches": lambda: re.search(str(want), text) is not None,
        "gt": lambda: _num(text) > _num(want),
        "ge": lambda: _num(text) >= _num(want),
        "lt": lambda: _num(text) < _num(want),
        "le": lambda: _num(text) <= _num(want),
    }
    if op not in ops:
        raise ValueError(f"unknown state op {op!r}")
    try:
        return ops[op](), text
    except ValueError:
        return False, text


def _check_commands(a: dict, art: dict):
    cmds = art["commands"]
    op, want = a.get("op", "contains"), a.get("value")
    items = want if isinstance(want, list) else [want]
    if op == "contains":
        return all(w in cmds for w in items), cmds
    if op == "not_contains":
        return all(w not in cmds for w in items), cmds
    if op == "contains_in_order":
        it = iter(cmds)
        return all(any(c == w for c in it) for w in items), cmds
    if op == "count":
        n = sum(1 for c in cmds if c == want)
        if "n" in a:
            return n == int(a["n"]), n
        return int(a.get("min", 0)) <= n <= int(a.get("max", 10**9)), n
    raise ValueError(f"unknown commands op {op!r}")


def _check_text(a: dict, text: str):
    op, want = a.get("op", "contains"), str(a.get("value", ""))
    if op == "contains":
        return want in text, None
    if op == "not_contains":
        return want not in text, None
    if op == "matches":
        return re.search(want, text, re.M) is not None, None
    if op == "not_matches":
        return re.search(want, text, re.M) is None, None
    raise ValueError(f"unknown text op {op!r}")


def _tree_file(a: dict, art: dict) -> tuple[Path | None, str | None]:
    """Resolve the assert's tree-relative `path`: (file, None), or (None, reason) if it escapes or is missing."""
    tree = art["tree"].resolve()
    f = (tree / a["path"]).resolve()
    if not f.is_relative_to(tree):
        return None, f"{a['path']} escapes the tree"
    if not f.is_file():
        return None, f"{a['path']} missing"
    return f, None


def _check_file(a: dict, art: dict):
    """Any tree-relative file (`path` must stay inside the tree) checked with the session_log text ops.

    A `*` / `?` / `[` in `path` is a glob (for names with a run-time part, e.g. an incident id): every
    matching file inside the tree, in name order, joined into one text. A missing file (no match) fails
    every op, including not_contains / not_matches."""
    if any(ch in a["path"] for ch in "*?["):
        tree = art["tree"].resolve()
        if Path(a["path"]).is_absolute() or ".." in Path(a["path"]).parts:
            return False, f"{a['path']} escapes the tree"
        files = sorted(p for p in tree.glob(a["path"]) if p.resolve().is_relative_to(tree) and p.is_file())
        if not files:
            return False, f"{a['path']} missing"
        return _check_text(a, "".join(p.read_bytes().decode("utf-8", "replace") for p in files))
    f, why = _tree_file(a, art)
    if f is None:
        return False, why
    return _check_text(a, f.read_bytes().decode("utf-8", "replace"))


def _check_capture_log(a: dict, art: dict):
    """Bot capture log (`path`, tree-relative) vs the fake MUD wire (logimport.compare_with_wire)."""
    from .logimport import compare_with_wire, load_wire, read_log
    log, why = _tree_file(a, art)
    if log is None:
        return False, why
    return compare_with_wire(read_log(log), load_wire(art["wire"]),
                             art["commands"], a.get("until"))


def _check_world(a: dict, art: dict):
    """Fake MUD room graph: `path = 'room'` (final room id) or `'moves'` (directions in order)."""
    path, op, want = a.get("path", "room"), a.get("op", "eq"), a.get("value")
    if path not in ("room", "moves"):
        raise ValueError(f"world path must be 'room' or 'moves', got {path!r}")
    actual = art["world"][path]
    if op == "eq":
        return actual == want, actual
    if op == "ne":
        return actual != want, actual
    if op == "contains" and path == "moves":
        return want in actual, actual
    raise ValueError(f"unknown world op {op!r} for {path!r}")


def _check_sim(a: dict, art: dict):
    """The [sim] simulator's final state (`path` = a dot path into its state(); ops as `state`)."""
    from .sim import lookup
    if art.get("sim") is None:
        raise ValueError("the scenario has no [sim]")
    try:
        actual = lookup(art["sim"], a["path"])
    except KeyError:
        actual = None
    op, want = a.get("op", "eq"), a.get("value")
    if actual is None:
        return op == "missing", "<missing>"
    text = actual if isinstance(actual, str) else json.dumps(actual, ensure_ascii=False)
    ops = {"exists": lambda: True, "missing": lambda: False, "eq": lambda: text == str(want),
           "ne": lambda: text != str(want), "contains": lambda: str(want) in text,
           "matches": lambda: re.search(str(want), text) is not None}
    if op not in ops:
        raise ValueError(f"unknown sim op {op!r}")
    return ops[op](), text


def evaluate(asserts: list[dict], art: dict) -> list[dict]:
    results = []
    for a in asserts:
        kind = a["kind"]
        # `covers` (coverage claims) never changes an assert's identity in verdict.json / tte diff.
        desc = a.get("desc") or json.dumps({k: v for k, v in a.items() if k not in ("desc", "covers")},
                                           ensure_ascii=False)
        try:
            if kind == "state":
                ok, actual = _check_state(a, art)
            elif kind == "commands":
                ok, actual = _check_commands(a, art)
            elif kind == "unmatched":
                op = a.get("op", "empty")
                ok = not art["unmatched"] if op == "empty" else len(art["unmatched"]) == int(a.get("n", 0))
                actual = art["unmatched"]
            elif kind in ("session_log", "tty", "tty_raw"):
                ok, actual = _check_text(a, art[kind])
            elif kind == "external_calls":
                calls = art["external_calls"]
                op = a.get("op", "empty")
                if op == "empty":
                    ok = not calls
                elif op == "count":
                    ok = len(calls) == int(a["n"])
                else:
                    ok = any(c.get("tool") == a.get("value") for c in calls)
                actual = [c.get("tool") for c in calls]
            elif kind == "connections":
                ok = art["connections"] == int(a["n"]) if "n" in a else art["connections"] >= int(a.get("min", 1))
                actual = art["connections"]
            elif kind == "file":
                ok, actual = _check_file(a, art)
            elif kind == "capture_log":
                ok, actual = _check_capture_log(a, art)
            elif kind == "world":
                ok, actual = _check_world(a, art)
            elif kind == "sim":
                ok, actual = _check_sim(a, art)
            elif kind == "steps":
                ok = art["steps_done"] == art["steps_total"]
                actual = f"{art['steps_done']}/{art['steps_total']}"
            else:
                raise ValueError(kind)
        except (ValueError, KeyError) as exc:
            ok, actual = False, f"assert error: {exc}"
        if isinstance(actual, list) and len(actual) > 40:
            actual = actual[:40] + [f"... {len(actual) - 40} more"]
        results.append({"kind": kind, "desc": desc, "ok": bool(ok), "actual": actual})
    return results
