"""`tte probe`: runtime cost probe (task 10-23-fh-runtime-cost, design.md §1).

Two surfaces, one row format (JSONL, written by an interposer only when TTE_PROBE_LOG is set):

- scenarios: every scenario once on the logical clock with e2e/fakeclock/logicalclock.c logging
  (runner.run_scenario(probe=True)), never cached, no coverage. Counts are deterministic.
- workloads: one tt++ on the real clock running e2e/probe/workloads.tin with e2e/probe/costprobe.c
  injected (ttpp.run_ttpp(probe_dylib=…)); each workload body runs between two mark rows, R times.

Rows (`k`): child (n, via, cmd, real_us[, lt_us]), read (path[, lt_us]), mark (name, phase, run,
ru_self_us, ru_child_us, real_us), exit (ru_self_us, ru_child_us, maxrss). A tool, not a gate:
nothing here runs inside `verify` (prd E6); only counts are deterministic, timings are reported
as median / p90 over runs 2..R (run 1 = cold).
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

from .util import E2E_DIR, REPO_ROOT, RUNS_DIR, clean_terminal, new_run_id, read_text, write_json

C_SOURCE = E2E_DIR / "probe" / "costprobe.c"
WORKLOADS = "e2e/probe/workloads.tin"
CFLAGS = ["-dynamiclib", "-O2", "-Wall", "-Wextra"]
CLASSES = ("sqlite", "mkdir", "bash", "other")
WORKLOAD_TIMEOUT = 900.0  # real seconds for the whole workload process
DEFAULT_REPEAT = 5
POOL_KEEP_DEFAULT = "4096"  # the patched tt++ default (docs/e2e-testing.md, tt++ binary)


# ---------------------------------------------------------------- build

def build_dylib(out: Path | None = None, extra_flags: tuple[str, ...] = ()) -> Path:
    """Compile costprobe.c (next to the source unless `out`), rebuilt when the source is newer
    (the same rule as lclock.build_dylib; built under a unique name and renamed into place)."""
    lib = out or C_SOURCE.with_suffix(".dylib")
    if not lib.exists() or lib.stat().st_mtime < C_SOURCE.stat().st_mtime or extra_flags:
        tmp = lib.with_name(f".{lib.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            try:
                subprocess.run(["clang", *CFLAGS, *extra_flags, "-o", str(tmp), str(C_SOURCE)],
                               check=True, capture_output=True, text=True)
            except FileNotFoundError:
                raise RuntimeError("cost probe: clang not found") from None
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(f"cost probe: building {C_SOURCE.name} failed:\n{exc.stderr}") from None
            os.replace(tmp, lib)
        finally:
            tmp.unlink(missing_ok=True)
    return lib


# ---------------------------------------------------------------- rows

def read_rows(path: Path) -> list[dict]:
    """Rows of a probe log, file order. A command cut at 300 bytes may split a UTF-8 sequence:
    decoded with replacement. A torn last line (crash) is skipped."""
    rows = []
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return rows
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


_SQLITE = re.compile(r"\bsqlite3\b")
_MKDIR = re.compile(r"^\s*mkdir\b")
_BASH = re.compile(r"\bbash\s")


def classify(cmd: str) -> str:
    """Fork class of a child's command (design §1.4): sqlite / mkdir / bash / other."""
    if _SQLITE.search(cmd):
        return "sqlite"
    if _MKDIR.search(cmd):
        return "mkdir"
    if _BASH.search(cmd):
        return "bash"
    return "other"


def norm_path(path: str) -> str:
    """READ path relative to the tree: tt++ reads `./pkg/x.tin` with CWD = sandbox tree; an
    absolute path inside a run's tree keeps only the part after `/tree/`."""
    if "/tree/" in path:
        path = path.split("/tree/", 1)[1]
    while path.startswith("./"):
        path = path[2:]
    return path


def summarize(rows: list[dict]) -> dict:
    """Counts of a row list: forks per class, READs per file, Σ child real_us."""
    forks = {c: 0 for c in CLASSES}
    reads: dict[str, int] = {}
    child_us = 0
    for r in rows:
        if r.get("k") == "child":
            forks[classify(r.get("cmd", ""))] += 1
            child_us += int(r.get("real_us", 0))
        elif r.get("k") == "read":
            p = norm_path(r.get("path", ""))
            reads[p] = reads.get(p, 0) + 1
    return {"forks": forks, "fork_total": sum(forks.values()), "reads": dict(sorted(reads.items())),
            "read_total": sum(reads.values()), "child_real_us": child_us}


def spans(rows: list[dict]) -> tuple[dict[tuple[str, int], dict], dict[str, list[dict]]]:
    """Mark spans: (name, run) -> {rows between begin and end, ru / real deltas}, and the rows
    outside any span keyed by the span they follow ('after:<name>', 'boot' before the first)."""
    out: dict[tuple[str, int], dict] = {}
    loose: dict[str, list[dict]] = {}
    cur = None
    last = "boot"
    for r in rows:
        if r.get("k") == "mark":
            key = (r.get("name", "?"), int(r.get("run", -1)))
            if r.get("phase") == "begin":
                cur = {"begin": r, "rows": []}
                out[key] = cur
            elif r.get("phase") == "end" and cur is not None and key in out and out[key] is cur:
                b = cur["begin"]
                cur["ru_self_us"] = r["ru_self_us"] - b["ru_self_us"]
                cur["ru_child_us"] = r["ru_child_us"] - b["ru_child_us"]
                cur["real_us"] = r["real_us"] - b["real_us"]
                cur["closed"] = True
                cur = None
                last = f"after:{key[0]}"
            continue
        if r.get("k") not in ("child", "read"):
            continue
        if cur is not None:
            cur["rows"].append(r)
        else:
            loose.setdefault(last, []).append(r)
    return out, loose


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[i]


def stats(values: list[float]) -> dict:
    """median / p90 (nearest rank) of the steady runs."""
    if not values:
        return {"median": None, "p90": None, "n": 0}
    return {"median": statistics.median(values), "p90": _pct(values, 0.9), "n": len(values)}


# ---------------------------------------------------------------- tty lines

_PROBE_LINE = re.compile(r"^PROBE (\S+) run=(\d+)((?: \w+=-?\d+)*)\s*$")
_POST_LINE = re.compile(r"^PROBEPOST (\S+) run=(\d+)((?: \w+=-?\d+)*)\s*$")
_KV = re.compile(r"(\w+)=(-?\d+)")


def parse_tty(text: str) -> tuple[dict[tuple[str, int], dict], dict[tuple[str, int], dict], list[str]]:
    """`PROBE W run=r k=v…` (span line) and `PROBEPOST W run=r k=v…` (after the dispose wait)
    printed by workloads.tin; `PROBEERR …` lines are returned as errors."""
    main, post, errs = {}, {}, []
    for ln in clean_terminal(text).splitlines():
        ln = ln.strip()
        if m := _PROBE_LINE.match(ln):
            main[(m[1], int(m[2]))] = {k: int(v) for k, v in _KV.findall(m[3])}
        elif m := _POST_LINE.match(ln):
            post[(m[1], int(m[2]))] = {k: int(v) for k, v in _KV.findall(m[3])}
        elif ln.startswith("PROBEERR"):
            errs.append(ln)
    return main, post, errs


# ---------------------------------------------------------------- workloads

def _ttpp_build() -> str:
    try:
        from .ttbuild import build_id
        return build_id()[:16]
    except Exception as exc:  # informational only
        return f"? ({exc!r})"


def _rev(ref: str | None) -> tuple[str, bool]:
    from .util import run
    rev = run(["git", "-C", str(REPO_ROOT), "rev-parse", ref or "HEAD"]).stdout.strip()
    dirty = False
    if ref is None:
        dirty = bool(run(["git", "-C", str(REPO_ROOT), "status", "--porcelain", "--untracked-files=no"]).stdout.strip())
    return rev, dirty


def _params(names: list[str], repeat: int) -> str:
    return ("#NOP probe parameters (generated by tte probe workloads);\n"
            f"#VARIABLE {{PROBE[LIST]}} {{{';'.join(names)}}};\n"
            f"#VARIABLE {{PROBE[REPEAT]}} {{{repeat}}};\n")


def workload_result(rows: list[dict], tty: str, repeat: int) -> tuple[dict, list[str]]:
    """Per workload: cold run, every run, steady (runs 2..R) median / p90 and the counts."""
    sp, loose = spans(rows)
    main, post, errs = parse_tty(tty)
    names: list[str] = []
    for name, _run in sp:
        if name not in names and not name.startswith("_"):
            names.append(name)
    out = {}
    for name in names:
        runs = []
        for r in range(1, repeat + 1):
            s = sp.get((name, r))
            if s is None:
                continue
            if not s.get("closed"):
                errs.append(f"{name} run {r}: no end mark")
                continue
            entry = {"run": r, "ru_self_us": s["ru_self_us"], "ru_child_us": s["ru_child_us"],
                     "real_us": s["real_us"], **summarize(s["rows"]),
                     **{k: v for k, v in main.get((name, r), {}).items()},
                     **{f"post_{k}": v for k, v in post.get((name, r), {}).items()}}
            runs.append(entry)
        if not runs:
            continue
        steady = [x for x in runs if x["run"] >= 2] or runs
        counts = [(x["forks"], x["reads"]) for x in steady]
        res = {
            "cold": runs[0],
            "runs": runs,
            "cpu_self_us": stats([x["ru_self_us"] for x in steady]),
            "cpu_child_us": stats([x["ru_child_us"] for x in steady]),
            "wall_us": stats([x.get("wall_us", x["real_us"]) for x in steady]),
            "alloc_len_burst": stats([x["alloc_len"] - x["alloc_len0"] for x in steady
                                      if "alloc_len" in x and "alloc_len0" in x]),
            "alloc_size_burst": stats([x["alloc_size"] - x["alloc_size0"] for x in steady
                                       if "alloc_size" in x and "alloc_size0" in x]),
            "forks": steady[-1]["forks"],
            "fork_total": steady[-1]["fork_total"],
            "reads": steady[-1]["reads"],
            "read_total": steady[-1]["read_total"],
            "counts_vary": any(c != counts[0] for c in counts),
            "after": summarize(loose.get(f"after:{name}", [])),
        }
        out[name] = res
    return out, errs


def run_workloads(names: list[str], repeat: int = DEFAULT_REPEAT, ref: str | None = None,
                  keep: bool = False, run_dir: Path | None = None) -> dict:
    """One tt++ process (real clock, costprobe injected) running the selected workloads serially."""
    from . import sandbox as sbx
    from .ttpp import run_ttpp
    run_dir = run_dir or RUNS_DIR / new_run_id("probe-wl")
    run_dir.mkdir(parents=True, exist_ok=True)
    lib = build_dylib()
    sb = sbx.build(run_dir, ref)
    if not (sb.tree / WORKLOADS).exists():
        raise RuntimeError(f"{WORKLOADS} missing in the sandbox tree")
    (sb.tree / "e2e" / "probe" / "params.tin").write_text(_params(names, repeat), encoding="utf-8")
    log = run_dir / "probe.jsonl"
    log.unlink(missing_ok=True)
    tty = run_dir / "tty.log"
    sock = "tte-" + run_dir.name[-12:]
    res = run_ttpp(sb, WORKLOADS, tty, WORKLOAD_TIMEOUT, sock=sock,
                   env_extra={"TTE_PROBE_LOG": str(log)}, probe_dylib=lib)
    text = read_text(tty)
    (run_dir / "output.txt").write_text(clean_terminal(text), encoding="utf-8")
    rows = read_rows(log)
    wl, errs = workload_result(rows, text, repeat)
    if res.status != "EXITED":
        errs.append(f"tt++ {res.status} {res.detail}".strip())
    if "PROBE DONE" not in clean_terminal(text):
        errs.append("workloads did not finish (no PROBE DONE line)")
    missing = [n for n in names if n not in wl]
    if missing:
        errs.append(f"no span for: {', '.join(missing)}")
    if not keep:
        sbx.remove_tree(sb)
    exit_row = next((r for r in reversed(rows) if r.get("k") == "exit"), {})
    return {"run_dir": str(run_dir.relative_to(REPO_ROOT)), "repeat": repeat, "workloads": wl,
            "boot": summarize(spans(rows)[1].get("boot", [])), "exit": exit_row, "errors": errs}


def workload_names() -> list[str]:
    """W ids declared in workloads.tin (`#NOP {probe-workload W# …}` lines), file order."""
    text = (E2E_DIR / "probe" / "workloads.tin").read_text(encoding="utf-8")
    return re.findall(r"^#NOP \{probe-workload (W\d+[a-z]?)\b", text, re.M)


# ---------------------------------------------------------------- scenarios

def scenario_result(run_dir: Path, verdict: dict) -> dict:
    rows = read_rows(run_dir / "probe.jsonl")
    s = summarize(rows)
    exit_row = next((r for r in reversed(rows) if r.get("k") == "exit"), {})
    top = sorted(s["reads"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    return {"status": verdict.get("status"), "logical_s": verdict.get("logical_s"),
            "forks": s["forks"], "fork_total": s["fork_total"], "read_total": s["read_total"],
            "reads": s["reads"], "top_reads": dict(top), "child_real_us": s["child_real_us"],
            "ru_self_us": exit_row.get("ru_self_us"), "maxrss": exit_row.get("maxrss")}


def run_scenarios(names: list[str], jobs: int = 8, ref: str | None = None, root: Path | None = None) -> dict:
    """Every scenario once, logical clock, probe log on, no cache, no coverage."""
    from .procpool import run_scenario
    root = root or RUNS_DIR / new_run_id("probe-scn")
    root.mkdir(parents=True, exist_ok=True)

    def one(name: str) -> tuple[str, dict]:
        d = root / "scenarios" / name
        try:
            v = run_scenario(name, ref=ref, run_dir=d, clock="logical", probe=True)
        except Exception as exc:  # one harness failure: flagged, the others still run
            v = {"status": "ERROR", "errors": [repr(exc)]}
        return name, scenario_result(d, v)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        results = dict(pool.map(one, names))
    return dict(sorted(results.items()))


def scenario_totals(scn: dict) -> dict:
    ok = {n: v for n, v in scn.items() if v.get("status") == "PASS"}
    tot = {c: sum(v["forks"][c] for v in ok.values()) for c in CLASSES}
    return {"scenarios": len(scn), "pass": len(ok), "forks": tot, "fork_total": sum(tot.values()),
            "read_total": sum(v["read_total"] for v in ok.values()),
            "child_real_ms": round(sum(v["child_real_us"] for v in ok.values()) / 1000, 1),
            "non_pass": sorted(n for n, v in scn.items() if v.get("status") != "PASS")}


# ---------------------------------------------------------------- report

def counts_only(data: dict) -> dict:
    """The deterministic part of a probe.json (for the 'identical counts' check)."""
    out: dict = {"scenarios": {}, "workloads": {}}
    for n, v in data.get("scenarios", {}).items():
        out["scenarios"][n] = {"status": v["status"], "forks": v["forks"], "reads": v["reads"]}
    for n, v in data.get("workloads", {}).items():
        out["workloads"][n] = {"forks": v["forks"], "reads": v["reads"], "counts_vary": v["counts_vary"]}
    return out


def _fmt(v, scale: float = 1.0) -> str:
    if v is None:
        return "—"
    if isinstance(v, float) or scale != 1.0:
        return f"{v / scale:,.0f}"
    return f"{v:,}"


def _forks_str(f: dict) -> str:
    return " / ".join(str(f.get(c, 0)) for c in CLASSES)


def render_md(data: dict) -> str:
    lines = [f"# Runtime cost probe `{data.get('id', '')}`", "",
             f"- rev `{data['rev']}`{' +dirty' if data.get('dirty') else ''}"
             f"{' (ref ' + data['ref'] + ')' if data.get('ref') else ''}; tt++ build `{data['ttpp_build']}`; "
             f"TTE_POOL_KEEP `{data['pool_keep']}`; {data['os']}",
             f"- forks are sqlite / mkdir / bash / other; CPU is getrusage self (µs); burst = ALLOC LEN / "
             "ALLOC SIZE after minus before the span, same pulse; timings median / p90 over runs 2..R", ""]
    if data.get("load"):
        lines += [f"- load average at start: {data['load']}; concurrent tt++: {data.get('ttpp_running', '?')}", ""]
    wl = data.get("workloads") or {}
    if wl:
        lines += ["## Workloads", "",
                  "| W | CPU self med | p90 | CPU child med | wall med | forks | READ | ALLOC LEN burst | ALLOC SIZE burst | cold CPU | note |",
                  "|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|"]
        for n, v in wl.items():
            note = []
            if v["counts_vary"]:
                note.append("counts vary")
            if v["after"]["fork_total"] or v["after"]["read_total"]:
                note.append(f"after span: {v['after']['fork_total']} forks {v['after']['read_total']} READ")
            extra = {k: x for k, x in v["runs"][-1].items() if k.startswith("x_")}
            note += [f"{k[2:]}={x}" for k, x in extra.items()]
            lines.append(f"| {n} | {_fmt(v['cpu_self_us']['median'])} | {_fmt(v['cpu_self_us']['p90'])} | "
                         f"{_fmt(v['cpu_child_us']['median'])} | {_fmt(v['wall_us']['median'])} | "
                         f"{_forks_str(v['forks'])} | {v['read_total']} | {_fmt(v['alloc_len_burst']['median'])} | "
                         f"{_fmt(v['alloc_size_burst']['median'])} | {_fmt(v['cold']['ru_self_us'])} | "
                         f"{'; '.join(note)} |")
        lines.append("")
        lines += ["READs per workload (steady run):", ""]
        for n, v in wl.items():
            if v["reads"]:
                lines.append(f"- {n}: " + ", ".join(f"`{p}` {c}" for p, c in v["reads"].items()))
        lines.append("")
    scn = data.get("scenarios") or {}
    if scn:
        t = data["totals"]
        lines += ["## Scenarios", "",
                  f"Totals over {t['pass']} PASS of {t['scenarios']}: forks {_forks_str(t['forks'])} "
                  f"(Σ {t['fork_total']}), `.tin` READ {t['read_total']}, Σ child real {t['child_real_ms']} ms"
                  + (f"; not PASS (not counted): {', '.join(t['non_pass'])}" if t['non_pass'] else ""), "",
                  "| scenario | status | forks | Σ | READ | child ms | top READs |",
                  "|---|---|---|---:|---:|---:|---|"]
        for n, v in sorted(scn.items(), key=lambda kv: (-kv[1]["fork_total"], kv[0])):
            top = ", ".join(f"{p.split('/')[-1]} {c}" for p, c in v["top_reads"].items())
            lines.append(f"| {n} | {v['status']} | {_forks_str(v['forks'])} | {v['fork_total']} | "
                         f"{v['read_total']} | {v['child_real_us'] / 1000:,.1f} | {top} |")
        lines.append("")
    if data.get("errors"):
        lines += ["## Errors", ""] + [f"- {e}" for e in data["errors"]] + [""]
    return "\n".join(lines)


def _delta(old, new) -> str:
    if old is None or new is None:
        return "—"
    d = new - old
    pct = f" ({d / old * 100:+.1f}%)" if old else ""
    return f"{d:+,.0f}{pct}"


def compare(old: dict, new: dict) -> tuple[str, list[str]]:
    """Delta table (abs and %) per workload metric and per scenario count; flags count increases."""
    flags: list[str] = []
    lines = [f"# Probe compare: `{old.get('id', '?')}` (rev {old.get('rev', '?')[:10]}) → "
             f"`{new.get('id', '?')}` (rev {new.get('rev', '?')[:10]}{' +dirty' if new.get('dirty') else ''})", ""]
    ow, nw = old.get("workloads") or {}, new.get("workloads") or {}
    if ow and nw:
        lines += ["## Workloads", "",
                  "| W | CPU self med old → new | Δ | forks old → new | READ old → new | ALLOC LEN burst old → new | Δ |",
                  "|---|---|---|---|---|---|---|"]
        for n in [*ow, *[x for x in nw if x not in ow]]:
            o, w = ow.get(n), nw.get(n)
            if o is None or w is None:
                lines.append(f"| {n} | {'absent' if o is None else 'present'} → {'absent' if w is None else 'present'} | | | | | |")
                continue
            oc, nc = o["cpu_self_us"]["median"], w["cpu_self_us"]["median"]
            ob, nb = o["alloc_len_burst"]["median"], w["alloc_len_burst"]["median"]
            lines.append(f"| {n} | {_fmt(oc)} → {_fmt(nc)} | {_delta(oc, nc)} | {_forks_str(o['forks'])} → "
                         f"{_forks_str(w['forks'])} | {o['read_total']} → {w['read_total']} | {_fmt(ob)} → {_fmt(nb)} | "
                         f"{_delta(ob, nb)} |")
            for c in CLASSES:
                if w["forks"][c] > o["forks"][c]:
                    flags.append(f"workload {n}: {c} forks {o['forks'][c]} → {w['forks'][c]}")
            if w["read_total"] > o["read_total"]:
                flags.append(f"workload {n}: READ {o['read_total']} → {w['read_total']}")
        lines.append("")
    os_, ns = old.get("scenarios") or {}, new.get("scenarios") or {}
    if os_ and ns:
        lines += ["## Scenarios (changed counts only)", "",
                  "| scenario | status | sqlite | mkdir | bash | other | READ |", "|---|---|---|---|---|---|---|"]
        for n in sorted(set(os_) | set(ns)):
            o, w = os_.get(n), ns.get(n)
            if o is None or w is None:
                lines.append(f"| {n} | {'new' if o is None else 'removed'} | | | | | |")
                continue
            if o["forks"] == w["forks"] and o["read_total"] == w["read_total"] and o["status"] == w["status"]:
                continue
            cells = [f"{o['forks'][c]} → {w['forks'][c]}" if o["forks"][c] != w["forks"][c] else str(w["forks"][c])
                     for c in CLASSES]
            rd = f"{o['read_total']} → {w['read_total']}" if o["read_total"] != w["read_total"] else str(w["read_total"])
            lines.append(f"| {n} | {o['status']} → {w['status']} | {' | '.join(cells)} | {rd} |")
            if o["status"] == "PASS" and w["status"] == "PASS":
                for c in CLASSES:
                    if w["forks"][c] > o["forks"][c]:
                        flags.append(f"scenario {n}: {c} forks {o['forks'][c]} → {w['forks'][c]}")
                if w["read_total"] > o["read_total"]:
                    flags.append(f"scenario {n}: READ {o['read_total']} → {w['read_total']}")
        ot, nt = old.get("totals") or {}, new.get("totals") or {}
        if ot and nt:
            lines += ["", f"Totals: forks {_forks_str(ot['forks'])} → {_forks_str(nt['forks'])}; READ "
                          f"{ot['read_total']} → {nt['read_total']}; child ms {ot['child_real_ms']} → {nt['child_real_ms']}"]
        lines.append("")
    lines += ["## Count increases", ""] + ([f"- {f}" for f in flags] or ["- none"]) + [""]
    return "\n".join(lines), flags


def _loadavg() -> str:
    try:
        return " ".join(f"{x:.2f}" for x in os.getloadavg())
    except OSError:
        return "?"


def _ttpp_running() -> int:
    out = subprocess.run(["pgrep", "-f", r"tt\+\+"], capture_output=True, text=True).stdout
    return len([x for x in out.split() if x.strip()])


def run_probe(mode: str, names: list[str], repeat: int, jobs: int, out: str | None, compare_to: str | None,
              ref: str | None = None, keep: bool = False) -> int:
    if platform.system() != "Darwin":
        print("tte probe: macOS only (DYLD interposers, like the logical clock)", file=sys.stderr)
        return 2
    if shutil.which("clang") is None:
        print("tte probe: clang not found", file=sys.stderr)
        return 2
    pid = new_run_id("probe")
    root = RUNS_DIR / pid
    root.mkdir(parents=True)
    rev, dirty = _rev(ref)
    data: dict = {"id": pid, "rev": rev, "dirty": dirty, "ref": ref, "ttpp_build": _ttpp_build(),
                  "pool_keep": os.environ.get("TTE_POOL_KEEP", POOL_KEEP_DEFAULT),
                  "os": f"{platform.system()} {platform.release()} {platform.machine()}", "mode": mode,
                  "load": _loadavg(), "ttpp_running": _ttpp_running(), "errors": []}
    t0 = time.monotonic()
    if mode in ("workloads", "all"):
        wnames = [n for n in names if re.fullmatch(r"W\d+[a-z]?", n)] or workload_names()
        res = run_workloads(wnames, repeat, ref=ref, keep=keep, run_dir=root / "workloads")
        data["workloads"] = res["workloads"]
        data["workload_run"] = res["run_dir"]
        data["boot"] = res["boot"]
        data["workload_exit"] = res["exit"]
        data["errors"] += res["errors"]
    if mode in ("scenarios", "all"):
        from .scenario import discover
        snames = [n for n in names if not re.fullmatch(r"W\d+[a-z]?", n)] or discover()
        scn = run_scenarios(snames, jobs, ref=ref, root=root)
        data["scenarios"] = scn
        data["totals"] = scenario_totals(scn)
    data["duration_s"] = round(time.monotonic() - t0, 1)
    write_json(root / "probe.json", data)
    md = render_md(data)
    (root / "probe.md").write_text(md + "\n", encoding="utf-8")
    code = 1 if data["errors"] else 0
    if out:
        o = Path(out)
        if not o.is_absolute():
            o = Path.cwd() / o
        o.parent.mkdir(parents=True, exist_ok=True)
        write_json(o.with_suffix(".json"), data)
        o.with_suffix(".md").write_text(md + "\n", encoding="utf-8")
    if compare_to:
        old = json.loads(Path(compare_to).read_text(encoding="utf-8"))
        cmd, flags = compare(old, data)
        (root / "compare.md").write_text(cmd + "\n", encoding="utf-8")
        if out:
            Path(o.parent / f"{o.name}-compare.md").write_text(cmd + "\n", encoding="utf-8")
        print(f"compare: {len(flags)} count increase(s); {(root / 'compare.md').relative_to(REPO_ROOT)}")
    for e in data["errors"]:
        print(f"probe error: {e}")
    print(f"probe: {(root / 'probe.md').relative_to(REPO_ROOT)} ({data['duration_s']} s)")
    return code
