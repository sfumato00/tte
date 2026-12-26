"""Scenario runs in worker processes (task 10-21-test-friction design §6).

On the logical clock a run's harness side is busy Python (the fake MUD and its clock poller every
POLL_S), and every run of one `tte` process used to share one interpreter: measured, `run --all`
took the same wall time at -j 4, 8 and 12 while that process sat at ~115% CPU (the GIL). Each run
now executes `runner.run_scenario` in a worker process of its own interpreter; the callers' thread
pools still decide what runs when and keep every cache decision in the parent.

Workers are spawned (macOS: fork with threads is unsafe), started on demand and reused.
`TTE_INPROC=1` runs scenarios in the calling thread as before (debugging, profiling).
Stopping: the workers share the terminal's process group, so Ctrl-C reaches them directly;
`stop_workers` (the parent's signal handlers) sends them SIGTERM; either way a worker kills its own
tmux servers (ttpp.stop_all) before it exits.
"""

from __future__ import annotations

import multiprocessing
import os
import signal
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

MAX_WORKERS = 32  # an upper bound: workers start only as concurrent submissions need them

_pool: ProcessPoolExecutor | None = None
_lock = threading.Lock()


def _child_init() -> None:
    from .ttpp import stop_all
    os.environ["TTE_NO_HOUSEKEEP"] = "1"

    def handler(sig, _frame):
        stop_all()
        raise SystemExit(128 + sig)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handler)


def _child_run(name: str, kwargs: dict) -> dict:
    from .runner import run_scenario
    return run_scenario(name, **kwargs)


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=MAX_WORKERS, initializer=_child_init,
                                        mp_context=multiprocessing.get_context("spawn"))
        return _pool


def run_scenario(name: str, templates=None, **kwargs) -> dict:
    """`runner.run_scenario(name, **kwargs)` in a worker process (same arguments, same verdict).
    `templates` (a `sandbox.Templates`): resolved here, in the caller's process, to the template of
    the run's source (`ref`), built on first use; the worker clones it. The run waits for a
    machine-wide slot first (slots.py, `TTE_SLOTS`)."""
    if templates is not None:
        kwargs["template"] = str(templates.get(kwargs.get("ref")))
    from .slots import slot
    from .ttpp import STOP
    with slot(stop=STOP.is_set):  # machine-wide cap on tt++ sessions (slots.py), held by this thread
        return _run(name, kwargs)


def _run(name: str, kwargs: dict) -> dict:
    if os.environ.get("TTE_INPROC"):
        from .runner import run_scenario as inproc
        return inproc(name, **kwargs)
    from .ttpp import STOP
    if STOP.is_set():
        raise RuntimeError("interrupted")
    try:
        return _get_pool().submit(_child_run, name, kwargs).result()
    except BrokenProcessPool:
        if STOP.is_set():
            raise RuntimeError("interrupted") from None
        raise


def stop_workers() -> None:
    """SIGTERM every worker (they kill their own tmux servers); no new runs start."""
    pool = _pool
    if pool is None:
        return
    for proc in list(getattr(pool, "_processes", {}).values()):
        try:
            proc.terminate()
        except (OSError, AttributeError):
            pass
    pool.shutdown(wait=False, cancel_futures=True)
