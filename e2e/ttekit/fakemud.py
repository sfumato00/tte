"""Scripted fake MUD server (design.md §5).

Runs an asyncio loop in a background thread on 127.0.0.1. Each client line is
matched against the next pending ordered step, then against reactive rules,
otherwise answered with DEFAULT_REPLY (the adapter's game answer, ext.py) and recorded as unmatched.
With a `[world]` (opt-in), movement commands and a bare `look` are answered from the current room
of a room graph between the ordered steps and the rules; a move without an edge falls through.
With a `[sim]` (opt-in, sim.py), a stateful simulator sees each line after the world and before the
rules, decorates room answers, and sends its own text at the instants it asks for: one timer (`SIM`
due + a waiter task posting a `sim` event to the processor, like `settled`), re-armed after every
event; a stale event (the simulator's due changed meanwhile) is dropped.
Each chunk is written and drained separately: chunk boundaries and IAC bytes
decide whether tt++ treats a newline-less prompt as its own line
(research/ttpp-probe.md, "Prompt flushing").

Clock (task 10-12-e2e-clock, design.md §4-§5): without a clock (`--clock real`) every wait is
real time and the code path is today's. With a `LogicalClock`, chunk `delay`, `CHUNK_GAP`,
`world.delay`, `settle` and the end of the scenario are logical; a reader task per connection
acks input at once (`mud_in`), one processor task handles connect / line / EOF / settle events
in arrival order (the previous line's sends finish first, as today) and holds the clock while
it works. It handles an event only once tt++ is parked at a pulse boundary and every byte tt++
wrote is read (`LogicalClock.at_boundary`): a reply or close never lands in the middle of a tt++
pulse, where whether tt++ sees it in the same pulse would depend on real time.
`wire.jsonl` rows gain `lt` (logical seconds); the reads of one connection at one logical instant
(one tt++ pulse) are one C->S row, however the kernel split them.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .digest import TRAVEL_VERBS
from .lclock import POLL_S, LogicalClock
from .perturb import LAT_MAX, PULSE_US, Perturb
from . import ext
from .scenario import Chunk, Scenario, encode_text
from .sim import Host, registry as sim_registry

# Leading CRLF: a pending newline-less `> ` prompt would otherwise be glued in front
# of the control line and defeat the ^ anchor of the entry.tin action.
DUMP_LINE = b"\r\n@@TTE:DUMP@@\r\n"
# Answer to a command no rule matches: the adapter's (the real server's) or a neutral one (ext.py).
# DEFAULT_REPLY is its gbk wire form; a FakeMud encodes it in the scenario charset (default_reply).
DEFAULT_REPLY_TEXT = ext.value("FAKEMUD_DEFAULT_REPLY", "What?\n> ")
DEFAULT_REPLY = encode_text(DEFAULT_REPLY_TEXT)
CHUNK_GAP = 0.05
# Logical clock: at most this many bytes sent and not yet read by tt++. Below the smallest TCP
# receive buffer (macOS loopback 128 KiB), so every byte written lands at once: tt++ waits for
# mud_out == tt_in + FIONREAD, which bytes stuck in the MUD's send queue could never satisfy.
WINDOW = 64 * 1024
LOOK = ("l", "look")
_LONG_DIRS = {"north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw",
              "southeast": "se", "southwest": "sw", "northup": "nu", "northdown": "nd", "southup": "su",
              "southdown": "sd", "eastup": "eu", "eastdown": "ed", "westup": "wu", "westdown": "wd",
              "up": "u", "down": "d"}
_IAC_IN = re.compile(rb"\xff(?:[\xfb-\xfe].|\xfa.*?\xff\xf0|[\xf0-\xfa])", re.S)

# Logical clock due keys (explicit dues next to the tasks' own sleep dues).
INPUT = "input"    # an event is queued for the idle processor: it takes over, then clears this
SETTLE = "settle"  # end of scenario: armed when the end is reached, before the watcher sleeps on it
SIM = "sim"        # the [sim] simulator's next own event: armed at once, so the clock cannot pass it


@dataclass(eq=False)
class _Peer:
    """Logical mode: one accepted connection (port = tt++'s local port, the slot key)."""
    port: int
    writer: asyncio.StreamWriter
    submitted: int = 0  # bytes handed to the transport
    counted: int = 0    # bytes published as mud_out (accepted by the kernel)
    closed: bool = False
    eof: bool = False   # the reader saw tt++'s side end


class FakeMud:
    def __init__(self, scenario: Scenario, run_dir: Path, clock: LogicalClock | None = None,
                 perturb: Perturb | None = None):
        self.sc = scenario
        self.codec = scenario.charset  # [meta] charset: server text out, client lines in
        self.default_reply = encode_text(DEFAULT_REPLY_TEXT, self.codec)
        self.clock = clock
        # seeded variation (logical clock only, perturb.py): `lat` and `close` are drawn here
        self.perturb = perturb if clock is not None and perturb is not None and perturb.seed else None
        # `lat` draws are keyed by the event and its occurrence (`line|hp|3`), not by position, so
        # one extra command on another revision does not shift every later draw
        self._seen: dict[str, int] = {}
        self.run_dir = run_dir
        self.port = 0
        self.steps_done = 0
        self.connections = 0
        self.commands: list[str] = []
        self.unmatched: list[str] = []
        self.dump_sent = False
        self.room = scenario.world.start if scenario.world else ""
        # Random road: moves left inside the current random node before the next one leaves it.
        self._rng = random.Random(scenario.world.seed if scenario.world else 0)
        self._seg_left = self._seg_draw(self.room)
        self.moves: list[str] = []
        self.errors: list[str] = []
        self._wire = open(run_dir / "wire.jsonl", "w", encoding="utf-8")
        self._last_input = time.monotonic()
        # seconds (real) or µs (logical): see _now / _span
        self._end_reached: float | None = None if scenario.end_after_step else self._now()
        if clock is not None and self._end_reached is not None:
            clock.set_due(SETTLE, self._end_reached + self._span(scenario.settle))
        # logical: the clock is held at the end of the scenario with no connection left;
        # the runner types tte_finish, then releases the clock (design §5)
        self.local_finish = threading.Event()
        self._writer: asyncio.StreamWriter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._lock: asyncio.Lock | None = None
        # real: receive times of the client lines (a reader task per connection) and how many of them
        # are answered or dropped; the dump waits for the lines received by the settle time (as on the
        # logical clock, where the settle event queues behind them)
        self._line_times: list[float] = []
        self._lines_done = 0
        self._handlers: set[asyncio.Task] = set()
        self._events: asyncio.Queue | None = None
        self._end_evt: asyncio.Event | None = None
        self._proc_waiting = False
        self._stopping = False
        self._peers: dict[asyncio.StreamWriter, _Peer] = {}
        self._cs: list | None = None  # logical: pending C->S row [port, lt µs, t, bytearray]
        # [sim]: time base (_now units), the armed due (sim seconds) and its waiter task
        self._t0 = self._now()
        self._sim_armed: float | None = None
        self._sim_task: asyncio.Task | None = None
        self.sim = None
        self._sim_broken = False  # a simulator error detaches it (its state stays readable)
        if scenario.sim is not None:
            spec = scenario.sim
            host = Host(cn=scenario.cn, room=lambda: self.room,
                        record=lambda ev, **kw: self._record("EVENT", event=f"sim_{ev}", **kw),
                        exits=lambda r: dict(scenario.world.rooms["edges"].get(r, {})) if scenario.world else {})
            self.sim = sim_registry()[spec.name](dict(spec.params), random.Random(spec.seed), host)

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    def ready_to_finish_locally(self) -> bool:
        """Scenario done but no connection to carry @@TTE:DUMP@@ for `settle` seconds."""
        return not self.sc.end_kill and not self.dump_sent and not self.connected and self._settled()

    def ready_to_kill(self) -> bool:
        """Real clock, `[end] kill`: settled and every line received by then answered; no dump is sent."""
        return bool(self.sc.end_kill) and not self.dump_sent and self._settled() and self._answered_by_settle()

    def mark_kill(self) -> None:
        """`[end] kill`: the runner ends tt++ by a signal instead of the dump (no state is written)."""
        self.dump_sent = True
        self._record("EVENT", event="kill", mode=self.sc.end_kill)

    def _settled(self) -> bool:
        return self._end_reached is not None and self._now() - self._end_reached >= self._span(self.sc.settle)

    # ------------------------------------------------------------ time (real or logical)

    def _now(self):
        """Real: monotonic seconds. Logical: the clock in µs."""
        return self.clock.now() if self.clock is not None else time.monotonic()

    def _span(self, secs: float):
        """A scenario duration in `_now` units."""
        return round(secs * 1_000_000) if self.clock is not None else secs

    async def _sleep(self, secs: float) -> None:
        if self.clock is None:
            await asyncio.sleep(secs)
        elif secs > 0:
            await self.clock.sleep_until(self.clock.now() + self._span(secs))

    async def _write(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        if self.clock is None:
            writer.write(data)
            await writer.drain()
            return
        peer = self._peers.get(writer)
        if peer is None:
            writer.write(data)
            return
        view = memoryview(data)
        while view:
            room = WINDOW - (peer.submitted - self.clock.tt_read(peer.port))
            if room <= 0:
                # tt++ must read first, in its pulses: never hold the clock while waiting
                await self._wait_unheld(lambda: peer.submitted - self.clock.tt_read(peer.port) >= WINDOW, peer)
                if writer.transport.is_closing() or peer.eof:
                    return
                continue
            piece, view = view[:room], view[room:]
            writer.write(piece)
            peer.submitted += len(piece)
            self._account(peer)
        if writer.transport.get_write_buffer_size():  # the kernel took less: no drain() under a due
            await self._wait_unheld(lambda: writer.transport.get_write_buffer_size() > 0, peer)

    async def _wait_unheld(self, blocked, peer: _Peer) -> None:
        """Wait (real time, the clock released) while `blocked()`; then hold the clock again and
        resume at a pulse boundary (tt++ reading is what unblocked the send)."""
        self.clock.idle()
        while blocked() and not peer.writer.transport.is_closing() and not peer.eof:
            await asyncio.sleep(POLL_S)
            self._account(peer)
        self._account(peer)
        await self.clock.sleep_until(self.clock.now())
        await self._at_boundary()

    async def _at_boundary(self) -> None:
        """Wait (real time, the caller holds the clock) until tt++ is parked at a pulse boundary and
        the reader has read all it wrote. tt++ parks at its next pulse sleep and stays there while
        the hold lasts; once it has exited it counts as parked. A tt++ that never parks again (killed)
        leaves this waiting until the runner stops the MUD (cancellation)."""
        while not self.clock.at_boundary():
            await asyncio.sleep(POLL_S)

    def _account(self, peer: _Peer) -> None:
        """Publish mud_out = bytes the kernel accepted (not bytes handed to the transport)."""
        sent = peer.submitted - peer.writer.transport.get_write_buffer_size()
        if sent > peer.counted:
            self.clock.mud_wrote(peer.port, sent - peer.counted)
            peer.counted = sent

    def _account_all(self) -> None:
        for peer in list(self._peers.values()):
            if peer.submitted > peer.counted:
                self._account(peer)

    def _close(self, writer: asyncio.StreamWriter) -> None:
        writer.close()
        peer = self._peers.get(writer) if self.clock is not None else None
        if peer is not None and not peer.closed:
            peer.closed = True
            if not peer.eof and not writer.transport.get_write_buffer_size():
                # the reader sees the EOF asynchronously: keep this instant until it has handled it
                self.clock.set_due(("closing", peer.port), self.clock.now())
            self.clock.mud_close(peer.port)

    def _mark_end(self) -> None:
        self._end_reached = self._now()
        if self.clock is not None:
            # armed now, in the step that ends the scenario: the clock cannot run past it
            self.clock.set_due(SETTLE, self._end_reached + self._span(self.sc.settle))
            if self._end_evt is not None:
                self._end_evt.set()

    def mark_local_finish(self) -> None:
        self.dump_sent = True
        self._record("EVENT", event="local_finish")

    # ------------------------------------------------------------ lifecycle

    def start(self) -> int:
        self._thread = threading.Thread(target=self._run, name="fakemud", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("fake MUD failed to start")
        return self.port

    def stop(self) -> None:
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(5)
        self._flush_cs()
        self._wire.close()

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        except Exception as exc:  # pragma: no cover - surfaced in verdict
            self.errors.append(f"fakemud crashed: {exc!r}")
            self._ready.set()
        finally:
            self._loop.close()

    async def _main(self) -> None:
        if self.clock is not None:
            return await self._main_logical()
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        watcher = asyncio.create_task(self._end_watcher())
        async with server:
            await self._stop.wait()
            # Close client connections before leaving the block: on python >= 3.12.1
            # Server.wait_closed() (run by __aexit__) waits for every open connection.
            watcher.cancel()
            server.close()
            handlers = list(self._handlers)
            for task in handlers:
                task.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)

    async def _main_logical(self) -> None:
        self._stop = asyncio.Event()
        self._events = asyncio.Queue()
        self._end_evt = asyncio.Event()
        if self._end_reached is not None:
            self._end_evt.set()
        self.clock.start_poller(self._account_all)
        server = await asyncio.start_server(self._handle_logical, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        workers = [asyncio.create_task(self._processor()), asyncio.create_task(self._end_watcher_logical())]
        self._ready.set()
        async with server:
            await self._stop.wait()
            self._stopping = True
            for task in workers:
                task.cancel()
            server.close()
            handlers = list(self._handlers)
            for task in handlers:
                task.cancel()
            await asyncio.gather(*handlers, *workers, return_exceptions=True)
            # As in _main: on python >= 3.12.1 Server.wait_closed() (run by __aexit__) waits for every
            # open connection, and a connection whose EOF the processor never handled (tt++ killed
            # mid-pulse, TIMEOUT) would stay open.
            for peer in self._peers.values():
                peer.writer.close()
        await self.clock.stop_poller()

    # ------------------------------------------------------------ recording

    def _record(self, direction: str, data: bytes = b"", **extra) -> None:
        if self._wire.closed:
            return
        self._flush_cs()
        row = {"t": round(time.time(), 3), "dir": direction}
        if self.clock is not None:
            try:
                row["lt"] = round(self.clock.now() / 1_000_000, 6)
            except ValueError:  # clock already unmapped (stop after a hung thread)
                pass
        self._write_row(row, data, extra)

    def _write_row(self, row: dict, data: bytes, extra: dict) -> None:
        if data:
            row["hex"] = data.hex()
        row.update(extra)
        self._wire.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._wire.flush()

    def _record_in(self, peer: _Peer, data: bytes) -> None:
        """Logical: C->S bytes, merged with the previous read of this connection at the same logical
        instant (tt++ writes a pulse's lines in one instant; the reader's split is real-time noise).
        Written when the next row is recorded, the instant changes, or the MUD stops."""
        try:
            lt = self.clock.now()
        except ValueError:
            return
        cs = self._cs
        if cs is not None and cs[0] == peer.port and cs[1] == lt:
            cs[3] += data
            return
        self._flush_cs()
        self._cs = [peer.port, lt, round(time.time(), 3), bytearray(data)]

    def _flush_cs(self) -> None:
        cs, self._cs = self._cs, None
        if cs is not None and not self._wire.closed:
            self._write_row({"t": cs[2], "dir": "C->S", "lt": round(cs[1] / 1_000_000, 6)}, bytes(cs[3]), {})

    # ------------------------------------------------------------ protocol

    async def _send(self, writer: asyncio.StreamWriter, chunks: list[Chunk]) -> None:
        for i, chunk in enumerate(chunks):
            await self._sleep(chunk.delay if chunk.delay else (CHUNK_GAP if i else 0))
            data = chunk.wire(self.codec)
            if writer.is_closing():
                return
            await self._write(writer, data)
            self._record("S->C", data)

    def _next_step(self):
        return self.sc.steps[self.steps_done] if self.steps_done < len(self.sc.steps) else None

    async def _consume(self, writer: asyncio.StreamWriter) -> None:
        step = self.sc.steps[self.steps_done]
        self.steps_done += 1
        self._record("EVENT", event="step", step=step.index, label=step.label)
        await self._send(writer, step.send)
        if step.world_room and self.sc.world is not None:
            # The server moved the character (synthetic relocation): the world continues from there.
            self._record("EVENT", event="world_teleport", src=self.room, dst=step.world_room)
            self.room = step.world_room
            self._seg_left = self._seg_draw(self.room)
            await self._send(writer, [Chunk("\n" + self._room_text() + "> ", self.sc.world.delay)])
        if self.steps_done == self.sc.end_after_step:
            self._mark_end()
        if step.disconnect:
            if self.perturb is not None and self.perturb.on("close") and self.perturb.pulses("close", 1, step.index):
                # perturbation: the close lands one pulse after the last send, not with it
                await self.clock.sleep_until(self.clock.now() + PULSE_US)
                await self._at_boundary()
            self._record("EVENT", event="server_disconnect", step=step.index)
            self._close(writer)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
        self._writer = writer
        self._record("EVENT", event="connect", n=self.connections)
        lines: asyncio.Queue = asyncio.Queue()
        n_in = n_done = 0

        async def read_lines() -> None:
            nonlocal n_in
            buf = b""
            try:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    self._record("C->S", data)
                    buf = _IAC_IN.sub(b"", buf + data)
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        self._line_times.append(time.monotonic())
                        n_in += 1
                        lines.put_nowait(raw)
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                lines.put_nowait(None)

        reading: asyncio.Task | None = None
        try:
            async with self._lock:
                step = self._next_step()
                if step and step.on == "connect":
                    await self._consume(writer)
                self._sim_rearm()
            reading = asyncio.create_task(read_lines())
            while not writer.is_closing():
                raw = await lines.get()
                if raw is None:
                    break
                # Lines still buffered after a `disconnect` step never reach the
                # (closed) server; they must not consume steps or count as unmatched.
                if writer.is_closing():
                    break
                line = raw.rstrip(b"\r").decode(self.codec, "replace")
                async with self._lock:
                    await self._line(writer, line)
                    self._sim_rearm()
                    n_done += 1
                    self._lines_done += 1
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        finally:
            if reading is not None:
                reading.cancel()
            self._lines_done += n_in - n_done  # never answered on this connection
            self._record("EVENT", event="disconnect", n=self.connections)
            if not writer.is_closing():
                writer.close()

    async def _line(self, writer: asyncio.StreamWriter, line: str) -> None:
        self._last_input = time.monotonic()
        step = self._next_step()
        if step and step.expect and step.matches(line):
            self.commands.append("<SECRET>" if step.secret else line)
            await self._consume(writer)
            return
        shown = "<SECRET>" if line == self.sc.password else line
        self.commands.append(shown)
        if line.strip() == "":
            await self._send(writer, [Chunk("> ")])
            return
        if await self._world(writer, line.strip()):
            return
        if self._sim_active():
            text = self.sim.on_line(line.strip(), self._sim_now())
            if text is not None:
                if text:
                    await self._send(writer, [Chunk(text)])
                return
        for rule in self.sc.rules:
            if self.steps_done < rule.after_step or (rule.times and rule.used >= rule.times):
                continue
            if re.search(rule.expect, line):
                rule.used += 1
                await self._send(writer, rule.send)
                return
        self.unmatched.append(shown)
        self._record("EVENT", event="unmatched", line=shown)
        await self._write(writer, self.default_reply)
        self._record("S->C", self.default_reply)

    def _seg_draw(self, node: str) -> int | None:
        """Entering a random node: the moves that stay inside it (length - 1), else None."""
        spec = self.sc.world.rooms.get("random", {}).get(node) if self.sc.world else None
        return self._rng.randint(*spec["length"]) - 1 if spec else None

    def world_step(self, src: str, d: str) -> str | None:
        """The room one move leads to (None: no exit). Inside a random node a move along one of its
        exits stays in the node until the drawn length is used up, then follows the edge."""
        dst = self.sc.world.rooms["edges"].get(src, {}).get(d)
        if dst is None:
            return None
        if self._seg_left:
            self._seg_left -= 1
            return src
        self._seg_left = self._seg_draw(dst) if dst != src else None
        return dst

    async def _world(self, writer: asyncio.StreamWriter, cmd: str) -> bool:
        w = self.sc.world
        if w is None or self.steps_done < w.after_step:
            return False
        if cmd not in LOOK:
            if cmd not in TRAVEL_VERBS:
                return False
            d = _LONG_DIRS.get(cmd, cmd)
            dst = self.world_step(self.room, d)
            if dst is None:
                return False
            self._record("EVENT", event="world_move", src=self.room, dir=d, dst=dst)
            src, self.room = self.room, dst
            self.moves.append(d)
            if self._sim_active():
                self.sim.on_move(src, dst, d, self._sim_now())
        # Leading newline + trailing prompt as the real server sends them when moves are queued
        # (seen in the captures): without it a pending `> ` glues to the next room title
        # (`> <title> - `) and the bot's `^%s%S - $` title action misses the room.
        await self._send(writer, [Chunk("\n" + self._room_text() + "> ", w.delay)])
        return True

    def _room_text(self) -> str:
        text = self.sc.world.rooms["nodes"][self.room]["text"]
        return self.sim.decorate(self.room, text, self._sim_now()) if self._sim_active() else text

    # ------------------------------------------------------------ [sim]

    def _sim_now(self) -> float:
        """Sim seconds since the fake MUD started (both clocks)."""
        span = self._now() - self._t0
        return span / 1_000_000 if self.clock is not None else span

    def _sim_active(self) -> bool:
        return (self.sim is not None and not self._sim_broken and self.steps_done >= self.sc.sim.after_step
                and not self.dump_sent)

    def sim_state(self) -> dict | None:
        return self.sim.state() if self.sim is not None else None

    def _sim_rearm(self) -> None:
        """Arm the timer for the simulator's next own event (or disarm it). Called after every event."""
        if self.sim is None:
            return
        due = self.sim.due() if self._sim_active() and self.connected else None
        if due == self._sim_armed and (due is None or self._sim_task is not None):
            return
        if self._sim_task is not None and self._sim_task is not asyncio.current_task():
            self._sim_task.cancel()
        self._sim_task = None
        self._sim_armed = due
        if self.clock is not None:
            self.clock.clear_due(SIM)
        if due is None:
            return
        if self.clock is not None:
            t_us = max(self._t0 + round(due * 1_000_000), self.clock.now())
            self.clock.set_due(SIM, t_us)
            task = asyncio.get_running_loop().create_task(self._sim_wait_logical(t_us, due))
        else:
            task = asyncio.get_running_loop().create_task(self._sim_wait_real(due))
        self._sim_task = task
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)

    async def _sim_wait_logical(self, t_us: int, due: float) -> None:
        clock = self.clock
        await clock.sleep_until(t_us)
        clock.set_due(INPUT, clock.now())
        clock.clear_due(SIM)
        self._post(("sim", None, due))
        self._handoff()

    async def _sim_wait_real(self, due: float) -> None:
        await asyncio.sleep(max(0.0, due - self._sim_now()))
        async with self._lock:
            if self._sim_task is asyncio.current_task():
                self._sim_task = None
            await self._sim_event(due)
            self._sim_rearm()

    async def _sim_event(self, due: float) -> None:
        """The simulator's event at `due`, unless stale (its due changed) or the run is over."""
        if due != self._sim_armed or not self._sim_active() or not self.connected:
            self._record("EVENT", event="sim_stale", due=due)
            return
        self._sim_armed = None
        # max: the logical instant is the due rounded to µs, which may fall just short of it
        text = self.sim.fire(max(self._sim_now(), due))
        nxt = self.sim.due()
        if nxt is not None and nxt <= due:
            # a simulator that does not consume its event would fire forever at one instant
            self.errors.append(f"simulator {self.sc.sim.name!r}: fire({due:g}) left due() at {nxt:g}")
            self._sim_broken = True
        if text:
            await self._send(self._writer, [Chunk(text)])

    def _answered_by_settle(self) -> bool:
        """Real: every client line received by the settle time is answered (or dropped)."""
        due = self._end_reached + self.sc.settle
        return self._lines_done >= sum(1 for t in self._line_times if t <= due)

    async def _end_watcher(self) -> None:
        if self.sc.end_kill:  # the runner ends tt++ by a signal (ready_to_kill)
            return
        while not self.dump_sent:
            await asyncio.sleep(0.1)
            if not self._settled() or not self._answered_by_settle():
                continue
            writer = self._writer
            if writer is None or writer.is_closing():
                continue
            async with self._lock:
                writer.write(DUMP_LINE)
                await writer.drain()
                self._record("EVENT", event="dump")
                self.dump_sent = True

    # ------------------------------------------------------------ logical clock (design §4-§5)

    def _post(self, event: tuple) -> None:
        self._events.put_nowait(event)

    def _handoff(self) -> None:
        """After queueing events under the INPUT due: keep it only while the processor is idle with
        work queued (it holds the clock itself, then clears INPUT). A processor sleeping behind a
        scheduled send must not be blocked by the lines queued behind it."""
        if not (self._proc_waiting and not self._events.empty()):
            self.clock.clear_due(INPUT)

    async def _handle_logical(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        clock = self.clock
        self.connections += 1
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
        self._writer = writer
        peer = _Peer(writer.get_extra_info("peername")[1], writer)
        self._peers[writer] = peer
        clock.set_due(INPUT, clock.now())  # before the accept is visible: the connect step runs first
        clock.mud_accept(peer.port)
        self._record("EVENT", event="connect", n=self.connections)
        self._post(("connect", peer))
        self._handoff()
        buf = b""
        try:
            while not writer.is_closing():
                data = await reader.read(65536)
                if not data or writer.is_closing():
                    break
                clock.set_due(INPUT, clock.now())  # before the ack: tt++ waits for these lines
                clock.mud_read(peer.port, len(data))
                self._record_in(peer, data)
                buf += data
                buf = _IAC_IN.sub(b"", buf)
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    self._post(("line", peer, raw.rstrip(b"\r").decode(self.codec, "replace")))
                self._handoff()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except asyncio.CancelledError:
            if self._stopping:
                return
            raise
        if self._stopping:
            return
        peer.eof = True
        clock.set_due(INPUT, clock.now())
        clock.clear_due(("closing", peer.port))
        clock.mud_eof(peer.port)
        self._post(("eof", peer))
        self._handoff()

    async def _processor(self) -> None:
        """Every connect / line / EOF / settle event, one at a time in arrival order."""
        try:
            await self._process_events()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # surfaced in the verdict, not lost in gather()
            self.errors.append(f"fakemud processor crashed: {exc!r}")
            raise

    async def _process_events(self) -> None:
        clock = self.clock
        while True:
            if self._events.empty():
                clock.idle()
                self._proc_waiting = True
                try:
                    event = await self._events.get()
                finally:
                    self._proc_waiting = False
            else:
                event = self._events.get_nowait()
            await clock.sleep_until(clock.now())  # hold this instant while the event is handled
            await self._at_boundary()  # react only between tt++ pulses, after all its input
            clock.clear_due(INPUT)
            kind, peer = event[0], event[1]
            if kind != "settled" and self.perturb is not None and self.perturb.on("lat"):
                what = f"{kind}|{event[2]}" if kind == "line" else kind
                self._seen[what] = self._seen.get(what, 0) + 1
                late = self.perturb.pulses("lat", LAT_MAX, what, self._seen[what])
                if late:  # perturbation: handled `late` pulses after it arrived (in order)
                    await clock.sleep_until(clock.now() + late * PULSE_US)
                    await self._at_boundary()
            try:
                if kind == "connect":
                    step = self._next_step()
                    if step and step.on == "connect":
                        await self._consume(peer.writer)
                elif kind == "line":
                    # Lines after a `disconnect` step never reach the (closed) server.
                    if not peer.writer.is_closing():
                        await self._line(peer.writer, event[2])
                elif kind == "eof":
                    self._record("EVENT", event="disconnect", n=self.connections)
                    if not peer.writer.is_closing():
                        self._close(peer.writer)
                elif kind == "settled":
                    await self._finish_logical()
                elif kind == "sim":
                    if self._sim_task is not None and self._sim_task.done():
                        self._sim_task = None
                    await self._sim_event(event[2])
            except (ConnectionError, asyncio.IncompleteReadError):
                if peer is not None and not peer.writer.is_closing():
                    self._close(peer.writer)
            self._sim_rearm()

    async def _end_watcher_logical(self) -> None:
        clock = self.clock
        await self._end_evt.wait()
        await clock.sleep_until(self._end_reached + self._span(self.sc.settle))
        clock.set_due(INPUT, clock.now())
        clock.clear_due(SETTLE)
        self._post(("settled", None))
        self._handoff()

    async def _finish_logical(self) -> None:
        """Settled at this instant (the processor holds the clock): dump in-band, or hold the clock
        for the runner to type tte_finish (local finish, design §5)."""
        if self.dump_sent:
            return
        if self.sc.end_kill:
            # hold the clock for the runner to deliver the signal (released right after it)
            self.clock.hold()
            self.mark_kill()
            self.local_finish.set()
            return
        writer = self._writer
        if writer is not None and not writer.is_closing():
            await self._write(writer, DUMP_LINE)
            self._record("EVENT", event="dump")
            self.dump_sent = True
            return
        self.clock.hold()
        self.mark_local_finish()
        self.local_finish.set()
