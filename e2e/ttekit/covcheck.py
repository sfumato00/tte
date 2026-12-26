"""`tte covcheck [--base REV]`: predict the coverage total of the working tree in seconds, before
`tte verify` (task 12-13-coverage-floor-precheck R3; docs/e2e-testing.md "Coverage pre-check").

Baseline: the run cache's coverage entries (logical clock) of REV (default HEAD), keyed exactly as a
verify of a tree equal to REV or `tte cache warm-rev REV` stores them: REV's bot files and REV's own
`e2e/` files (`runcache.Keyer` hashes the working tree's `e2e/`, which a change that adds `covers`
claims has already moved). From each scenario's cached run it reads what fired (`cov.log` against
`cov_map.json`) and which asserts passed (`verdict.json`); it never parses the state dumps.

Prediction: the working tree's inventory and `covers` claims applied to those fire sets.
Upper-bound assumptions (nothing runs): a definition added since REV fires in every scenario, every
assert of a scenario whose assert count changed since REV passes, a scenario added since REV fires everything it claims. A code change
that stops or starts an existing definition firing is not predicted. `#n` suffixes renumber when a
same-named definition is inserted before others in one file: such a shift shows as added + removed.

Exit 0: predicted total >= e2e/coverage-floor; 1: below (or the exemption file does not fit the
working tree); 2: no complete baseline (run `e2e/tte cache warm-rev REV`).
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import coverage as C
from . import inventory as inv
from . import runcache
from .util import REPO_ROOT, read_text

CLOCK = "logical"  # verify's default clock; the coverage entries of the two clocks never mix
SCEN_PREFIX = "e2e/scenarios/"


class BaselineError(Exception):
    pass


# ---------------------------------------------------------------- prediction (pure)

def _matcher(records: list[dict]):
    """claim -> frozenset[id], `coverage.claim_matches` semantics, with records indexed by (kind, file)."""
    match = C.claim_matcher(records)
    return lambda claim: frozenset(match(claim))


def covered_ids(records: list[dict], scenarios: dict[str, dict], assume_fired: set[str] = frozenset()) -> set[str]:
    """IDs that some PASS assert claims and that fired in its scenario.

    `scenarios`: name -> {"fired": set of IDs or None (= everything fires), "ok": [bool per assert],
    "covers": [[claim, ...] per assert]}; an assert beyond `ok` counts as passing."""
    match = _matcher(records)
    out: set[str] = set()
    for s in scenarios.values():
        fired = s["fired"]
        for idx, claims in enumerate(s["covers"]):
            if not claims or (idx < len(s["ok"]) and not s["ok"][idx]):
                continue
            ids = set().union(*(match(c) for c in claims))
            out |= ids if fired is None else ids & (fired | assume_fired)
    return out


def predict(base: dict, now_records: list[dict], now_scenarios: dict[str, dict], now_exempt: set[str],
            changed_files: set[str]) -> dict:
    """`base`: {"records", "scenarios" (as `covered_ids`, with fire sets), "exempt"} of the base
    revision; `now_scenarios`: name -> {"covers"} of the working tree. Returns the report dict."""
    base_ids = [r["id"] for r in base["records"]]
    base_set = set(base_ids)
    base_cov = covered_ids(base["records"], base["scenarios"]) - base["exempt"]
    base_den = len(base_ids) - len(base["exempt"])

    now_ids = [r["id"] for r in now_records]
    now_set = set(now_ids)
    added = sorted(now_set - base_set)
    removed = sorted(base_set - now_set)
    new_scen = sorted(n for n in now_scenarios if n not in base["scenarios"])
    scen = {}
    for name, s in now_scenarios.items():
        b = base["scenarios"].get(name)
        # asserts pair with the base results by position: only while their number is unchanged (an
        # assert inserted mid-scenario would shift a FAIL onto another one); else all pass (upper bound)
        ok = b["ok"] if b is not None and len(b["ok"]) == len(s["covers"]) else []
        scen[name] = {"covers": s["covers"], "fired": None if b is None else b["fired"], "ok": ok}
    covered = covered_ids(now_records, scen, assume_fired=set(added)) - now_exempt
    den = len(now_ids) - len(now_exempt)
    match = _matcher(now_records)
    claimed = set()
    for s in now_scenarios.values():
        for claims in s["covers"]:
            for c in claims or []:
                claimed |= match(c)
    fired_any = set().union(*(s["fired"] for s in base["scenarios"].values())) if base["scenarios"] else set()
    cheap = sorted(i for i in (fired_any & now_set) - covered - now_exempt if i.split("|", 2)[1] in changed_files)
    return {
        "base_numerator": len(base_cov), "base_denominator": base_den, "base_pct": C._pct(len(base_cov), base_den),
        "numerator": len(covered), "denominator": den, "pct": C._pct(len(covered), den),
        "added": added, "added_unclaimed": [i for i in added if i not in claimed and i not in now_exempt],
        "removed": removed, "removed_covered": [i for i in removed if i in base_cov],
        "new_scenarios": new_scen, "fired_unattributed_changed": cheap,
    }


# ---------------------------------------------------------------- baseline (run cache)

def _git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO_ROOT), *args], check=True, capture_output=True).stdout


def rev_e2e_files(rev: str) -> list[tuple[str, str, str]]:
    """(path, mode, blob sha) of `rev`'s `e2e/` files that a run reads: `runcache.all_e2e_files` of a
    checkout of `rev` (same filters; git's blob sha is `runcache._blob_sha`)."""
    from .sandbox import is_excluded
    out = []
    for rec in _git("ls-tree", "-r", "-z", rev, "e2e/").split(b"\0"):
        if not rec:
            continue
        meta, path = rec.split(b"\t", 1)
        mode, kind, sha = meta.decode().split()
        rel = path.decode("utf-8", "surrogateescape")
        if kind == "blob" and not is_excluded(rel) and not runcache.is_non_input(rel):
            out.append((rel, mode, sha))
    return sorted(out)


def rev_scenarios(e2e: list[tuple[str, str, str]]) -> list[str]:
    """Scenario names (`scenario.discover` of a checkout) in a `rev_e2e_files` list."""
    return sorted(p[len(SCEN_PREFIX):-len("/scenario.toml")] for p, _m, _s in e2e
                  if p.startswith(SCEN_PREFIX) and p.endswith("/scenario.toml") and p.count("/") == 3)


def _exempt_of(rev: str, ids: set[str]) -> set[str]:
    try:
        text = _git("show", f"{rev}:{C.EXEMPT_REL}").decode("utf-8")
    except subprocess.CalledProcessError:
        return set()
    return {cols[0] for raw in text.splitlines() if raw.strip() and not raw.startswith("#")
            and (cols := raw.split("\t"))[0] in ids}


def load_baseline(rev: str) -> dict:
    """The `predict` base of `rev` from the run cache; BaselineError names what is missing."""
    e2e = rev_e2e_files(rev)
    names = rev_scenarios(e2e)
    env, bot = runcache.env_digest(), runcache.bot_digest(rev)
    records, scenarios, missing = None, {}, []
    for name in names:
        key = runcache._key("coverage", CLOCK, env, bot, name, runcache._digest(runcache.e2e_files(name, e2e)))
        hit = runcache.get(key, 1)
        if hit is None:
            missing.append(name)
            continue
        d = hit[0]
        if records is None:  # one source tree: every run's map holds the same definitions
            records = json.loads(read_text(d / C.MAP_FILE))["definitions"]
        fires = {int(x) for x in set(read_text(d / C.LOG_FILE).split()) if x.isdigit()}  # C.read_fires, faster
        meta = json.loads(read_text(d / C.META_FILE))
        verdict = json.loads(read_text(d / "verdict.json"))
        ok = [bool(a.get("ok")) for a in verdict.get("asserts", [])]
        if len(ok) != len(meta["covers"]) or any(i >= len(records) for i in fires):
            raise BaselineError(f"{name}: cached run {d} does not fit its coverage map")
        scenarios[name] = {"fired": {records[i]["id"] for i in fires}, "ok": ok, "covers": meta["covers"]}
    if missing or records is None:
        raise BaselineError(f"no cached coverage run of {rev} for {len(missing)}/{len(names)} scenario(s)"
                            f" ({', '.join(missing[:5])}{', ...' if len(missing) > 5 else ''})")
    return {"records": records, "scenarios": scenarios,
            "exempt": _exempt_of(rev, {r["id"] for r in records})}


# ---------------------------------------------------------------- working tree

def changed_files(rev: str) -> set[str]:
    tracked = _git("diff", "--name-only", "-z", rev).split(b"\0")
    untracked = _git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
    return {p.decode("utf-8", "surrogateescape") for p in tracked + untracked if p}


def now_scenarios() -> dict[str, dict]:
    from .scenario import discover, load
    return {n: {"covers": [a.get("covers") or [] for a in load(n).asserts]} for n in discover()}


def _lines(title: str, ids: list[str], limit: int = 40) -> list[str]:
    if not ids:
        return []
    out = [f"{title} ({len(ids)}):"] + [f"  {i}" for i in ids[:limit]]
    return out + ([f"  ... {len(ids) - limit} more"] if len(ids) > limit else [])


def run_covcheck(base: str = "HEAD") -> int:
    from .verify import FLOOR_FILE
    t0 = time.monotonic()
    rev = _git("rev-parse", "--verify", f"{base}^{{commit}}").decode().strip()
    try:
        floor = float(read_text(FLOOR_FILE).strip())
    except ValueError:
        print(f"tte covcheck: {FLOOR_FILE.relative_to(REPO_ROOT)} missing or not a number")
        return 2
    try:
        b = load_baseline(rev)
    except BaselineError as exc:
        print(f"tte covcheck: {exc}\n  fill it: e2e/tte cache warm-rev {base}   (or run tte verify on a tree equal "
              f"to {base})")
        return 2
    now_records = [e.record() for e in inv.inventory(REPO_ROOT)]
    try:
        exempt = {r["id"] for r in C.load_exempt(REPO_ROOT / C.EXEMPT_REL, {r["id"] for r in now_records})}
    except C.CoverageError as exc:
        print(f"tte covcheck: {exc}")
        return 1
    r = predict(b, now_records, now_scenarios(), exempt, changed_files(rev))
    ok = r["pct"] >= floor
    print(f"tte covcheck vs {base} ({rev[:10]}), {time.monotonic() - t0:.1f} s, no tt++ run")
    print(f"- {base}: {r['base_numerator']}/{r['base_denominator']} = {r['base_pct']}%")
    print(f"- working tree, predicted (upper bound): {r['numerator']}/{r['denominator']} = {r['pct']}% "
          f"vs floor {floor}% -> {'PASS' if ok else 'BELOW THE FLOOR'}")
    print(f"- definitions: {len(r['added'])} added, {len(r['removed'])} removed "
          f"({len(r['removed_covered'])} of them covered on {base})")
    for line in (_lines("Added, claimed by no `covers` (each lowers the total)", r["added_unclaimed"])
                 + _lines(f"Removed, covered on {base}", r["removed_covered"])
                 + _lines("New scenarios (assumed to fire everything they claim)", r["new_scenarios"])
                 + _lines("Fired on the base but unattributed, in changed files (cheapest genuine claims)",
                          r["fired_unattributed_changed"])):
        print(line)
    if not ok:
        print("Claim each added definition in the assert that shows it (genuinely), or claim a fired-but-"
              "unattributed one per added definition; then rerun e2e/tte covcheck.")
    return 0 if ok else 1
