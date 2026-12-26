"""Run times of earlier runs, for longest-first scheduling (task 10-21-test-friction design §2).

A pool that starts its longest job last finishes that much later; starting it first lets the short
ones fill in around it. `durations.json` in the run cache directory (shared by every worktree) maps
`<kind>:<clock>:<name>` (kind `scn` = scenario, `unit` = unit test) to the seconds of its latest
run. Best effort: an unreadable store means alphabetical order, a failed write is ignored.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path


def _path() -> Path:
    from .runcache import cache_root
    return cache_root() / "durations.json"


def load(path: Path | None = None) -> dict[str, float]:
    try:
        data = json.loads((path or _path()).read_text())
    except Exception:  # noqa: BLE001 - no store (or no git): plain order
        return {}
    return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))} if isinstance(data, dict) else {}


def order(names: list[str], kind: str, clock: str, known: dict[str, float] | None = None) -> list[str]:
    """`names` longest first by the last recorded run; names never run come first (they may be long)."""
    known = load() if known is None else known
    inf = float("inf")
    return sorted(names, key=lambda n: -known.get(f"{kind}:{clock}:{n}", inf))


def record(kind: str, clock: str, seconds: dict[str, float], path: Path | None = None) -> None:
    """Merge `{name: seconds}` into the store (read-merge-write under a lock)."""
    if not seconds:
        return
    try:
        path = path or _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = load(path)
            data.update({f"{kind}:{clock}:{n}": round(float(s), 2) for n, s in seconds.items()})
            tmp = path.with_name(f".{path.name}.{os.getpid()}")
            tmp.write_text(json.dumps(data, sort_keys=True))
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - best effort
        pass
