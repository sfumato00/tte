# tt-v3

TinTin++ MUD bot engine with a toy demo world. Before editing or reviewing `.tin`, load
[tintin-expert](.codex/skills/tintin-expert/SKILL.md) (syntax, lint, tests). Architecture, contracts,
conventions: [.trellis/spec/backend/](.trellis/spec/backend/index.md).

## Running tt++ (safety)
- Run `tt++` only through the e2e harness `e2e/tte` ([docs/e2e-testing.md](docs/e2e-testing.md)):
  sandbox copy, fake credentials, private tmux server, network tools blocked. Never start `tt++`
  directly from an agent, never point a test at a non-localhost server.
- Never commit credentials or deployment settings: `config_local.tin` (the `Servers` table), profile
  files under `Config[PROFILE_BASE]` and `state.conf` stay untracked (`.gitignore`).

## Verification (every `.tin` change)
1. `e2e/tte verify` must exit 0. In one pass it runs `tte unit` (must report `new failures: 0`;
   known failures live in `e2e/unit-baseline.json`; never add entries to make a change pass),
   every scenario in `e2e/scenarios/` once on the working tree with coverage (real bot vs the fake
   MUD), `tte diff` against `HEAD` (base runs come from a content-addressed cache), and the coverage
   gate against `e2e/coverage-floor`. Then:
   - read `verdict.json` of any non-PASS run;
   - read `diff.md` and explain every reported change as intended or fix it ("changed" alone is not
     a failure; unexplained changes are);
   - raise `e2e/coverage-floor` when coverage rises; never lower it to make a change pass.
     Exemptions (`e2e/coverage-exempt.tsv`, ≤ 5%) need a reviewer's approval per entry.
   The single commands (`tte unit`, `tte run`, `tte diff`, `tte coverage`) stay available for
   focused runs; `tte diff --no-cache` reruns every base run.
   Scenarios run on a logical clock by default (waits cost no real time). Run
   `e2e/tte verify --perturb 2` instead (must exit 0) when a change touches `#DELAY` / `#TICKER` /
   `@Epoch` / `@MicroEpoch` / whole-second comparisons, the command engine or throttle,
   `#SCRIPT` / `#SYSTEM`, a scenario's `delay` / `settle` / `world.delay`, or the e2e clock
   itself: every scenario also runs at 2 seeded variations of timing; a perturbed failure gates only
   when the base passes at that seed (read `verify.md`; `tte run <name> --seed S` replays one).
   `e2e/tte verify --clock real` stays a manual check
   ([clock modes](docs/e2e-testing.md#clock-modes---clock)).
2. New server-text behaviour needs a scenario. The demo world is fictional, so its scenarios are
   hand-written with `synthetic = true` and a `synthetic_reason`; synthetic scenarios count toward
   coverage only through their `[[assert]]`s ([coverage](docs/e2e-testing.md#coverage)).
3. Lint every changed `.tin` file explicitly, including new files (a no-target run skips untracked
   files): `bash .codex/skills/tintin-expert/lint.sh path/to/file.tin`. Exit 0 = no new ERRORs vs
   `.codex/skills/tintin-expert/baseline.tsv`; WARNs don't fail the run, but review them and the
   changed code path. Never refresh the baseline to make a change pass.
4. Game specifics (server text, commands, rooms, the game's charset) go into the overlay
   (`Config[OVERLAY]`, example `demo/overlay.tin`) and reach the engine through its ports
   (`GamePort`, [docs/task-workflow.md](docs/task-workflow.md) "Busy probe port" / "Game ports"),
   never into `core/`, `models/`, `pkg/` or `tasks/abstract/`.

## Hard constraints (detail in the linked owner)
- Write canonical `Char[State][*]` only in hook handlers, never in `#ACTION`; hooks are idempotent;
  use `Events`, never `EVENTS`. An `#ACTION` only publishes `Events[...]`: game server text lives in
  the overlay (or pattern files it READs as class `event_bus`), engine-level client text in `pkg/event_bus/`. Accumulating scanners (an adapter's room,
  inventory or listing scanners) only record; they never branch or send
  ([contracts](.trellis/spec/backend/architecture-contracts.md)).
- Never write `Vitals[…]` directly; use `vitals_spend` / `vitals_gain` / `vitals_set`
  (`pkg/pkg_vitals_ledger.tin`, [contracts](.trellis/spec/backend/architecture-contracts.md)).
- Send MUD commands only through `CE {…}` (queues when throttled) or `cmd_transient` (drops when
  throttled), both in `pkg/pkg_command_engine.tin` ([contracts](.trellis/spec/backend/architecture-contracts.md)).
  Log only through `Info` / `Warn` / `Error` / `Debug` (`pkg/pkg_print.tin`, [logging](.trellis/spec/backend/logging-guidelines.md)).
- SQL only through `pkg/pkg_db.tin`, never `sqlite3` directly. `@SqlEscape{}` every interpolated value,
  pass SQL double-braced, use `*ExecTxn`; never write `BEGIN`/`COMMIT`/`PRAGMA` ([DB](.trellis/spec/backend/database-guidelines.md)).
- [docs/task-workflow.md](docs/task-workflow.md) is the task framework authority. Changes to
  `pkg/pkg_task.tin`, task states, drivers, refresh scheduling, cooldown, room/travel transitions,
  teardown or the task module contract MUST update it and add or extend a unit test under `tests/`
  in the same change. `_task_pump` is the only dispatch entry; never call `task_run` directly.

## Repository map ([detail](.trellis/spec/backend/directory-structure.md))
- `main.tin` READs `demo/main.tin`, which loads `config.tin`, `core/core.tin` and `pkg/pkg_connect.tin`
  and defines `conn`. `core/core.tin` loads the engine (`models/`, `pkg/`), then the overlay
  `Config[OVERLAY]` once. Tasks live in `tasks/`; tests in `tests/`; the harness in `e2e/`.
- State root: untracked `state.conf` (see `state.conf.example`, default `./.state`). It holds the
  `#CLASS WRITE` state files and `$Config[STATE_DB]` (ephemeral runtime state, never configuration).
