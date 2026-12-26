"""`tte unit --compare <run-dir>`: refactor gates G1-G3 against an earlier unit run.

G1 status per test, G2 the ordered `<TAG> PASS|FAIL…` lines, G3 the whole `output.txt`, both sides
masked with `diff.Normalizer` (run paths, run ids, timestamps, epochs). G1/G2 differences fail the
run; G3 differences are listed only (docs/e2e-framework-eval.md "Refactor gates").
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

from .diff import Normalizer
from .util import REPO_ROOT, RUNS_DIR, read_text

# Same tag rule as unit.parse_verdict's fallback; sliced from the tag like its fail lines.
_TAG_LINE = re.compile(r"\b[A-Z][A-Z0-9_]+ (?:PASS|FAIL)\b")
_UNIT_ID = re.compile(r"unit-\d{8}-\d{6}-[0-9a-f]{6}")
_MAX_DIFF_LINES = 40


class CompareError(Exception):
    pass


def resolve_run_dir(arg: str) -> Path:
    """Accept a path or a bare run id under .e2e-runs/."""
    path = Path(arg)
    if not path.is_absolute() and not path.exists() and (RUNS_DIR / arg).exists():
        path = RUNS_DIR / arg
    path = path.resolve()
    if not (path / "summary.json").is_file():
        raise CompareError(f"{path}: no summary.json (not a tte unit run dir)")
    return path


def load_run(run_dir: Path) -> dict:
    summary = json.loads(read_text(run_dir / "summary.json") or "{}")
    roots = {str(run_dir)}
    if summary.get("run_id"):
        # The run may have been copied: its output still names the original location.
        roots.add(str(RUNS_DIR / summary["run_id"]))
    normalizers = [Normalizer(Path(r), None) for r in sorted(roots, key=len, reverse=True)]

    def mask(text: str) -> str:
        for n in normalizers:
            text = n.text(text)
        return _UNIT_ID.sub("<UNIT_ID>", text)

    tests = {}
    for r in summary.get("results", []):
        out = read_text(run_dir / "tests" / r["name"] / "output.txt")
        masked = mask(out)
        tests[r["name"]] = {"status": r["status"], "tags": tag_lines(masked), "output": masked}
    return {"dir": run_dir, "run_id": summary.get("run_id", run_dir.name),
            "git_rev": summary.get("git_rev", "?"), "tests": tests}


def tag_lines(text: str) -> list[str]:
    lines = []
    for ln in text.splitlines():
        m = _TAG_LINE.search(ln)
        if m:
            lines.append(ln[m.start():].strip())
    return lines


def compare(old: dict, new: dict, keep_old) -> dict:
    """keep_old(name) -> bool selects the old tests this run is expected to have."""
    old_tests = {n: t for n, t in old["tests"].items() if keep_old(n)}
    new_tests = new["tests"]
    report = {"added": sorted(set(new_tests) - set(old_tests)),
              "removed": sorted(set(old_tests) - set(new_tests)),
              "g1": {}, "g2": {}, "g3": {}}
    for name in sorted(set(old_tests) & set(new_tests)):
        a, b = old_tests[name], new_tests[name]
        if a["status"] != b["status"]:
            report["g1"][name] = {"old": a["status"], "new": b["status"]}
        if a["tags"] != b["tags"]:
            report["g2"][name] = _udiff(a["tags"], b["tags"])
        if a["output"] != b["output"]:
            report["g3"][name] = _udiff(a["output"].splitlines(), b["output"].splitlines())
    return report


def _udiff(a: list[str], b: list[str]) -> list[str]:
    return [ln for ln in difflib.unified_diff(a, b, "old", "new", lineterm="", n=0)
            if not ln.startswith(("---", "+++"))]


def failed(report: dict) -> bool:
    return bool(report["g1"] or report["g2"])


def render_md(report: dict, old: dict, new: dict) -> str:
    out = [f"# tte unit --compare", "",
           f"- old: `{old['run_id']}` (git_rev {old['git_rev']})",
           f"- new: `{new['run_id']}` (git_rev {new['git_rev']})",
           f"- G1 status changes: {len(report['g1'])}; G2 tag-line changes: {len(report['g2'])}; "
           f"G3 output changes (listed only): {len(report['g3'])}",
           f"- added: {', '.join(report['added']) or '-'}; removed: {', '.join(report['removed']) or '-'}",
           f"- result: {'FAIL (G1/G2 differ)' if failed(report) else 'OK'}", ""]
    if report["g1"]:
        out += ["## G1 status", ""]
        out += [f"- `{n}`: {d['old']} -> {d['new']}" for n, d in report["g1"].items()]
        out.append("")
    for key, title in (("g2", "G2 PASS/FAIL lines"), ("g3", "G3 full output (masked)")):
        if not report[key]:
            continue
        out += [f"## {title}", ""]
        for name, lines in report[key].items():
            shown = lines[:_MAX_DIFF_LINES]
            more = len(lines) - len(shown)
            out += [f"### {name}", "", "```diff", *shown]
            if more:
                out.append(f"... {more} more line(s)")
            out += ["```", ""]
    return "\n".join(out)


def summary_line(report: dict, old: dict, md_path: Path) -> str:
    parts = [f"G1 {len(report['g1'])}", f"G2 {len(report['g2'])}", f"G3 {len(report['g3'])} (listed only)"]
    if report["added"]:
        parts.append(f"added: {', '.join(report['added'])}")
    if report["removed"]:
        parts.append(f"removed: {', '.join(report['removed'])}")
    changed = sorted(set(report["g1"]) | set(report["g2"]))
    tail = f"; G1/G2 changed: {', '.join(changed)}" if changed else ""
    return (f"--- compare vs {old['run_id']}: {'; '.join(parts)}{tail}; "
            f"report: {_rel(md_path)}")


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)
