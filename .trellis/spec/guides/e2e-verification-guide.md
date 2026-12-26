# E2E Verification Guide (tt++ runtime)

> **Purpose**: Think through how a `.tin` change is verified at runtime, what each gate can and
> cannot see, and the traps met while building `e2e/tte`.

Owners (read these, this guide does not restate them):

- Hard constraints (tt++ only through `e2e/tte`, the verification gates, the unit baseline): `AGENTS.md`.
- Commands, flags, artifacts, scenario format: `docs/e2e-testing.md`.
- Writing unit tests, the kit and its stubs, the refactor gate: `.codex/skills/tintin-expert/references/testing.md`.
- tt++ runtime semantics (triggers, events, scope, sessions, `#WRITE`, `#ZAP`):
  `.codex/skills/tintin-expert/references/runtime.md`; server text in trigger arguments:
  `.codex/skills/tintin-expert/references/data-boundaries.md`.

## The loop

Lint every changed `.tin` file, then `e2e/tte verify` (unit, every scenario once with coverage, the
diff against `HEAD` from those runs, the coverage gate against `e2e/coverage-floor`; must exit 0), and
explain every change listed in its diff report (`docs/e2e-testing.md`, "One-pass verification"). The
single commands (`tte unit`, `tte run`, `tte diff`, `tte coverage`) remain for focused runs. A green
run is a floor: the questions below decide whether it means anything for your change.

## What the gates cannot see

- A harness bug that makes tests vacuous is silent, which is why the kit has its own raw selftest
  (`tests/kit_selftest.test.tin`). A baseline FAIL that turns PASS fails `e2e/tte unit` until its
  `e2e/unit-baseline.json` entry is removed.
- `e2e/tte diff` compares screen output (`tty`), `session.log` and definition bodies (`defs`) only for
  code that a scenario runs. A display-only regression (every log line printing a literal
  `@OutputPrefix{}`) shows in `tty` / `session_log`, but `run` still passes unless an assert reads the
  output. Pin display or log behaviour with a unit test, or with a `tty` / `session_log` assert.
- `diff` 0 changes proves nothing for code that no scenario runs. Name the unit test or scenario that
  runs the changed code; if none exists, write a characterization test first (refactor gate in
  `.codex/skills/tintin-expert/references/testing.md`).
- A test named after the code may not run it. A test that reads a task module directly bypasses
  `_task_load`, so nothing loads its `Task[DEPENDENCY]` unless the test does. A test that calls
  `TestStubLoadm` skips every `loadm`: each skipped package prints `SKIPDEP <name>` and `tte unit`
  lists it under the test ("skipped deps", `results[].skipped_deps`). A package listed there never ran.
- Output-only effects (for example the line a valueless `#VARIABLE {x};` prints) never reach
  `#ACTION`s or state; only a full `output.txt` comparison (`tte unit --compare`) pins them.
- Optimistic Vitals predictions have one owner (`pkg/pkg_vitals_ledger.tin`, contract in
  `.trellis/spec/backend/architecture-contracts.md`). A loop that stops only because the prediction
  drops shows a broken ledger as a TIMEOUT, not a FAIL.

## Making a green run mean something

- Plant a deliberate bug (mutation check) to show that a gate actually catches the regression you
  care about. Do it before trusting a green run.
- Characterization tests come before a refactor of untested code. Pin the OBSERVED values: run an
  observation pass with `#SHOWME`, then turn each value into an `Expect`. Pin suspected bugs too, so a
  silent "fix" fails the test. Avoid inputs whose output is non-deterministic (tt++ stack errors print
  memory addresses).
- A fix regression must fail on the old code: run the new scenario with `e2e/tte run <scenario> --ref
  HEAD` (or before the fix). Keep the timing margins of `[[step]]` delays at 2-3 s or more on both sides
  of any deadline the scenario races: a 0.2 s margin can pass on the old code.
- Known nondeterminism, so it is not mistaken for a regression: `@Epoch{}` has whole-second resolution
  (`pkg/pkg_datetime.tin`), so scheduling gates race second boundaries. These races are real-time
  ones: on the logical clock repeated runs of one tree are identical, so a logical diff takes no base2
  and every difference it lists is a change. Under heavy CPU load, real-time `tte diff` base samples
  miss more noise: rerun with `--no-cache` before treating a change as real. Assert minimum sequences
  (`contains_in_order`), not counts that depend on these races.
- Timing-related changes gate on `tte verify --perturb 2` (AGENTS.md Verification 1): seeded `phase` /
  `rng` / `lat` / `close` / `script` variation of logical runs, a failure counted only when the base
  passes at the same seed. Reproduce with `tte run <name> --seed S`; `--dims` narrows it to the cause.
- When a behaviour claim about tt++ rests only on `#help` text, confirm it with a throwaway probe test
  through `e2e/tte unit` before documenting or relying on it; delete the probe after.

## Coverage (`tte run --coverage`, `tte coverage`)

- The metric is definition-level: a definition counts only when it fired in a scenario **and** a PASS
  `[[assert]]` there claims it with `covers` (`docs/e2e-testing.md` "Coverage"). Claim only what the
  assert really checks: the assert reads a value the definition writes, or a command it sends. A
  definition that fires only because the scenario's own `setup` called it does not count.
- Stub test: claim a definition only if replacing it with a constant stub would make the assert fail.
  A pass-through gate observed only on the branch that lets the flow continue does not count. Neither
  does a lookup observed only on its default/empty result. Claim the gate once a scenario also drives
  the blocking branch and asserts the block.
- `#DEBUG` cannot measure this: its output lands in tty/session.log, it names only runtime names, and
  it prints nothing for `#EVENT`. Coverage injects `#LINE LOG` markers into the sandbox copy
  (`e2e/ttekit/coverage.py`), never into repo files.
- tt++ 2.02.61 `#CLASS … WRITE` dumps a pending named `#DELAY` as `#TICKER {name} {body} {secs}`.
  Parsers of state dumps must not count those as tickers.
- Stock tt++ 2.02.61 replays the first line of its previous read when a server close lands in a later pulse
  than the data. The `capture_log` assert tolerates one such line per connection end
  (`logimport._drop_eof_replays`). A `session_log` / `tty` assert on the lines just before a server
  `disconnect` can see that line twice on real time: close a pulse later (an empty chunk with a
  `delay`) or allow the repeat. The harness build has patch 0003 (`third_party/tintin/`), which removes
  the replay; the tolerance stays for capture logs from stock binaries and for `TTE_TTPP` runs.
- The gate is a ratchet: `tte coverage <run> --min "$(cat e2e/coverage-floor)"` exits 1 below the
  floor. Raise the floor when coverage rises, never lower it.

## Harness pitfalls

- `--clock real` runs (a manual check) take wall time and break when the host sleeps: a gap of minutes
  in `session.log` means the run is void, not a code failure. On macOS run it with `caffeinate -i` on
  AC power, and rerun the whole verify, since other scenarios of that run may be affected too.
- Scenario runs execute in worker processes (`e2e/ttekit/procpool.py`), one interpreter each. Debug or
  profile a run in the `tte` process with `TTE_INPROC=1`. A worker's `print` goes to the terminal
  directly, not through a caller's redirected `sys.stdout`.
- Interrupting `tte` (Ctrl-C, closed terminal, `kill`) kills its tmux servers; leftovers of a
  `kill -9` are reaped by the next `tte` run (`tmux.owner`, `e2e/tte reap`). Run directories older
  than 7 days are pruned unless they hold `.keep` or a note under `.trellis/` / `docs/` cites their
  run id.
- `[end] settle` is a fixed wait: under `--clock real` every second of it is idle wall time. Size it
  from a logical run's bot-time span plus ~1.5x, not "generously".
- The dump waits for the answers to every client line received by the settle time, on both clocks
  (`e2e/ttekit/fakemud.py`); a scenario whose assert needs a late answer of a burst still needs a
  settle that reaches past the burst's last line, not past its last answer.
- Asserting the side effect of a background `#SYSTEM {… &}` (a shim call recorded in
  `external_calls.jsonl`) is flaky on the logical clock: the scenario ends shortly after in real time
  and teardown kills the child before it runs. Fix the fixture, not the clock: after the trigger, add a
  bounded real-time poll `#SYSTEM {for … ; do test -s '$TTE[RUN_DIR]/<file>' && exit 0; sleep 0.1;
  done}` (no `$` in the shell text; a `#SYSTEM` child costs no logical time).
- Unit-test stubs of lookups drift when a config value moves to a threshold the stub does not know:
  the code rejects it silently and a `last_command`-style assertion reads the previous step's
  leftover. Pair such an assertion with an `Expect` that `Test[errors]` did not grow.
- `| tail -1` swallows a command's exit code: gate on `cmd; echo $?` or `set -o pipefail`.
- Logs under `log/` (git-ignored) can hold secrets typed in a session. Never paste logs into issues
  or prompts.
