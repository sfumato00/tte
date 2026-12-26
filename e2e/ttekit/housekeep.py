"""Housekeeping (task 10-21-test-friction design §4.2-4.4): orphaned tmux servers, old run
directories, stale tmux socket files, Spotlight markers.

- `reap`: a tte tmux server is an orphan when the tte process that started it is gone. The owner
  is named by `tmux.owner` (ttpp.run_ttpp) in the run directory, the parent of the server's start
  directory (the sandbox tree). Servers of an older harness have no owner file: they count as
  orphans only after ORPHAN_AGE_S, longer than any run, so a live run of another worktree on an
  old commit is never touched. Live servers are found in the process list, not by probing
  sockets (the socket directory holds tens of thousands of stale files).
- `prune_runs`: run directories older than N days, except `.keep`, a live owner, and every run
  id that a text file under `.trellis/` or `docs/` mentions (task notes cite their runs).
- `autoprune`: at most once per PRUNE_EVERY_S, prune in a detached `nice` child so that a run
  never waits for a large delete.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .util import E2E_DIR, REPO_ROOT, RUNS_DIR

ORPHAN_AGE_S = 2 * 3600
PRUNE_EVERY_S = 3600
DEFAULT_KEEP_DAYS = 7.0
STALE_SOCKET_S = 3600
NEVER_INDEX = ".metadata_never_index"
KEEP_MARKER = ".keep"
OWNER_FILE = "tmux.owner"  # = ttpp.OWNER_FILE (kept import-free: ttpp pulls in the sandbox)

_SOCK = re.compile(r"^tte-[0-9A-Za-z_.-]+$")
_SERVER = re.compile(r"^tmux -L (tte-\S+) .* -c (\S+) sh -c ")
_RUN_ID = re.compile(r"(?<![0-9A-Za-z])((?:[a-z][a-z0-9_]*-)+\d{8}-\d{6}-[0-9a-f]{6})(?![0-9a-f])")


@dataclass
class Server:
    pid: int
    sock: str
    tree: str
    age_s: float


def parse_etime(s: str) -> float:
    """ps etime `[[dd-]hh:]mm:ss` → seconds."""
    days, _, rest = s.strip().rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts
    return (int(days) if days else 0) * 86400 + h * 3600 + m * 60 + sec


def parse_servers(ps_out: str) -> list[Server]:
    """`ps -Ao pid=,etime=,command=` → the tte tmux servers in it."""
    out = []
    for line in ps_out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        m = _SERVER.match(parts[2])
        if m:
            out.append(Server(int(parts[0]), m.group(1), m.group(2), parse_etime(parts[1])))
    return out


def read_owner(tree: str) -> dict | None:
    try:
        return json.loads((Path(tree).parent / OWNER_FILE).read_text())
    except (OSError, ValueError):
        return None


def tte_alive(pid: int) -> bool:
    """Is `pid` a live python process running ttekit (pid reuse by anything else does not count)?"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    return "ttekit" in cmd or "multiprocessing" in cmd  # procpool workers are spawned interpreters


def is_orphan(owner: dict | None, age_s: float, alive) -> bool:
    if owner is None or not isinstance(owner.get("pid"), int):
        return age_s > ORPHAN_AGE_S
    return not alive(owner["pid"])


def live_servers() -> list[Server]:
    out = subprocess.run(["ps", "-Ao", "pid=,etime=,command="], capture_output=True, text=True).stdout
    return parse_servers(out)


def reap(dry_run: bool = False, quiet: bool = False) -> list[Server]:
    orphans = [s for s in live_servers() if is_orphan(read_owner(s.tree), s.age_s, tte_alive)]
    for s in orphans:
        if not quiet:
            print(f"{'would reap' if dry_run else 'reaped'} {s.sock} (pid {s.pid}, up {s.age_s / 3600:.1f} h) {s.tree}")
        if not dry_run:
            subprocess.run(["tmux", "-L", s.sock, "kill-server"], capture_output=True)
            try:
                os.kill(s.pid, 15)
            except OSError:
                pass
    return orphans


def socket_dir() -> Path:
    return Path(os.environ.get("TMUX_TMPDIR") or "/private/tmp") / f"tmux-{os.getuid()}"


def clean_sockets(now: float | None = None) -> int:
    """Delete `tte-*` socket files with no live server, untouched for STALE_SOCKET_S."""
    now = time.time() if now is None else now
    live = {s.sock for s in live_servers()}
    n = 0
    try:
        entries = list(os.scandir(socket_dir()))
    except OSError:
        return 0
    for e in entries:
        if not _SOCK.match(e.name) or e.name in live:
            continue
        try:
            if now - e.stat(follow_symlinks=False).st_mtime > STALE_SOCKET_S:
                os.unlink(e.path)
                n += 1
        except OSError:
            pass
    return n


# ---------------------------------------------------------------- run directories

def referenced_run_ids(roots: list[Path] | None = None) -> set[str]:
    roots = roots if roots is not None else [REPO_ROOT / ".trellis", REPO_ROOT / "docs"]
    ids: set[str] = set()
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if not fn.endswith((".md", ".json", ".jsonl", ".txt", ".tsv")):
                    continue
                try:
                    ids.update(_RUN_ID.findall(Path(dirpath, fn).read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    pass
    return ids


def _live_owner(d: Path) -> bool:
    # run/<owner>, cov|cand/<scenario>/, unit/tests/<test>/, verify/base/<scenario>/<role>/
    owners = [p for pat in ("", "*/", "*/*/", "*/*/*/") for p in d.glob(pat + OWNER_FILE)]
    for owner in owners:
        try:
            pid = json.loads(owner.read_text()).get("pid")
        except (OSError, ValueError):
            continue
        if isinstance(pid, int) and tte_alive(pid):
            return True
    return False


def prune_candidates(runs_dir: Path, days: float, referenced: set[str], now: float | None = None) -> list[Path]:
    """Run directories to delete: older than `days` by mtime, no `.keep`, not referenced."""
    now = time.time() if now is None else now
    out = []
    try:
        entries = sorted(runs_dir.iterdir())
    except OSError:
        return out
    for d in entries:
        if d.name.startswith(".") or not d.is_dir() or d.is_symlink():
            continue
        try:
            if now - d.stat().st_mtime <= days * 86400:
                continue
        except OSError:
            continue
        if (d / KEEP_MARKER).exists() or any(r in d.name for r in referenced):
            continue
        out.append(d)
    return out


def prune_runs(days: float, quiet: bool = False) -> int:
    cands = [d for d in prune_candidates(RUNS_DIR, days, referenced_run_ids()) if not _live_owner(d)]
    for d in cands:
        shutil.rmtree(d, ignore_errors=True)
    if not quiet:
        print(f"tte clean: removed {len(cands)} run director{'y' if len(cands) == 1 else 'ies'} older than "
              f"{days:g} days (kept: .keep, referenced in .trellis/ or docs/, live)")
    return len(cands)


def keep_days() -> float:
    try:
        return float(os.environ.get("TTE_RUNS_KEEP_DAYS", DEFAULT_KEEP_DAYS))
    except ValueError:
        return DEFAULT_KEEP_DAYS


def mark_never_index(d: Path) -> None:
    """Keep Spotlight out of a directory of churning run artifacts."""
    try:
        d.mkdir(parents=True, exist_ok=True)
        (d / NEVER_INDEX).touch(exist_ok=True)
    except OSError:
        pass


def autoprune(now: float | None = None) -> bool:
    """Start the detached pruning child when the last one is PRUNE_EVERY_S old. True = started."""
    now = time.time() if now is None else now
    mark_never_index(RUNS_DIR)
    stamp = RUNS_DIR / ".last-prune"
    try:
        if now - stamp.stat().st_mtime < PRUNE_EVERY_S:
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        stamp.touch()
        log = open(RUNS_DIR / ".prune.log", "ab")
    except OSError:
        return False
    cmd = ["nice", "-n", "15", str(E2E_DIR / "tte"), "clean", "--older-than", f"{keep_days():g}",
           "--sockets", "--quiet"]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                         env={**os.environ, "TTE_NO_HOUSEKEEP": "1"})
    except OSError:
        return False
    finally:
        log.close()
    return True


def on_start(command: str) -> None:
    """Called by `tte <command>` before it works: reap orphans, kick off pruning."""
    if os.environ.get("TTE_NO_HOUSEKEEP") or command not in ("run", "unit", "diff", "verify", "cache", "probe"):
        return
    try:
        reap(quiet=True)
        autoprune()
        from .runcache import cache_root
        mark_never_index(cache_root())
    except Exception as exc:  # noqa: BLE001 - housekeeping never fails a run
        print(f"tte: housekeeping skipped: {exc!r}", file=sys.stderr)
