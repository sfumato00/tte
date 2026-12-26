"""`tte unit`: run tests/*.test.tin headlessly, one cloned sandbox per test.

Each test prints `<NAME> PASS` or `<NAME> FAIL…` via #SHOWME and ends with
#END (references/testing.md). Per-test trees are required because state.conf,
.state/ and log/ are CWD-relative (design.md §9).
"""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import sandbox as sbx
from .ttpp import run_ttpp
from .util import E2E_DIR, REPO_ROOT, RUNS_DIR, clean_terminal, new_run_id, read_text, run, write_json

BASELINE_PATH = E2E_DIR / "unit-baseline.json"

# A test may declare a longer timeout or force real time in its first lines (task 11-09-unit-test-timeout):
# `#NOP {tte-timeout 50: 320 pairs};`, `#NOP {tte-clock real: spawns real socat timing};`.
TIMEOUT_CAP = 120
TIMEOUT_HEAD_LINES = 20
_TIMEOUT_DECL = re.compile(r"^#NOP \{tte-timeout (\S+): (.*\S)\};\s*$")
_CLOCK_DECL = re.compile(r"^#NOP \{tte-clock (logical|real): (.*\S)\};\s*$")
_TMUX_DECL = re.compile(r"^#NOP \{tte-tmux: (.*\S)\};\s*$")
_FULL_CLONE_DECL = re.compile(r"^#NOP \{tte-full-clone: (.*\S)\};\s*$")


@dataclass
class UnitResult:
    name: str
    status: str  # PASS | FAIL | ERROR | TIMEOUT
    duration: float
    fail_lines: list[str] = field(default_factory=list)
    detail: str = ""
    known: str = ""  # baseline reason when the outcome matches a known failure
    log: str = ""
    skipped_deps: list[str] = field(default_factory=list)  # `SKIPDEP name` lines (kit TestStubLoadm)
    timeout: float = 0.0  # the timeout this test ran with (default or its tte-timeout declaration)
    cpu_tt: float | None = None  # CPU s of its tmux server tree, tt++ included (cpuacct.py; report only)
    wall: dict = field(default_factory=dict)  # wall s per phase: clone, ttpp, post (report only)
    cached: bool = False  # a PASS of identical inputs reused from the run cache (task 12-11-verify-100x D4)
    pty: bool = False  # True when tt++ ran directly via PTY (reaped by this process)


# Tests whose fixture generator scans the template before it is pruned (docs included): their cache
# key covers every file of the template, the other tests' key what is left after pruning.
GENERATOR_TESTS = ("action_overlap", "callback_call_sites", "name_registry", "hook_registry")


def _cache_keys(names: list[str], timeout: float, clock: str = "logical") -> tuple[dict[str, str], tuple[str, str]]:
    """Run-cache key of each test's result, and the (ordinary, whole) digests they were taken from."""
    from . import runcache
    env = runcache.env_digest()
    digests = runcache.unit_digests()
    keys = {n: runcache.derived_key("unit", env, digests[1] if n in GENERATOR_TESTS else digests[0], n,
                                    f"timeout={timeout}", f"clock={clock}")
            for n in names}
    return keys, digests


def _cached_result(verdict: dict) -> UnitResult:
    known = {f for f in UnitResult.__dataclass_fields__}
    r = UnitResult(**{k: v for k, v in verdict.items() if k in known})
    r.cached = True
    return r


def matches(name: str, patterns: list[str]) -> bool:
    return not patterns or any(fnmatch.fnmatch(name, p) or p in name for p in patterns)


def discover(patterns: list[str]) -> list[str]:
    names = sorted(p.name[: -len(".test.tin")] for p in (REPO_ROOT / "tests").glob("*.test.tin"))
    return [n for n in names if matches(n, patterns)]


def git_rev() -> str:
    """HEAD of the tested working tree, `+dirty` when tracked files differ from it."""
    try:
        rev = run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"]).stdout.strip()
        dirty = run(["git", "-C", str(REPO_ROOT), "status", "--porcelain", "--untracked-files=no"]).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "?"
    return f"{rev}+dirty" if dirty else rev


def _parse_verdict_clean(name: str, text: str) -> tuple[str, list[str], str]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if any("FILE NOT FOUND" in ln for ln in lines):
        return "ERROR", [], next(ln for ln in lines if "FILE NOT FOUND" in ln)
    tag = re.escape(name.upper())
    fail_re = re.compile(rf"\b{tag} FAIL\b")
    pass_re = re.compile(rf"\b{tag} PASS\b")
    fails = [ln[m.start():] for ln in lines if (m := fail_re.search(ln))]
    if fails:
        return "FAIL", fails, ""
    if any(pass_re.search(ln) for ln in lines):
        return "PASS", [], ""
    # Fallback for tests whose tag differs from the file name.
    generic_fail = [ln for ln in lines if re.search(r"\b[A-Z][A-Z0-9_]+ FAIL\b", ln)]
    if generic_fail:
        return "FAIL", generic_fail, "tag differs from file name"
    if any(re.search(r"\b[A-Z][A-Z0-9_]+ PASS\b", ln) for ln in lines):
        return "PASS", [], "tag differs from file name"
    return "ERROR", [], "no PASS/FAIL line in output"


def parse_verdict(name: str, tty_text: str) -> tuple[str, list[str], str]:
    """Return (status, fail_lines, detail) from captured tty output."""
    return _parse_verdict_clean(name, clean_terminal(tty_text))


_SKIPDEP = re.compile(r"^SKIPDEP (\S+)$")


def _parse_skipped_deps_clean(text: str) -> list[str]:
    seen: list[str] = []
    for ln in text.splitlines():
        m = _SKIPDEP.match(ln.strip())
        if m and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def parse_skipped_deps(tty_text: str) -> list[str]:
    """Packages the kit's TestStubLoadm skipped, first-seen order, each once."""
    return _parse_skipped_deps_clean(clean_terminal(tty_text))


def declared_timeout(path: Path) -> tuple[int | None, str]:
    """(seconds, "") from a `#NOP {tte-timeout N: reason};` in the first lines, (None, "") when there
    is none, (None, why) when it is malformed: N an integer 1..TIMEOUT_CAP, a non-empty reason."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace").splitlines()[:TIMEOUT_HEAD_LINES]
    except OSError:
        return None, ""
    for ln in head:
        if not ln.startswith("#NOP {tte-timeout"):
            continue
        m = _TIMEOUT_DECL.match(ln)
        if not m:
            return None, f"tte-timeout: malformed (want `#NOP {{tte-timeout N: reason}};`): {ln.strip()}"
        if not m.group(1).isdigit() or not 1 <= int(m.group(1)) <= TIMEOUT_CAP:
            return None, f"tte-timeout: {m.group(1)} is not an integer 1..{TIMEOUT_CAP}"
        return int(m.group(1)), ""
    return None, ""


def declared_clock(path: Path) -> tuple[str | None, str]:
    """('logical'|'real', "") from `#NOP {tte-clock <clock>: reason};` in the first lines, (None, "") when absent."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace").splitlines()[:TIMEOUT_HEAD_LINES]
    except OSError:
        return None, ""
    for ln in head:
        if not ln.startswith("#NOP {tte-clock"):
            continue
        m = _CLOCK_DECL.match(ln)
        if not m:
            return None, f"tte-clock: malformed (want `#NOP {{tte-clock real|logical: reason}};`): {ln.strip()}"
        return m.group(1), ""
    return None, ""


def declared_tmux(path: Path) -> tuple[bool, str]:
    """True from `#NOP {tte-tmux: reason};` in the first lines, (False, why) when malformed."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace").splitlines()[:TIMEOUT_HEAD_LINES]
    except OSError:
        return False, ""
    for ln in head:
        if not ln.startswith("#NOP {tte-tmux"):
            continue
        m = _TMUX_DECL.match(ln)
        if not m:
            return False, f"tte-tmux: malformed (want `#NOP {{tte-tmux: reason}};`): {ln.strip()}"
        return True, ""
    return False, ""


def declared_full_clone(path: Path) -> tuple[bool, str]:
    """True from `#NOP {tte-full-clone: reason};` in the first lines, (False, why) when malformed."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace").splitlines()[:TIMEOUT_HEAD_LINES]
    except OSError:
        return False, ""
    for ln in head:
        if not ln.startswith("#NOP {tte-full-clone"):
            continue
        m = _FULL_CLONE_DECL.match(ln)
        if not m:
            return False, f"tte-full-clone: malformed (want `#NOP {{tte-full-clone: reason}};`): {ln.strip()}"
        return True, ""
    return False, ""


def effective_timeout(default: float, declared: int | None) -> float:
    """A declaration only lengthens: never less than the default / --timeout."""
    return max(default, declared) if declared else default


def load_baseline() -> dict:
    if not BASELINE_PATH.exists():
        return {}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8")).get("tests", {})


def classify(results: list[UnitResult], baseline: dict) -> tuple[list[str], list[str]]:
    """Return (new_failures, fixed) and mark known failures on the results in place.

    Only the results of this run are classified, so a baseline entry for a test that was not
    selected is never reported as fixed.
    """
    new_failures, fixed = [], []
    for r in results:
        known = baseline.get(r.name)
        if r.status == "PASS":
            if known:
                fixed.append(r.name)
            continue
        if known and known.get("status") == r.status:
            r.known = known.get("reason", "known failure")
        else:
            new_failures.append(r.name)
    return new_failures, fixed


def exit_code(new_failures: list[str], fixed: list[str]) -> int:
    """1 on a new failure or a stale baseline entry (a known failure that now passes)."""
    return 1 if new_failures or fixed else 0


def _run_one(template: sbx.Sandbox, run_dir: Path, name: str, idx: int, timeout: float, keep: bool,
             run_id: str, *, clock: str = "real") -> UnitResult:
    tdir = run_dir / "tests" / name
    t0 = time.monotonic()
    tpl_test = template.tree / "tests" / f"{name}.test.tin"
    declared, bad = declared_timeout(tpl_test)
    if bad:
        return UnitResult(name, "ERROR", 0.0, [], bad, timeout=timeout)
    decl_clock, bad_clock = declared_clock(tpl_test)
    if bad_clock:
        return UnitResult(name, "ERROR", 0.0, [], bad_clock, timeout=timeout)
    needs_tmux, bad_tmux = declared_tmux(tpl_test)
    if bad_tmux:
        return UnitResult(name, "ERROR", 0.0, [], bad_tmux, timeout=timeout)
    full_clone, bad_clone = declared_full_clone(tpl_test)
    if bad_clone:
        return UnitResult(name, "ERROR", 0.0, [], bad_clone, timeout=timeout)
    clone = sbx.clone(template, tdir) if full_clone else sbx.clone_overlay(template, tdir)
    log = tdir / "tty.log"
    timeout = effective_timeout(timeout, declared)
    eff_clock = decl_clock or clock
    clk = None
    if eff_clock == "logical":
        from .lclock import LogicalClock
        start_us = int(time.time()) * 1_000_000
        clk = LogicalClock.create(tdir / "clock.bin", start_us, start_us + round(timeout * 1_000_000), 0)
    t1 = time.monotonic()
    try:
        res = run_ttpp(clone, f"tests/{name}.test.tin", log, timeout, sock=f"tte-{run_id}-{idx}",
                       clock_file=None if clk is None else clk.path,
                       env_extra={"TTE_EXTERNAL_LOG": str(tdir / "external_calls.jsonl")},
                       use_pty=not needs_tmux)
    finally:
        if clk is not None:
            clk.close()
    t2 = time.monotonic()
    cleaned_tty = clean_terminal(read_text(log))
    if res.status == "EXITED":
        status, fails, detail = _parse_verdict_clean(name, cleaned_tty)
    else:
        status, fails, detail = res.status, [], res.detail
    clean = tdir / "output.txt"
    clean.write_text(cleaned_tty, encoding="utf-8")
    if status == "PASS" and not keep:
        sbx.remove_tree(clone)
    wall = {"clone": round(t1 - t0, 3), "ttpp": round(t2 - t1, 3), "post": round(time.monotonic() - t2, 3)}
    return UnitResult(name, status, round(res.duration, 2), fails, detail, log=str(clean.relative_to(REPO_ROOT)),
                      skipped_deps=_parse_skipped_deps_clean(cleaned_tty), timeout=timeout, cpu_tt=res.cpu, wall=wall,
                      pty=not needs_tmux)


def run_unit(patterns: list[str], jobs: int = 4, timeout: float = 30.0, keep: bool = False,
             compare_to: str | None = None, run_id: str | None = None, use_cache: bool = False,
             clock: str = "logical") -> int:
    """`run_id`: the run dir name under RUNS_DIR (tte verify passes its own to find the report), else new.

    `clock`: "logical" (default, standalone LogicalClock without FakeMud) or "real"; tests with
    `#NOP {tte-clock real: reason};` override to real time.
    `use_cache` (tte verify): a test whose sandbox inputs, tt++ / python and timeout are those of a
    cached PASS is not run again; its result is reused and marked `cached` (task 12-11-verify-100x
    D4). The keys are taken before the template is copied; a PASS is stored only when the inputs did
    not change meanwhile. Classification against the baseline is unchanged."""
    names = discover(patterns)
    if not names:
        print("tte unit: no tests matched", patterns)
        return 2
    old_dir = None
    if compare_to:
        from .unitcompare import CompareError, resolve_run_dir
        try:
            old_dir = resolve_run_dir(compare_to)
        except CompareError as e:
            print(f"tte unit --compare: {e}")
            return 2
    run_id = run_id or new_run_id("unit")
    run_dir = RUNS_DIR / run_id
    t0 = time.monotonic()
    keys, digests, reused = {}, None, {}
    if use_cache:
        from . import runcache
        keys, digests = _cache_keys(names, timeout, clock=clock)
        for n in names:
            v = runcache.get_verdict(keys[n])
            if v is not None:
                reused[n] = _cached_result(v)
    todo = [n for n in names if n not in reused]
    results_by_name: dict[str, UnitResult] = dict(reused)
    template = sbx.build(run_dir / "template") if todo else None
    if template is not None:
        results_by_name.update(_run_todo(template, run_dir, todo, names, timeout, keep, run_id, jobs, clock=clock))
    results = [results_by_name[n] for n in names]
    if use_cache and digests is not None:
        passed = [r for r in results if r.status == "PASS" and not r.cached]
        now = runcache.unit_digests() if passed else digests
        for r in passed:  # only when nobody edited that test's inputs while it ran
            i = 1 if r.name in GENERATOR_TESTS else 0
            if now[i] == digests[i]:
                runcache.put_verdict(keys[r.name], asdict(r), clock)
    baseline = load_baseline()
    new_failures, fixed = classify(results, baseline)

    if template is not None and not keep:
        sbx.remove_tree(template)
    counts = {s: sum(1 for r in results if r.status == s) for s in ("PASS", "FAIL", "ERROR", "TIMEOUT")}
    summary = {
        "run_id": run_id,
        "clock": clock,
        "source": template.source if template is not None else "worktree",
        "git_rev": git_rev(),
        "duration": round(time.monotonic() - t0, 2),
        "counts": counts,
        "cached": len(reused),
        "new_failures": new_failures,
        "baseline_now_passing": fixed,
        "results": [asdict(r) for r in results],
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    write_json(run_dir / "summary.json", summary)

    width = max(len(n) for n in names)
    for r in results:
        note = f"  [known: {r.known}]" if r.known else ""
        first = f"  {r.fail_lines[0]}" if r.fail_lines and not r.known else ""
        detail = f"  ({r.detail})" if r.detail and r.status != "PASS" and not r.known else ""
        reuse = "  (cached: identical inputs)" if r.cached else ""
        print(f"{r.status:<7} {r.name:<{width}} {r.duration:6.1f}s{note}{first}{detail}{reuse}")
        if r.skipped_deps:
            print(f"{'':<7} {'':<{width}} skipped deps (loadm stub): {', '.join(r.skipped_deps)}")
    print(f"--- {counts['PASS']} passed, {counts['FAIL']} failed, {counts['ERROR']} error, "
          f"{counts['TIMEOUT']} timeout; new failures: {len(new_failures)}; "
          + (f"{len(reused)} reused (identical inputs); " if reused else "")
          + f"summary: {(run_dir / 'summary.json').relative_to(REPO_ROOT)}")
    if fixed:
        print(f"--- baseline entries now passing: remove from e2e/unit-baseline.json: {', '.join(fixed)}")
    code = exit_code(new_failures, fixed)
    if old_dir is not None:
        from . import unitcompare as uc
        old, new = uc.load_run(old_dir), uc.load_run(run_dir)
        report = uc.compare(old, new, lambda n: matches(n, patterns))
        md = run_dir / "compare.md"
        md.write_text(uc.render_md(report, old, new) + "\n", encoding="utf-8")
        print(uc.summary_line(report, old, md))
        if uc.failed(report):
            code = 1
    return code


def _run_todo(template: sbx.Sandbox, run_dir: Path, todo: list[str], names: list[str], timeout: float,
              keep: bool, run_id: str, jobs: int, *, clock: str = "logical") -> dict[str, UnitResult]:
    """Run `todo` on `template` (its fixture generators first, only for selected generator tests)."""
    if clock == "logical":
        from .lclock import build_dylib
        build_dylib()
    if "action_overlap" in todo:
        # Generator errors become an action_overlap FAIL inside the fixture (design §2.8).
        from .actions import write_fixture
        write_fixture(template.tree)
    if "callback_call_sites" in todo:
        # Same contract: generator errors become a callback_call_sites FAIL (e2e/ttekit/callsites.py).
        from . import callsites
        callsites.write_fixture(template.tree)
    if "name_registry" in todo:
        # Same contract: generator errors become a name_registry FAIL (e2e/ttekit/names.py).
        # Imported under another name: `names` is the list of selected tests here.
        from . import names as name_registry
        name_registry.write_fixture(template.tree)
    if "hook_registry" in todo:
        # Same contract: generator errors and stale leaf blocks become a hook_registry FAIL (e2e/ttekit/hooks.py).
        # tte verify runs every unit test, so it enforces the drift check.
        from . import hooks
        hooks.write_fixture(template.tree)
    # after the generators, which scan the whole tree: every test clones what is left
    sbx.prune_for_runs(template.tree, sbx.UNIT_PRUNE)
    from . import durations
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        # longest first (durations.py)
        futures = {n: pool.submit(_run_one, template, run_dir, n, names.index(n), timeout, keep, run_id, clock=clock)
                   for n in durations.order(todo, "unit", clock)}
        results = {n: futures[n].result() for n in todo}
    durations.record("unit", clock, {r.name: r.duration for r in results.values() if r.status in ("PASS", "FAIL")})
    return results


def clean_runs(keep: int) -> int:
    if not RUNS_DIR.exists():
        return 0
    runs = sorted((p for p in RUNS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    for old in runs[keep:]:
        shutil.rmtree(old, ignore_errors=True)
    print(f"tte clean: kept {min(keep, len(runs))}, removed {max(0, len(runs) - keep)}")
    return 0
