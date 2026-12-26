"""`tte diff`: side effects of the working tree vs a base revision (design.md §8).

Each scenario runs twice on the base revision (product code from REV, harness
and scenarios from the working tree) and once on the working tree. Artifacts
are normalised (epochs, timestamps, run paths, ports, addresses), then compared
per facet: verdict, commands, state, definitions, state DB, monitor DB, files,
external calls, unmatched commands, screen output (tty) and session log.
Anything that already differs between the two base runs is noise and reported
separately, never as a change.
"""

from __future__ import annotations

import difflib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .procpool import run_scenario  # a worker process per run (procpool.py)
from .scenario import discover, load
from .util import REPO_ROOT, RUNS_DIR, clean_terminal, new_run_id, read_text, run, write_json

_EPOCH_US = re.compile(r"(?<!\d)1[5-9]\d{14}(?!\d)")
_EPOCH_MS = re.compile(r"(?<!\d)1[5-9]\d{11}(?!\d)")
_EPOCH = re.compile(r"(?<!\d)1[5-9]\d{8}(?!\d)")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?: \[[A-Z]{2,5}\])?")
_STAMP = re.compile(r"(?<!\d)\d{8}_\d{6}(?!\d)")
_RUN_ID = re.compile(r"run-[A-Za-z0-9_]+-\d{8}-\d{6}-[0-9a-f]{6}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{6,}")
# Single-pass Normalizer regex (preserves sequential precedence for disjoint/non-overlapping tokens;
# addresses with epoch-length hex suffixes are handled via the `ADDR` match callback below).
_NORM_RE = re.compile(
    r"(?P<RUN_ID>run-[A-Za-z0-9_]+-\d{8}-\d{6}-[0-9a-f]{6})"
    r"|(?P<TIME>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?: \[[A-Z]{2,5}\])?)"
    r"|(?P<STAMP>(?<!\d)\d{8}_\d{6}(?!\d))"
    r"|(?P<EPOCH_US>(?<!\d)1[5-9]\d{14}(?!\d))"
    r"|(?P<EPOCH_MS>(?<!\d)1[5-9]\d{11}(?!\d))"
    r"|(?P<EPOCH>(?<!\d)1[5-9]\d{8}(?!\d))"
    r"|(?P<ADDR>0x[0-9a-fA-F]{6,})"
)
_NORM_TAGS = {
    "RUN_ID": "<RUN_ID>", "TIME": "<TIME>", "STAMP": "<STAMP>",
    "EPOCH_US": "<EPOCH_US>", "EPOCH_MS": "<EPOCH_MS>", "EPOCH": "<EPOCH>", "ADDR": "<ADDR>",
}


def _norm_sub(m: re.Match) -> str:
    tag = m.lastgroup
    if tag == "ADDR":
        # Preserve sequential order where _EPOCH_US/_EPOCH_MS/_EPOCH ran before _ADDR (e.g. 0x1700000000).
        val = m.group(0)
        tail = val[2:]
        if _EPOCH_US.fullmatch(tail):
            return "0x<EPOCH_US>"
        if _EPOCH_MS.fullmatch(tail):
            return "0x<EPOCH_MS>"
        if _EPOCH.fullmatch(tail):
            return "0x<EPOCH>"
    return _NORM_TAGS[tag]


# Echo of a sent command (pkg/event_bus/event_bus.tin:39): the number after *** is the size of the
# sliding command window, which depends on timing, not on what was sent (commands.txt has that).
_CMD_WINDOW = re.compile(r"(输入指令: .* \*\*\* )\d+(/\d+)$")


class Normalizer:
    def __init__(self, run_dir: Path, port: int | None, repo_root: Path | str | None = None):
        self.run_dir = str(run_dir)
        self.port = str(port) if port else None
        # Runs of other worktrees (shared cache, runcache.py) embed their own repository root.
        self.repo_root = str(repo_root) if repo_root else None
        self._port_re = re.compile(rf"(?<!\d){re.escape(self.port)}(?!\d)") if self.port else None
        self._cache: dict[str, str] = {}

    def text(self, s: str) -> str:
        cached = self._cache.get(s) if len(s) <= 256 else None
        if cached is not None:
            return cached
        orig = s
        if self.run_dir in s:
            s = s.replace(self.run_dir, "<RUN>")
        if self.repo_root and self.repo_root in s:
            s = s.replace(self.repo_root, "<REPO>")
        if len(s) >= 8:
            s = _NORM_RE.sub(_norm_sub, s)
        if self.port and s == self.port:
            s = "<PORT>"
        if len(orig) <= 256:
            if len(self._cache) >= 50000:
                self._cache.clear()
            self._cache[orig] = s
        return s

    def free(self, s: str) -> str:
        """`text` for free text (file content, log lines): the port is masked inside it too."""
        s = self.text(s)
        if self._port_re is not None:
            s = self._port_re.sub("<PORT>", s)
        return s

    def line(self, s: str) -> str:
        """One line of tty / session log output."""
        return _CMD_WINDOW.sub(r"\1<N>\2", self.free(s).rstrip())


def _flatten(obj, prefix: str, out: dict) -> None:
    if isinstance(obj, dict) and obj:
        for k, v in obj.items():
            _flatten(v, f"{prefix}[{k}]" if prefix else str(k), out)
    else:
        out[prefix] = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)


_DEFER_STATE = threading.local()


def _ignored(key: str, ignore: tuple[str, ...] | list[str]) -> bool:
    return any(key == ig or key.startswith(ig + "[") for ig in ignore)


class _RawState:
    """Lazy wrapper around `state.json`: defers flattening identical large subtrees until diffed."""

    def __init__(self, raw: dict, text: str, norm: Normalizer, ignore: tuple[str, ...]):
        self.raw = raw
        self.text = text
        self.norm = norm
        self.ignore = ignore
        self._flat: dict[str, str] | None = None

    def materialize(self) -> dict[str, str]:
        if self._flat is None:
            state: dict[str, str] = {}
            ignore = self.ignore
            norm_text = self.norm.text
            for session, variables in self.raw.items():
                flat: dict = {}
                _flatten(variables, "", flat)
                for key, value in flat.items():
                    if _ignored(key, ignore):
                        continue
                    state[f"{session}:{norm_text(key)}"] = norm_text(value)
            self._flat = state
        return self._flat


def _prefixes(key: str) -> list[str]:
    out = []
    idx = key.find("[")
    while idx != -1:
        out.append(key[:idx])
        idx = key.find("[", idx + 1)
    return out


def _norm_flat_branch(session: str, prefix: str, obj, norm: Normalizer, ignore: tuple[str, ...],
                      out: dict[str, str]) -> None:
    flat: dict = {}
    _flatten(obj, prefix, flat)
    norm_text = norm.text
    for key, value in flat.items():
        if _ignored(key, ignore):
            continue
        out[f"{session}:{norm_text(key)}"] = norm_text(value)


def _count_port_tokens(obj, port_set: set[str], counts: dict[str, int], count_key: str | None = None) -> None:
    if count_key is not None and count_key in port_set:
        counts[count_key] = counts.get(count_key, 0) + 1
    if isinstance(obj, dict) and obj:
        for k, v in obj.items():
            ks = str(k)
            if ks in port_set:
                counts[ks] = counts.get(ks, 0) + 1
            _count_port_tokens(v, port_set, counts)
    elif isinstance(obj, str):
        if obj in port_set:
            counts[obj] = counts.get(obj, 0) + 1
    else:
        s = json.dumps(obj, ensure_ascii=False)
        if s in port_set:
            counts[s] = counts.get(s, 0) + 1


def _diff_raw_node(session: str, prefix: str, a_obj, b_obj, a_norm: Normalizer, b_norm: Normalizer,
                   ignore: tuple[str, ...], flat_a: dict[str, str], flat_b: dict[str, str],
                   deferred_equal: list[tuple[str, str]],
                   port_set: set[str] | None = None,
                   ca: dict[str, int] | None = None, cb: dict[str, int] | None = None) -> None:
    if isinstance(a_obj, dict) and a_obj and isinstance(b_obj, dict) and b_obj:
        all_keys = dict.fromkeys((*a_obj.keys(), *b_obj.keys()))
        for k in all_keys:
            child_prefix = f"{prefix}[{k}]" if prefix else str(k)
            in_a, in_b = k in a_obj, k in b_obj
            ks = str(k) if port_set else None
            if _ignored(child_prefix, ignore):
                if port_set:
                    if in_a and ca is not None:
                        _count_port_tokens(a_obj[k], port_set, ca, ks)
                    if in_b and cb is not None:
                        _count_port_tokens(b_obj[k], port_set, cb, ks)
                continue
            if in_a and in_b:
                va, vb = a_obj[k], b_obj[k]
                if va == vb:
                    deferred_equal.append((session, child_prefix))
                    continue
                if port_set and ks in port_set:
                    if ca is not None:
                        ca[ks] = ca.get(ks, 0) + 1
                    if cb is not None:
                        cb[ks] = cb.get(ks, 0) + 1
                _diff_raw_node(session, child_prefix, va, vb, a_norm, b_norm, ignore,
                               flat_a, flat_b, deferred_equal, port_set, ca, cb)
            elif in_a:
                if port_set and ca is not None:
                    _count_port_tokens(a_obj[k], port_set, ca, ks)
                _norm_flat_branch(session, child_prefix, a_obj[k], a_norm, ignore, flat_a)
            else:
                if port_set and cb is not None:
                    _count_port_tokens(b_obj[k], port_set, cb, ks)
                _norm_flat_branch(session, child_prefix, b_obj[k], b_norm, ignore, flat_b)
        return
    if a_obj is not _MISSING:
        if port_set and ca is not None:
            _count_port_tokens(a_obj, port_set, ca)
        _norm_flat_branch(session, prefix, a_obj, a_norm, ignore, flat_a)
    if b_obj is not _MISSING:
        if port_set and cb is not None:
            _count_port_tokens(b_obj, port_set, cb)
        _norm_flat_branch(session, prefix, b_obj, b_norm, ignore, flat_b)


_MISSING = object()


def _has_differing_path_needle(a: _RawState, b: _RawState) -> bool:
    needles: list[str] = []
    if a.norm.run_dir != b.norm.run_dir:
        needles.extend(s for s in (a.norm.run_dir, b.norm.run_dir) if s)
    if a.norm.repo_root != b.norm.repo_root:
        needles.extend(s for s in (a.norm.repo_root, b.norm.repo_root) if s)
    for n in needles:
        if n in a.text or n in b.text:
            return True
        esc = json.dumps(n, ensure_ascii=False)[1:-1]
        if esc != n and (esc in a.text or esc in b.text):
            return True
    return False


def _port_token_totals(ports: tuple[str, ...], text_a: str, text_b: str,
                       seen_a: dict[str, int], seen_b: dict[str, int]) -> bool:
    """True when every port token occurrence in `text_a`/`text_b` is accounted for in `seen_a`/`seen_b`.
    Checks ultra-fast C `str.count` first and only invokes the JSON-token regex if a substring
    count exceeds `seen` (e.g. a 5-digit port appearing as digits inside a timestamp)."""
    for p in ports:
        sub_a = text_a.count(p)
        sub_b = text_b.count(p)
        if sub_a == seen_a.get(p, 0) and sub_b == seen_b.get(p, 0):
            continue
        rx = re.compile(rf'(?:"{re.escape(p)}"|(?<=[: \[,]){re.escape(p)}(?=[,}}\]\s]))')
        if (len(rx.findall(text_a)) if sub_a else 0) != seen_a.get(p, 0):
            return False
        if (len(rx.findall(text_b)) if sub_b else 0) != seen_b.get(p, 0):
            return False
    return True


def _raw_state_diff(a: _RawState, b: _RawState) -> dict:
    if a.ignore != b.ignore or _has_differing_path_needle(a, b):
        return _dict_diff_plain(a.materialize(), b.materialize())
    ports = tuple(dict.fromkeys(p for p in (a.norm.port, b.norm.port) if p)) if a.norm.port != b.norm.port else ()
    port_set = set(ports)
    seen_a: dict[str, int] = {}
    seen_b: dict[str, int] = {}
    flat_a: dict[str, str] = {}
    flat_b: dict[str, str] = {}
    deferred: list[tuple[str, str]] = []
    ignore = a.ignore
    for session in dict.fromkeys((*a.raw.keys(), *b.raw.keys())):
        va = a.raw.get(session, _MISSING)
        vb = b.raw.get(session, _MISSING)
        if va is _MISSING:
            if port_set:
                _count_port_tokens(vb, port_set, seen_b, session)
            _norm_flat_branch(session, "", vb, b.norm, ignore, flat_b)
            continue
        if vb is _MISSING:
            if port_set:
                _count_port_tokens(va, port_set, seen_a, session)
            _norm_flat_branch(session, "", va, a.norm, ignore, flat_a)
            continue
        if va == vb:
            continue
        _diff_raw_node(session, "", va, vb, a.norm, b.norm, ignore, flat_a, flat_b,
                       deferred, port_set or None, seen_a, seen_b)
    if ports and not _port_token_totals(ports, a.text, b.text, seen_a, seen_b):
        return _dict_diff_plain(a.materialize(), b.materialize())
    if deferred and (flat_a or flat_b):
        # Collision guard: fall back to full materialization if a skipped subtree's normalized key prefix
        # intersects any normalized key emitted from a differing sibling branch (preserves overwrite order).
        touched = set(flat_a) | set(flat_b)
        touched_prefixes = {p for k in touched for p in _prefixes(k)}
        for session, prefix in deferred:
            norm_pfx = f"{session}:{a.norm.text(prefix)}"
            if norm_pfx in touched or norm_pfx in touched_prefixes or any(p in touched for p in _prefixes(norm_pfx)):
                return _dict_diff_plain(a.materialize(), b.materialize())
    return _dict_diff_plain(flat_a, flat_b)


def load_facets(run_dir: Path, ignore: list[str], origin: dict | None = None) -> dict:
    """Artifacts of one run → normalised, comparable facets. `origin` = meta of a cached run
    (runcache.get): its artifacts embed the directory and repository it ran in, not `run_dir`."""
    verdict = json.loads(read_text(run_dir / "verdict.json") or "{}")
    norm = Normalizer(origin["run_dir"] if origin else run_dir, verdict.get("port"),
                      origin["repo_root"] if origin else REPO_ROOT)
    state_text = read_text(run_dir / "state.json")
    state_raw = json.loads(state_text or "{}")
    if getattr(_DEFER_STATE, "on", False):
        state: dict[str, str] | _RawState = _RawState(state_raw, state_text, norm, tuple(ignore))
    else:
        state = _RawState(state_raw, state_text, norm, tuple(ignore)).materialize()
    files = {}
    for f in json.loads(read_text(run_dir / "files.json") or "[]"):
        content = f.get("head")
        if content is not None and f.get("size", 0) > len(content.encode()):
            # head is the first 4000 bytes (collect.files_changed): a cut line may hold half a timestamp
            content = content[:content.rfind("\n") + 1]
        files[norm.text(f["path"])] = f"{f['change']}: " + (norm.free(content) if content is not None
                                                            else f"<binary {f.get('size')}B>")
    calls = [json.loads(ln) for ln in read_text(run_dir / "external_calls.jsonl").splitlines() if ln.strip()]
    defs = {f"{session}:{norm.text(key)}": value
            for session, table in json.loads(read_text(run_dir / "defs.json") or "{}").items()
            for key, value in table.items()}
    return {
        "verdict": {"status": verdict.get("status", "MISSING"),
                    **{f"assert: {a['desc']}": "ok" if a["ok"] else "FAILED" for a in verdict.get("asserts", [])}},
        "commands": [norm.text(c) for c in read_text(run_dir / "commands.txt").splitlines()],
        "unmatched": [norm.text(c) for c in verdict.get("unmatched", [])],
        "state": state,
        "state_db": sorted({norm.text(ln) for ln in read_text(run_dir / "state_db.sql").splitlines() if ln}),
        "monitor_db": sorted({norm.text(ln) for ln in read_text(run_dir / "monitor_db.sql").splitlines() if ln}),
        "files": files,
        "external_calls": [norm.text(json.dumps([c.get("tool"), c.get("argv")], ensure_ascii=False))
                           for c in calls],
        "defs": defs,
        "tty": [norm.line(ln) for ln in clean_terminal(read_text(run_dir / "tty.log")).splitlines()],
        "session_log": [norm.line(ln) for ln in read_text(run_dir / "session.log").splitlines()],
    }


# ---------------------------------------------------------------- comparison

def _dict_diff_plain(a: dict, b: dict) -> dict:
    out = {}
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            out[k] = {"base": a.get(k, "<absent>"), "candidate": b.get(k, "<absent>")}
    return out


def _dict_diff(a: dict | _RawState, b: dict | _RawState) -> dict:
    if isinstance(a, _RawState) and isinstance(b, _RawState):
        return _raw_state_diff(a, b)
    if isinstance(a, _RawState):
        a = a.materialize()
    if isinstance(b, _RawState):
        b = b.materialize()
    return _dict_diff_plain(a, b)


def _seq_hunks(a: list, b: list) -> list[dict]:
    hunks = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag != "equal":
            hunks.append({"op": tag, "at": i1, "base": a[i1:i2], "candidate": b[j1:j2]})
    return hunks


def _set_diff(a: list, b: list) -> dict:
    sa, sb = set(a), set(b)
    return {"removed": sorted(sa - sb), "added": sorted(sb - sa)}


DICT_FACETS = ("verdict", "state", "defs", "files")
SEQ_FACETS = ("commands", "unmatched", "external_calls", "tty", "session_log")
SET_FACETS = ("state_db", "monitor_db")


def compare(base1: dict, base2: dict, cand: dict) -> dict:
    """Per facet: {'changes': …, 'noise': …} where noise = base1 vs base2 differences."""
    same_base = base1 is base2
    result = {}
    for facet in DICT_FACETS:
        noise = {} if same_base else _dict_diff(base1[facet], base2[facet])
        diff_cand = _dict_diff(base1[facet], cand[facet])
        changes = diff_cand if not noise else {k: v for k, v in diff_cand.items() if k not in noise}
        result[facet] = {"changes": changes, "noise": noise}
    for facet in SEQ_FACETS:
        if same_base or base1[facet] == base2[facet]:
            noise = []
            changes = [] if base1[facet] == cand[facet] else _seq_hunks(base1[facet], cand[facet])
        else:
            noise = _seq_hunks(base1[facet], base2[facet])
            noise_keys = {json.dumps([h["base"], h["candidate"]], ensure_ascii=False) for h in noise}
            noisy_items = {x for h in noise for x in h["base"] + h["candidate"]}
            changes = []
            for h in _seq_hunks(base1[facet], cand[facet]):
                key = json.dumps([h["base"], h["candidate"]], ensure_ascii=False)
                if key in noise_keys or (set(h["base"] + h["candidate"]) <= noisy_items):
                    continue
                changes.append(h)
        result[facet] = {"changes": changes, "noise": noise}
    for facet in SET_FACETS:
        if same_base or base1[facet] == base2[facet]:
            noise = {"removed": [], "added": []}
            d = {"removed": [], "added": []} if base1[facet] == cand[facet] else _set_diff(base1[facet], cand[facet])
            changes = d
        else:
            noise = _set_diff(base1[facet], base2[facet])
            noisy = set(noise["removed"]) | set(noise["added"])
            d = _set_diff(base1[facet], cand[facet])
            changes = {k: [x for x in v if x not in noisy] for k, v in d.items()}
        result[facet] = {"changes": changes if any(changes.values()) else {}, "noise": noise}
    return result


def compare_many(bases: list[dict], cand: dict) -> dict:
    """`compare` with more than two base samples (cached runs, task 10-11-verify-fast): noise is
    everything that differs between bases[0] and any other sample; a change has to survive all."""
    if len(bases) < 2:
        return compare(bases[0], bases[0], cand)
    results = [compare(bases[0], other, cand) for other in bases[1:]]
    out = {}
    for facet in results[0]:
        parts = [r[facet] for r in results]
        if facet in DICT_FACETS:
            changes = {k: v for k, v in parts[0]["changes"].items() if all(k in p["changes"] for p in parts)}
            noise = {k: v for p in parts for k, v in p["noise"].items()}
        elif facet in SEQ_FACETS:
            def key(h):
                return json.dumps([h["at"], h["base"], h["candidate"]], ensure_ascii=False)
            keep = set.intersection(*({key(h) for h in p["changes"]} for p in parts))
            changes = [h for h in parts[0]["changes"] if key(h) in keep]
            seen, noise = set(), []
            for p in parts:
                for h in p["noise"]:
                    if key(h) not in seen:
                        seen.add(key(h))
                        noise.append(h)
        else:
            changes = {k: [x for x in parts[0]["changes"].get(k, []) if all(x in p["changes"].get(k, []) for p in parts)]
                       for k in ("removed", "added")}
            changes = changes if any(changes.values()) else {}
            noise = {k: sorted({x for p in parts for x in p["noise"].get(k, [])}) for k in ("removed", "added")}
        out[facet] = {"changes": changes, "noise": noise}
    return out


def identical_result() -> dict:
    """`compare(f, f, f)` for any facets f: what a candidate compared with itself gives (task
    12-11-verify-100x D2), without loading its facets."""
    empty = {**{f: {} for f in DICT_FACETS}, **{f: [] for f in SEQ_FACETS}, **{f: [] for f in SET_FACETS}}
    return compare(empty, empty, empty)


def has_changes(facets: dict) -> bool:
    return any(bool(f["changes"]) for f in facets.values())


def noise_count(facets: dict) -> int:
    n = 0
    for f in facets.values():
        noise = f["noise"]
        n += sum(len(v) for v in noise.values()) if isinstance(noise, dict) and set(noise) <= {"removed", "added"} \
            else len(noise)
    return n


# ---------------------------------------------------------------- report

def _md_facet(name: str, facet: dict) -> list[str]:
    ch = facet["changes"]
    if not ch:
        return []
    lines = [f"#### {name}"]
    if name in DICT_FACETS:
        for k, v in list(ch.items())[:200]:
            lines.append(f"- `{k}`: `{_short(v['base'])}` → `{_short(v['candidate'])}`")
    elif name in SEQ_FACETS:
        for h in ch[:100]:
            lines.append(f"- {h['op']} at #{h['at']}: {json.dumps(h['base'], ensure_ascii=False)} → "
                         f"{json.dumps(h['candidate'], ensure_ascii=False)}")
    else:
        for x in ch.get("removed", [])[:100]:
            lines.append(f"- removed: `{_short(x)}`")
        for x in ch.get("added", [])[:100]:
            lines.append(f"- added: `{_short(x)}`")
    lines.append("")
    return lines


def _short(v, n: int = 160) -> str:
    s = str(v).replace("\n", "\\n").replace("`", "'")
    return s if len(s) <= n else s[:n] + f"…(+{len(s) - n})"


def render_md(report: dict) -> str:
    out = [f"# tte diff: {report['base']} → working tree", "",
           f"- base revision: `{report['base_rev']}`",
           f"- clock: {report['clock']} (base and candidate runs alike)",
           f"- scenarios: {len(report['scenarios'])}, changed: {report['changed']}, "
           f"exit code: {report['exit_code']}",
           f"- candidates reused from the cache (identical inputs): {report.get('cand_reused', 0)}; "
           f"inputs identical to the base (no base run): {report.get('same_inputs', 0)}", ""]
    for sc in report["scenarios"]:
        verdicts = " / ".join(f"{k}={v}" for k, v in sc["statuses"].items())
        out.append(f"## {sc['name']} — {'CHANGED' if sc['changed'] else 'no change'} ({verdicts})")
        out.append("")
        for facet in DICT_FACETS + SEQ_FACETS + SET_FACETS:
            out += _md_facet(facet, sc["facets"][facet])
        out.append(f"Noise (differs between the two base runs, ignored): {sc['noise']} item(s)"
                   + (f"; see diff.json" if sc["noise"] else ""))
        runs = sc["runs"]
        cached = sc.get("cached", [])
        more = [f"`{v}`" for k, v in runs.items() if k not in ("base1", "cand")]
        if sc.get("same_inputs"):
            base2 = "no base run (inputs identical to the base: the candidate is its own base)"
        elif more:
            base2 = ", ".join(more)
        elif sc["changed"]:
            base2 = "no base2 (logical clock: repeated runs are identical, nothing to filter)"
        else:
            base2 = "base2 not needed (candidate equals base1)"
        out.append(f"Runs: base `{runs['base1']}`, {base2}, candidate `{runs['cand']}`"
                   + (f"; from the cache: {', '.join(cached)}" if cached else ""))
        out.append("")
    if report["errors"]:
        out.append("## Errors")
        out += [f"- {e}" for e in report["errors"]]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- driver

def _rel(p: Path) -> str:
    try:
        return str(Path(p).relative_to(REPO_ROOT))
    except ValueError:
        return str(p)  # a cache entry outside this worktree


def clone_run_dir(src: Path, dst: Path) -> bool:
    """Copy a cached run directory to `dst` (APFS clone on macOS, else a plain copy). False, and no
    `dst` left behind, when it fails or `dst` already exists."""
    import shutil
    import sys

    from .sandbox import _clonefile
    src, dst = Path(src), Path(dst)
    if dst.exists():
        return False
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin" and _clonefile(src, dst):
            return True
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, symlinks=True)
        return True
    except OSError:
        shutil.rmtree(dst, ignore_errors=True)
        return False


class _Obtainer:
    """Runs (or, with a cache, looks up) one role of one scenario. Roles: cand = working tree,
    base1 / base2 = `base_rev` (cached samples in slot order). Only PASS runs whose inputs did not
    change while they ran go into the cache (runcache.put, Keyer.key_still_valid).

    A base sample is never one of this invocation's own runs (`own`) nor a cached run already used
    for the scenario (`used`): when the working tree and the base have the same key (an e2e-only
    change, a clean tree) the candidate's stored copy would otherwise become base1, or base1's copy
    base2 (an empty noise filter)."""

    def __init__(self, base_rev: str, cand_dir, base_dir, use_cache: bool, coverage: bool, clock: str,
                 names=()):
        from . import runcache
        from .sandbox import Templates
        self.rc = runcache
        self.names = list(names)
        # one sandbox per source, cloned by each run; every key of a source is taken before its copy
        self.templates = Templates(before_build=self._key_all, coverage=coverage)
        self.base_rev, self.cand_dir, self.base_dir = base_rev, cand_dir, base_dir
        self.coverage, self.clock = coverage, clock  # one clock for every role (task 10-12-e2e-clock §6)
        self.keyer = runcache.Keyer("coverage" if coverage else "plain", clock) if use_cache else None
        self.keys: dict = {}
        self.own: set[str] = set()  # resolved run dirs this invocation ran
        self.used: dict[str, set[str]] = {}  # scenario -> resolved cache dirs used as its samples
        self._pending: list[tuple[str, str, str | None, str, Path, dict]] = []
        self._pending_lock = threading.Lock()
        if self.keyer:
            try:
                runcache.prune()
            except OSError as exc:  # the cache is best effort
                print(f"  tte: run cache prune failed: {exc!r}", flush=True)

    def acceptable(self, name: str, d: Path, meta: dict) -> bool:
        return (meta.get("run_dir") not in self.own
                and str(Path(d).resolve()) not in self.used.get(name, set()))

    def take(self, name: str, d: Path, meta: dict) -> dict:
        self.used.setdefault(name, set()).add(str(Path(d).resolve()))
        return {"dir": d, "origin": meta, "cached": True,
                "verdict": json.loads(read_text(d / "verdict.json") or "{}")}

    def _key_all(self, ref: str | None) -> None:
        for name in self.names:
            self.key(name, "cand" if ref is None else "base1")

    def key(self, name: str, role: str) -> str | None:
        if not self.keyer:
            return None
        ref = None if role == "cand" else self.base_rev
        if (name, ref) not in self.keys:
            self.keys[(name, ref)] = self.keyer.key(ref, name)
        return self.keys[(name, ref)]

    def same_inputs(self, name: str) -> bool:
        """Logical clock, cache on, the working tree and the base give `name` the same key (an
        e2e-only or docs-only change, a clean tree): runs of identical inputs are identical on every
        facet on the logical clock (`need_base2_for`), so the candidate is its own base (task
        12-11-verify-100x D2). Real time keeps independent base samples (the noise filter)."""
        return bool(self.keyer) and self.clock == "logical" and self.key(name, "cand") == self.key(name, "base1")

    def reuse(self, name: str, key: str):
        """A cached PASS of the candidate's own key, cloned into its run dir (task 12-11-verify-100x
        D1, logical clock only): `tte verify` and `tte coverage` read the candidate there. None when
        there is none or the clone fails (then the candidate runs)."""
        dst = Path(self.cand_dir(name))
        for d, meta in self.rc.samples(key):
            if not self.acceptable(name, d, meta):
                continue
            if clone_run_dir(d, dst):
                r = self.take(name, d, meta)
                r["dir"] = dst
                return r
        return None

    def __call__(self, item):
        """item = (name, role) → (item, {"dir", "origin", "verdict", "cached"})."""
        name, role = item
        ref = None if role == "cand" else self.base_rev
        key = self.key(name, role)
        if key and role != "cand":
            for d, meta in self.rc.samples(key):
                if self.acceptable(name, d, meta):
                    return item, self.take(name, d, meta)
        if key and role == "cand" and self.clock == "logical":
            r = self.reuse(name, key)
            if r is not None:
                return item, r
        d = self.cand_dir(name) if role == "cand" else self.base_dir(name, role)
        self.own.add(str(Path(d).resolve()))  # before put: its copy carries this run_dir
        try:
            verdict = run_scenario(name, ref=ref, run_dir=d, coverage=self.coverage, clock=self.clock,
                                   templates=self.templates)
        except Exception as exc:  # harness failure, reported with exit code 2
            verdict = {"status": "ERROR", "errors": [repr(exc)]}
        if key and verdict.get("status") == "PASS":
            with self._pending_lock:
                self._pending.append((name, role, ref, key, Path(d), verdict))
        return item, {"dir": d, "origin": None, "verdict": verdict, "cached": False}

    def flush_puts(self) -> None:
        """Validate inputs once across all finished PASS runs and store the valid ones."""
        with self._pending_lock:
            pending = self._pending
            self._pending = []
        if not pending or not self.keyer:
            return
        role_rank = {"cand": 0, "base1": 1}
        pending.sort(key=lambda t: (role_rank.get(t[1], 2), t[0]))
        valid_set: set[tuple[str | None, str]] | None = None
        if hasattr(self.keyer, "valid_now_many"):
            try:
                valid_set = self.keyer.valid_now_many([(ref, name, key) for name, _r, ref, key, _d, _v in pending])
            except Exception as exc:  # noqa: BLE001 - the cache is best effort
                print(f"  tte: run cache batch validation failed: {exc!r}", flush=True)
                return
        for name, role, ref, key, d, verdict in pending:
            try:  # the cache is best effort: a failed store must not lose this run
                ok = (ref, name) in valid_set if valid_set is not None else self.keyer.key_still_valid(ref, name, key)
                if ok:
                    self.rc.put(key, d, verdict, self.clock)
            except Exception as exc:  # noqa: BLE001
                print(f"  tte: run cache store failed for {name} [{role}]: {exc!r}", flush=True)


def need_base2_for(cached: bool, clock: str, cand_differs: bool) -> bool:
    """Does a scenario get a second base sample (the noise filter)? Without the cache always, as
    before the cache (`--no-cache`, which also re-checks determinism). With it only where the candidate
    differs from base1, and only on real time: logical runs of one tree are identical on every facet
    (task 10-21-test-friction research/timing.md, 269/269 cached pairs), so a second sample can filter
    nothing; were one ever to differ, that shows up as a change, never as hidden noise."""
    if not cached:
        return True
    return cand_differs and clock != "logical"


def diff_report(names: list[str], base: str, base_rev: str, *, jobs: int, use_cache: bool,
                coverage: bool, clock: str, cand_dir, base_dir, on_run=None) -> dict:
    """Compare the working tree with `base_rev` for every scenario (design.md §8; task
    10-11-verify-fast design §3). With the cache, base2 is only obtained where the candidate differs
    from base1: when cand == base1 no item can be a change, whatever base2 holds. Without it
    (`--no-cache`) every scenario gets base1 and base2 afresh, as before the cache. `clock`: every
    run, base and candidate, runs on it (task 10-12-e2e-clock design §6); cached samples are keyed by it."""
    obtain = _Obtainer(base_rev, cand_dir, base_dir, use_cache, coverage, clock, names)
    try:
        return _diff_report(names, base, base_rev, obtain, jobs=jobs, use_cache=use_cache, clock=clock,
                            on_run=on_run)
    finally:
        obtain.templates.remove()


def _diff_report(names: list[str], base: str, base_rev: str, obtain: _Obtainer, *, jobs: int, use_cache: bool,
                 clock: str, on_run) -> dict:
    t0 = time.monotonic()
    got: dict = {}
    errors: list[str] = []

    serial = {n for n in names if load(n).serial}
    from . import durations
    rank = {n: i for i, n in enumerate(durations.order(names, "scn", clock))}
    ran: dict[str, float] = {}

    def collect(items):
        """Pool for most runs, longest first (durations.py); `[meta] serial = true` scenarios alone
        afterwards, as in `tte run`."""
        def done(item, r):
            name, role = item
            got[item] = r
            print(f"  {r['verdict'].get('status', '?'):<7} {name} [{role}{', cached' if r['cached'] else ''}]",
                  flush=True)
            if not r["cached"] and r["verdict"].get("duration"):
                ran[name] = r["verdict"]["duration"]
            if on_run:
                on_run(name, role, r)
        pooled = sorted((i for i in items if i[0] not in serial), key=lambda i: rank.get(i[0], -1))
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            for item, r in pool.map(obtain, pooled):
                done(item, r)
        for item in (i for i in items if i[0] in serial):
            done(*obtain(item))
        obtain.flush_puts()

    same = {n for n in names if obtain.same_inputs(n)}
    collect([(n, role) for n in names for role in ("cand", "base1") if not (role == "base1" and n in same)])
    for n in same:
        got[(n, "base1")] = got[(n, "cand")]
    facets: dict = {}

    def failed(name, role):
        r = got[(name, role)]
        if r["verdict"].get("status") == "ERROR" and not (Path(r["dir"]) / "verdict.json").exists():
            errors.append(f"{name} [{role}]: {r['verdict'].get('errors')}")
            return True
        return False

    def load_role(name, role):
        r = got[(name, role)]
        return load_facets(Path(r["dir"]), load(name).ignore, r["origin"])

    need_base2 = []
    first_cmp: dict[str, dict] = {}
    # Cached logical runs skip need_base2_for unconditionally, so eager base1-vs-cand compare is skipped too;
    # --no-cache runs always need base2 (need_base2_for(False, ...) is True) so they also skip eager compare.
    check_early = bool(obtain.keyer) and need_base2_for(True, clock, True)

    def _load_one(name: str):
        old_defer = getattr(_DEFER_STATE, "on", False)
        _DEFER_STATE.on = True
        try:
            f1 = load_role(name, "base1")
            fc = load_role(name, "cand")
            c1 = compare(f1, f1, fc) if check_early else None
            return name, f1, fc, c1
        finally:
            _DEFER_STATE.on = old_defer

    to_load = []
    for name in names:
        if failed(name, "cand") | (name not in same and failed(name, "base1")):
            continue
        if name in same:  # its own base: nothing to load or compare (identical_result)
            facets[name] = None
            continue
        to_load.append(name)

    if len(to_load) > 1:
        with ThreadPoolExecutor(max_workers=min(4, max(1, jobs))) as pool:
            loaded = list(pool.map(_load_one, to_load))
    else:
        loaded = [_load_one(n) for n in to_load]

    for name, f1, fc, c1 in loaded:
        facets[name] = (f1, fc)
        if not obtain.keyer:
            need_base2.append(name)
        elif c1 is not None:
            first_cmp[name] = c1
            if need_base2_for(True, clock, has_changes(c1)):
                need_base2.append(name)

    # More base samples for the noise filter: every other cached run of the same content (never
    # this invocation's own runs, _Obtainer.acceptable); a fresh base2 only where none exists.
    extra: dict[str, list] = {n: [] for n in need_base2}
    if obtain.keyer:
        for name in need_base2:
            for d, meta in obtain.rc.samples(obtain.key(name, "base1")):
                if obtain.acceptable(name, d, meta):
                    extra[name].append(obtain.take(name, d, meta))
    collect([(n, "base2") for n in need_base2 if not extra[n]])
    for name in need_base2:
        if (name, "base2") not in got and extra[name]:
            got[(name, "base2")] = extra[name].pop(0)
        for n, r in enumerate(extra[name], 3):
            got[(name, f"base{n}")] = r

    ready = [n for n in names if n in facets and not (n in need_base2 and failed(n, "base2"))]

    def _compare_one(name: str):
        if facets[name] is None:
            return name, identical_result()
        roles = ["base1"] + sorted((r for (n, r) in got if n == name and r.startswith("base") and r != "base1"),
                                   key=lambda r: int(r[4:])) + ["cand"]
        if len(roles) == 2 and name in first_cmp:
            return name, first_cmp[name]
        old_defer = getattr(_DEFER_STATE, "on", False)
        _DEFER_STATE.on = True
        try:
            f1, fc = facets[name]
            bases = [f1] + [load_role(name, r) for r in roles[1:-1]]
            return name, compare_many(bases, fc)
        finally:
            _DEFER_STATE.on = old_defer

    if len(ready) > 1 and any(facets[n] is not None for n in ready):
        with ThreadPoolExecutor(max_workers=min(4, max(1, jobs))) as pool:
            compared = dict(pool.map(_compare_one, ready))
    else:
        compared = dict(_compare_one(n) for n in ready)

    scenarios, changed = [], 0
    for name in ready:
        roles = ["base1"] + sorted((r for (n, r) in got if n == name and r.startswith("base") and r != "base1"),
                                   key=lambda r: int(r[4:])) + ["cand"]
        result = compared[name]
        is_changed = has_changes(result)
        changed += is_changed
        scenarios.append({
            "name": name, "changed": is_changed, "noise": noise_count(result),
            "statuses": {r: got[(name, r)]["verdict"].get("status") for r in roles},
            "runs": {r: _rel(got[(name, r)]["dir"]) for r in roles},
            "cached": [r for r in roles if got[(name, r)]["cached"]],
            "same_inputs": name in same,
            "facets": result,
        })
    durations.record("scn", clock, ran)
    exit_code = 2 if errors else (1 if changed else 0)
    return {"base": base, "base_rev": base_rev, "clock": clock, "duration": round(time.monotonic() - t0, 1),
            "changed": changed, "exit_code": exit_code, "errors": errors, "scenarios": scenarios,
            "cache": use_cache, "base2_runs": len(need_base2), "same_inputs": len(same),
            "cand_reused": sum(1 for n in names if (n, "cand") in got and got[(n, "cand")]["cached"])}


def write_diff_report(report: dict, root: Path) -> None:
    write_json(root / "diff.json", report)
    (root / "diff.md").write_text(render_md(report), encoding="utf-8")
    for sc in report["scenarios"]:
        n = sum(len(f["changes"]) if not isinstance(f["changes"], dict) or "added" not in f["changes"]
                else len(f["changes"]["added"]) + len(f["changes"]["removed"]) for f in sc["facets"].values())
        print(f"{'CHANGED' if sc['changed'] else 'same':<8} {sc['name']}  ({n} change(s), {sc['noise']} noise)")
    for e in report["errors"]:
        print(f"ERROR    {e}")
    print(f"--- {report['changed']} scenario(s) changed vs {report['base']} ({report['base_rev'][:10]}), "
          f"clock {report['clock']}; "
          f"report: {_rel(root / 'diff.md')}")


def run_diff(names: list[str], base: str = "HEAD", jobs: int = 3, use_cache: bool = True,
             clock: str = "logical") -> int:
    base_rev = run(["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", f"{base}^{{commit}}"]).stdout.strip()
    root = RUNS_DIR / new_run_id("diff")
    root.mkdir(parents=True)
    report = diff_report(names, base, base_rev, jobs=jobs, use_cache=use_cache, coverage=False, clock=clock,
                         cand_dir=lambda n: root / n / "cand", base_dir=lambda n, role: root / n / role)
    write_diff_report(report, root)
    return report["exit_code"]
