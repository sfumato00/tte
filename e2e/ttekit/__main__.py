"""tte command line. Usage: e2e/tte <command> [...]; see docs/e2e-testing.md."""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path
import socket
import subprocess
import sys


def cmd_doctor(_args) -> int:
    ok = True

    def check(label: str, good: bool, info: str = "") -> None:
        nonlocal ok
        ok &= good
        print(f"{'ok ' if good else 'BAD'} {label}{(': ' + info) if info else ''}")

    check("python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0])
    for tool in ("tmux", "sqlite3", "git", "bash", "clang", "make"):  # clang: --clock logical, make: tt++
        path = shutil.which(tool)
        check(tool, path is not None, path or "not found")
    from .ttbuild import is_patched, ttpp_bin
    try:
        binary = ttpp_bin()
    except RuntimeError as exc:
        check("tt++ (patched build of third_party/tintin)", False, str(exc))
    else:
        source = "TTE_TTPP" if os.environ.get("TTE_TTPP") else "third_party/tintin build"
        check(f"tt++ ({source})", True, str(binary))
        ver = subprocess.run([str(binary), "-V"], capture_output=True, text=True).stdout.strip().splitlines()
        print(f"    {ver[0] if ver else ''}  pool-release patch: {'yes' if is_patched(binary) else 'NO'}")
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
        check("bind 127.0.0.1", True)
    except OSError as exc:
        check("bind 127.0.0.1", False, str(exc))
    return 0 if ok else 1


def cmd_unit(args) -> int:
    from .unit import run_unit
    clock = resolve_clock(args.clock)
    if clock is None:
        return 2
    return run_unit(args.patterns, jobs=args.jobs, timeout=args.timeout, keep=args.keep,
                    compare_to=args.compare, clock=clock)


def cmd_clean(args) -> int:
    from . import housekeep
    if args.sockets:
        n = housekeep.clean_sockets()
        if not args.quiet:
            print(f"tte clean: removed {n} stale tmux socket file(s)")
    if args.older_than is not None:
        housekeep.prune_runs(args.older_than, quiet=args.quiet)
        return 0
    if args.keep is None:
        if not args.sockets:
            print("tte clean: give --older-than DAYS or --keep N", file=sys.stderr)
            return 2
        return 0
    from .unit import clean_runs
    return clean_runs(args.keep)


def cmd_reap(args) -> int:
    from .housekeep import reap
    found = reap(dry_run=args.dry_run)
    if not found:
        print("tte reap: no orphaned tte tmux servers")
    return 0


def run_many(names: list[str], one, jobs: int, serial: set[str], report,
             start_order: list[str] | None = None) -> list[dict]:
    """Run `one(name)` for every scenario: the non-serial ones in a pool of `jobs` threads, then each
    serial one alone. `report(verdict)` is called in scenario order (pool part first, then serial).
    `start_order`: the order the pool starts them in (durations.order: longest first)."""
    from concurrent.futures import ThreadPoolExecutor
    pooled = [n for n in names if n not in serial]
    alone = [n for n in names if n in serial]
    rank = {n: i for i, n in enumerate(start_order or [])}
    out = []
    if pooled:
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            futures = {n: pool.submit(one, n) for n in sorted(pooled, key=lambda n: rank.get(n, -1))}
            for n in pooled:
                v = futures[n].result()
                report(v)
                out.append(v)
    for n in alone:
        v = one(n)
        report(v)
        out.append(v)
    return out


# Default parallel scenario runs per clock and unit tests (task 10-21-test-friction research/timing.md):
# a logical run is CPU work in its own worker process (procpool.py), a real one mostly waits.
DEFAULT_JOBS = {"logical": 8, "real": 12}
UNIT_JOBS = 12  # `tte unit`; inside `verify` (alongside the scenarios, off its critical path) 4


def scenario_jobs(flag: int | None, clock: str) -> int:
    """`-j` when given, else the default of the clock."""
    return flag if flag is not None else DEFAULT_JOBS[clock]


def resolve_clock(flag: str | None) -> str | None:
    """--clock, else the TTE_CLOCK environment variable, else logical (task 10-12-e2e-clock).
    The environment is read here only (never by ttpp / runner). None: invalid value (reported)."""
    import os
    from .runner import CLOCKS
    clock = flag or os.environ.get("TTE_CLOCK") or "logical"
    if clock not in CLOCKS:
        print(f"tte: clock must be one of {', '.join(CLOCKS)} (--clock / TTE_CLOCK), not {clock!r}",
              file=sys.stderr)
        return None
    return clock


def cmd_run(args) -> int:
    import time
    from .procpool import run_scenario
    from .runner import print_verdict
    from .scenario import discover, load
    clock = resolve_clock(args.clock)
    if clock is None:
        return 2
    names = discover() if args.all else args.scenarios
    if not names:
        print("tte run: give scenario names or --all")
        return 2
    from .perturb import Perturb, parse_seeds
    try:
        seeds = parse_seeds(args.seed) if args.seed is not None else [0]
        Perturb.parse(1, args.dims)
    except ValueError as exc:
        print(f"tte run: {exc}")
        return 2
    if seeds != [0] and clock != "logical":
        print("tte run: --seed needs the logical clock")
        return 2
    cov_root = None
    if args.coverage:
        from .util import RUNS_DIR, new_run_id
        cov_root = RUNS_DIR / new_run_id("cov")
        cov_root.mkdir(parents=True)
    scenarios = {n: load(n) for n in names}
    serial = {n for n, sc in scenarios.items() if sc.serial}

    # one item per scenario and seed: `name` (seed 0, today's run) or `name@seed`
    items = [n if s == 0 else f"{n}@{s}" for n in names for s in seeds]

    def one(item: str) -> dict:
        name, _, seed = item.partition("@")
        perturb = Perturb.parse(int(seed), args.dims) if seed else None
        try:
            if cov_root is not None:
                return run_scenario(name, ref=args.ref, keep=args.keep, coverage=True,
                                    run_dir=cov_root / item.replace("@", "-s"), clock=clock, perturb=perturb)
            return run_scenario(name, ref=args.ref, keep=args.keep, clock=clock, perturb=perturb)
        except Exception as exc:  # harness failure of one scenario: ERROR, the others still run
            return {"status": "ERROR", "scenario": name, "duration": 0, "steps": "?", "asserts": [],
                    "unmatched": [], "strict": False, "errors": [repr(exc)], "run_dir": "-",
                    **({"perturb": perturb.as_dict()} if perturb else {})}

    from . import durations
    jobs = scenario_jobs(args.jobs, clock)
    t0 = time.monotonic()
    rank = durations.order(names, "scn", clock)
    verdicts = run_many(items, one, jobs, {i for i in items if i.partition("@")[0] in serial}, print_verdict,
                        start_order=[i for n in rank for i in items if i.partition("@")[0] == n])
    if seeds == [0]:  # perturbed runs are not today's durations
        durations.record("scn", clock, {v["scenario"]: v["duration"] for v in verdicts
                                        if v.get("status") in ("PASS", "FAIL", "TIMEOUT") and v.get("duration")})
    worst = max({"PASS": 0, "FAIL": 1}.get(v["status"], 2) for v in verdicts)
    print(f"--- {sum(v['status'] == 'PASS' for v in verdicts)}/{len(verdicts)} PASS in "
          f"{time.monotonic() - t0:.0f}s (-j {jobs}, clock {clock}"
          f"{f', serial: {len(serial)}' if serial else ''})")
    if cov_root is not None:
        from .util import REPO_ROOT
        print(f"coverage run: {cov_root.relative_to(REPO_ROOT)}  (report: e2e/tte coverage "
              f"{cov_root.relative_to(REPO_ROOT)})")
    return worst


def cmd_coverage(args) -> int:
    from .coverage import CoverageError, summary_lines, write_report
    try:
        r = write_report(Path(args.run_dir))
    except CoverageError as exc:
        print(f"tte coverage: {exc}", file=sys.stderr)
        return 2
    for line in summary_lines(r):
        print(line)
    print(f"wrote {Path(args.run_dir) / 'coverage.md'} and coverage.json")
    if args.min is not None:
        if r["total_pct"] < args.min:
            print(f"tte coverage: total {r['total_pct']}% is below the minimum {args.min}% "
                  "(e2e/coverage-floor: never lower it to make a change pass)", file=sys.stderr)
            return 1
        print(f"coverage gate: total {r['total_pct']}% >= minimum {args.min}%")
    return 0


def cmd_import(args) -> int:
    from pathlib import Path
    from .importer import import_capture
    from .scenario import load
    out = import_capture(Path(args.capture), args.name, capture_user=args.capture_user, user=args.user,
                         force=args.force)
    sc = load(out / "scenario.toml")
    print(f"tte import: wrote {out} ({len(sc.steps)} steps); scenario loads cleanly")
    return 0


def cmd_diff(args) -> int:
    from .diff import run_diff
    from .scenario import discover
    clock = resolve_clock(args.clock)
    if clock is None:
        return 2
    names = discover() if args.all or not args.scenarios else args.scenarios
    return run_diff(names, base=args.base, jobs=scenario_jobs(args.jobs, clock), use_cache=not args.no_cache,
                    clock=clock)


def cmd_verify(args) -> int:
    from .verify import run_verify
    clock = resolve_clock(args.clock)
    if clock is None:
        return 2
    if args.perturb and clock != "logical":
        print("tte verify: --perturb needs the logical clock")
        return 2
    return run_verify(jobs=scenario_jobs(args.jobs, clock), unit_jobs=args.unit_jobs, base=args.base,
                      use_cache=not args.no_cache,
                      warm=not args.no_warm, warm_jobs=args.warm_jobs, scenarios=args.scenarios, clock=clock,
                      perturb=args.perturb)


def cmd_covcheck(args) -> int:
    from .covcheck import run_covcheck
    return run_covcheck(base=args.base)


def cmd_probe(args) -> int:
    from .probe import run_probe
    return run_probe(args.mode, args.names, repeat=args.repeat, jobs=args.jobs, out=args.out,
                     compare_to=args.compare, ref=args.ref, keep=args.keep)


def cmd_cache(args) -> int:
    from . import runcache
    if args.cache_cmd == "warm":
        from .verify import warm
        clock = resolve_clock(args.clock)
        if clock is None:
            return 2
        return warm(ref=args.ref, coverage=args.coverage, jobs=args.jobs, scenarios=args.scenarios, clock=clock)
    if args.cache_cmd == "warm-rev":
        from .warmrev import cmd
        return cmd(args.rev, args.detach, args.jobs)
    if args.cache_cmd == "prune":
        gb = args.max_gb if args.max_gb is not None else None
        n = runcache.prune(int(gb * 1024 ** 3) if gb is not None else None)
        print(f"tte cache prune: removed {n} entr{'y' if n == 1 else 'ies'} from {runcache.cache_root()}")
        return 0
    root = runcache.cache_root()
    entries = [e for p in root.iterdir() if p.is_dir() for e in p.iterdir() if e.is_dir()] if root.exists() else []
    size = sum(runcache._size(e) for e in entries)
    print(f"{root}: {len(entries)} entries, {size / 1024 ** 2:.0f} MiB")
    return 0


def cmd_digest(args) -> int:
    from .digest import run_digest
    return run_digest(args.captures, args.seen, args.name, args.max_lines, args.out, args.travel, args.where)


def cmd_segment(args) -> int:
    from .segment import run_segment
    return run_segment(args.capture, args.rows, args.name, args.max_lines, args.out_dir, args.prefix,
                       args.force)


def cmd_hooks(args) -> int:
    from .hooks import run_hooks
    from .util import REPO_ROOT
    return run_hooks(REPO_ROOT, check=args.check, golden=args.golden, show_source=args.show, extract=args.extract)


def cmd_gen(args) -> int:
    from .gen import run_gen
    return run_gen(args.name, args.capture, args.rows, args.sub, args.world, args.start, args.force)


def cmd_reloadcheck(args) -> int:
    from .reloadcheck import check
    from .scenario import discover
    from .util import RUNS_DIR, new_run_id
    names = discover() if args.all else args.scenarios
    if not names:
        print("tte reloadcheck: give scenario names or --all")
        return 2
    root = RUNS_DIR / new_run_id("reloadcheck")
    root.mkdir(parents=True)
    return check(names, args.at, args.jobs, root)


def add_clock(parser: argparse.ArgumentParser) -> None:
    """--clock on unit / run / diff / verify / cache warm (task 10-12-e2e-clock & 12-16-verify-speedup-3)."""
    parser.add_argument("--clock", choices=("logical", "real"), default=None,
                        help="logical (default; TTE_CLOCK overrides the default) or real time")


# Subcommands of the public harness; a private tree adds the adapter's (ext.py, adapter.register).
PUBLIC_SUBCOMMANDS = ("doctor", "unit", "run", "coverage", "covcheck", "diff", "import", "digest", "segment", "hooks", "gen", "reloadcheck",
                      "verify", "probe", "cache", "clean", "reap")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tte", description="tt++ e2e test harness")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("doctor", help="check local prerequisites")
    d.set_defaults(func=cmd_doctor)

    u = sub.add_parser("unit", help="run tests/*.test.tin headlessly")
    u.add_argument("patterns", nargs="*", help="test names / globs / substrings (default: all)")
    u.add_argument("-j", "--jobs", type=int, default=UNIT_JOBS)
    u.add_argument("--timeout", type=float, default=30.0, help="seconds per test")
    u.add_argument("--keep", action="store_true", help="keep sandbox trees of passing tests")
    u.add_argument("--compare", metavar="RUN_DIR", default=None,
                   help="compare with an earlier unit run (G1 status, G2 PASS/FAIL lines, G3 output)")
    add_clock(u)
    u.set_defaults(func=cmd_unit)

    s = sub.add_parser("run", help="run fake-MUD scenarios against the real bot boot")
    s.add_argument("scenarios", nargs="*", help="scenario names under e2e/scenarios/")
    s.add_argument("--all", action="store_true")
    s.add_argument("--ref", default=None, help="test product code from a git revision")
    s.add_argument("--keep", action="store_true", help="keep the sandbox tree")
    s.add_argument("-j", "--jobs", type=int, default=None,
                   help=f"scenarios run in parallel (default: logical {DEFAULT_JOBS['logical']}, real "
                        f"{DEFAULT_JOBS['real']}); [meta] serial = true ones run alone afterwards")
    add_clock(s)
    s.add_argument("--coverage", action="store_true",
                   help="record definition fires (sandbox copy instrumented); runs go under .e2e-runs/cov-*/")
    s.add_argument("--seed", default=None, metavar="S",
                   help="perturb the logical run (e2e/ttekit/perturb.py) with seed S; a range A..B or a "
                        "list A,B,C runs every scenario once per seed; 0 = unperturbed")
    s.add_argument("--dims", default=None, metavar="D,…",
                   help="perturbation dimensions with --seed (default all: phase,rng,lat,close,script)")
    s.set_defaults(func=cmd_run)

    cv = sub.add_parser("coverage", help="definition-level coverage report of a `tte run --coverage` directory")
    cv.add_argument("run_dir", help=".e2e-runs/cov-<id> (or one scenario directory inside it)")
    cv.add_argument("--min", type=float, default=None, metavar="PCT",
                    help="exit 1 when the total coverage %% is below PCT (gate: --min \"$(cat e2e/coverage-floor)\")")
    cv.set_defaults(func=cmd_coverage)

    f = sub.add_parser("diff", help="side effects of the working tree vs a base revision")
    f.add_argument("scenarios", nargs="*", help="scenario names (default: all)")
    f.add_argument("--all", action="store_true")
    f.add_argument("--base", default="HEAD", help="base revision (default HEAD)")
    f.add_argument("-j", "--jobs", type=int, default=None,
                   help=f"parallel scenario runs (default: logical {DEFAULT_JOBS['logical']}, real {DEFAULT_JOBS['real']})")
    f.add_argument("--no-cache", action="store_true",
                   help="run base1 and base2 of every scenario afresh (no run cache, task 10-11-verify-fast)")
    add_clock(f)
    f.set_defaults(func=cmd_diff)

    m = sub.add_parser("import", help="turn a capture into a scenario skeleton")
    m.add_argument("capture")
    m.add_argument("name", help="scenario directory name under e2e/scenarios/")
    m.add_argument("--capture-user", default="", help="account name in the capture, replaced by --user")
    m.add_argument("--user", default="e2etest")
    m.add_argument("--force", action="store_true")
    m.set_defaults(func=cmd_import)

    g = sub.add_parser("digest", help="new response patterns of captures, grouped by command verb")
    g.add_argument("captures", nargs="+")
    g.add_argument("--seen", nargs="*", default=None,
                   help="captures whose patterns count as known (default: every other e2e/captures/*.jsonl)")
    g.add_argument("--name", action="append", default=[], help="name to normalise to <ME> (repeatable)")
    g.add_argument("--max-lines", type=int, default=400)
    g.add_argument("--out", default="")
    g.add_argument("--travel", action="store_true",
                   help="detail movement verbs too (default: one summary line)")
    g.add_argument("--where", action="store_true",
                   help="end each pattern with @r<row>: JSONL line of the command whose response first had it")
    g.set_defaults(func=cmd_digest)

    sg = sub.add_parser("segment", help="one row range of a capture: transcript, or scenario fragments")
    sg.add_argument("capture")
    sg.add_argument("--rows", required=True, help="A:B, 1-based JSONL lines as printed by digest --where")
    sg.add_argument("--name", action="append", default=[],
                    help="OLD=NEW substitution, e.g. <cn>=测试员 or <id>=e2etest (repeatable)")
    sg.add_argument("--max-lines", type=int, default=200)
    sg.add_argument("--out-dir", default="", help="write fragment files here instead of printing a transcript")
    sg.add_argument("--prefix", default="seg", help="fragment file prefix")
    sg.add_argument("--force", action="store_true")
    sg.set_defaults(func=cmd_segment)

    hk = sub.add_parser("hooks", help="hook registry: write the leaf blocks of pkg/hooks/hooks.tin from the "
                                      "hook-leaf declarations (docs/e2e-testing.md, Hook registry)")
    hk.add_argument("--check", action="store_true", help="write nothing; exit 1 on an error or a stale block")
    hk.add_argument("--golden", default=None, metavar="TSV",
                    help="compare each fan-out's (key, value) order with a TSV (source, idx, key, value[, line])")
    hk.add_argument("--show", default=None, metavar="SOURCE",
                    help="order, key, declarer, constraints and reason of one fan-out ('all': every fan-out)")
    hk.add_argument("--extract", nargs="?", const="", default=None, metavar="FILE",
                    help="TSV of the write order of every fan-out body (default pkg/hooks/hooks.tin)")
    hk.set_defaults(func=cmd_hooks)

    gn = sub.add_parser("gen", help="scenario skeleton from capture row ranges (login, marker step, rules)")
    gn.add_argument("name")
    gn.add_argument("--capture", required=True)
    gn.add_argument("--rows", action="append", default=[], help="A:B (repeatable), as printed by digest --where")
    gn.add_argument("--name", dest="sub", action="append", default=[], help="OLD=NEW substitution (repeatable)")
    gn.add_argument("--world", default="", help="rooms file relative to e2e/, e.g. library/rooms/<name>.json")
    gn.add_argument("--start", default="", help="world start room id (default: the graph's start)")
    gn.add_argument("--force", action="store_true")
    gn.set_defaults(func=cmd_gen)

    cc = sub.add_parser("covcheck", help="predict the coverage total of the working tree in seconds (no tt++), "
                                         "from the run cache's coverage runs of --base; run before tte verify")
    cc.add_argument("--base", default="HEAD", help="baseline revision (default HEAD)")
    cc.set_defaults(func=cmd_covcheck)

    v = sub.add_parser("verify", help="AGENTS.md verification in one pass: unit, scenarios with coverage, "
                                      "diff vs HEAD (cached base runs), coverage gate")
    v.add_argument("scenarios", nargs="*", help="focused run on these scenarios (the coverage gate then fails)")
    v.add_argument("-j", "--jobs", type=int, default=None,
                   help=f"parallel scenario runs (default: logical {DEFAULT_JOBS['logical']}, real {DEFAULT_JOBS['real']})")
    v.add_argument("--unit-jobs", type=int, default=4)
    v.add_argument("--base", default="HEAD", help="diff base revision (default HEAD)")
    v.add_argument("--no-cache", action="store_true", help="no run cache: every base run afresh")
    v.add_argument("--no-warm", action="store_true", help="no background cache warm-up after a passing verify")
    v.add_argument("--warm-jobs", type=int, default=2)
    v.add_argument("--perturb", type=int, default=0, metavar="K",
                   help="logical clock: also run every scenario once per K content seeds (seeded "
                        "perturbation); a failure counts only when the base passes at that seed")
    add_clock(v)
    v.set_defaults(func=cmd_verify)

    rc = sub.add_parser("reloadcheck", help="hot reload: run scenarios with and without a typed reload after a "
                                            "step and diff what they end with (state, wire, defs, DBs)")
    rc.add_argument("scenarios", nargs="*", help="scenario names under e2e/scenarios/")
    rc.add_argument("--all", action="store_true")
    rc.add_argument("--at", type=int, default=None, metavar="N",
                    help="type reload after step N (default: the middle step of each scenario)")
    rc.add_argument("-j", "--jobs", type=int, default=2, help="scenarios checked in parallel (2 runs each)")
    rc.set_defaults(func=cmd_reloadcheck)

    pr = sub.add_parser("probe", help="runtime cost probe: forks, .tin READs, CPU, memory burst (task "
                                      "10-23-fh-runtime-cost; a tool, not a gate)")
    pr.add_argument("mode", choices=("workloads", "scenarios", "all"),
                    help="workloads: e2e/probe/workloads.tin on the real clock; scenarios: every scenario on "
                         "the logical clock; all: both")
    pr.add_argument("names", nargs="*", help="workload ids (W3 …) and / or scenario names (default: all)")
    pr.add_argument("--repeat", type=int, default=5, help="runs per workload (run 1 = cold; stats over 2..R)")
    pr.add_argument("-j", "--jobs", type=int, default=8, help="parallel scenario runs")
    pr.add_argument("--ref", default=None, help="measure the product code of a git revision (current e2e/)")
    pr.add_argument("--out", default=None, metavar="DIR/NAME", help="also write NAME.md / NAME.json there")
    pr.add_argument("--compare", default=None, metavar="PROBE_JSON", help="delta table against an earlier probe.json")
    pr.add_argument("--keep", action="store_true", help="keep the workload sandbox tree")
    pr.set_defaults(func=cmd_probe)

    ca = sub.add_parser("cache", help="run cache of tte diff / tte verify (git common dir, shared by worktrees)")
    ca_sub = ca.add_subparsers(dest="cache_cmd", required=True)
    cw = ca_sub.add_parser("warm", help="run scenarios until each cache entry holds its samples (logical 1, real 2)")
    cw.add_argument("scenarios", nargs="*", help="default: all")
    cw.add_argument("--ref", default=None, help="git revision (default: the working tree)")
    cw.add_argument("--coverage", action="store_true", help="coverage-mode entries (what tte verify uses)")
    cw.add_argument("-j", "--jobs", type=int, default=2)
    add_clock(cw)
    cr = ca_sub.add_parser("warm-rev", help="warm a commit's coverage entries in a throwaway worktree "
                                            "(what a fresh worktree from it looks up)")
    cr.add_argument("rev", nargs="?", default=None, help="default: origin/main")
    cr.add_argument("--detach", action="store_true", help="run niced in the background (log in <git common dir>/tte-warm/)")
    cr.add_argument("-j", "--jobs", type=int, default=2)
    cp = ca_sub.add_parser("prune", help="drop least recently used entries above the size cap")
    cp.add_argument("--max-gb", type=float, default=None, help="default: $TTE_CACHE_MAX_GB or 8")
    ca_sub.add_parser("stats", help="entries and size")
    ca.set_defaults(func=cmd_cache)

    c = sub.add_parser("clean", help="delete old run directories under .e2e-runs/")
    c.add_argument("--keep", type=int, default=None, help="keep the N newest run directories, delete the rest")
    c.add_argument("--older-than", type=float, default=None, metavar="DAYS",
                   help="delete run directories older than DAYS (keeps .keep, ids cited in .trellis/ or docs/, live)")
    c.add_argument("--sockets", action="store_true", help="also delete stale tte tmux socket files")
    c.add_argument("--quiet", action="store_true")
    c.set_defaults(func=cmd_clean)

    rp = sub.add_parser("reap", help="kill tte tmux servers whose tte process is gone (any worktree)")
    rp.add_argument("--dry-run", action="store_true", help="list them only")
    rp.set_defaults(func=cmd_reap)
    from .ext import adapter
    if adapter() is not None:  # private tree: the capture / MAP toolchain (absent in a public tree)
        adapter().register(sub)
    return p


def install_stop_handlers() -> None:
    """Ctrl-C, kill and a closed terminal kill this process's tmux servers before it exits (task
    10-21-test-friction design §4.1); pool threads then return at once instead of running on."""
    import atexit
    import signal
    from .procpool import stop_workers
    from .ttpp import stop_all

    def handler(sig, _frame):
        stop_all()
        stop_workers()
        if sig == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + sig)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handler)
    atexit.register(stop_all)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    install_stop_handlers()
    from .housekeep import on_start
    on_start(args.command)
    try:
        return args.func(args)
    except Exception as exc:  # harness error: exit 2, never 1 (= FAIL / changes / new failures)
        import traceback
        traceback.print_exc()
        print(f"tte {args.command}: error: {exc!r}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
