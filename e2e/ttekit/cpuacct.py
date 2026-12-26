"""CPU accounting for verify's cost report (task 12-10-verify-speedup-2): CPU seconds, not wall time,
so a measurement holds up while other sessions load the machine.

tt++ is not a child of tte: it runs under a private tmux server that daemonizes (its parent is
launchd), so `RUSAGE_CHILDREN` and `/usr/bin/time tte …` never see it. `ttpp.run_ttpp` keeps that
server alive past the session's end (`exit-empty off`) and reads it here with `proc_pid_rusage`:
the server's own time plus the time of the children it reaped (tt++, `sh`, the pipe-pane `cat`),
plus a pane that is still alive. Darwin only; elsewhere every reading is None.
"""

from __future__ import annotations

import ctypes
import os
import resource
import subprocess
import sys
from functools import lru_cache


class _RusageInfoV2(ctypes.Structure):  # <sys/resource.h> struct rusage_info_v2
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
        "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
        "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time", "ri_child_pkg_idle_wkups",
        "ri_child_interrupt_wkups", "ri_child_pageins", "ri_child_elapsed_abstime", "ri_diskio_bytesread",
        "ri_diskio_byteswritten")]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


RUSAGE_INFO_V2 = 2


@lru_cache(maxsize=1)
def _lib():
    """(proc_pid_rusage, seconds per ri_* tick) or None. The ri_* times are mach absolute time
    units (Apple Silicon: 125/3 ns per tick), not nanoseconds."""
    if sys.platform != "darwin":
        return None
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        fn = libproc.proc_pid_rusage
        fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        fn.restype = ctypes.c_int
        tb = _Timebase()
        ctypes.CDLL(None).mach_timebase_info(ctypes.byref(tb))
        return fn, tb.numer / tb.denom / 1e9
    except (OSError, AttributeError):
        return None


def proc_cpu(pid: int | None) -> tuple[float, float] | None:
    """(own user+system s, reaped children's user+system s) of a live process, or None."""
    lib = _lib()
    if lib is None or not pid:
        return None
    fn, scale = lib
    ri = _RusageInfoV2()
    if fn(int(pid), RUSAGE_INFO_V2, ctypes.byref(ri)) != 0:
        return None
    return ((ri.ri_user_time + ri.ri_system_time) * scale,
            (ri.ri_child_user_time + ri.ri_child_system_time) * scale)


def tree_cpu(server_pid: int | None, live_pids=()) -> float | None:
    """CPU s of a tmux server's tree: itself, what it reaped, and `live_pids` not yet reaped."""
    server = proc_cpu(server_pid)
    if server is None:
        return None
    total = server[0] + server[1]
    for pid in live_pids:
        got = proc_cpu(pid)
        if got is not None:
            total += got[0]
    return round(total, 3)


def self_cpu() -> float:
    """This process + its reaped children (tmux clients, git, sqlite3, …), user+system s."""
    own, children = self_cpu_split()
    return own + children


def self_cpu_split() -> tuple[float, float]:
    """(this process, its reaped children) user+system s."""
    s, c = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return s.ru_utime + s.ru_stime, c.ru_utime + c.ru_stime


def process_cpu_by_name(name: str) -> float | None:
    """Summed `ps` TIME of the processes named `name` (fseventsd: machine-wide, context only)."""
    try:
        out = subprocess.run(["ps", "-axo", "time=,comm="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    total, seen = 0.0, False
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or os.path.basename(parts[1].strip()) != name:
            continue
        seen = True
        total += parse_ps_time(parts[0])
    return round(total, 2) if seen else None


def parse_ps_time(text: str) -> float:
    """`ps` TIME: [[dd-]hh:]mm:ss.cc → seconds."""
    days, _, rest = text.rpartition("-")
    secs = 0.0
    for part in rest.split(":"):
        secs = secs * 60 + float(part)
    return secs + (int(days) * 86400 if days else 0)
