"""`tte reloadcheck`: does a hot reload (pkg/pkg_reload.tin, docs/hot-reload.md) change what a scenario ends with?

Each scenario runs twice on the logical clock. Both runs get the same marker line from the fake MUD after step
`--at` (default: the middle step), so the server text is identical. In the candidate run an operator action in the
setup types `reload` when the marker arrives; in the base run the same action does nothing. The two runs are then
compared like `tte diff` (diff.load_facets / compare): final variables, wire commands, verdict and asserts,
definitions, external calls and the two DBs. tty, session log and changed files are left out: the reload's own log
lines are expected there. IGNORE lists the paths a reload changes by design (the engine's holders, the typed line);
the optional e2e/reloadcheck.ignore lists known, explained differences of this tree.

A difference is either a state path that a reload loses or resets (a `state_init` is missing: lint R025's net for
what static analysis cannot see) or a declared change. The candidate must log `[reload] done`; its
`[reload] dropped root` and `[reload] exit` lines are reported too. Exit 1 on any difference or a reload that did
not finish, 0 when every scenario ends the same.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .scenario import Chunk, Scenario

MARK = "TTE_RELOAD_MARK"
# The engine's own holders and event; the operator's typed line; a buffer line count (the reload's own lines add to it);
# the event journal's mkdir cache (the reload's own journal row, task 12-10-hot-reload-deploy-hook, may be a session's
# first row).
IGNORE = ["Reload", "ReloadState", "ReloadSnap", "ReloadFresh", "Events[RELOAD]", "Events[INPUT][TYPED]", "KillLines[WM]",
          "EventLog[MADE]"]
GATED = ("verdict", "state", "commands", "unmatched", "defs", "external_calls", "state_db", "monitor_db")
SETUP = """
#NOP {tte reloadcheck (e2e/ttekit/reloadcheck.py): the marker line arrives in both runs, and both type a line (typed};
#NOP {input has its own effects: Events[INPUT], the UI, the command history); the candidate types reload, the base an};
#NOP {alias that does nothing.};
#VARIABLE {Config[RELOAD_ENABLED]} {1};
#ALIAS {tte_reload_nop} {#NOP {%%0}};
#ACTION {^%s$} {#SYSTEM {sh tests/lib/type_keys.sh line %s}};
"""


KNOWN = "e2e/reloadcheck.ignore"  # optional: known, explained differences (one state key path prefix per line, # comments)


def known() -> tuple[list[str], set[str], dict[str, list[str]]]:
    """(state path prefixes, skipped scenarios, per-scenario path prefixes) of e2e/reloadcheck.ignore: a plain line
    is a path for every scenario, `skip <scenario>` skips one, `in <scenario> <path>` ignores a path in one."""
    from .util import REPO_ROOT, read_text
    paths, skip, scoped = [], set(), {}
    for ln in read_text(REPO_ROOT / KNOWN).splitlines():
        ln = ln.split("#", 1)[0].strip()
        if ln.startswith("skip "):
            skip.add(ln.split()[1])
        elif ln.startswith("in "):
            _, name, path = ln.split(None, 2)
            scoped.setdefault(name, []).append(path)
        elif ln:
            paths.append(ln)
    return paths, skip, scoped


def default_at(sc: Scenario) -> int:
    return max(1, len(sc.steps) // 2)


def arm(sc: Scenario, at: int, inject: bool) -> None:
    """Called by runner.run_scenario on the loaded scenario (in the worker process)."""
    if not 1 <= at <= len(sc.steps):
        raise ValueError(f"reloadcheck: step {at} out of range 1..{len(sc.steps)} ({sc.name})")
    sc.steps[at - 1].send.append(Chunk(MARK + "\n", delay=0.5))
    sc.setup = _once(sc.setup) + SETUP % (MARK, "reload" if inject else "tte_reload_nop")


def _once(setup: str) -> str:
    """The replay re-reads the setup (class tte_setup is in the registry like any module), as it re-reads an entry
    file: configuration there (a spec selection, variables) must run again. An operator command standing in for a
    person at the console (ui_on: the bot itself turns the UI on from Config[UI], not on a replay) must not: wrap
    those top-level lines in @ReloadActive{}, in both runs."""
    out, depth = [], 0
    for line in setup.split("\n"):
        bare = line.strip()
        if depth == 0 and OPERATOR.match(bare):
            line = "#IF {!@ReloadActive{}} {%s};" % bare[:-1]
        depth += line.count("{") - line.count("}")
        out.append(line)
    return "\n".join(out)


# Scenario-owned variables (TteX, TkX, tk_x): the setup sets them, and the replay re-reads the setup (class tte_setup
# is in the registry like any module), so they restart there; the bot's own roots are compared in full.
OPERATOR = re.compile(r"^(?:ui_on|ui_off|ui_toggle);$")
CLOCK = re.compile(r"\b\d\d:\d\d:\d\d\b")
ALERT_HASH_KEY = re.compile(r"^(?P<prefix>(?:[^:]+:)?Ui\[ALERT_C\]\[[^\]]+\])\[h\]\Z")
ALERT_HASH_VAL = re.compile(r"^(?:[0-9]+|<EPOCH(?:_MS|_US)?>|<PORT>)\Z")
SCENARIO_ROOT = re.compile(r"^(?:Tte|Tk|tk_)")


def _normalize_state(state: dict) -> dict:
    """Normalize wall-clock values across the two runs (which start at different wall seconds):
    - drawn clocks (`HH:MM:SS`, e.g. UI status bar and alert text);
    - `Ui[ALERT_C][<n>][h]` (pkg/pkg_ui.tin `@UiAlertText` `%H` cache hash of the timestamped alert line),
      only when its value is a hash token and its sibling `Ui[ALERT_C][<n>][t]` carries a wall-clock time,
      so real alert text diffs (`[t]` / `Ui[ALERTS]`) and hash corruption or loss are still reported."""
    out = {}
    for k, v in state.items():
        if not isinstance(v, str):
            out[k] = v
            continue
        m = ALERT_HASH_KEY.match(k)
        if m and ALERT_HASH_VAL.match(v):
            sib = state.get(f"{m.group('prefix')}[t]")
            if isinstance(sib, str) and (CLOCK.search(sib) or "<TIME>" in sib):
                out[k] = "<CLOCK_HASH>"
                continue
        out[k] = CLOCK.sub("HH:MM:SS", v)
    return out


def _scenario_roots(run_dir: Path) -> set[str]:
    import json
    try:
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {k for ses in state.values() if isinstance(ses, dict) for k in ses if SCENARIO_ROOT.match(k)}


def _reload_last(run_dir: Path) -> dict[str, dict]:
    """Reload[LAST] per session of a run's state dump: the evidence that a session reloaded. The session log can miss
    the `[reload] done` line (a reconnect reopens it)."""
    try:
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for ses, roots in state.items():
        rl = roots.get("Reload") if isinstance(roots, dict) else None
        last = rl.get("LAST") if isinstance(rl, dict) else None
        if isinstance(last, dict):
            out[ses] = last
    return out


def _dropped(last: dict[str, dict]) -> list[str]:
    """The roots Reload[LAST][dropped] names in any session (a #LIST: '' when empty)."""
    out = set()
    for v in last.values():
        d = v.get("dropped") or {}
        out.update(d.values() if isinstance(d, dict) else [str(d)])
    return sorted(out)


def _reload_lines(run_dir: Path) -> list[str]:
    from .util import read_text
    return [ln for ln in read_text(run_dir / "session.log").splitlines() if "[reload]" in ln]


def check(names: list[str], at: int | None, jobs: int, root: Path) -> int:
    from concurrent.futures import ThreadPoolExecutor
    from .diff import compare, load_facets
    from .procpool import run_scenario
    from .scenario import load

    known_paths, skipped, scoped = known()
    ignore_all = IGNORE + known_paths
    for name in sorted(set(names) & skipped):
        print(f"{name}: skipped ({KNOWN})")
    names = [n for n in names if n not in skipped]
    plan = []
    for name in names:
        sc = load(name)
        plan.append((name, at or default_at(sc), sc.ignore))

    def one(item):
        name, step, _ = item
        out = {}
        for kind, inject in (("base", False), ("reload", True)):
            try:
                out[kind] = run_scenario(name, clock="logical", run_dir=root / f"{name}-{kind}",
                                         reload_at=step, reload_inject=inject)
            except Exception as exc:  # one scenario's harness failure: reported, the others still run
                out[kind] = {"status": "ERROR", "errors": [repr(exc)]}
        return out

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        runs = list(pool.map(one, plan))

    failed = 0
    md = ["# tte reloadcheck", ""]
    report = {}
    for (name, step, ignore), out in zip(plan, runs):
        entry: dict = {"at": step, "base": out["base"].get("status"), "reload": out["reload"].get("status")}
        lines = []
        if "ERROR" in (entry["base"], entry["reload"]):
            entry["error"] = out["base"].get("errors", []) + out["reload"].get("errors", [])
        else:
            bdir, cdir = root / f"{name}-base", root / f"{name}-reload"
            own = _scenario_roots(bdir) | _scenario_roots(cdir)
            ign = ignore + ignore_all + scoped.get(name, []) + sorted(own)
            base = load_facets(bdir, ign)
            cand = load_facets(cdir, ign)
            for facets in (base, cand):
                facets["defs"] = {k: v for k, v in facets["defs"].items() if MARK not in k}
                # The two runs start at different wall times: drawn clocks and their derived alert hashes are not changes.
                facets["state"] = _normalize_state(facets["state"])
            res = compare(base, base, cand)
            entry["changes"] = {f: res[f]["changes"] for f in GATED if res[f]["changes"]}
            lines = _reload_lines(cdir)
            entry["reload_log"] = lines
            entry["reload_last"] = _reload_last(cdir)
        last = entry.get("reload_last", {})
        done = any("[reload] done" in ln for ln in lines) or bool(last)
        dropped = _dropped(last)
        entry["dropped"] = dropped
        ok = "error" not in entry and done and not entry.get("changes") and not dropped \
            and not any("dropped root" in ln or "[reload] exit" in ln for ln in lines)
        failed += not ok
        report[name] = entry
        md.append(f"## {name} (reload after step {step}): {'SAME' if ok else 'DIFFERS'}")
        md.append(f"- runs: base {entry['base']}, reload {entry['reload']}")
        if not done and "error" not in entry:
            md.append("- the reload did not finish (no `[reload] done` line, no Reload[LAST] in the state dump)")
        if dropped:
            md.append(f"- dropped roots (Reload[LAST][dropped]): {', '.join(dropped)}")
        for ln in lines:
            if "done" not in ln:
                md.append(f"- log: `{ln.strip()[:200]}`")
        for err in entry.get("error", []):
            md.append(f"- error: {err}")
        for facet, ch in entry.get("changes", {}).items():
            md.append(f"- {facet}:")
            if isinstance(ch, dict) and facet not in ("state_db", "monitor_db"):
                for k, v in list(ch.items())[:60]:
                    md.append(f"  - `{k}`: base `{str(v['base'])[:120]}` → reload `{str(v['candidate'])[:120]}`")
                if len(ch) > 60:
                    md.append(f"  - … {len(ch) - 60} more")
            else:
                md.append(f"  - `{json.dumps(ch, ensure_ascii=False)[:600]}`")
        md.append("")
    (root / "reloadcheck.md").write_text("\n".join(md), encoding="utf-8")
    (root / "reloadcheck.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    for name in names:
        e = report[name]
        n = sum(len(v) for v in e.get("changes", {}).values() if isinstance(v, (dict, list)))
        print(f"{name}: base {e['base']}, reload {e['reload']}, {n} change(s), "
              f"{len(e.get('dropped', []))} dropped root(s)")
    print(f"--- {len(names) - failed} same, {failed} differ; report: {root / 'reloadcheck.md'}")
    return 1 if failed else 0
