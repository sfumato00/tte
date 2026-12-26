"""Machine-wide tte job slots (task 11-08-tte-job-slots, design.md).

Several sessions each running `tte verify -j 8` used to start 30-50 tt++ sessions at once on 12
cores (load 150-300): every run got several times slower. A slot is permission to run one scenario
run of any kind (procpool.run_scenario: verify cand / base / perturb, run, diff, cache warm); every
`tte` process of every worktree of the
repository draws from the same N slots: `<git common dir>/tte-slots/<i>`, i = 0..N-1, each held with
`flock`, so the kernel frees a slot when its holder dies (kill -9 included). Two descriptors in one
process conflict too (BSD flock), so the threads of one `tte` compete like processes.

Unit tests take none: they run on the real clock, mostly wait, and run beside verify's scenarios
off its critical path; a slot held by a sleeping test would only starve the scenario runs.

N: `TTE_SLOTS`, else the number of CPUs: scenario-run throughput peaks there (research/curve.md of
the task: runs/min at -j 6 / 12 / 18 / 24 / 32 = 215 / 255 / 255 / 247 / 231 on 12 cores) while
each run gets slower with every run beyond it. A single verify (-j 8) never waits.
`TTE_SLOTS=0` turns slots off (the behaviour before).
A process with a smaller N only narrows its own choice; there is no shared count to go stale.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import random
import subprocess
import time
from pathlib import Path

ENV = "TTE_SLOTS"
RETRY_S = 0.02  # a full round found every slot busy: wait this long, try again

_dir_cache: dict[str, Path] = {}


def limit() -> int:
    """Slots per machine: TTE_SLOTS (0 = off), else os.cpu_count(); an unreadable value = the default."""
    raw = os.environ.get(ENV, "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return os.cpu_count() or 1


def slot_dir(repo: Path | None = None) -> Path:
    """`<git common dir>/tte-slots` of the repository (shared by every worktree)."""
    from .util import REPO_ROOT
    repo = repo or REPO_ROOT
    key = str(repo)
    if key not in _dir_cache:
        common = subprocess.run(["git", "-C", key, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, check=True).stdout.strip()
        _dir_cache[key] = Path(common) / "tte-slots"
    return _dir_cache[key]


@contextlib.contextmanager
def slot(n: int | None = None, base: Path | None = None, stop=None):
    """Hold one of `n` (default limit()) slots for the block; yields its index (None when off).
    `stop()` (optional) is checked while waiting: True raises RuntimeError("interrupted")."""
    n = limit() if n is None else n
    if n <= 0:
        yield None
        return
    try:
        base = base or slot_dir()
        base.mkdir(parents=True, exist_ok=True)
    except (OSError, subprocess.CalledProcessError):
        yield None  # no git / unwritable: run unlimited rather than not at all
        return
    fd, idx = -1, None
    while idx is None:
        start = random.randrange(n)
        for k in range(n):
            i = (start + k) % n
            f = os.open(base / str(i), os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(f)
                continue
            fd, idx = f, i
            break
        if idx is None:
            if stop is not None and stop():
                raise RuntimeError("interrupted")
            time.sleep(RETRY_S)
    try:
        yield idx
    finally:
        os.close(fd)  # closing the last descriptor releases the flock
