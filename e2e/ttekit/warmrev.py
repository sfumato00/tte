"""`tte cache warm-rev [REV] [--detach] [-j N]`: fill the run cache for a commit, in a throwaway worktree.

Why (task 11-08-verify-base-cache-miss, research/cause.md): when a branch rebases onto a newer
`origin/main` before landing, the landed tree was never verified and the next verify from main runs
every base scenario. Running this command (detached) warms the cache for the landed commit.

The run cache key takes `e2e/` from the working tree even for `--ref` (`runcache.Keyer`), and the
primary checkout is shared and may be dirty, so the warm runs in its own `git worktree add --detach`
of the commit (exactly what a fresh worktree from main sees), with that commit's own `e2e/tte cache
warm --coverage`, and removes the worktree afterwards.

One warm at a time (`<git common dir>/tte-warm/lock`): a live holder for the same commit makes this a
no-op; a holder for another commit is superseded (main moved on, its tree is no longer what a fresh
worktree gets). Deleting `<git common dir>/tte-warm/` is always safe when no warm runs.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .util import E2E_DIR, REPO_ROOT

DEFAULT_REV = "origin/main"
SUPERSEDE_WAIT_S = 60.0
LOG_MAX_BYTES = 1 << 20


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True)


def warm_dir(repo: Path = REPO_ROOT) -> Path:
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(common) / "tte-warm"


def resolve_rev(rev: str | None, repo: Path = REPO_ROOT) -> str:
    """REV, else origin/main, as a full commit sha (ValueError when unknown)."""
    name = rev or DEFAULT_REV
    p = _git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}", check=False)
    if p.returncode != 0 or not p.stdout.strip():
        raise ValueError(f"not a commit: {name}")
    return p.stdout.strip()


# ---------------------------------------------------------------- lock

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_warm(pid: int) -> bool:
    """Alive and a warm-rev (a pid of a crashed holder may since belong to another program)."""
    if not _alive(pid):
        return False
    p = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return "warm-rev" in p.stdout


def _read_lock(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def acquire(lock: Path, sha: str, log=print, wait_s: float = SUPERSEDE_WAIT_S) -> bool:
    """Take the lock for `sha`. False: a live warm of the same commit holds it (nothing to do)."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    me = {"pid": os.getpid(), "pgid": os.getpgrp(), "sha": sha, "start": time.time()}
    for _ in range(20):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            holder = _read_lock(lock)
            pid = int(holder.get("pid", 0)) if holder else 0
            if holder is None and time.time() - _mtime(lock) < 5:
                time.sleep(0.2)  # being written by a concurrent acquire
                continue
            if pid and pid != os.getpid() and _is_warm(pid):
                if holder.get("sha") == sha:
                    log(f"tte cache warm-rev: {sha[:12]} is already being warmed (pid {pid})")
                    return False
                log(f"tte cache warm-rev: superseding the warm of {str(holder.get('sha'))[:12]} (pid {pid})")
                _terminate(holder, wait_s)
            try:
                lock.unlink()
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w") as f:
            json.dump(me, f)
        return True
    raise RuntimeError(f"could not take {lock}")


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _terminate(holder: dict, wait_s: float) -> None:
    pid, pgid = int(holder["pid"]), int(holder.get("pgid") or holder["pid"])
    try:
        # its own session (--detach), so the group is it and its inner warm; else only the process
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + wait_s
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)


def release(lock: Path) -> None:
    holder = _read_lock(lock)
    if holder and int(holder.get("pid", 0)) == os.getpid():
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------- worktrees

def _remove_worktree(repo: Path, path: Path) -> None:
    _git(repo, "worktree", "remove", "--force", str(path), check=False)
    if path.exists():  # not a registered worktree (a half-made one): plain directory
        import shutil
        shutil.rmtree(path, ignore_errors=True)


def sweep(repo: Path, base: Path, log=print) -> int:
    """Remove every throwaway worktree under `base` (call with the lock held: none is live)."""
    n = 0
    for p in sorted(base.iterdir()) if base.exists() else []:
        if p.is_dir():
            _remove_worktree(repo, p)
            n += 1
    _git(repo, "worktree", "prune", check=False)
    if n:
        log(f"tte cache warm-rev: removed {n} stale worktree(s) under {base}")
    return n


# ---------------------------------------------------------------- run

def run_warm_rev(sha: str, jobs: int = 2, repo: Path = REPO_ROOT, log=print) -> int:
    """Foreground: lock, sweep, worktree at `sha`, its own `e2e/tte cache warm --coverage`, clean up."""
    base = warm_dir(repo)
    lock = base / "lock"
    log(f"=== tte cache warm-rev {sha} pid {os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}")
    if not acquire(lock, sha, log=log):
        return 0
    wt = base / sha[:12]
    prev = signal.signal(signal.SIGTERM, _raise_exit)
    try:
        sweep(repo, base, log=log)
        p = _git(repo, "worktree", "add", "--detach", str(wt), sha, check=False)
        if p.returncode != 0:
            log(f"tte cache warm-rev: git worktree add failed: {p.stderr.strip()}")
            return 2
        cmd = [str(wt / "e2e" / "tte"), "cache", "warm", "--coverage", "--clock", "logical", "-j", str(jobs)]
        log("tte cache warm-rev: " + " ".join(cmd[1:]) + f"  (in {wt})")
        sys.stdout.flush()
        rc = subprocess.run(cmd, cwd=str(wt), stdin=subprocess.DEVNULL).returncode
        log(f"tte cache warm-rev: done (exit {rc})")
        return rc
    except SystemExit:
        log("tte cache warm-rev: terminated (superseded)")
        return 143
    finally:
        _remove_worktree(repo, wt)
        _git(repo, "worktree", "prune", check=False)
        release(lock)
        signal.signal(signal.SIGTERM, prev)


def _raise_exit(signum, frame):  # noqa: ARG001 - signal handler signature
    raise SystemExit(143)


def start_detached(sha: str, jobs: int = 2, repo: Path = REPO_ROOT) -> Path:
    """Niced, own session, output appended to `<tte-warm>/warm-rev.log` (sweep removes directories
    only); the log is rotated to `warm-rev.log.1` above LOG_MAX_BYTES. Returns the log path."""
    base = warm_dir(repo)
    base.mkdir(parents=True, exist_ok=True)
    log = base / "warm-rev.log"
    try:
        if log.stat().st_size > LOG_MAX_BYTES:
            os.replace(log, log.with_name("warm-rev.log.1"))
    except OSError:
        pass
    with open(log, "a") as out:
        subprocess.Popen(["nice", "-n", "10", str(E2E_DIR / "tte"), "cache", "warm-rev", sha, "-j", str(jobs)],
                         cwd=str(repo), stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    return log


def cmd(rev: str | None, detach: bool, jobs: int) -> int:
    try:
        sha = resolve_rev(rev)
    except ValueError as exc:
        print(f"tte cache warm-rev: {exc}", file=sys.stderr)
        return 2
    if detach:
        log = start_detached(sha, jobs)
        print(f"tte cache warm-rev: warming {sha[:12]} in the background (log: {log})")
        return 0
    return run_warm_rev(sha, jobs)
