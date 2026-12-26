"""`tte verify`: the AGENTS.md verification gate in one pass (task 10-11-verify-fast, design §4).

unit, alongside every scenario once on the working tree with coverage → diff against the base
revision (base runs from the run cache) → coverage gate against e2e/coverage-floor → verify.json /
verify.md. Unit runs in a thread while the scenarios run (task 10-12-e2e-clock: unit waits on real time,
the scenarios use the CPU); its output is held and printed after the scenario stage.
When every gate passes, a background `tte cache warm` runs the working tree once more, so the
commit of this content finds two cached base samples (design §3b).
On the real clock there is no diff and no warm-up (task 10-21-real-verify-pass-gate): every scenario
runs once with coverage and the gate is PASS; its diffs only ever showed timing noise.
`--perturb K` (logical clock, task 10-21-lclock-perturb): every scenario also runs plain once per seed
seed_i = hash(its plain logical cache key, i), i = 1..K (perturb.seeds_for). A failure is rerun on
the base revision with the same seed: failing there too = pre-existing (listed), passing = new (gate).
Files generated from the MAP must equal a fresh build (DERIVED; task 12-18-hunt-map-initials-sync,
D-HUNTMAP-001): a MAP change carries its regenerated files.
A full logical-clock verify whose every gate passed raises e2e/coverage-floor to the total rounded down
to 0.1 (never lowers it; task 12-13-coverage-floor-precheck R2).
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import ext
from .util import E2E_DIR, REPO_ROOT, RUNS_DIR, new_run_id, read_text, run, write_json

FLOOR_FILE = E2E_DIR / "coverage-floor"
# Real-time diffs held only timing noise (16 real verifies since 2026-10-12, task 10-21-real-verify-pass-gate).
REAL_NO_DIFF = "real clock: PASS gate only (its diffs are timing noise); tte diff --clock real runs one by hand"

# Files generated from pkg/map: (file, directory to run in, module; `--check` exits 1 when stale, no
# option rebuilds). Skipped in a tree without the generator.
DERIVED = [
    ("tools/monitor_web/static/world_graph.json", "tools", "monitor_web.mapgraph"),
    *ext.value("EXTRA_DERIVED", ()),
]


def check_derived() -> dict:
    """The gate: {"ok", "stale": {file: {"why", "fix"}}}."""
    stale = {}
    for file, cwd, module in DERIVED:
        if not (REPO_ROOT / cwd / (module.replace(".", "/") + ".py")).is_file():
            continue
        r = subprocess.run([sys.executable, "-m", module, "--check"], cwd=REPO_ROOT / cwd, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if r.returncode:
            stale[file] = {"why": r.stdout.strip(), "fix": f"cd {cwd} && python3 -m {module}"}
            print(f"tte verify: {file} does not match the MAP; regenerate and commit it: "
                  f"{stale[file]['fix']}\n{r.stdout.strip()}", flush=True)
    return {"ok": not stale, "stale": stale}


def _rel(p: Path) -> str:
    try:
        return str(Path(p).relative_to(REPO_ROOT))
    except ValueError:
        return str(p)


class _ThreadStdout:
    """sys.stdout that sends the writes of one thread to a buffer (the unit stage) and the rest on."""

    def __init__(self, real, thread: threading.Thread, buf: io.StringIO):
        self.real, self.thread, self.buf = real, thread, buf

    def write(self, s: str) -> int:
        return (self.buf if threading.current_thread() is self.thread else self.real).write(s)

    def flush(self) -> None:
        self.real.flush()

    def __getattr__(self, name):
        return getattr(self.real, name)


def run_verify(jobs: int = 4, unit_jobs: int = 4, base: str = "HEAD", use_cache: bool = True,
               warm: bool = True, warm_jobs: int = 2, scenarios: list[str] | None = None,
               clock: str = "logical", perturb: int = 0) -> int:
    """`scenarios`: a subset for focused runs; the coverage gate then cannot pass (it needs all).
    `clock`: every scenario run (candidate, diff base, the warm-up) runs on it; unit stays real time.
    `perturb`: K seeded runs per scenario (logical clock only)."""
    if perturb and clock != "logical":
        raise ValueError("--perturb needs the logical clock")
    from .coverage import CoverageError, summary_lines, write_report
    from .diff import diff_report, write_diff_report
    from .scenario import discover, load
    from .unit import run_unit

    base_rev = run(["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", f"{base}^{{commit}}"]).stdout.strip()
    root = RUNS_DIR / new_run_id("verify")
    root.mkdir(parents=True)
    t0 = time.monotonic()
    gates: dict[str, dict] = {}
    from .cpuacct import process_cpu_by_name, self_cpu
    cpu_main0, fsev0, load0 = self_cpu(), process_cpu_by_name("fseventsd"), os.getloadavg()
    scen_cpu = CpuSum()

    # 0. generated files, first: it takes seconds and the fix is one command
    gates["derived"] = check_derived()

    # 1. unit (AGENTS.md: new failures 0), in a thread alongside 2 + 3
    print("=== tte verify: unit (alongside the scenarios; output follows them)", flush=True)
    unit_out, unit_res = io.StringIO(), {}
    unit_id = new_run_id("unit")  # this verify's own unit run (another tte unit may run alongside)

    def _unit() -> None:
        t = time.monotonic()
        try:
            unit_res["code"] = run_unit([], jobs=unit_jobs, run_id=unit_id, use_cache=use_cache, clock=clock)
        except Exception as exc:  # a crash is a harness error (exit 2), not a lost thread
            print(f"tte verify: unit crashed: {exc!r}")
            unit_res["code"] = 2
        unit_res["seconds"] = round(time.monotonic() - t)

    unit_thread = threading.Thread(target=_unit, name="tte-verify-unit")
    real_stdout = sys.stdout
    sys.stdout = _ThreadStdout(real_stdout, unit_thread, unit_out)
    try:
        unit_thread.start()

        # 2 + 3. scenarios with coverage, diff against the base
        t = time.monotonic()
        names = scenarios or discover()
        cand_root = root / "cand"
        if clock == "real":
            print(f"=== tte verify: scenarios with coverage, clock real (no diff: {REAL_NO_DIFF})", flush=True)
            report = run_candidates(names, jobs, cand_root, scen_cpu)
        else:
            print(f"=== tte verify: scenarios with coverage + diff vs {base} ({base_rev[:10]}), clock {clock}",
                  flush=True)
            report = diff_report(names, base, base_rev, jobs=jobs, use_cache=use_cache, coverage=True,
                                 clock=clock, cand_dir=lambda n: cand_root / load(n).name,
                                 base_dir=lambda n, role: root / "base" / n / role,
                                 on_run=lambda _n, _role, r: None if r["cached"] else scen_cpu.add(r["verdict"]))
        scen_seconds = round(time.monotonic() - t)
        scen_load = os.getloadavg()
        unit_thread.join()
    finally:
        unit_thread.join()
        sys.stdout = real_stdout
    print("=== tte verify: unit output", flush=True)
    print(unit_out.getvalue(), end="", flush=True)
    code = unit_res.get("code", 2)
    unit_dir = RUNS_DIR / unit_id
    unit_dir = unit_dir if unit_dir.is_dir() else None
    gates["unit"] = {"ok": code == 0, "exit": code, "seconds": unit_res.get("seconds"),
                     "report": _rel(unit_dir / "summary.json") if unit_dir else None,
                     "cpu": _unit_cpu(unit_dir),
                     "reused": json.loads(read_text(unit_dir / "summary.json") or "{}").get("cached", 0) if unit_dir else 0}
    verdicts = {n: json.loads(read_text(cand_root / load(n).name / "verdict.json") or "{}") for n in names}
    bad = {n: v.get("status", "MISSING") for n, v in verdicts.items() if v.get("status") != "PASS"}
    gates["scenarios"] = {"ok": not bad, "pass": len(names) - len(bad), "total": len(names),
                          "not_pass": bad, "seconds": scen_seconds, "runs": _rel(cand_root),
                          "cpu": scen_cpu.as_dict(), "load_avg_end": scen_load,
                          "reused": report.get("cand_reused", 0), "same_inputs": report.get("same_inputs", 0)}
    if clock == "real":
        gates["diff"] = {"ok": True, "skipped": REAL_NO_DIFF, "changed": [], "errors": []}
    else:
        (root / "diff").mkdir()
        write_diff_report(report, root / "diff")
        gates["diff"] = {"ok": not report["errors"],
                         "changed": [s["name"] for s in report["scenarios"] if s["changed"]],
                         "errors": report["errors"], "base2_runs": report["base2_runs"],
                         "report": _rel(root / "diff" / "diff.md")}

    # 3b. seeded perturbation (after the plain stages: their runs are the reference)
    if perturb:
        print(f"=== tte verify: perturbation, {perturb} seed(s) per scenario, attribution vs {base} "
              f"({base_rev[:10]})", flush=True)
        gates["perturb"] = run_perturbed(scenarios or discover(), perturb, jobs, base_rev, root / "perturb",
                                         use_cache=use_cache)

    # 4. coverage gate (never lower the floor to make a change pass)
    try:  # a missing or broken floor must not turn into floor 0 (a gate that always passes)
        floor = float(read_text(FLOOR_FILE).strip())
    except ValueError:
        floor = None
    if floor is None:
        gates["coverage"] = {"ok": False, "error": f"{_rel(FLOOR_FILE)} missing or not a number",
                             "floor": None}
    elif scenarios:
        gates["coverage"] = {"ok": False, "error": "scenario subset: the coverage gate needs every scenario",
                             "floor": floor}
    else:
        try:
            cov = write_report(cand_root)
            for line in summary_lines(cov):
                print(line)
            gates["coverage"] = {"ok": cov["total_pct"] >= floor, "total_pct": cov["total_pct"],
                                 "floor": floor, "report": _rel(cand_root / "coverage.md")}
        except CoverageError as exc:
            gates["coverage"] = {"ok": False, "error": str(exc), "floor": floor}

    ok = all(g["ok"] for g in gates.values())
    if ok and not scenarios and clock == "logical":  # R2 ratchet: a full, passing, logical-clock verify only
        raised = ratchet_floor(gates["coverage"]["total_pct"], floor)
        if raised is not None:
            gates["coverage"]["raised_to"] = raised
            print(f"tte verify: {_rel(FLOOR_FILE)} raised {floor} -> {raised} (total rounded down to 0.1)")
    fsev1 = process_cpu_by_name("fseventsd")
    cpu = {"main": round(max(0.0, self_cpu() - cpu_main0 - _unit_pty_cpu(unit_dir)), 1),
           "fseventsd_machine_wide": round(fsev1 - fsev0, 1) if fsev0 is not None and fsev1 is not None else None}
    for key in ("tt", "harness"):
        cpu[key] = round(sum((g.get("cpu") or {}).get(key) or 0 for g in gates.values()), 1)
    cpu["total"] = round(cpu["main"] + cpu["tt"] + cpu["harness"], 1)
    harness_error = (bool(report["errors"]) or any(s == "ERROR" for s in bad.values())
                     or gates["unit"]["exit"] == 2 or bool(gates.get("perturb", {}).get("errors")))
    exit_code = 0 if ok else (2 if harness_error else 1)
    summary = {"base": base, "base_rev": base_rev, "exit_code": exit_code,
               "seconds": round(time.monotonic() - t0), "jobs": jobs, "clock": clock, "cache": use_cache,
               "load_avg": os.getloadavg(), "load_avg_start": load0, "cpu": cpu, "gates": gates}
    warm = ok and warm and use_cache and clock != "real"  # real: no diff, so no base samples to fill
    if warm:
        summary["warm_log"] = _rel(root / "warm.log")
    write_json(root / "verify.json", summary)
    (root / "verify.md").write_text(render_md(summary), encoding="utf-8")
    print(render_md(summary))
    if warm:
        start_warm(root / "warm.log", warm_jobs, clock)
    return exit_code


def floor_of(total_pct: float) -> float:
    """The floor a total allows: rounded down to 0.1, on integer hundredths (75.29 -> 75.2, 75.3 -> 75.3)."""
    return int(round(total_pct * 100)) // 10 / 10


def ratchet_floor(total_pct: float, floor: float) -> float | None:
    """Write `floor_of(total_pct)` into FLOOR_FILE when it is above `floor`; never lower. Returns it, or None."""
    new = floor_of(total_pct)
    if new <= floor:
        return None
    FLOOR_FILE.write_text(f"{new:.1f}\n", encoding="utf-8")
    return new


class CpuSum:
    """CPU s of the runs a stage ran itself (a cached run's verdict holds the CPU of its own, older
    run: callers add only fresh ones). Thread-safe."""

    def __init__(self):
        self.tt = self.harness = 0.0
        self.runs = self.unread = 0
        self._lock = threading.Lock()

    def add(self, verdict: dict) -> None:
        c = verdict.get("cpu") or {}
        with self._lock:
            self.runs += 1
            if c.get("tt") is None:
                self.unread += 1
            self.tt += c.get("tt") or 0
            self.harness += c.get("harness") or 0

    def as_dict(self) -> dict:
        return {"tt": round(self.tt, 1), "harness": round(self.harness, 1), "runs": self.runs,
                "tt_unread": self.unread}


def _unit_cpu(unit_dir: Path | None) -> dict | None:
    """The unit stage's tt++ CPU (its harness side runs in this process: `cpu.main`)."""
    if unit_dir is None:
        return None
    # a reused result (task 12-11-verify-100x D4) holds the CPU of its own, older run
    results = [r for r in json.loads(read_text(unit_dir / "summary.json") or "{}").get("results", [])
               if not r.get("cached")]
    got = [r["cpu_tt"] for r in results if r.get("cpu_tt") is not None]
    return {"tt": round(sum(got), 1), "runs": len(results), "tt_unread": len(results) - len(got)}


def _unit_pty_cpu(unit_dir: Path | None) -> float:
    """CPU s already counted in `unit.cpu.tt` from direct-PTY children reaped by this process."""
    if unit_dir is None:
        return 0.0
    results = json.loads(read_text(unit_dir / "summary.json") or "{}").get("results", [])
    return sum(r["cpu_tt"] for r in results
               if not r.get("cached") and r.get("pty") and r.get("cpu_tt") is not None)


def run_candidates(names: list[str], jobs: int, cand_root: Path, cpu: CpuSum | None = None) -> dict:
    """Real clock: every scenario once on the working tree with coverage (pool of `jobs`, longest
    first, `[meta] serial` alone), nothing cached; returns the harness errors as `diff_report` does."""
    from . import durations
    from .__main__ import run_many
    from .procpool import run_scenario
    from .runner import print_verdict
    from .scenario import load
    from .sandbox import Templates
    errors: list[str] = []
    templates = Templates(coverage=True)

    def one(name: str) -> dict:
        try:
            return run_scenario(name, coverage=True, run_dir=cand_root / load(name).name, clock="real",
                                templates=templates)
        except Exception as exc:  # one scenario's harness failure must not stop the others
            errors.append(f"{name} [cand]: {exc!r}")
            return {"status": "ERROR", "scenario": name, "duration": 0, "steps": "?", "asserts": [],
                    "unmatched": [], "strict": False, "errors": [repr(exc)], "run_dir": "-"}

    with templates:
        verdicts = run_many(names, one, jobs, {n for n in names if load(n).serial}, print_verdict,
                            start_order=durations.order(names, "scn", "real"))
    for v in verdicts:
        if cpu is not None:
            cpu.add(v)
    durations.record("scn", "real", {v["scenario"]: v["duration"] for v in verdicts
                                     if v.get("status") in ("PASS", "FAIL", "TIMEOUT") and v.get("duration")})
    return {"errors": errors}


def run_perturbed(names: list[str], k: int, jobs: int, base_rev: str, root: Path, use_cache: bool = True) -> dict:
    """Every scenario once per content seed on the working tree (plain); each failure once more on
    `base_rev` with the same seed. New = fails here, passes there (the gate). The gate reads the
    status only: runs skip the dumps only `tte diff` reads (`dumps=False`).

    The seeds come from the scenario's plain run-cache key, so identical inputs mean identical
    seeded runs: a PASS is stored by (key, seed) and reused while the inputs stay the same (task
    12-11-verify-100x D3); `use_cache=False` runs every seed."""
    from . import runcache
    from .__main__ import run_many
    from .perturb import Perturb, seeds_for
    from .procpool import run_scenario
    from .runcache import Keyer
    from .runner import print_verdict
    from .sandbox import Templates
    from .scenario import load
    keyer = Keyer("plain", "logical")
    templates = Templates()  # built on the first run: none when every seed is reused
    keys = {n: keyer.key(None, n) for n in names}  # before any template copy (Templates.get)
    items = [f"{n}@{s}" for n in names for s in seeds_for(keys[n], k)]
    pkey = {i: runcache.derived_key("perturb", keys[i.partition("@")[0]], i.partition("@")[2]) for i in items}
    reused = {}
    if use_cache:
        for i in items:
            v = runcache.get_verdict(pkey[i])
            if v is not None:
                reused[i] = v
    todo = [i for i in items if i not in reused]
    if reused:
        print(f"--- perturbation: {len(reused)} of {len(items)} run(s) reused (identical inputs, cached PASS)",
              flush=True)
    serial = {i for i in todo if load(i.partition("@")[0]).serial}
    errors: list[str] = []

    def runner(ref: str | None, sub: str):
        def one(item: str) -> dict:
            name, _, seed = item.partition("@")
            p = Perturb(int(seed))
            try:
                return run_scenario(name, ref=ref, run_dir=root / sub / f"{load(name).name}-s{seed}",
                                    clock="logical", perturb=p, templates=templates, dumps=False)
            except Exception as exc:  # one run's harness failure must not stop the others
                errors.append(f"{item} [{sub}]: {exc!r}")
                return {"status": "ERROR", "scenario": name, "duration": 0, "steps": "?", "asserts": [],
                        "unmatched": [], "strict": False, "errors": [repr(exc)], "run_dir": "-",
                        "perturb": p.as_dict()}
        return one

    # longest first, as the candidate stage (durations.py): a long run started last is the stage's tail
    from . import durations
    rank = {n: i for i, n in enumerate(durations.order(names, "scn", "logical"))}
    start_order = sorted(todo, key=lambda i: rank.get(i.partition("@")[0], -1))
    t = time.monotonic()
    with templates:
        fresh = dict(zip(todo, run_many(todo, runner(None, "cand"), jobs, serial, print_verdict,
                                        start_order=start_order))) if todo else {}
        got = {**reused, **fresh}
        if use_cache:
            passed = {i for i, v in fresh.items() if v.get("status") == "PASS"}
            names_passed = {i.partition("@")[0] for i in passed}
            valid = keyer.valid_now({n: keys[n] for n in names_passed}) if passed else set()
            for i in sorted(passed):
                if i.partition("@")[0] in valid:  # its inputs did not change while it ran
                    runcache.put_verdict(pkey[i], fresh[i], "logical")
        failed = [i for i in items if got[i].get("status") != "PASS"]
        base = {}
        if failed:
            print(f"--- perturbation: {len(failed)} failure(s); each once more on {base_rev[:10]}, same seed",
                  flush=True)
            base = dict(zip(failed, run_many(failed, runner(base_rev, "base"), jobs,
                                             {i for i in failed if i in serial}, print_verdict)))
    new = [i for i in failed if base[i].get("status") == "PASS"]
    old = [i for i in failed if i not in new]
    cpu = CpuSum()
    for v in list(fresh.values()) + list(base.values()):  # a reused verdict holds its own, older run's CPU
        cpu.add(v)
    return {"ok": not new, "seeds": k, "runs": len(items), "reused": len(reused), "new": new, "preexisting": old,
            "status": {i: got[i].get("status") for i in failed}, "errors": errors,
            "seconds": round(time.monotonic() - t), "report": _rel(root), "cpu": cpu.as_dict(),
            "load_avg_end": os.getloadavg()}


def render_md(s: dict) -> str:
    g = s["gates"]
    mark = {True: "PASS", False: "FAIL"}
    lines = [f"# tte verify: working tree vs {s['base']} ({s['base_rev'][:10]})", "",
             f"- exit code: {s['exit_code']}; {s['seconds']} s at -j {s['jobs']}, clock {s['clock']}; load average "
             + " ".join(f"{x:.1f}" for x in s["load_avg"]), *_cpu_lines(s), "",
             "| gate | result | detail | report |", "|---|---|---|---|"]
    stale = g["derived"]["stale"]
    detail = "; ".join(f"{f} is stale: {x['fix']}" for f, x in stale.items()) or "generated files match the MAP"
    lines.append(f"| derived | {mark[not stale]} | {detail} | - |")
    u = g["unit"]
    reused = f", {u['reused']} reused: identical inputs" if u.get("reused") else ""
    lines.append(f"| unit | {mark[u['ok']]} | exit {u['exit']}, {u['seconds']} s{reused} | {u['report'] or '-'} |")
    sc = g["scenarios"]
    detail = f"{sc['pass']}/{sc['total']} PASS, {sc['seconds']} s"
    if sc.get("reused") or sc.get("same_inputs"):
        detail += f" ({sc.get('reused', 0)} reused, {sc.get('same_inputs', 0)} own base: identical inputs)"
    if sc["not_pass"]:
        detail += "; " + ", ".join(f"{n} {st}" for n, st in sorted(sc["not_pass"].items()))
    lines.append(f"| scenarios | {mark[sc['ok']]} | {detail} | {sc['runs']} |")
    d = g["diff"]
    if "skipped" in d:
        lines.append(f"| diff | skipped | {d['skipped']} | - |")
    else:
        detail = (f"{len(d['changed'])} changed (explain each), base2 needed for {d['base2_runs']} scenario(s)"
                  + (f"; errors: {len(d['errors'])}" if d["errors"] else ""))
        lines.append(f"| diff | {mark[d['ok']]} | {detail} | {d['report']} |")
    p = g.get("perturb")
    if p is not None:
        detail = (f"{p['runs']} runs ({p['seeds']} seed(s) per scenario"
                  + (f", {p['reused']} reused: identical inputs" if p.get("reused") else "") + f"), {p['seconds']} s; "
                  f"{len(p['new'])} new, {len(p['preexisting'])} pre-existing failure(s)"
                  + (f"; errors: {len(p['errors'])}" if p["errors"] else ""))
        lines.append(f"| perturb | {mark[p['ok']]} | {detail} | {p['report']} |")
    c = g["coverage"]
    detail = (f"{c['total_pct']}% vs floor {c['floor']}%" if "total_pct" in c else f"error: {c['error']}")
    lines.append(f"| coverage | {mark[c['ok']]} | {detail} | {c.get('report', '-')} |")
    if "raised_to" in c:
        lines += ["", f"Coverage floor raised: e2e/coverage-floor {c['floor']} -> {c['raised_to']} (written; commit it "
                  "with the change)"]
    if d["changed"]:
        lines += ["", "Changed scenarios (read diff.md, explain every change as intended or fix it):", ""]
        lines += [f"- {n}" for n in d["changed"]]
    if p is not None and (p["new"] or p["preexisting"]):
        lines += ["", "Perturbed failures (`e2e/tte run <name> --seed <seed>` replays one):", ""]
        lines += [f"- {i} {p['status'][i]}: new (passes on the base)" for i in p["new"]]
        lines += [f"- {i} {p['status'][i]}: pre-existing (fails on the base too)" for i in p["preexisting"]]
    if "warm_log" in s:
        lines += ["", f"Cache warm-up started in the background: {s['warm_log']}"]
    return "\n".join(lines) + "\n"


def _cpu_lines(s: dict) -> list[str]:
    c = s.get("cpu")
    if not c:
        return []
    per = ", ".join(f"{name} {g['cpu']['tt']}" for name, g in s["gates"].items() if g.get("cpu"))
    return [f"- CPU s: total {c['total']} = tt++ {c['tt']} ({per}) + workers {c['harness']} + tte {c['main']}; "
            f"fseventsd (machine-wide) {c['fseventsd_machine_wide']}"]


# ---------------------------------------------------------------- warm-up

def start_warm(log: Path, jobs: int, clock: str) -> None:
    """Detached, niced `tte cache warm`: it outlives this process and never blocks the caller.
    The clock is passed explicitly (it inherits only the environment, not verify's --clock)."""
    with open(log, "w") as out:
        subprocess.Popen(["nice", "-n", "10", str(E2E_DIR / "tte"), "cache", "warm", "--coverage", "-j", str(jobs),
                          "--clock", clock],
                         cwd=str(REPO_ROOT), stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)


def warm(ref: str | None = None, coverage: bool = True, jobs: int = 2, samples: int | None = None,
         scenarios: list[str] | None = None, clock: str = "logical") -> int:
    """Run every scenario of `ref` (None = working tree) until its cache entry holds `samples` runs.
    Default: 1 on the logical clock (repeated runs are identical, a diff takes no base2 there), 2 on
    real time (base1 + base2), task 10-21-test-friction design §1."""
    if samples is None:
        samples = 1 if clock == "logical" else 2
    from concurrent.futures import ThreadPoolExecutor

    from . import runcache
    from .procpool import run_scenario
    from .scenario import discover, load

    keyer = runcache.Keyer("coverage" if coverage else "plain", clock)
    root = RUNS_DIR / new_run_id("warm")
    names = scenarios or discover()
    keys = {n: keyer.key(ref, n) for n in names}
    todo = [n for n in names if len(runcache.samples(keys[n])) < samples]
    print(f"tte cache warm: {len(todo)}/{len(names)} scenario(s) need a run "
          f"({'working tree' if ref is None else ref}, {keyer.mode}, clock {clock})", flush=True)
    serial = {n for n in todo if load(n).serial}
    from .sandbox import Templates
    templates = Templates(coverage=coverage)  # every key above is older than the copy

    def one(name: str) -> tuple[str, str, Path, dict] | None:
        key = keys[name]
        if len(runcache.samples(key)) >= samples:  # filled meanwhile (a verify, another warm-up)
            print(f"skip    {name}", flush=True)
            return None
        d = root / name
        try:
            v = run_scenario(name, ref=ref, run_dir=d, coverage=coverage, clock=clock, templates=templates)
        except Exception as exc:  # one scenario's harness failure must not stop the others
            print(f"ERROR   {name} {exc!r}", flush=True)
            return None
        if v.get("status") != "PASS":
            print(f"{v.get('status', '?'):<7} {name} (not cached)", flush=True)
            return None
        return name, key, d, v

    from . import durations
    t0 = time.monotonic()
    pending: list[tuple[str, str, Path, dict]] = []
    with templates:
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            for item in pool.map(one, durations.order([n for n in todo if n not in serial], "scn", clock)):
                if item is not None:
                    pending.append(item)
        for n in todo:
            if n in serial:
                item = one(n)
                if item is not None:
                    pending.append(item)
    if pending:
        try:
            valid = keyer.valid_now_many([(ref, name, key) for name, key, _d, _v in pending])
        except Exception as exc:  # noqa: BLE001 - the cache is best effort
            print(f"ERROR   cache batch validation failed: {exc!r}", flush=True)
            valid = set()
        for name, key, d, v in pending:
            if (ref, name) not in valid:
                print(f"stale   {name} (inputs changed while it ran; not cached)", flush=True)
                continue
            try:
                slot = runcache.put(key, d, v, clock)
            except Exception as exc:  # noqa: BLE001 - the cache is best effort
                print(f"ERROR   {name} cache store failed: {exc!r}", flush=True)
                continue
            print(f"{v.get('status', '?'):<7} {name}" + (f" -> r{slot}" if slot else " (not cached)"), flush=True)
    import shutil
    shutil.rmtree(root, ignore_errors=True)  # the cache holds copies of what is worth keeping
    print(f"--- tte cache warm done in {time.monotonic() - t0:.0f}s", flush=True)
    return 0
