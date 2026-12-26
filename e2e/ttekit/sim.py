"""Stateful scenario simulators (`[sim]`, task 11-23-pvp-nk-sim).

A scenario may attach one simulator: a Python object that plays a stateful part of the game the
ordered steps, the stateless rules and the room graph cannot (actors that fight, follow, wake up).
The fake MUD gives it every client line after `[sim] after_step` steps (order per line: ordered
step → world → sim → rules → the default reply), lets it add lines to a `[world]` room answer, tells
it about `[world]` moves, and sends its own text at the instants it asks for (`due` / `fire`), on
the logical clock between tt++ pulses like every other fake-MUD event.

Simulators are registered by name: the game adapter's `SIMULATORS` (`ext.value`) and `register()`
(tests). A public tree has none; a scenario naming an unknown simulator does not load.

Interface (duck-typed; time is seconds since the fake MUD started, on both clocks):

    factory(params: dict, rng: random.Random, host: Host) -> simulator
    on_line(line, now) -> str | None    text answering the line, or None: not answered here (the
                                        rules answer it); the simulator may still update its state
    decorate(room, text, now) -> str    the text of a [world] room answer (actors present)
    on_move(src, dst, d, now) -> None   the character moved along a [world] edge
    due() -> float | None               the instant of its next own event, None: nothing scheduled
    fire(now) -> str                    the text of the events due at `now` ("" = nothing to send)
    state() -> dict                     its state for the `sim` assert (JSON-serialisable)

Text uses no scenario escapes: it is sent as given (GBK-encoded, "\\n" as CRLF like fragments).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from . import ext

_REGISTRY: dict[str, Callable] = {}


def register(name: str, factory: Callable) -> None:
    """Add a simulator factory (tests; the adapter uses `SIMULATORS`)."""
    _REGISTRY[name] = factory


def unregister(name: str) -> None:
    _REGISTRY.pop(name, None)


def registry() -> dict[str, Callable]:
    return {**ext.value("SIMULATORS", {}), **_REGISTRY}


@dataclass
class Host:
    """What the fake MUD offers a simulator."""
    cn: str = ""                                     # the character's name ([meta] cn)
    room: Callable[[], str] = lambda: ""             # current [world] room id ("" without a world)
    record: Callable[..., None] = lambda event, **kw: None   # a wire.jsonl EVENT row
    exits: Callable[[str], dict] = lambda room: {}   # [world] edges of a room {dir: room}


@dataclass
class SimSpec:
    """`[sim]` of a scenario."""
    name: str
    after_step: int = 0
    seed: int = 0
    params: dict = field(default_factory=dict)


def lookup(state: dict, path: str):
    """`a.b.c` in a nested dict (KeyError when missing)."""
    cur = state
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(path)
        cur = cur[part]
    return cur
