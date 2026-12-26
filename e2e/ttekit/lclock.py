"""Logical clock shared by tt++ and the fake MUD (task 10-12-e2e-clock, design.md §2-§4).

One file per scenario run (`clock.bin`), mapped by tt++ through the injected
`e2e/fakeclock/logicalclock.c` and by the harness process. tt++ advances the clock one
pulse at a time and only while the MUD is not behind; the MUD side here publishes when
it next has work (`mud_due_us`) and how many bytes it read / wrote per connection.

Map layout (keep in sync with the LC_* defines in e2e/fakeclock/logicalclock.c;
e2e/selftest/test_lclock.py compares them). Little-endian int64 fields, one writer each:

  header (128 bytes)                        writer
     0  magic       "TTECLOCK"              harness (create)
     8  version     3                       harness (create)
    16  logical_us  the clock               harness (create), tt++ (advance)
    24  limit_us    absolute cap            harness
    32  mud_due_us  earliest MUD work       harness (DUE_NONE = none)
    40  mud_port    fake MUD listen port    harness
    48  nslots      32                      harness (create)
    56  tt_pulses   pulses advanced         tt++ (diagnostic)
    64  tt_parked   0 running, 1 parked at a pulse boundary, 2 exited   tt++
    72  pert_seed   perturbation seed, 0 = off (task 10-21-lclock-perturb)   harness (create)
    80  pert_dims   bit 0: script (#SCRIPT / #SYSTEM cost)                  harness (create)
    88  script_max  pulses a child process may cost (drawn 0..script_max)   harness (create)
    96  reserved    0 (to 128)
  slot i at 128 + 64*i (32 slots)
     0  port        client local port       tt++ (0 = free)
     8  tt_out      bytes tt++ wrote        tt++
    16  tt_in       bytes tt++ read         tt++
    24  tt_open     1 open, 0 closed        tt++
    32  mud_in      bytes the MUD read      harness
    40  mud_out     bytes the MUD wrote     harness
    48  mud_open    0 not accepted, 1 open, 2 closed by the MUD   harness
    56  mud_eof     1 = the MUD read EOF (tt++ closed or reset)   harness

Ordering contract (tt++ reads mud_due_us, the slot counters, then mud_due_us again):
- input: publish a blocking due (`set_due(key, now())`) before `mud_read`;
- output: `mud_wrote` before the due that covered the send is released.
- a connection tt++ has closed holds the clock until `mud_eof` (or `mud_close`).
- reactions to tt++ (its lines, connect, EOF) wait for `at_boundary()` while holding a due:
  tt++ is parked at a pulse boundary (it cannot leave while the due is <= now) and the MUD has
  read every byte it wrote, so a reaction never lands in the middle of a tt++ pulse.

All harness writes go through one lock, so the harness process is a single writer
even when the runner thread (hold / release) and the fake-MUD thread both write.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import mmap
import os
import struct
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

MAGIC = 0x4B434F4C43455454  # b"TTECLOCK" read as a little-endian int64
VERSION = 3  # 3: perturbation fields (task 10-21-lclock-perturb)
NSLOTS = 32
HDR_SIZE = 128
SLOT_SIZE = 64
SIZE = HDR_SIZE + NSLOTS * SLOT_SIZE  # 2176

HEADER = {"magic": 0, "version": 8, "logical_us": 16, "limit_us": 24, "mud_due_us": 32,
          "mud_port": 40, "nslots": 48, "tt_pulses": 56, "tt_parked": 64, "pert_seed": 72, "pert_dims": 80,
          "script_max": 88}
SLOT = {"port": 0, "tt_out": 8, "tt_in": 16, "tt_open": 24, "mud_in": 32, "mud_out": 40,
        "mud_open": 48, "mud_eof": 56}

MUD_NEW, MUD_OPEN, MUD_CLOSED = 0, 1, 2
TT_RUNNING, TT_PARKED, TT_EXITED = 0, 1, 2
DUE_NONE = 2**63 - 1
POLL_S = 0.0005  # real seconds between poller rounds (design §4: ~0.5 ms)
HOLD = "hold"

C_SOURCE = Path(__file__).resolve().parent.parent / "fakeclock" / "logicalclock.c"
CFLAGS = ["-dynamiclib", "-O2", "-Wall", "-Wextra", "-lsqlite3"]

_I64 = struct.Struct("<q")


def build_dylib(out: Path | None = None, extra_flags: tuple[str, ...] = ()) -> Path:
    """Compile logicalclock.c (next to the source unless `out`), rebuilt when the source is newer.

    Built under a unique name and renamed into place: parallel runs never load a half-written file."""
    lib = out or C_SOURCE.with_suffix(".dylib")
    if not lib.exists() or lib.stat().st_mtime < C_SOURCE.stat().st_mtime or extra_flags:
        tmp = lib.with_name(f".{lib.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            try:
                subprocess.run(["clang", *CFLAGS, *extra_flags, "-o", str(tmp), str(C_SOURCE)],
                               check=True, capture_output=True, text=True)
            except FileNotFoundError:
                raise RuntimeError("logical clock: clang not found (needed for --clock logical; "
                                   "or run with --clock real)") from None
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(f"logical clock: building {C_SOURCE.name} failed:\n{exc.stderr}") from None
            os.replace(tmp, lib)
        finally:
            tmp.unlink(missing_ok=True)
    return lib


def _slot_off(i: int, field: str) -> int:
    return HDR_SIZE + i * SLOT_SIZE + SLOT[field]


@dataclass
class _Conn:
    """The MUD side of one accepted connection, keyed by the client's local port."""
    port: int
    mud_in: int = 0
    mud_out: int = 0
    state: int = MUD_OPEN
    eof: int = 0
    slot: int | None = None  # bound once tt++ has published a slot with this port
    dirty: bool = True


class LogicalClock:
    """Harness side of the clock map: now, sleep_until, due publishing, slot counters."""

    def __init__(self, path: Path):
        self.path = Path(path)
        with open(self.path, "r+b") as fh:
            self._mm = mmap.mmap(fh.fileno(), SIZE)
        if self.get("magic") != MAGIC or self.get("version") != VERSION or self.get("nslots") != NSLOTS:
            self._mm.close()
            raise ValueError(f"{self.path}: not a version {VERSION} clock map")
        self._lock = threading.RLock()
        self._published: int | None = None
        self._dues: dict[object, int] = {}  # key (task, name) -> logical instant of work
        self._waiters: list[tuple[int, int, asyncio.Future]] = []
        self._seq = itertools.count()
        self._conns: dict[int, _Conn] = {}  # latest connection per port
        self.errors: list[str] = []  # poller crashes (the runner copies them into the verdict)
        self._bound: dict[int, _Conn] = {}  # slot index -> connection
        self._poller: asyncio.Task | None = None
        self._hook = None
        self._closed = False

    @classmethod
    def create(cls, path: Path, start_us: int, limit_us: int, mud_port: int, pert_seed: int = 0,
               pert_dims: int = 0, script_max: int = 0) -> "LogicalClock":
        """Write a fresh map: clock at `start_us`, cap at the absolute instant `limit_us`.
        `pert_*` / `script_max`: the interposer's share of a `Perturb` (perturb.py); 0 = off."""
        buf = bytearray(SIZE)
        for name, value in (("magic", MAGIC), ("version", VERSION), ("logical_us", start_us),
                            ("limit_us", limit_us), ("mud_due_us", DUE_NONE),
                            ("mud_port", mud_port), ("nslots", NSLOTS), ("pert_seed", pert_seed),
                            ("pert_dims", pert_dims), ("script_max", script_max)):
            _I64.pack_into(buf, HEADER[name], value)
        path = Path(path)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(bytes(buf))
        os.replace(tmp, path)
        return cls(path)

    def close(self) -> None:
        """Unmap. Stop the poller first (`stop_poller` on its loop) or its loop must have ended."""
        with self._lock:
            self._closed = True
            self._mm.close()

    # ---- raw fields ----

    def get(self, field: str) -> int:
        return _I64.unpack_from(self._mm, HEADER[field])[0]

    def set(self, field: str, value: int) -> None:
        _I64.pack_into(self._mm, HEADER[field], value)

    def slot_get(self, i: int, field: str) -> int:
        return _I64.unpack_from(self._mm, _slot_off(i, field))[0]

    def slot_set(self, i: int, field: str, value: int) -> None:
        _I64.pack_into(self._mm, _slot_off(i, field), value)

    def now(self) -> int:
        return self.get("logical_us")

    def set_limit(self, limit_us: int) -> None:
        with self._lock:
            self.set("limit_us", limit_us)

    def set_mud_port(self, port: int) -> None:
        with self._lock:
            self.set("mud_port", port)

    # ---- due publishing ----

    def due(self) -> int:
        """Earliest pending MUD work: min(task waits / holds, explicit dues), DUE_NONE if none."""
        with self._lock:
            return min(self._dues.values(), default=DUE_NONE)

    def _publish(self) -> None:
        with self._lock:
            if self._closed:
                return
            due = min(self._dues.values(), default=DUE_NONE)
            if due != self._published:
                self.set("mud_due_us", due)
                self._published = due

    def set_due(self, key: str, t: int) -> None:
        """Explicit work at logical `t` (`now()` = work pending now: tt++ does not advance)."""
        with self._lock:
            self._dues[key] = t
            self._publish()

    def clear_due(self, key: str) -> None:
        with self._lock:
            self._dues.pop(key, None)
            self._publish()

    def hold(self) -> int:
        """Freeze the clock at the current instant until `release` (local finish, design §5).

        Deterministic only while the clock is already blocked (e.g. by the woken settle task):
        otherwise tt++ may complete one more pulse. Returns the instant held."""
        with self._lock:
            t = self.now()
            self._dues[HOLD] = t
            self._publish()
            return t

    def release(self) -> None:
        self.clear_due(HOLD)

    # ---- sleeping ----

    async def sleep_until(self, t: int) -> None:
        """Wait until logical `t`. tt++ stops at the first pulse boundary >= t until the MUD is done.

        After this returns, the calling task keeps the clock blocked (its due stays t <= now) until
        it calls `sleep_until` again, calls `idle()`, or ends. So the work it does after waking
        (a send, then `mud_wrote`) lands at this logical instant."""
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("sleep_until needs a task")
        with self._lock:
            if task not in self._dues:
                task.add_done_callback(self._forget)
            self._dues[task] = t
            self._publish()
            if t <= self.now():
                return
            fut = asyncio.get_running_loop().create_future()
            heapq.heappush(self._waiters, (t, next(self._seq), fut))
        self._ensure_poller()
        try:
            await fut
        except asyncio.CancelledError:
            self._forget(task)
            raise

    def idle(self) -> None:
        """The calling task has finished its work at this instant (releases its due)."""
        task = asyncio.current_task()
        if task is not None:
            self._forget(task)

    def _forget(self, task) -> None:
        with self._lock:
            if self._dues.pop(task, None) is not None:
                self._publish()

    def _resolve(self) -> None:
        """Wake every waiter whose instant has come, earliest first (ties: registration order)."""
        now = self.now()
        while self._waiters and self._waiters[0][0] <= now:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(None)

    def _ensure_poller(self) -> None:
        if self._poller is None or self._poller.done():
            self._poller = asyncio.get_running_loop().create_task(self._poll())

    def start_poller(self, hook=None) -> None:
        """Run the poller on the calling loop from now on (slot binding needs it before any sleep).

        `hook()` (optional) runs every round on the loop thread (the fake MUD's write accounting)."""
        self._hook = hook
        self._ensure_poller()

    async def stop_poller(self) -> None:
        """Cancel the poller and wait for it (on its own loop, before `close` unmaps)."""
        task, self._poller = self._poller, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _poll(self) -> None:
        try:
            while not self._closed:
                self._resolve()
                if self._hook is not None:
                    self._hook()
                self.sync()
                await asyncio.sleep(POLL_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # waiters would never wake: say why
            self.errors.append(f"logical clock poller crashed: {exc!r}")
            raise

    # ---- connections (slot accounting by the client's local port) ----

    def mud_accept(self, port: int) -> None:
        """The MUD accepted a connection whose peer (tt++ local) port is `port`."""
        with self._lock:
            self._conns[port] = _Conn(port)
            self.sync()

    def _conn(self, port: int) -> _Conn:
        conn = self._conns.get(port)
        if conn is None:
            raise ValueError(f"lclock: no accepted connection from port {port}")
        return conn

    def mud_read(self, port: int, n: int) -> None:
        """The MUD read `n` bytes. Publish a blocking due first if they start work."""
        with self._lock:
            conn = self._conn(port)
            conn.mud_in += n
            conn.dirty = True
            self.sync()

    def mud_wrote(self, port: int, n: int) -> None:
        """`n` bytes are in the kernel towards tt++ (count only what the socket accepted)."""
        with self._lock:
            conn = self._conn(port)
            conn.mud_out += n
            conn.dirty = True
            self.sync()

    def at_boundary(self) -> bool:
        """tt++ is parked at a pulse boundary (or has exited) and the MUD has read every byte tt++
        wrote on its live connections (tt_out is final while parked). Only meaningful while the
        caller holds a due <= now: then tt++ cannot leave the boundary before the caller is done."""
        with self._lock:
            if self._closed:
                return True
            if self.get("tt_parked") == TT_RUNNING:
                return False
            self.sync()
            for i, conn in self._bound.items():
                if conn.state == MUD_OPEN and not conn.eof and conn.mud_in < self.slot_get(i, "tt_out"):
                    return False
            return True

    def tt_read(self, port: int) -> int:
        """Bytes tt++ has read on the connection from `port` (0 until its slot is bound)."""
        with self._lock:
            conn = self._conn(port)
            if conn.slot is None:
                self.sync()
            return 0 if conn.slot is None or self._closed else self.slot_get(conn.slot, "tt_in")

    def mud_close(self, port: int) -> None:
        """The MUD closed the connection (tt++ waits until the FIN has landed)."""
        with self._lock:
            conn = self._conn(port)
            conn.state = MUD_CLOSED
            conn.dirty = True
            self.sync()

    def mud_eof(self, port: int) -> None:
        """The MUD's reader saw the connection end (EOF or reset): every byte it will read is acked."""
        with self._lock:
            conn = self._conn(port)
            conn.eof = 1
            conn.dirty = True
            self.sync()

    def sync(self) -> None:
        """Bind connections to the slots tt++ published and write their counters, state last."""
        with self._lock:
            if self._closed:
                return
            unbound = [c for c in self._conns.values() if c.slot is None]
            for conn in unbound:
                for i in range(NSLOTS):
                    if i not in self._bound and self.slot_get(i, "port") == conn.port:
                        conn.slot = i
                        self._bound[i] = conn
                        break
            for i, conn in self._bound.items():
                if conn.dirty:
                    self.slot_set(i, "mud_in", conn.mud_in)
                    self.slot_set(i, "mud_out", conn.mud_out)
                    self.slot_set(i, "mud_eof", conn.eof)
                    self.slot_set(i, "mud_open", conn.state)
                    conn.dirty = False
