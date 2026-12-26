# Regression tests

Use `tests/*.test.tin`. Run them with the e2e harness, never with `tt++` directly:

```bash
e2e/tte unit                       # all tests, one cloned sandbox per test, in parallel (-j)
e2e/tte unit print_hold capture_log # selected tests (names, globs or substrings)
```

Each test must print `<NAME> PASS` or `<NAME> FAIL…` (NAME = file name in upper
case) and end with `#END {\};`; a test that never ends is reported as TIMEOUT (default
30 s, `--timeout`), one that prints no verdict or reads a missing file as ERROR.
Results land in the run directory `unit-<id>` of the generated `.e2e-runs` tree:
`summary.json`, and per test `tests/<name>/output.txt`. Exit codes and the known-failure
baseline (`e2e/unit-baseline.json`, never extended to make a change pass) are in
`docs/e2e-testing.md`.
Do not unit-test configuration files.

## Writing a test

- Inject `Events[…]` to exercise fan-out, or `Hooks[…]` to isolate a consumer
  (`tests/sig_keepalive.test.tin` writes `Hooks[COMMAND][EMPTY][SIG]`).
  Use `#SHOW {raw server line};` / `#SHOWME` only when testing an action pattern itself.
- Hook handlers must tolerate repeated identical writes. Distinct step values
  (`1`, `2`, `3`) help tracing; they are not required to fire an update handler.
- Start every test with the shared kit `tests/lib/kit.tin`: `TestBegin {NAME}`, then
  `Fail` / `Expect` / `TestEnd`. Do not define them in the test. `tests/kit_selftest.test.tin`
  guards the kit itself with raw `#IF` + `#SHOWME`; keep it passing when you change the kit,
  and never check the kit with the kit (a selftest written that way passes with a neutered `Expect`).
- Opt-in stubs from the kit: `TestStubLog {silent|record}` (record: `Test[log][Warn][count]`,
  `Test[log][Warn][last]`, per level), `TestStubCE` (`CE` and `cmd_transient` record
  `Test[cmd][count|last|list]`; nothing is sent), `TestClock {start} [step]` + `TestTick {n}`
  (deterministic `Epoch` / `MicroEpoch`), `TestStubTaskDelay` (`task_delay` as a plain named
  `#DELAY`, `Test[task_delay][NAME]` records the seconds), `TestStubLoadm` (`loadm` reads nothing;
  each skipped name is counted in `Test[skipdep][NAME]` and printed once as `SKIPDEP NAME`, which
  `tte unit` lists per test). Call them right after `TestBegin`, BEFORE reading real modules and
  before your own custom stubs of the same names: a stub replaces whatever is already defined,
  and a stub called after a real module replaces production code. `pkg/pkg_print.tin` loads
  standalone (needs only `@Epoch`), so load it instead of stubbing logging when the output does
  not matter.
- To assert what reaches the server, define test aliases named after the server verbs, so the
  real `CE` / `Cmd` path and its history run (`tests/command_engine_idle.test.tin` defines
  `look`); count `#EVENT {SEND OUTPUT}` only to catch any other line (an unknown word goes there
  in the harness; its `%0` ends with `\r`, see [runtime](runtime.md)).
- A test that reads a task module directly bypasses `_task_load`: load its `Task[DEPENDENCY]`
  packages yourself, or use `TestStubLoadm` so the skips are listed.
- Shared assertion helpers (`ExpectFile`, `ExpectMissingFile`, `ExpectFileContains`,
  `ExpectNonEmptyFile`, `ExpectGreater`, `ExpectAtLeast`, `ExpectNear`) live in the kit too. Add
  a new generic helper there, with a pass and fail probe in `kit_selftest`, not as a local copy.
- Keep module-specific stubs local to the test. Load only required modules, not
  `core/core.tin`; inspect load-time side effects.
- Files a test writes (state DBs, logs, reports) go under the sandbox-relative
  `./.state/test/<test-name>/` (create or clear it first, as `tests/incident_logging.test.tin`
  does), never an absolute `/tmp` path: tests run in parallel and every run shares `/tmp`.

## Timers

- `e2e/tte unit` runs on real time, and a `#TICKER` never fires there (gts, no session):
  call the ticker's alias instead (`_command_engine_drain`, [runtime](runtime.md)).
- Use named `#DELAY` blocks for timing-dependent assertions and cancel pending timers at
  cleanup. Due one-shots fire in name order, not due order: a check after a pending production
  delay waits longer and is named `zz_…`, a step that must run before it is named `aa_…`.
  Chain each step from the previous one; count repeating timers by event, not in a window.
  The kit's rules are in its header (`tests/lib/kit.tin`).
- `TestNowUs VAR` reads real wall time in microseconds whatever `TestClock` does; read it before
  the trigger of a production `#DELAY` to bound real time.
- `TestDeadline NAME SECONDS LABEL` arms (or re-arms) `zz_NAME_deadline`: when it fires the
  test fails with LABEL and ends, so a missing event shows as FAIL, not TIMEOUT. Re-arm it at
  each awaited event; `TestDeadlineOff NAME` cancels it.
- To type a line at the terminal (`RECEIVED INPUT`, char / line mode), run
  `#SYSTEM {sh tests/lib/type_keys.sh line '…'}` from a `#DELAY` (tt++ reads the keys only in its
  main loop, after the file is loaded); the script types only into the test's own tte tmux
  server and refuses any other (`type_keys.sh check` prints the guard verdict). Typed keys go to
  the active session; a background session's `#SHOWME` (a `Fail` line) is not shown, so assert
  once the typed-to session is gone. Make it gone: `#ZAP` it before the checks and `TestEnd`
  (guard with `#INFO {SESSIONS} {SAVE}`). Never rely on a `#RUN` child exiting by then: a `#RUN`
  from a foreground `#DELAY` stays the active session until its child ends, and the sandbox shim
  can outlive a fixed delay under load (`ERROR no PASS/FAIL line`).

## Sweeps and minimal surface

- Do not add a per-case check for a property a generated sweep already covers. The sweeps:
  `action_overlap` (every `#ACTION` under `pkg/`, `tasks/` and `core/`: overlap and duplicate patterns),
  `hook_registry` (every fan-out of `pkg/hooks/hooks.tin` publishes its declared leaves once,
  in order) and `task_module_read` (every file under `tasks/` leaves no name outside class
  `task_module` after teardown). `tte unit` writes the first two fixtures under the generated
  `tests/generated/`; see `docs/e2e-testing.md`.
- A check that asserts caller wiring ("X calls Y before Z") is not a duplicate of Y's own test.
  Delete a check as duplicate only after a scratch mutation turns the remaining owner red and no
  mutation you can find turns only the deleted check red.

## Change gates

- Migration / refactor gate (also for changes to tests or the kit): if no test pins the
  current behaviour, add a characterization test first. Then compare every test's
  `<NAME> PASS|FAIL` lines and its full `output.txt` (timestamps masked) before and after:
  run `e2e/tte unit` before the change, then `e2e/tte unit --compare <that run dir>` after it.
  Verdict lines alone miss a replaced stub that silences a test's `Warn` / `Error` output.
- A new test must fail on the old code: put the old body back (or drop the guard) and see it
  go red. Two asserts that pass on old code:
  - Re-read guard (`#IF {&{X} == 0}`): set a non-default value before the re-read and expect
    it after; expecting the default passes even without the guard.
  - Order assert: a regex such as `quit[\s\S]*save[\s\S]*quit` also matches a log where the
    middle step came late and a retry followed. Pin adjacency instead.
- Keep the repository's `#END {\};` ending; do not fix its apparent brace imbalance.
  The linter's brace count skips `#END` lines (`.codex/skills/tintin-expert/lint.pl`).

## Example

A port-driven consumer tested in isolation (shape of `tests/sig_keepalive.test.tin`): the kit
records `CE`, the test writes the hook leaf directly and varies the overlay's port.

```tintin++
#NOP {pkg/pkg_sig.tin: on an empty queue, queue GamePort[KEEPALIVE]; unset or empty = nothing.};
#CLASS {test_kit} {READ} {./tests/lib/kit.tin};
TestBegin {MY_KEEPALIVE};
TestStubLog {record};
TestStubCE;

#CLASS {sig} {READ} {./pkg/pkg_sig.tin};

#VARIABLE {GamePort[KEEPALIVE]} {tk_alive};
#VARIABLE {Test[cmd]} {{count}{0}{last}{}{list}{}};
#VARIABLE {Hooks[COMMAND][EMPTY][SIG]} {1};
Expect {$Test[cmd][count]|$Test[cmd][last]} {1|tk_alive} {the port's value is queued};

#VARIABLE {GamePort[KEEPALIVE]} {};
#VARIABLE {Test[cmd]} {{count}{0}{last}{}{list}{}};
#VARIABLE {Hooks[COMMAND][EMPTY][SIG]} {1};
Expect {$Test[cmd][count]} {0} {an empty port sends nothing};

#UNVARIABLE {GamePort};
#VARIABLE {Test[cmd]} {{count}{0}{last}{}{list}{}};
#VARIABLE {Hooks[COMMAND][EMPTY][SIG]} {1};
Expect {$Test[cmd][count]} {0} {no port sends nothing};

TestEnd;
#END {\};
```
