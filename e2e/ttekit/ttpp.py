"""Run tt++ headless inside a private tmux server.

tt++ needs a terminal, so it runs in a detached tmux session on a private
socket (`tmux -L <name>`), which also confines the bot's own tmux calls
(an adapter's `broadcast`) to the sandbox. The pane is piped to a log file
before tt++ starts (a ready-file gate avoids losing early output).
Confirmed behaviours: research/ttpp-probe.md.

Logical clock (task 10-12-e2e-clock, design.md §6): only when the caller passes `clock_file`
is e2e/fakeclock/logicalclock.c built and injected, inline in the `sh -c` line (/bin/sh is
SIP-protected and purges DYLD_* from its own environment). Nothing here reads TTE_CLOCK, so
`tte unit` and every caller that passes no clock file run tt++ exactly as before.

Lifetime (task 10-21-test-friction design §4.1-4.2): every server this process starts is in `_LIVE`
until killed; `stop_all()` (signal handlers and atexit in __main__) kills them and makes running
and later `run_ttpp` calls return at once. `tmux.owner` next to the tty log names the owning
process for `tte reap` (ttekit/housekeep.py).
"""

from __future__ import annotations

import array
import fcntl
import json
import os
import pty
import select
import shlex
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .sandbox import Sandbox
from .ttbuild import ttpp_bin

OWNER_FILE = "tmux.owner"

_LIVE: set[str] = set()
_LIVE_PIDS: set[int] = set()
_LIVE_LOCK = threading.RLock()  # re-entrant: stop_all runs in signal handlers of the main thread
STOP = threading.Event()


def _kill_pg(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            done, _, _ = os.wait4(pid, os.WNOHANG)
            if done != 0:
                return
        except ChildProcessError:
            return
        time.sleep(0.01)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def stop_all() -> None:
    """Stop every tt++ this process runs: no new server starts, running ones are killed."""
    STOP.set()
    with _LIVE_LOCK:
        socks = sorted(_LIVE)
        pids = sorted(_LIVE_PIDS)
    for sock in socks:
        kill(sock)
    for pid in pids:
        _kill_pg(pid)


@dataclass
class TtResult:
    status: str  # EXITED | TIMEOUT | ERROR
    duration: float
    tty_log: Path
    detail: str = ""
    cpu: float | None = None  # CPU s of the run's tmux server tree, tt++ included (cpuacct.py)


def _tmux(sock: str, *args: str, env=None, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", "-L", sock, "-f", "/dev/null", *args], env=env, check=check,
                          capture_output=True, text=True)


def _alive(sock: str, env) -> bool:
    return _tmux(sock, "has-session", "-t", "main", env=env, check=False).returncode == 0


def send_keys(sock: str, text: str) -> None:
    """Type a line into the tt++ input (used when no server connection is left)."""
    subprocess.run(["tmux", "-L", sock, "send-keys", "-t", "main", "-l", text], capture_output=True)
    subprocess.run(["tmux", "-L", sock, "send-keys", "-t", "main", "Enter"], capture_output=True)


def _tty_input_pending(tty_path: str) -> int | None:
    if not tty_path.startswith("/dev/"):
        return None
    try:
        fd = os.open(tty_path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        buf = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, buf, True)
        return buf[0]
    except OSError:
        return None
    finally:
        os.close(fd)


def pane_input_pending(sock: str) -> int | None:
    """Bytes typed into the pane that tt++ has not read yet (FIONREAD on the pane's tty);
    None when the tty cannot be probed."""
    tty = subprocess.run(["tmux", "-L", sock, "display-message", "-p", "-t", "main", "#{pane_tty}"],
                         capture_output=True, text=True).stdout.strip()
    return _tty_input_pending(tty)


class PtyChannel:
    """Interactive handle passed to `run_ttpp(..., use_pty=True)` for typing lines into the PTY."""

    def __init__(self) -> None:
        self._master_fd: int | None = None
        self._slave_name: str = ""
        self._lock = threading.Lock()

    def attach(self, master_fd: int, slave_name: str) -> None:
        with self._lock:
            self._master_fd = master_fd
            self._slave_name = slave_name

    def detach(self) -> None:
        with self._lock:
            self._master_fd = None
            self._slave_name = ""

    def send_line(self, text: str) -> None:
        with self._lock:
            fd = self._master_fd
            if fd is None:
                return
            os.write(fd, (text + "\r").encode("utf-8"))

    def type_line(self, text: str, timeout: float = 2.0) -> bool:
        with self._lock:
            tty_name = self._slave_name
            fd = self._master_fd
        if fd is None:
            return False
        before = _tty_input_pending(tty_name)
        payload = (text + "\r").encode("utf-8")
        try:
            os.write(fd, payload)
        except OSError:
            return False
        if before is None:
            time.sleep(0.2)
            return False
        end = time.monotonic() + timeout
        want = before + len(text.encode("utf-8")) + 1
        while time.monotonic() < end:
            n = _tty_input_pending(tty_name)
            if n is None:
                time.sleep(0.2)
                return False
            if n >= want:
                return True
            time.sleep(0.005)
        return False


def type_line(sock: str, text: str, timeout: float = 2.0) -> bool:
    """`send_keys`, then wait (real time) until the line is in tt++'s terminal input queue.

    Logical clock: the harness holds the clock meanwhile, so tt++ reads the line in the first
    pulse after the release, the same pulse in every run. False: the queue could not be
    probed or the line did not show up in time (a short real wait is used instead)."""
    before = pane_input_pending(sock)  # e.g. unread terminal replies already queued
    send_keys(sock, text)
    if before is None:
        time.sleep(0.2)
        return False
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        n = pane_input_pending(sock)
        if n is None:
            time.sleep(0.2)
            return False
        if n >= before + len(text.encode()) + 1:  # + Enter
            return True
        time.sleep(0.005)
    return False


def kill(sock: str) -> None:
    subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def pane_pid(sock: str) -> int | None:
    """Pid of the pane's process: tt++ itself (the pane's `sh -c` execs it)."""
    out = subprocess.run(["tmux", "-L", sock, "display-message", "-p", "-t", "main", "#{pane_pid}"],
                         capture_output=True, text=True).stdout.strip()
    return int(out) if out.isdigit() else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def end_by_signal(sock: str, mode: str) -> int | None:
    """`[end] kill` (task 11-08-session-end-reason): end tt++ the way production does.

    "session": `tmux kill-session` (scripts/run.sh's restart: the pty closes, tt++ gets SIGHUP);
    "segv": SIGSEGV to tt++. Returns tt++'s pid (None if the pane was already gone)."""
    pid = pane_pid(sock)
    if mode == "session":
        subprocess.run(["tmux", "-L", sock, "kill-session", "-t", "main"], capture_output=True)
    elif mode == "segv":
        if pid is not None:
            os.kill(pid, signal.SIGSEGV)
    else:
        raise ValueError(f"unknown end kill mode {mode!r}")
    return pid


def ttpp_command(target: str, ready: Path, clock_file: Path | None = None,
                 probe_dylib: Path | None = None) -> str:
    """The `sh -c` line of the pane: wait for the log pipe, then exec tt++ (injected only with a clock file).

    `probe_dylib`: the real-clock cost probe (e2e/probe/costprobe.c, task 10-23-fh-runtime-cost),
    never together with the clock (both interpose popen); the logical clock writes the probe rows itself."""
    prefix = ""
    if clock_file is not None and probe_dylib is not None:
        raise ValueError("the cost probe dylib runs on the real clock only (the logical clock logs probe rows itself)")
    if clock_file is not None:
        from .lclock import build_dylib
        prefix = (f"DYLD_INSERT_LIBRARIES={shlex.quote(str(build_dylib()))} "
                  f"TTE_CLOCK_FILE={shlex.quote(str(clock_file))} ")
    elif probe_dylib is not None:
        prefix = f"DYLD_INSERT_LIBRARIES={shlex.quote(str(probe_dylib))} "
    return (f"while [ ! -e {shlex.quote(str(ready))} ]; do sleep 0.05; done; "
            f"{prefix}exec {shlex.quote(str(ttpp_bin()))} -G {shlex.quote(target)}")


def run_ttpp_pty(sb: Sandbox, target: str, tty_log: Path, timeout: float,
                 env_extra: dict[str, str] | None = None, on_tick=None, clock_file: Path | None = None,
                 probe_dylib: Path | None = None, pty_channel: PtyChannel | None = None) -> TtResult:
    """Run `tt++ -G <target>` directly inside a Python-owned pty.openpty() (no tmux server or shell
    wrapper). Gives instant exit detection via 10ms wait4() and exact kernel rusage CPU."""
    if clock_file is not None and probe_dylib is not None:
        raise ValueError("the cost probe dylib runs on the real clock only (the logical clock logs probe rows itself)")
    tty_log.parent.mkdir(parents=True, exist_ok=True)
    if STOP.is_set():
        return TtResult("ERROR", 0.0, tty_log, "interrupted")

    env = sb.env(**(env_extra or {}))
    # Silent non-logged tmux shim keeps scripts/ui helpers happy without touching sb.bin_dir or external_calls.jsonl.
    pty_bin = tty_log.parent / "pty_bin"
    pty_bin.mkdir(parents=True, exist_ok=True)
    tmux_shim = pty_bin / "tmux"
    tmux_shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tmux_shim.chmod(0o755)
    env["PATH"] = f"{pty_bin}{os.pathsep}{env.get('PATH', '')}"
    env.setdefault("TERM", "screen-256color")
    if clock_file is not None:
        from .lclock import build_dylib
        env["DYLD_INSERT_LIBRARIES"] = str(build_dylib())
        env["TTE_CLOCK_FILE"] = str(clock_file)
    elif probe_dylib is not None:
        env["DYLD_INSERT_LIBRARIES"] = str(probe_dylib)

    master_fd, slave_fd = pty.openpty()
    slave_name = os.ttyname(slave_fd)
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
    os.set_blocking(master_fd, False)
    start = time.monotonic()
    if pty_channel is not None:
        pty_channel.attach(master_fd, slave_name)

    proc = None
    cpu = None
    try:
        with open(tty_log, "wb") as out:
            def _drain_available() -> None:
                while True:
                    r, _, _ = select.select([master_fd], [], [], 0.0)
                    if not r:
                        break
                    try:
                        data = os.read(master_fd, 65536)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if not data:
                        break
                    out.write(data)
                out.flush()

            proc = subprocess.Popen(
                [str(ttpp_bin()), "-G", target],
                cwd=str(sb.tree),
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
            )
            with _LIVE_LOCK:
                _LIVE_PIDS.add(proc.pid)

            def _reap() -> float | None:
                try:
                    _, st, ru = os.wait4(proc.pid, 0)
                    proc.returncode = os.waitstatus_to_exitcode(st)
                    return round(ru.ru_utime + ru.ru_stime, 3)
                except ChildProcessError:
                    proc.returncode = 0
                    return None

            res: TtResult
            while True:
                r, _, _ = select.select([master_fd], [], [], 0.01)
                if r:
                    _drain_available()
                try:
                    pid_done, st, ru = os.wait4(proc.pid, os.WNOHANG)
                except ChildProcessError:
                    pid_done, st, ru = proc.pid, 0, None
                if pid_done != 0:
                    _drain_available()
                    r2, _, _ = select.select([master_fd], [], [], 0.005)
                    if r2:
                        _drain_available()
                    proc.returncode = os.waitstatus_to_exitcode(st)
                    if ru is not None:
                        cpu = round(ru.ru_utime + ru.ru_stime, 3)
                    res = TtResult("EXITED", time.monotonic() - start, tty_log)
                    break
                if STOP.is_set():
                    _kill_pg(proc.pid)
                    cpu = _reap()
                    _drain_available()
                    res = TtResult("ERROR", time.monotonic() - start, tty_log, "interrupted")
                    break
                if time.monotonic() - start > timeout:
                    _kill_pg(proc.pid)
                    cpu = _reap()
                    _drain_available()
                    res = TtResult("TIMEOUT", time.monotonic() - start, tty_log, f"killed after {timeout}s")
                    break
                if on_tick is not None and on_tick():
                    _kill_pg(proc.pid)
                    cpu = _reap()
                    _drain_available()
                    res = TtResult("EXITED", time.monotonic() - start, tty_log, "stopped by harness")
                    break
    except Exception as exc:  # noqa: BLE001
        res = TtResult("ERROR", time.monotonic() - start, tty_log, repr(exc))
    finally:
        if pty_channel is not None:
            pty_channel.detach()
        if proc is not None:
            with _LIVE_LOCK:
                _LIVE_PIDS.discard(proc.pid)
        for fd in (slave_fd, master_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(pty_bin, ignore_errors=True)
    res.cpu = cpu
    return res


def run_ttpp(sb: Sandbox, target: str, tty_log: Path, timeout: float, sock: str,
             env_extra: dict[str, str] | None = None, on_tick=None, clock_file: Path | None = None,
             probe_dylib: Path | None = None, use_pty: bool = False,
             pty_channel: PtyChannel | None = None) -> TtResult:
    """Run `tt++ -G <target>` with CWD = sandbox tree until it exits or times out.

    `on_tick` (optional) is called every poll; returning True requests a stop
    (used by scenario runs once the harness has collected what it needs).
    `clock_file`: run tt++ on that logical clock map (e2e/ttekit/lclock.py); None = real time.
    `probe_dylib`: inject the real-clock cost probe (ttpp_command).
    `use_pty`: True runs directly in pty.openpty() (fast, no tmux server); False uses private tmux.
    """
    if use_pty:
        return run_ttpp_pty(sb, target, tty_log, timeout, env_extra=env_extra, on_tick=on_tick,
                            clock_file=clock_file, probe_dylib=probe_dylib, pty_channel=pty_channel)
    tty_log.parent.mkdir(parents=True, exist_ok=True)
    ready = tty_log.with_name(tty_log.name + ".ready")
    ready.unlink(missing_ok=True)
    env = sb.env(**(env_extra or {}))
    inner = ttpp_command(target, ready, clock_file, probe_dylib)
    kill(sock)
    start = time.monotonic()
    if STOP.is_set():
        return TtResult("ERROR", 0.0, tty_log, "interrupted")
    with _LIVE_LOCK:
        _LIVE.add(sock)
    server = pane = None
    try:
        _tmux(sock, "new-session", "-d", "-s", "main", "-x", "200", "-y", "50", "-c", str(sb.tree),
              f"sh -c {shlex.quote(inner)}", env=env)
        # CPU accounting (cpuacct.py): the server outlives the session (the pane is still gated on
        # the ready file here), so the time of the tt++ it reaped can be read before kill-server.
        _tmux(sock, "set", "-s", "exit-empty", "off", env=env, check=False)
        server = _server_pid(sock, env)
        pane = pane_pid(sock)  # `sh`, then tt++ itself (exec)
        (tty_log.parent / OWNER_FILE).write_text(json.dumps({"pid": os.getpid(), "sock": sock,
                                                             "started": time.time()}) + "\n")
        _tmux(sock, "pipe-pane", "-o", "-t", "main", f"cat >> {shlex.quote(str(tty_log))}", env=env)
        ready.touch()
        res = _wait(sock, env, start, timeout, tty_log, on_tick, pane)
    except subprocess.CalledProcessError as exc:
        res = TtResult("ERROR", time.monotonic() - start, tty_log, (exc.stderr or str(exc)).strip())
    finally:
        cpu = _tree_cpu(server, pane)
        kill(sock)
        with _LIVE_LOCK:
            _LIVE.discard(sock)
        ready.unlink(missing_ok=True)
        # pipe-pane's `cat` may still be flushing after the pane closed.
        time.sleep(0.05)
    res.cpu = cpu
    return res


SESSION_CHECK_EVERY = 10  # polls (0.1 s each) between two `tmux has-session` checks


def _running(sock: str, env, pane: int | None, n: int) -> bool:
    """The session is up. Polled every 0.1 s: a `tmux has-session` costs ~4 ms of CPU (a fork and
    exec, ~10/s per live run), so while the pane's pid (tt++ itself: the pane's `sh` execs it) is
    alive only every SESSION_CHECK_EVERY-th poll asks tmux. The end is still only ever `has-session`
    failing: tmux closes the session once it has read the pane's last output, so the log is complete
    (a dead pid alone does not say that). A session that ends with tt++ still alive (`kill-session`)
    is seen within 1 s (task 12-10-verify-speedup-2)."""
    if pane is None or n % SESSION_CHECK_EVERY == 0 or not pid_alive(pane):
        return _alive(sock, env)
    return True


def _wait(sock: str, env, start: float, timeout: float, tty_log: Path, on_tick,
          pane: int | None = None) -> TtResult:
    n = 0
    while _running(sock, env, pane, n):
        n += 1
        if STOP.is_set():
            return TtResult("ERROR", time.monotonic() - start, tty_log, "interrupted")
        if time.monotonic() - start > timeout:
            return TtResult("TIMEOUT", time.monotonic() - start, tty_log, f"killed after {timeout}s")
        if on_tick is not None and on_tick():
            return TtResult("EXITED", time.monotonic() - start, tty_log, "stopped by harness")
        time.sleep(0.1)
    return TtResult("EXITED", time.monotonic() - start, tty_log)


def _server_pid(sock: str, env) -> int | None:
    out = _tmux(sock, "display-message", "-p", "#{pid}", env=env, check=False).stdout.strip()
    return int(out) if out.isdigit() else None


def _tree_cpu(server: int | None, pane: int | None) -> float | None:
    """CPU s of this run's tmux server tree (tt++ included); None when unreadable. Never raises:
    the caller's kill must run. A tt++ not reaped yet (still running, or dying after kill-session)
    adds its own time."""
    try:
        from .cpuacct import tree_cpu
        if server is None:
            return None
        return tree_cpu(server, [pane] if pane and pid_alive(pane) else [])
    except Exception:  # noqa: BLE001 - accounting is best effort
        return None
