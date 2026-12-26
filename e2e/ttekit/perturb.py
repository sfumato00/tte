"""Seeded perturbation of logical-clock runs (task 10-21-lclock-perturb, design.md).

A logical run delivers every fake-MUD action at a pulse boundary, starts at a whole second, seeds
tt++'s random generator with 1012 and lets `#SCRIPT` / `#SYSTEM` children cost no time. Real time
varies each of these. A `Perturb` varies them too, repeatably: every draw is a hash of
(seed, site, key…), never one shared stream, so a draw at one site does not shift the others and the
same seed means the same variation on two revisions as far as their executions agree.

Dimensions (each on its own switch, `--dims`):

  phase  start = whole second + 10 ms × (0..99)                 runner.run_scenario
  rng    tt++ RANDOM SEED drawn instead of 1012                 params TTE[SEED], harness/entry.tin
  lat    each connect / line / EOF handled 0..LAT_MAX pulses late    fakemud._process_events
         (keyed by the event and its occurrence: `line|hp|3`)
  close  a `disconnect` step closes 0 or 1 pulse after its sends      fakemud._consume
  script each tt++ popen / system costs 0..SCRIPT_MAX pulses, paid at the next pulse boundary
         (keyed by the call's ordinal; drawn in C)              e2e/fakeclock/logicalclock.c

Seed 0 (or no dimension) is today's logical run, byte for byte.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

DIMS = ("phase", "rng", "lat", "close", "script")
PULSE_US = 10_000
LAT_MAX = 2      # pulses; calibrated in design.md §5
SCRIPT_MAX = 2   # pulses per child process; calibrated in design.md §5
SCRIPT_BIT = 1   # clock map header pert_dims (logicalclock.c LC_PERT_SCRIPT)


def _h64(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest(), "little")


@dataclass(frozen=True)
class Perturb:
    seed: int = 0
    dims: frozenset = field(default_factory=lambda: frozenset(DIMS))

    def __post_init__(self):
        bad = set(self.dims) - set(DIMS)
        if bad:
            raise ValueError(f"unknown perturbation dimension(s) {sorted(bad)}; known: {', '.join(DIMS)}")

    @classmethod
    def parse(cls, seed: int, dims: str | None = None) -> "Perturb":
        names = DIMS if not dims else tuple(d.strip() for d in dims.split(",") if d.strip())
        return cls(int(seed), frozenset(names))

    def on(self, dim: str) -> bool:
        return self.seed != 0 and dim in self.dims

    def draw(self, site: str, *key) -> int:
        """A 64-bit value for one decision; same (seed, site, key) → same value."""
        return _h64("|".join([str(self.seed), site, *map(str, key)]))

    def pulses(self, site: str, most: int, *key) -> int:
        """0..most pulses for one decision."""
        return self.draw(site, *key) % (most + 1) if most > 0 else 0

    def as_dict(self) -> dict:
        return {"seed": self.seed, "dims": sorted(self.dims)}


def parse_seeds(spec: str) -> list[int]:
    """`7`, `1..32` or `1,5,9` → seeds (0 = unperturbed)."""
    out: list[int] = []
    for part in str(spec).split(","):
        lo, sep, hi = part.strip().partition("..")
        try:
            out += list(range(int(lo), int(hi) + 1)) if sep else [int(lo)]
        except ValueError:
            raise ValueError(f"seed must be N, A..B or A,B,…, not {spec!r}") from None
    if not out or any(s < 0 for s in out):
        raise ValueError(f"seed must be N, A..B or A,B,… of non-negative integers, not {spec!r}")
    return out


def seeds_for(key: str, k: int) -> list[int]:
    """The K seeds of one scenario's content (its plain logical run-cache key; decision D2): the same
    content always gets the same seeds, other content other seeds. Never 0 (0 = off)."""
    return [1 + _h64(f"{key}|{i}") % (2**31 - 1) for i in range(1, k + 1)]
