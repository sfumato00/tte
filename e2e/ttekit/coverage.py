"""Definition-level e2e coverage (task 10-10-cov-c1-measure; docs/e2e-testing.md "Coverage").

`tte run --coverage` calls `instrument` on each sandbox tree before tt++ starts: every definition
body in core/ pkg/ tasks/ missions/ gets `#LINE LOG {../cov.log} {<n>};` as its first statement
(sandbox copy only; tt++ runs in <run_dir>/tree), and the run directory gets the index map
(`cov_map.json`) and the scenario's assert claims (`cov_meta.json`). A coverage template
(`sandbox.Templates(coverage=True)`) is analysed and instrumented once (`prepare_template`); each
run cloned from it only merges its own inputs (`instrument_clone`). `tte coverage <run-dir>` reads
only those files, the run's verdict.json / cov.log / state dumps and `e2e/coverage-exempt.tsv`, so
two reports on the same run directory are identical.

Counting rule (parent decision D5): a definition is covered iff in some scenario it fired and a
PASS `[[assert]]` of that scenario claims it through `covers = ["KIND|file|name-glob", ...]`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path, PurePosixPath

from . import inventory as inv
from .actions import DEF_KINDS, SCOPE_DIRS, read_tin, scan_definitions
from .util import REPO_ROOT, read_text, write_json

MAP_FILE = "cov_map.json"
META_FILE = "cov_meta.json"
# Precomputed per-run R2 dump classification (written by runner.py so coverage.compute() skips 66k dumps).
R2_FILE = "cov_r2.json"
# Static analysis of a coverage template (`prepare_template`), next to its tree/, never inside it.
STATIC_FILE = "cov_static.json"
SETUP_REL = "e2e/harness/setup.tin"
LOG_FILE = inv.MARKER_FILE
EXEMPT_REL = "e2e/coverage-exempt.tsv"
EXEMPT_CAP = 0.05
REPORT_JSON = "coverage.json"
REPORT_MD = "coverage.md"
# Files that may refer to a definition (dead-code search), besides the scope directories.
_NOT_REFERRERS = ("tests/", "e2e/", "docs/", "db/", ".codex/", ".agents/", ".trellis/")


class CoverageError(Exception):
    pass


# ---------------------------------------------------------------- covers claims

def parse_claim(claim: str) -> tuple[str, str, str]:
    """`KIND|file|name-glob` → parts; KIND and file literal, wildcard only in the name."""
    if not isinstance(claim, str):
        raise ValueError(f"covers entry must be a string, got {claim!r}")
    parts = claim.split("|", 2)
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"covers entry {claim!r}: expected 'KIND|file|name-glob'")
    kind, file, _name = parts
    if kind not in DEF_KINDS:
        raise ValueError(f"covers entry {claim!r}: KIND must be one of {', '.join(DEF_KINDS)}")
    if any(ch in file for ch in "*?[]"):
        raise ValueError(f"covers entry {claim!r}: the file must be literal (wildcards only in the name)")
    if file.split("/")[0] not in SCOPE_DIRS or not file.endswith(".tin"):
        raise ValueError(f"covers entry {claim!r}: file must be a .tin under {', '.join(SCOPE_DIRS)}")
    return kind, file, parts[2]


def check_covers(value, root: Path = REPO_ROOT) -> list[str]:
    """Validate an assert's `covers` list (scenario.load); the files must exist in `root`."""
    if not isinstance(value, list) or not value:
        raise ValueError("covers must be a non-empty list of 'KIND|file|name-glob' strings")
    for claim in value:
        _kind, file, _ = parse_claim(claim)
        if not (root / file).is_file():
            raise ValueError(f"covers entry {claim!r}: {file} does not exist")
    return list(value)


def _glob_re(name_glob: str) -> re.Pattern:
    return re.compile(".*".join(re.escape(p) for p in name_glob.split("*")), re.S)


def claim_matches(claim: str, records: list[dict]) -> list[str]:
    """IDs a claim covers. A name equal to a definition's name (ID name part, with any `#n`)
    matches exactly that definition; otherwise `*` in the name matches any run of characters."""
    kind, file, name = parse_claim(claim)
    pool = [r for r in records if r["kind"] == kind and r["file"] == file]
    exact = [r["id"] for r in pool if r["id"].split("|", 2)[2] == name]
    if exact:
        return exact
    rx = _glob_re(name)
    return [r["id"] for r in pool if rx.fullmatch(r["id"].split("|", 2)[2])]


def claim_matcher(records: list[dict]):
    """claim -> tuple[id, ...], `claim_matches` semantics, with records indexed by (kind, file) and memoised."""
    pools: dict[tuple[str, str], list[dict]] = {}
    for r in records:
        pools.setdefault((r["kind"], r["file"]), []).append(r)
    memo: dict[str, list[str]] = {}

    def match(claim: str) -> list[str]:
        if claim not in memo:
            kind, file, _ = parse_claim(claim)
            memo[claim] = claim_matches(claim, pools.get((kind, file), []))
        return memo[claim]
    return match


# ---------------------------------------------------------------- instrumentation (run side)

def _is_referrer(rel: str) -> bool:
    return not rel.startswith(_NOT_REFERRERS) and (PurePosixPath(rel).suffix in (".tin", ".sh", ".py")
                                                   or rel.startswith("scripts/"))


def _referrer_corpus(tree: Path) -> dict[str, str]:
    corpus = {}
    for p in sorted(tree.rglob("*")):
        rel = p.relative_to(tree).as_posix()
        if p.is_file() and _is_referrer(rel):
            corpus[rel] = read_tin(p)
    runs = REPO_ROOT / "runs"  # hand-maintained session scripts: read for names only, never run
    if runs.is_dir():
        for p in sorted(runs.rglob("*.tin")):
            corpus["runs/" + p.relative_to(runs).as_posix()] = read_tin(p)
    return corpus


def _is_oos_source(rel: str) -> bool:
    return rel.endswith(".tin") and not rel.startswith("tests/") and rel != SETUP_REL


def _oos_file(rel: str, text: str) -> list:
    """`_out_of_scope` of one source: [rel, defs, errors, delays]."""
    defs, errors, delays = [], [], set()
    try:
        delays |= {d.name for d in scan_definitions(text, rel, ("DELAY",)) if d.body is not None}
        if rel.split("/")[0] not in SCOPE_DIRS:
            for d in scan_definitions(text, rel):
                defs.append({"kind": d.kind, "file": rel, "name": d.name})
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        errors.append(f"{rel}: {exc}")
    return [rel, defs, errors, sorted(delays)]


def _oos_tree(tree: Path) -> list[list]:
    """`_oos_file` of every tree source, in today's order (sorted paths)."""
    return [_oos_file(rel, read_tin(p)) for p in sorted(tree.rglob("*.tin"))
            if _is_oos_source(rel := p.relative_to(tree).as_posix())]


def _oos_merge(parts: list[list], setup: str) -> tuple[list[dict], list[str], list[str]]:
    defs, errors, delays = [], [], set()
    for _rel, d, e, dl in [*parts, _oos_file(SETUP_REL, setup)]:
        defs += d
        errors += e
        delays |= set(dl)
    return defs, errors, sorted(delays)


def _out_of_scope(tree: Path, setup: str) -> tuple[list[dict], list[str], list[str]]:
    """Definitions outside the scope directories that a scenario run can load (api/, models/,
    config, main.tin, the harness, the scenario setup): excluded from R2 instead of 'unmapped'.
    Also every `#DELAY {name}` of the tree and the setup: tt++ 2.02.61 `#CLASS … WRITE` dumps a
    pending named delay as `#TICKER {name} {body} {seconds}`."""
    return _oos_merge(_oos_tree(tree), setup)


def analyze(tree: Path) -> dict:
    """Every input of `cov_map.json` that depends on the uninstrumented `tree` alone (JSON-able):
    the inventory with each body's offset, the dead-code analysis up to `inventory.classify`, and
    `_out_of_scope` file by file. `finish` adds a run's own files and its setup."""
    tree = Path(tree)
    entries = inv.inventory(tree)
    corpus = _referrer_corpus(tree)
    unref, templates = inv.unreferenced(entries, corpus)
    return {"version": 1, "definitions": [e.record() for e in entries], "bodies": [e.body[0] for e in entries],
            "unreferenced": unref, "templates": templates, "referrers": sorted(corpus),
            "out_of_scope": _oos_tree(tree)}


def apply_markers(tree: Path, static: dict) -> None:
    """Insert the fire markers of `analyze(tree)` into the (still uninstrumented) sandbox `tree`."""
    tree = Path(tree)
    by_file: dict[str, list[tuple[int, int]]] = {}
    for n, (rec, pos) in enumerate(zip(static["definitions"], static["bodies"])):
        by_file.setdefault(rec["file"], []).append((pos, n))
    tree_real = tree.resolve()
    for rel, inserts in by_file.items():
        path = tree / rel
        # Only ever rewrite a regular file of the sandbox copy: sandbox._copy_file keeps symlinks
        # as symlinks, and writing through one could reach the repository.
        if path.is_symlink() or not path.resolve().is_relative_to(tree_real):
            raise CoverageError(f"{rel}: refusing to instrument a symlink or a file outside {tree}")
        text = inv.instrument_text(read_tin(path), inserts)
        path.write_bytes(text.encode("utf-8", "surrogateescape"))


def finish(static: dict, extra: dict[str, str], setup: str) -> dict:
    """`cov_map.json` of a run: `analyze` of its tree before `extra` (rel → text, files the run
    wrote into the tree since, outside the scope directories) were added, and the scenario setup.
    Identical to analysing the tree with them (selftest test_template_instrument_equals_full)."""
    for rel in extra:
        if rel.split("/")[0] in SCOPE_DIRS:
            raise CoverageError(f"{rel}: a run-written file inside the scope directories")
        if rel in static["referrers"] or any(p[0] == rel for p in static["out_of_scope"]):
            raise CoverageError(f"{rel}: already in the analysed tree")
    cands, dynamic = inv.classify(static["unreferenced"], static["templates"],
                                  {r: t for r, t in extra.items() if _is_referrer(r)})
    parts = static["out_of_scope"] + [_oos_file(r, t) for r, t in extra.items() if _is_oos_source(r)]
    parts.sort(key=lambda p: Path(p[0]))  # today's order: sorted(tree.rglob)
    oos, oos_errors, delays = _oos_merge(parts, setup)
    return {"version": 1, "definitions": static["definitions"], "dead_candidates": cands,
            "dead_dynamic": dynamic, "out_of_scope": oos, "out_of_scope_errors": oos_errors,
            "delays": delays}


def _write_run(run_dir: Path, cmap: dict, scenario) -> dict:
    write_json(run_dir / MAP_FILE, cmap, compact=True)
    write_json(run_dir / META_FILE, {"scenario": scenario.name, "synthetic": scenario.synthetic,
                                     "covers": [a.get("covers", []) for a in scenario.asserts]})
    (run_dir / LOG_FILE).touch()
    return cmap


def _check_layout(tree: Path, run_dir: Path) -> None:
    if Path(tree).resolve() != (Path(run_dir) / "tree").resolve():
        raise CoverageError(f"{tree}: the marker log {inv.MARKER_LOG} needs the tree at <run_dir>/tree")


def instrument(tree: Path, run_dir: Path, scenario) -> dict:
    """Inject fire markers into the sandbox `tree` (= run_dir/tree) and write cov_map.json /
    cov_meta.json."""
    tree, run_dir = Path(tree), Path(run_dir)
    _check_layout(tree, run_dir)
    static = analyze(tree)  # first: entry offsets are into the uninstrumented text
    apply_markers(tree, static)
    return _write_run(run_dir, finish(static, {}, scenario.setup), scenario)


def prepare_template(template: Path) -> None:
    """Analyse and instrument a `sandbox.Templates` directory once (STATIC_FILE next to its tree)."""
    template = Path(template)
    static = analyze(template / "tree")
    apply_markers(template / "tree", static)
    write_json(template / STATIC_FILE, static)


_STATIC_CACHE: dict[Path, tuple[int, dict]] = {}


def _load_static(template: Path) -> dict:
    p = Path(template) / STATIC_FILE
    mtime_ns = p.stat().st_mtime_ns
    hit = _STATIC_CACHE.get(p)
    if hit is not None and hit[0] == mtime_ns:
        return hit[1]
    data = json.loads(p.read_text(encoding="utf-8"))
    _STATIC_CACHE[p] = (mtime_ns, data)
    return data


def instrument_clone(template: Path, tree: Path, run_dir: Path, scenario, extra: dict[str, str]) -> dict:
    """`instrument` for a clone of a `prepare_template` directory: its tree already has the markers;
    `extra` = the files the run wrote into it before this call (rel → text)."""
    _check_layout(tree, run_dir)
    return _write_run(Path(run_dir), finish(_load_static(Path(template)), extra, scenario.setup), scenario)


# ---------------------------------------------------------------- exemptions

def load_exempt(path: Path, ids: set[str]) -> list[dict]:
    """`e2e/coverage-exempt.tsv`: id, category, reason, unlock condition; `#` lines are comments."""
    rows, seen = [], {}
    if not path.is_file():
        return rows
    rel = path.name
    for n, raw in enumerate(read_text(path).splitlines(), start=1):
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = raw.split("\t")
        if len(cols) != 4 or not all(c.strip() for c in cols):
            raise CoverageError(f"{rel}:{n}: expected 4 non-empty tab-separated fields (id, category, reason, unlock)")
        if cols[0] not in ids:
            raise CoverageError(f"{rel}:{n}: {cols[0]!r} is not a definition ID of this run")
        if cols[0] in seen:
            raise CoverageError(f"{rel}:{n}: {cols[0]!r} already exempted on line {seen[cols[0]]}")
        seen[cols[0]] = n
        rows.append({"id": cols[0], "category": cols[1], "reason": cols[2], "unlock": cols[3], "line": n})
    cap = math.floor(len(ids) * EXEMPT_CAP)
    if len(rows) > cap:
        raise CoverageError(f"{rel}: {len(rows)} exemptions exceed the cap of {cap} "
                            f"({EXEMPT_CAP:.0%} of {len(ids)} definitions)")
    return rows


# ---------------------------------------------------------------- report

def scenario_dirs(run_root: Path) -> list[Path]:
    run_root = Path(run_root)
    if not run_root.is_dir():
        raise CoverageError(f"{run_root}: not a directory")
    if (run_root / META_FILE).is_file():
        return [run_root]
    dirs = sorted(p for p in run_root.iterdir() if (p / META_FILE).is_file())
    if not dirs:
        raise CoverageError(f"{run_root}: no coverage run (no {META_FILE}); run e2e/tte run --all --coverage")
    return dirs


def read_fires(path: Path) -> tuple[set[int], int]:
    fired, bad = set(), 0
    for ln in read_text(path).splitlines():
        s = ln.strip()
        if s.isdigit():
            fired.add(int(s))
        elif s:
            bad += 1
    return fired, bad


# parse_dump results by dump text: a verify's ~54 000 class dumps hold ~4 000 distinct texts (most
# classes are the same in every scenario), and parsing them was ~95 % of `compute` (63 s; task
# 12-11-verify-100x). Pure function of the text; a failing parse is not kept (it raises again).
_DUMP_MEMO: dict[str, tuple] = {}


def _parse_dump_memo(text: str, where: str) -> tuple:
    key = hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()
    hit = _DUMP_MEMO.get(key)
    if hit is None:
        hit = _DUMP_MEMO[key] = tuple(inv.parse_dump(text, where))
    return hit


def _dump_defs(run_dir: Path) -> list[tuple[str, str, inv.DumpDef]]:
    out = []
    for session in ("s1", "gts"):
        for f in sorted((run_dir / f"state_{session}").glob("*.tin")):
            for d in _parse_dump_memo(read_text(f), f.name):
                out.append((session, f.stem, d))
    return out


def _load_json(path: Path, missing_ok: bool = False) -> dict:
    text = read_text(path)
    if not text:
        if missing_ok:
            return {}
        raise CoverageError(f"{path}: missing or empty")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CoverageError(f"{path}: not valid JSON ({exc})") from exc


def _pct(num: int, den: int) -> float:
    return round(100.0 * num / den, 2) if den else 0.0


def _group(records: list[dict], key, covered: set[str], fired: set[str], exempt: set[str]) -> dict:
    out: dict[str, dict] = {}
    for r in records:
        g = out.setdefault(key(r), {"total": 0, "exempt": 0, "fired": 0, "covered": 0})
        g["total"] += 1
        g["exempt"] += r["id"] in exempt
        g["fired"] += r["id"] in fired
        g["covered"] += r["id"] in covered
    for g in out.values():
        g["pct"] = _pct(g["covered"], g["total"] - g["exempt"])
    return dict(sorted(out.items()))


def _def_ids_sha1(records: list[dict]) -> str:
    return hashlib.sha1("\0".join(r["id"] for r in records).encode("utf-8")).hexdigest()


def classify_dumps(dump_texts: list[tuple[str, str, str]], cmap: dict) -> dict:
    """Classify R2 dump definitions for one scenario run (`[(session, cls_stem, text), ...]`)."""
    records = cmap["definitions"]
    oos = cmap["out_of_scope"]
    delays = cmap.get("delays", [])
    unmapped: set[str] = set()
    oos_hits: dict[str, int] = {}
    pending_delays: set[str] = set()
    for _session, cls, text in dump_texts:
        for dd in _parse_dump_memo(text, f"{cls}.tin"):
            if dd.index is not None:
                if dd.index >= len(records) or records[dd.index]["kind"] != dd.kind:
                    unmapped.add(f"{dd.kind}|{cls}|{dd.name} (marker {dd.index}: wrong kind)")
                continue
            if dd.kind == "TICKER" and any(inv.match_name(n, dd.name) for n in delays):
                pending_delays.add(dd.name)
                continue
            src = next((o["file"] for o in oos if o["kind"] == dd.kind and inv.match_name(o["name"], dd.name)), None)
            if src is not None:
                oos_hits[src] = oos_hits.get(src, 0) + 1
                continue
            unmapped.add(f"{dd.kind}|{cls}|{dd.name}")
    return {
        "version": 1,
        "def_sha1": _def_ids_sha1(records),
        "unmapped": sorted(unmapped),
        "oos_hits": dict(sorted(oos_hits.items())),
        "pending_delays": sorted(pending_delays),
    }


def compute(run_root: Path, exempt_path: Path | None = None) -> dict:
    run_root = Path(run_root)
    dirs = scenario_dirs(run_root)
    cmap = _load_json(dirs[0] / MAP_FILE)
    records = cmap["definitions"]
    def_ids = [r["id"] for r in records]
    cmap_sha1 = _def_ids_sha1(records)
    match_claim = claim_matcher(records)
    scenarios, fired_any = [], set()
    attributed: dict[str, set[str]] = {}  # id -> scenarios that attribute it
    attributed_capture: set[str] = set()
    assert_rows, unmatched_claims, problems = [], [], []
    unmapped: dict[str, set[str]] = {}
    oos_hits: dict[str, int] = {}
    pending_delays: set[str] = set()
    for idx_dir, d in enumerate(dirs):
        meta = _load_json(d / META_FILE)
        verdict = _load_json(d / "verdict.json", missing_ok=True)
        fires, bad = read_fires(d / LOG_FILE)
        if bad:
            problems.append(f"{d.name}: {bad} unreadable line(s) in {LOG_FILE}")
        if any(i >= len(records) for i in fires):
            raise CoverageError(f"{d.name}: {LOG_FILE} has an index outside the map")
        fired_ids = {records[i]["id"] for i in fires}
        fired_any |= fired_ids
        results = verdict.get("asserts", [])
        if len(results) != len(meta["covers"]):
            raise CoverageError(f"{d.name}: verdict has {len(results)} asserts, {META_FILE} {len(meta['covers'])}")
        mine: set[str] = set()
        for idx, (res, claims) in enumerate(zip(results, meta["covers"]), start=1):
            if not claims:
                continue
            ids = set()
            for claim in claims:
                hit = match_claim(claim)
                if not hit:
                    unmatched_claims.append(f"{meta['scenario']} assert {idx}: {claim}")
                ids |= set(hit)
            got = sorted(ids & fired_ids) if res.get("ok") else []
            assert_rows.append({"scenario": meta["scenario"], "assert": idx, "desc": res.get("desc", ""),
                                "ok": bool(res.get("ok")), "claimed": len(ids), "attributed": len(got)})
            mine |= set(got)
        for i in mine:
            attributed.setdefault(i, set()).add(meta["scenario"])
        if not meta["synthetic"]:
            attributed_capture |= mine
        scenarios.append({"name": meta["scenario"], "status": verdict.get("status", "MISSING"),
                          "synthetic": meta["synthetic"], "fired": len(fired_ids), "attributed": len(mine)})
        r2_path = d / R2_FILE
        if r2_path.is_file():
            r2 = _load_json(r2_path)
            if r2.get("def_sha1") != cmap_sha1:
                raise CoverageError(f"{d.name}: definition map differs from {dirs[0].name} (mixed source trees)")
            for u in r2.get("unmapped", []):
                unmapped.setdefault(u, set()).add(meta["scenario"])
            for src, cnt in r2.get("oos_hits", {}).items():
                oos_hits[src] = oos_hits.get(src, 0) + cnt
            pending_delays.update(r2.get("pending_delays", []))
            continue
        m = cmap if idx_dir == 0 else _load_json(d / MAP_FILE)
        if idx_dir != 0 and [r["id"] for r in m["definitions"]] != def_ids:
            raise CoverageError(f"{d.name}: definition map differs from {dirs[0].name} (mixed source trees)")
        oos = m["out_of_scope"]  # per scenario: the setup differs
        delays = m.get("delays", [])
        for session, cls, dd in _dump_defs(d):
            if dd.index is not None:
                if dd.index >= len(records) or records[dd.index]["kind"] != dd.kind:
                    unmapped.setdefault(f"{dd.kind}|{cls}|{dd.name} (marker {dd.index}: wrong kind)",
                                        set()).add(meta["scenario"])
                continue
            if dd.kind == "TICKER" and any(inv.match_name(n, dd.name) for n in delays):
                pending_delays.add(dd.name)
                continue
            src = next((o["file"] for o in oos if o["kind"] == dd.kind and inv.match_name(o["name"], dd.name)), None)
            if src is not None:
                oos_hits[src] = oos_hits.get(src, 0) + 1
                continue
            unmapped.setdefault(f"{dd.kind}|{cls}|{dd.name}", set()).add(meta["scenario"])
    assert cmap is not None
    records = cmap["definitions"]
    ids = [r["id"] for r in records]
    exempt_rows = load_exempt(exempt_path or REPO_ROOT / EXEMPT_REL, set(ids))
    exempt = {r["id"] for r in exempt_rows}
    covered = {i for i in attributed if i not in exempt}
    covered_capture = {i for i in attributed_capture if i not in exempt}
    den = len(ids) - len(exempt)
    fired = {i for i in fired_any if i not in exempt}
    by_file = _group(records, lambda r: r["file"], covered, fired, exempt)
    return {
        "run": str(run_root.resolve().relative_to(REPO_ROOT)) if run_root.resolve().is_relative_to(REPO_ROOT)
        else str(run_root),
        "scenarios": scenarios,
        "inventory": len(ids),
        "exempt": len(exempt),
        "exempt_cap": math.floor(len(ids) * EXEMPT_CAP),
        "denominator": den,
        "numerator": len(covered),
        "numerator_capture": len(covered_capture),
        "total_pct": _pct(len(covered), den),
        "capture_only_pct": _pct(len(covered_capture), den),
        "fired": len(fired),
        "fired_pct": _pct(len(fired), den),
        "by_kind": _group(records, lambda r: r["kind"], covered, fired, exempt),
        "by_dir": _group(records, lambda r: r["file"].split("/")[0], covered, fired, exempt),
        "by_module": _group(records, lambda r: inv.module_of(r["file"]), covered, fired, exempt),
        "by_file": by_file,
        "covered": sorted(covered),
        "uncovered": sorted(i for i in ids if i not in covered and i not in exempt),
        "fired_unattributed": sorted(fired - covered),
        "attribution": sorted(assert_rows, key=lambda a: (-a["attributed"], a["scenario"], a["assert"])),
        "unmatched_claims": sorted(unmatched_claims),
        "exemptions": exempt_rows,
        "dead_candidates": cmap["dead_candidates"],
        "dead_dynamic": cmap["dead_dynamic"],
        "unmapped_dump": [{"definition": k, "scenarios": sorted(v)} for k, v in sorted(unmapped.items())],
        "out_of_scope_dump": dict(sorted(oos_hits.items())),
        "pending_delays_dump": sorted(pending_delays),
        "problems": sorted(problems + cmap.get("out_of_scope_errors", [])),
    }


def _by_file_list(ids: list[str]) -> list[str]:
    groups: dict[str, list[str]] = {}
    for i in ids:
        kind, file, name = i.split("|", 2)
        groups.setdefault(file, []).append(f"{kind} `{name}`")
    lines = []
    for file, items in groups.items():
        lines.append(f"- `{file}` ({len(items)}): " + ", ".join(items))
    return lines


def _table(title: str, groups: dict) -> list[str]:
    lines = [f"| {title} | defs | exempt | fired | covered | % |", "|---|---:|---:|---:|---:|---:|"]
    for k, g in groups.items():
        lines.append(f"| {k} | {g['total']} | {g['exempt']} | {g['fired']} | {g['covered']} | {g['pct']} |")
    return lines


def render_md(r: dict) -> str:
    out = [
        f"# Coverage report: `{r['run']}`",
        "",
        "Definition-level e2e coverage (docs/e2e-testing.md \"Coverage\"). A definition counts when it",
        "fired in a scenario and a PASS assert of that scenario claims it (`covers`).",
        "",
        f"- Definitions (inventory): **{r['inventory']}**; exempt {r['exempt']} (cap {r['exempt_cap']})",
        f"- Denominator: **{r['denominator']}**",
        f"- Covered: **{r['numerator']}** = **{r['total_pct']}%** total; "
        f"capture-only {r['numerator_capture']} = **{r['capture_only_pct']}%**",
        f"- Fired at least once: {r['fired']} ({r['fired_pct']}%); fired but unattributed: "
        f"{len(r['fired_unattributed'])}",
        f"- Dead-code candidates: {len(r['dead_candidates'])} (+{len(r['dead_dynamic'])} reachable only "
        "through a runtime-built name)",
        f"- Dump definitions not mapped to the inventory (R2): {len(r['unmapped_dump'])}",
        "",
        "## Scenarios",
        "",
        "| scenario | status | synthetic | fired | attributed |",
        "|---|---|---|---:|---:|",
    ]
    out += [f"| {s['name']} | {s['status']} | {'yes' if s['synthetic'] else 'no'} | {s['fired']} | {s['attributed']} |"
            for s in r["scenarios"]]
    out += ["", "## By kind", ""] + _table("kind", r["by_kind"])
    out += ["", "## By directory", ""] + _table("dir", r["by_dir"])
    out += ["", "## By module", ""] + _table("module", r["by_module"])
    out += ["", "## Assert attribution (largest first)", "",
            "| scenario | # | assert | ok | claimed | attributed |", "|---|---:|---|---|---:|---:|"]
    out += [f"| {a['scenario']} | {a['assert']} | {a['desc']} | {'PASS' if a['ok'] else 'FAIL'} | "
            f"{a['claimed']} | {a['attributed']} |" for a in r["attribution"]] or ["| (none) | | | | | |"]
    if r["unmatched_claims"]:
        out += ["", "### Claims matching no definition", ""] + [f"- {c}" for c in r["unmatched_claims"]]
    out += ["", f"## Fired but unattributed ({len(r['fired_unattributed'])})", ""] + _by_file_list(r["fired_unattributed"])
    out += ["", f"## Dead-code candidates ({len(r['dead_candidates'])})", ""]
    out += [f"- `{c['id']}`: {c['reason']}" for c in r["dead_candidates"]]
    if r["dead_dynamic"]:
        out += ["", f"### Referenced only through a runtime-built name ({len(r['dead_dynamic'])})", ""]
        out += [f"- `{i}`" for i in r["dead_dynamic"]]
    out += ["", f"## Unmapped dump definitions ({len(r['unmapped_dump'])})", ""]
    out += [f"- `{u['definition']}` ({', '.join(u['scenarios'])})" for u in r["unmapped_dump"]] or ["- none"]
    out += ["", "Out-of-scope definitions seen in the dumps (by source file): "
            + (", ".join(f"`{k}` {v}" for k, v in r["out_of_scope_dump"].items()) or "none"),
            "", "Pending `#DELAY`s in the dumps (written as `#TICKER` by tt++, not definitions): "
            + (", ".join(f"`{n}`" for n in r["pending_delays_dump"]) or "none")]
    if r["exemptions"]:
        out += ["", "## Exemptions", ""] + [f"- `{e['id']}` ({e['category']}): {e['reason']}; unlock: {e['unlock']}"
                                           for e in r["exemptions"]]
    if r["problems"]:
        out += ["", "## Problems", ""] + [f"- {p}" for p in r["problems"]]
    out += ["", f"## Uncovered by file ({len(r['uncovered'])})", ""] + _by_file_list(r["uncovered"])
    return "\n".join(out) + "\n"


def write_report(run_root: Path, exempt_path: Path | None = None) -> dict:
    r = compute(run_root, exempt_path)
    root = Path(run_root)
    (root / REPORT_JSON).write_text(json.dumps(r, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                    encoding="utf-8")
    (root / REPORT_MD).write_text(render_md(r), encoding="utf-8")
    return r


def summary_lines(r: dict) -> list[str]:
    return [
        f"coverage: {r['numerator']}/{r['denominator']} = {r['total_pct']}% total, "
        f"{r['numerator_capture']}/{r['denominator']} = {r['capture_only_pct']}% capture-only "
        f"(inventory {r['inventory']}, exempt {r['exempt']}/{r['exempt_cap']})",
        f"fired {r['fired']} ({r['fired_pct']}%), fired but unattributed {len(r['fired_unattributed'])}, "
        f"dead candidates {len(r['dead_candidates'])}, unmapped dump {len(r['unmapped_dump'])}",
    ]

