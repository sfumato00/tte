# E2E testing (`e2e/tte`)

`e2e/tte` is the only sanctioned way to execute tt++ in this repository. It runs the bot code
headlessly in an isolated sandbox and writes every result to files, so an AI agent (or a human)
can verify a change without a live session, without a real server, and without real accounts.

```bash
e2e/tte doctor               # check prerequisites (python >= 3.11, tt++, tmux, sqlite3, git, bash, clang, make)
e2e/tte verify               # the AGENTS.md gate in one pass: unit, scenarios + coverage, diff vs HEAD
e2e/tte verify --perturb 2   # + every scenario at 2 seeded timing variations (see Clock modes)
e2e/tte verify --clock real  # on real time: unit, scenarios + coverage, no diff (manual check)
e2e/tte unit [name…]         # run tests/*.test.tin
e2e/tte run --all            # boot the real bot against the fake MUD, all scenarios
e2e/tte run demo_login       # one scenario (directory name under e2e/scenarios/)
e2e/tte diff                 # side effects of the working tree vs HEAD, all scenarios
e2e/tte coverage <run-dir>   # definition-level coverage of a `run --coverage` directory
e2e/tte hooks [--check]      # hook registry: regenerate / check the fan-out leaf blocks
e2e/tte cache warm|prune|stats  # run cache of diff / verify
e2e/tte clean --older-than 7    # prune old run directories (also automatic, see Housekeeping)
e2e/tte reap [--dry-run]     # kill tte tmux servers whose tte process is gone (also automatic)
```

Requirements: python ≥ 3.11 (override with `TTE_PYTHON`), tmux, sqlite3, git, bash, clang (builds the
logical clock, the default of `run` / `diff` / `verify`), make plus the tt++ build dependencies (macOS:
brew `pcre2`, `gnutls`, `zlib`; Debian: `libpcre2-dev`, `libgnutls28-dev`, `zlib1g-dev`). The logical
clock is injected with `DYLD_INSERT_LIBRARIES`, which only macOS honours; elsewhere run with
`--clock real` (or `TTE_CLOCK=real`).

### tt++ binary

Every harness tt++ run (unit, run, diff, verify) uses the patched tt++ that a deployment uses:
`third_party/tintin/` (pinned upstream 2.02.61 tarball + `patches/*.patch`, see its README), built by
`scripts/build_tintin.sh` into `<git common dir>/tte-ttpp/<id>/` (normally `.git/tte-ttpp`) on first
use and shared by every worktree (`e2e/ttekit/ttbuild.py`; `<id>` is a hash of the tarball, the
patches and the script, so a change to any of them builds a new one). `tte doctor` prints the path and
whether the pool-release patch is in. The run cache keys on the binary's bytes, so a new build re-runs
the base runs once.

- `TTE_TTPP=/path/to/tt++` runs another binary instead (a stock tt++ for comparison, an ASan build from
  `scripts/build_tintin.sh --asan <prefix>`).
- `TTE_POOL_KEEP=<n>` is passed on as `TTV3_POOL_KEEP` (the sandbox drops every other `TTV3_*`): the
  number of freed pool strings tt++ keeps for reuse (default 4096); `-1` restores stock behaviour.
  `tests/ttpp_pool_release.test.tin` fails with `-1` and prints SKIP on a stock binary.

## Safety model

Every tt++ run happens in its own sandbox under the run root `.e2e-runs` (gitignored):

| Guard | How |
|-------|-----|
| No secrets | The tree is a copy of `git ls-files -co --exclude-standard` minus local state and credential files (`log`, `state`, `.state`, `config_local.tin`, `state.conf`, `*.db*`). An empty profile directory and an empty `config_local.tin` are generated; the bot logs in with a fake profile (`[meta] user` / `password`, default `e2etest` / `E2eTest1`). |
| No shared state | Generated `state.conf` (`TTV3_STATE_ROOT=./.state`): every database and state file the run creates lives inside the sandbox tree. |
| No network | `curl`, `wget`, `socat`, `ssh`, `scp`, `sftp`, `nc`, `ncat`, `telnet` are shims on `PATH` (`e2e/harness/shim.sh`) that record the call in `external_calls.jsonl` and exit 126. |
| Localhost only | `e2e/harness/entry.tin` points every `Servers[*]` entry at `127.0.0.1` and the fake MUD's port and drops `Proxy` right before `conn`. |
| No foreign tmux | tt++ runs in a private tmux server (`tmux -L tte-…`), so nothing in the run can type into a real session. |
| No hangs | Wall-clock timeout per run; the private tmux server is killed. |

Limitation: shims only catch tools resolved through `PATH` (an absolute `/usr/bin/curl` bypasses them).

## Unit tests

```bash
e2e/tte unit                          # all tests, 12 in parallel (longest first), 30 s timeout each
e2e/tte unit vitals_ledger 'cmd_*'    # names, globs or substrings
e2e/tte unit -j 8 --timeout 60 --keep
e2e/tte unit --compare <unit-run-dir> # refactor gates G1-G3 against an earlier run
```

- Each test gets its own cloned tree (`state.conf`, `.state/`, `log/` are CWD-relative). Verdict: the
  `<NAME> PASS` / `<NAME> FAIL…` line printed by the test (NAME = file name in upper case). No line →
  `ERROR`; `#READ … FILE NOT FOUND` → `ERROR`; no exit before the timeout → `TIMEOUT`.
- A test using the kit's `TestStubLoadm` prints `SKIPDEP <name>` once per stubbed `loadm`; the summary
  lists them under the test (`skipped deps (loadm stub): …`, `results[].skipped_deps` in
  `summary.json`). Those packages did not run in that test.
- Artifacts: `unit-<id>/summary.json` in the run root (`git_rev`: tested `HEAD`, `+dirty` when tracked
  files differ) and `tests/<name>/{output.txt,tty.log,external_calls.jsonl}`. Trees of passing tests
  are deleted unless `--keep`.
- `--compare <run-dir>` (take the reference run BEFORE the change): per test G1 status, G2 the ordered
  `<TAG> PASS|FAIL…` lines, G3 the whole `output.txt`, both sides masked like `tte diff`. Writes
  `compare.md`. A G1 or G2 difference exits 1; G3 differences are listed only: explain each one.
- Exit code: 0 when every non-PASS result is a known failure in `e2e/unit-baseline.json` with the same
  status and no selected test with a baseline entry passes; 1 on any new failure or when a baseline
  entry now passes (remove the entry: that is the acceptance); 2 when nothing matched or on a harness
  error. Never add entries to make a change pass.

Writing tests: see [testing](../.codex/skills/tintin-expert/references/testing.md). Every test uses the
shared kit `tests/lib/kit.tin` (`TestBegin` / `Expect` / `TestEnd`, opt-in stubs), guarded by
`tests/kit_selftest.test.tin`. `run` / `diff` do not see code that no scenario runs: refactors of such
code need characterization unit tests, compared with `--compare`.

### Timers in unit tests

`tte unit` runs on real time, so a test timer races the CPU. In tt++ 2.02.61 a named `#DELAY` is a
one-shot ticker: every one-shot due in a pass fires in **name** order (`strcmp`), not due order; its due
time is tt++'s clock at creation plus the wait, and re-arming a pending one truncates fractional
seconds (`#UNDELAY` it first). Every timer wait follows:

- W1 event first: check a production effect where it happens (a stub, a callback); a "not before
  X s" claim is a lower bound on `TestNowUs`, read **before** the trigger (`ExpectAtLeast`).
- W2 follow: a check of one pending production delay is created after its trigger, waits longer
  (plus a margin) and is named `zz_<test>_<step>`, so a same-pass tie fires production first.
- W2b lead: a test step that must run before a pending production delay waits less and is named
  `aa_<test>_<step>`.
- W3 repeating timers: assert at the Nth event and gaps ≥ the interval, never a count in a window.
- W4 windows ("nothing fires") only where no production timer that could cause it is pending.
- W5 each step creates the next; no check scheduled from load time.
- W6 an awaiting test keeps a `TestDeadline` (`zz_<name>_deadline`), re-armed at each awaited
  event and off during windows, so a missing event is a FAIL, not a TIMEOUT. (No production `#DELAY` /
  `#TICKER` name starts with `zz` or `aa`.)

### `#ACTION` overlap detector

tt++ fires one `#ACTION` per line (lowest priority number, then pattern sort order) and a second
`#ACTION` with the same pattern replaces the first ([runtime](../.codex/skills/tintin-expert/references/runtime.md)).
`tests/action_overlap.test.tin` replays every `#ACTION` in the `pkg`, `tasks`, `core` and `missions`
directories (top-level and nested, tracked and untracked) against every sample line; a line matched by
2+ patterns fails unless it is reviewed.

- Fixture: when `action_overlap` is selected, `tte unit` generates its files under `tests/generated/`
  in the sandbox (gitignored, never stale). `e2e/ttekit/actions.py` builds the inventory, one synthetic
  line per pattern, the server text of every scenario and the sample values of `$VAR` patterns
  (`VARIABLE_SAMPLES`; an unmapped variable is an error). Matching is tt++'s own: one verbatim replica
  per pattern, each line is shown, the winner killed and the line re-shown until nothing fires. A
  generator error becomes an `action_overlap` FAIL.
- Allow-list `tests/fixtures/action_overlap.allow.tsv`: `winner_pattern<TAB>loser_pattern<TAB>reason`,
  patterns verbatim. The row pins the winner (`wrong winner` otherwise); a row no sample exercises
  fails as `stale allow entry`. Add a row only for an intended or harmless overlap, with a `#NOP` note
  at the code; otherwise narrow the pattern, merge, or route through `Events[…]` / `Hooks[…]`.
- Sample overrides `tests/fixtures/action_overlap.samples.tsv`: `pattern<TAB>line`, for a pattern
  whose synthetic line is wrong or too generic.
- Duplicates (one pattern text at 2+ source sites) always fail and cannot be allow-listed.
- Failure lines: `ACTION_OVERLAP FAIL: <kind>: …` with file:line, `{pattern}`, the sample line and its
  source. Kinds: `unlisted overlap`, `wrong winner`, `stale allow entry`, `stale sample`, `duplicate
  pattern`, `no sample for …` (add an override), `fixture not generated or generator failed`, `oracle
  broken` (a harness bug).
- Blind spots: lines where tt++ glues the prompt (`> `) onto server text are not sampled; `#ACTION`s
  outside the scanned directories (e.g. in `demo/overlay.tin`) are not checked.

### Hook registry

The fan-outs of `pkg/hooks/hooks.tin` (`#EVENT {VARIABLE UPDATED Events[…] / Exception[…]}` writing
`Hooks[…]` leaves) are generated from declarations. Fan-out files: `pkg/hooks/hooks.tin` (required) and
every other `pkg/hooks/*.tin` in name order (e.g. one your overlay READs for its own sources); a source
has one fan-out across all files. A module that subscribes a leaf declares it in its own file as a
top-level line directly above the subscriber's `#EVENT` (or above the top-level definition holding a
nested subscriber), and never edits the generated leaf lists:

```
#NOP {hook-leaf <source> <key> <order>[ first][ last][ after:<ref>,…][ before:<ref>,…][ -- <reason>]};
```

- `<source>`: the fan-out's `Events[…]` / `Exception[…]` variable; `<key>`: the full `Hooks[…]` key (its
  file must hold `#EVENT {VARIABLE UPDATED <key>}`); `<order>`: an integer 1–9999, unique in the source
  (keys are written in increasing order; leave gaps).
- Constraints are checked, never used to sort: `after:` / `before:` name another key by its last
  segment or full key (a trailing `?` makes the ref optional); `first` / `last` = before / after every
  other key not named in its own constraints. Each constraint needs `-- <reason>`.
- Each fan-out carries the marker `#NOP {hook-fanout <source> <value>};` on the line above its `#EVENT`
  (the value every leaf is written with); `hooks.tin` also declares the framework keys (bare keys,
  `[task]` slots, leaves without a subscriber). Guards and `#SWITCH` stay hand-written; the body holds no
  `#NOP` or blank line.
- `e2e/tte hooks` rewrites the leaf block of every marked body; `--check` writes nothing and exits 1 on
  an error or a stale block; `--show <source|all>` prints order, key, declaring `file:line` and reason;
  `--golden <tsv>` and `--extract [file]` compare / print write orders.
- Drift check: `tests/hook_registry.test.tin` (fixture `tests/generated/hook_registry.fixture.tin`,
  generated by `tte unit`) fails on a generator error or a stale block, then fires every fan-out once
  and compares the writes with the declared order. Lint R019 fails a fan-out `#EVENT` in `pkg/hooks/`
  without its marker. Errors name the fix; non-canonical spellings are errors, never skipped.
- Example, from `pkg/pkg_print.tin`, then `e2e/tte hooks`:

  ```
  #NOP {hook-leaf Events[SESSION][DISCONNECTED] Hooks[SESSION][DISCONNECTED][print] 5 first -- cleanup_session drops a held tail unprocessed: show the queued log lines before the other leaves log};
  ```
- On a rebase conflict in `hooks.tin`: resolve the declarations, take either side, run `e2e/tte hooks`.

## Scenarios (fake MUD)

`e2e/tte run` boots the real bot exactly like a deployment (`main.tin`, or the scenario's `[meta]
main`, then `conn <user>`) inside a sandbox, but every `Servers[*]` entry points at a local fake MUD
that plays a scripted scenario. When the scenario ends, the fake MUD sends `@@TTE:DUMP@@`;
`e2e/harness/entry.tin` then dumps all tt++ state and exits.

```
run-<scenario>-<id>/    (in the run root)
  verdict.json          PASS | FAIL | TIMEOUT | ERROR, every assert with actual value, unmatched commands
  commands.txt          every line the bot sent, in order (passwords → <SECRET>)
  wire.jsonl            raw bytes both directions + events; `t` real time, `lt` logical time
  tty.log, session.log  tt++ screen output / session text log
  state.json            all tt++ variables of session s1 and gts (Profile[password] masked)
  defs.json             s1/gts #ACTION/#ALIAS/#FUNCTION/#EVENT/#TICKER: KIND|name → sha1 of the body
  state_db.sql          sorted dump of .state/state.db
  files.json            files created/modified/deleted in the tree
  external_calls.jsonl  blocked curl/socat/ssh/… attempts
```

Exit code: 0 all PASS, 1 any FAIL, 2 any TIMEOUT/ERROR. `--keep` keeps the sandbox tree; `--ref <rev>`
runs the product code of another revision with the current harness and scenarios. `-j N` (default 8
on the logical clock, 12 on real time) runs N scenarios at once, each in its own sandbox, port, tmux
socket and worker process (`TTE_INPROC=1` runs them in the `tte` process, for debugging). A scenario
with `[meta] serial = true` runs alone after the pool: mark one only when its verdict differs between
`-j 1` and `-j 4` runs (measured, not guessed).

### Current scenarios

The current scenarios run the demo world (`demo/main.tin` + `demo/overlay.tin`, a toy adapter over a
fictional UTF-8 server):

| Scenario | Covers |
|---|---|
| `demo_login` | `Login:` → name + password burst → welcome → `LOGIN_COMPLETE`, `Session[READY]` 1, prompt fan-out; no `[Error]` at boot (overlay, busy probe, game ports defined) |
| `demo_task_pump` | `task demo` (`tasks/task_demo.tin`, LOCAL driver, no room) through `_task_pump`: one `wind bear` via CE, its answer → COMPLETE → teardown, end published |
| `demo_ce_throttle` | the throttle line closes the CE gate (queue cleared), a CE send while closed is held, the busy probe (`GamePort[BUSY_PROBE]`) is answered → `THROTTLE_REOPENED`, the held command drains |

### Clock modes (`--clock`)

`run`, `diff`, `verify` and `cache warm` take `--clock logical` (default; `TTE_CLOCK` overrides the
default) or `--clock real`. `tte unit` always runs on real time. `verdict.json` records `clock` and,
on the logical clock, `logical_s` (bot seconds the scenario took).

| | `logical` (default) | `real` |
|---|---|---|
| Time of tt++ and the fake MUD | one shared logical clock: waits (`#DELAY`, `#TICKER`, step `delay`, `settle`) cost no real time | wall clock |
| Injected | `e2e/fakeclock/logicalclock.c` (built with clang on first use) + `TTE[CLOCK]` = `logical` in the harness params (fixed `RANDOM SEED` per session) | nothing |
| Repeatability | two runs of the same tree give identical commands, state, wire and `logical_s` | phase noise between runs |
| `[meta] timeout` | caps the logical clock (bot seconds); a stalled clock also ends at the real timeout | real seconds |

How it works: tt++ sleeps only in the main-loop `select` of each 10 ms pulse. The interposer turns
that call into "wait until the fake MUD has caught up, advance the clock one pulse, return";
`gettimeofday` / `time` return the shared clock. The fake MUD reacts to tt++ (its lines, a connect, an
EOF) only while tt++ is parked at a pulse boundary, so a reply or close never lands mid-pulse.
`#SCRIPT` / `#SYSTEM` children (sqlite3, sh) block tt++'s main loop, so their real run time costs no
logical time; they are most of a logical run's wall time.

A plain logical run resolves a race that depends on real latency or phase the same way every run.
Run `e2e/tte verify --perturb 2` (AGENTS.md Verification 1) when a change touches any of:

- `#DELAY`, `#TICKER`, `@Epoch` / `@MicroEpoch` or whole-second time comparisons;
- the command engine and throttle (`pkg/pkg_command_engine.tin`);
- `#CONFIG {PACKET PATCH}`;
- `#SCRIPT` / `#SYSTEM` calls (their real duration is invisible on the logical clock);
- a scenario's `delay` / `settle`;
- the clock itself (`e2e/fakeclock/`, `e2e/ttekit/lclock.py`, the clock paths of `fakemud.py`,
  `runner.py`, `ttpp.py`).

A scenario failing on the logical clock but passing on real time passed through a race: fix its fixture.

#### Seeded perturbation (`--seed`, `--perturb`)

A seed varies what real time varies, the same way every time (`e2e/ttekit/perturb.py`):

| Dimension | Variation |
|---|---|
| `phase` | start = whole second + 10 ms × 0..99 |
| `rng` | tt++ `RANDOM SEED` drawn instead of 1012 (`TTE[SEED]`) |
| `lat` | each connect / line / EOF handled 0..2 pulses late, in order |
| `close` | a `disconnect` step closes 0 or 1 pulse after its sends |
| `script` | each `popen` / `system` child costs 0..2 pulses |

- Every draw is a hash of (seed, dimension, key), so one extra command shifts no other draw. Seed 0
  is the plain logical run, byte for byte.
- `e2e/tte run <name> --seed S` replays one seed (`--seed 1..32` or `1,5,9`: one run per seed;
  `--dims lat,close` narrows the dimensions). `verdict.json` records `perturb`.
- `e2e/tte verify --perturb K`: every scenario also runs plain at K seeds derived from its content. A
  failure is rerun on the base revision at the same seed: failing there too = pre-existing (listed,
  does not gate), passing = new (the `perturb` gate fails). `verify.md` lists them.
- Not covered: tt++'s own CPU time, chunks split across pulses, production network latency.
  `e2e/tte verify --clock real` stays for those, by hand.

### Writing a scenario

`e2e/scenarios/<name>/scenario.toml` (+ optional `fragments/`). Example after `demo_login`:

```toml
[meta]
name = 'my_flow'
description = '…'
timeout = 60          # seconds, whole run (bot seconds on the logical clock)
strict = true         # unmatched client commands fail the run
synthetic = true      # hand-written server text (see Synthetic scenarios)
synthetic_reason = 'the demo world is a fictional toy server; there is nothing to capture'
main = './demo/main.tin'        # entry READ instead of ./main.tin (TTE[MAIN]); tree-relative
overlay = './demo/overlay.tin'  # Config[OVERLAY] set before main loads; tree-relative
charset = 'utf-8'     # fake MUD wire codec: 'gbk' (default) or 'utf-8'; the bot's #CONFIG CHARSET is the tree's
setup = '''
#NOP tt++ code after main loads, before conn. Never reuse a bot pattern here.;
#ACTION {^TTE_MARK$} {CE {clap}};
'''
# serial = false; user = 'e2etest'; password = 'E2eTest1'; ignore = ['Some[Key]'] (paths tte diff skips)

[[step]]              # ordered; consumed by the next client line matching `expect` (re.search)
on = 'connect'        # …or by a new connection (exactly one of `on` / `expect`)
send = ['Welcome banner\n', 'Login: ']      # list = separate chunks

[[step]]
expect = '^e2etest$'
label = 'name'

[[step]]
expect = '.+'
secret = true         # logged as <SECRET>
send = ['\nWelcome.\n> ', { text = '\nTTE_MARK\n', delay = 1.0 }]   # delay before this chunk
# delay = 0.5 (added to the first chunk); disconnect = true (close after sending)

[[rule]]              # unordered, any time after `after_step` steps were consumed
expect = '^status$'
send = { file = 'status.txt', delay = 1.0 }   # fragments/status.txt
after_step = 3        # times = N: answer at most N times (0 = unlimited)

[[assert]]
kind = 'state'
path = 'Session[READY]'
op = 'eq'             # exists missing nonempty (default) empty eq ne contains matches gt ge lt le
value = '1'
desc = 'what this proves'
covers = ['EVENT|pkg/pkg_session.tin|VARIABLE UPDATED Hooks[SESSION][LOGIN_COMPLETE]']   # see Coverage

[end]
after_step = 3        # scenario is over after this many steps (default: all) …
settle = 4            # … plus this many seconds (rules keep answering)
```

**End of a scenario.** The dump (`@@TTE:DUMP@@`) goes out `settle` seconds after the `after_step` step,
once every client line received by then has been answered; a line received later is not waited for.
Both clocks: on the logical clock the settle event queues behind the lines already received, on the real
clock the fake MUD reads lines in a reader task and the end watcher waits for that count.

**Pressing keys.** A scenario or unit test types into the tt++ pane as an operator would with
`#SYSTEM {sh tests/lib/type_keys.sh keys F1}` (tmux key names: `F1`, `S-F1`, `PPage`, `End`, `C-r`, `Tab`,
`Enter`, `Left`) or `… text 'TEXT'` (literal, no Enter). Both return once the bytes are in the pane tty's input queue
(else they print `TYPE_KEYS TIMEOUT`), so tt++, blocked in `#SYSTEM` meanwhile, reads them in its next pulse; the
script refuses any tmux server but the run's own `tte-*` one. In a scenario, call it from `#DELAY`s under an
`#ACTION {^TTE_GO$}` in `setup` so they run in `s1` (the session on screen, whose macros and buffer the keys reach),
one key per delay, and read the effect in a later delay. `tests/type_keys.test.tin` checks the helper.

| Assert kind | Ops |
|---|---|
| `state` | as above, on `path` in `session` (default `s1`, or `gts`); a missing path passes only `missing` |
| `commands` | `contains` (default), `not_contains` (value = a command or a list), `contains_in_order` (a list, gaps allowed), `count` (value = a command; `n`, or `min` / `max`) |
| `unmatched` | `empty` (default), or `n` = the exact count |
| `session_log`, `tty` | `contains` (default), `not_contains`, `matches`, `not_matches` (`re.M`; a `matches` across lines must not assume adjacency) |
| `file` | `path` = a tree-relative file (must stay inside the tree), ops as `session_log`; a missing file fails every op |
| `external_calls` | `empty` (default), `count` with `n`, otherwise `value` = a tool that was called |
| `connections` | `n` exact, else `min` (default 1) |
| `steps` | every step was consumed |
| `capture_log` | `path` = the bot's capture log, optional `until`: the log equals the wire up to that text |
| `sim` | `path` = a dot path into the `[sim]` simulator's final `state()`, ops `exists missing eq ne contains matches` |

Server text (inline strings and fragment files) is UTF-8 with escapes: `\xNN` raw byte (telnet IAC,
`\x1b` for ANSI colour), `\n` newline (sent as CRLF), `\r`, `\t`, `\\`; it is sent in the `[meta]
charset`. `@x.txt` and `{ file = 'x.txt' }` refer to the scenario's own `fragments/`, `@shared/x.txt`
to a `_shared` directory next to the scenario directories; a fragment must stay inside its directory.
Per client line the order is: ordered step, then the `[world]` room graph and the `[sim]` simulator
when the scenario has them, then rules, then the fake MUD's default reply (`What?` and a prompt).

**Simulators (`[sim]`, task `11-23-pvp-nk-sim`).** A scenario may attach one stateful simulator
(`e2e/ttekit/sim.py`): Python code for what steps, rules and a room graph cannot play (actors that fight,
follow, wake up on their own time).

```toml
[sim]
name = 'toy'          # a registered simulator (the game adapter's SIMULATORS, or sim.register in tests)
after_step = 5        # it sees nothing before this many steps were consumed
seed = 0              # its random.Random
params = { every = 1.0 }   # passed to its factory; unknown names should be refused by the simulator
```

- Order per client line: ordered step → world → **sim** → rules → the default reply. `on_line` returns
  the answer, `""` (answered, nothing sent) or `None` (not answered here: the rules answer it; the
  simulator may still have changed its state).
- Its own events: `due()` is the instant of the next one (seconds since the fake MUD started); the fake
  MUD arms one timer (logical clock: a `sim` due and a waiter task posting a `sim` event to the
  processor, handled at a tt++ pulse boundary like every other event; real clock: an asyncio task)
  and sends `fire(now)`. It is re-armed after every event; an event whose due changed meanwhile is
  dropped (`sim_stale` in `wire.jsonl`). `--perturb` (`lat`) delays sim events like lines. A
  `fire` that leaves `due()` at or before the fired instant is a simulator error (verdict `errors`).
- With a `[world]`: `decorate(room, text, now)` returns the room answer's text (actors present),
  `on_move(src, dst, dir, now)` sees each move.
- Its answers should start on a line of their own (`\n…`) when they answer a command of a burst
  (Timing matters).
- `state()` is the simulator's final state: in `verdict.json` (`sim`) and for the `sim` assert
  (`path` = a dot path, ops `exists missing eq ne contains matches`).

- **Setup pitfall.** An `#ACTION` in `setup` with a pattern the bot already uses replaces the bot's
  action. Use marker lines (`TTE_…`) sent by the server, as the demo scenarios do.
- **Timing matters.** With `#CONFIG {PACKET PATCH} {0.75}` (`config.tin`), tt++ only treats a
  newline-less prompt such as `> ` as its own line if a telnet command follows it or the next data
  arrives more than 0.75 s later; otherwise it is glued to the next response and `^`-anchored actions
  miss it. Use chunk `delay = 1.0` to model standalone commands. A bot log line (`pkg/pkg_print.tin`)
  inside that window is queued until the held prompt is processed (`tests/print_hold.test.tin`); a raw
  `#SHOWME` / `#ECHO` still ends the window.
- **State phases by `after_step`.** Rules listed first with a higher `after_step` shadow later ones
  (first match wins), so an answer can change after a step. Under `--perturb` a task cycle can still
  run on the previous phase's answer: answer repeated commands with rules too, and assert order
  (`contains_in_order`, a `session_log` `matches` across `[\s\S]*`) rather than exact counts.

## Coverage

```bash
e2e/tte run --all --coverage                # runs go under cov-<id>/<scenario>/ in the run root
e2e/tte coverage <cov-run-dir>              # → coverage.json + coverage.md in that directory
e2e/tte coverage <cov-run-dir> --min "$(cat e2e/coverage-floor)"   # the gate on its own (`tte verify` runs it)
```

**Gate (ratchet).** `--min <pct>` exits 1 when the total coverage is below `<pct>` (equal passes; a bad
run directory or exemption file exits 2). `e2e/coverage-floor` holds the total % last reached (rounded
down). Raise it when coverage rises; never lower it to make a change pass.

**Metric (definition level).** Denominator: every `#ACTION` / `#ALIAS` / `#FUNCTION` / `#EVENT` /
`#TICKER` in the `core`, `pkg`, `tasks` and `missions` directories (tracked and untracked, abbreviations
and nested definitions included, `#NOP` / `#SHOWME` / `#ECHO` text skipped), minus approved exemptions.
Your overlay's files (e.g. `demo/`) are outside the scope: not counted and not claimable. A definition
is **covered** when, in some scenario, it fired at least once **and** a PASS `[[assert]]` of that
scenario claims it with `covers`. Unit tests never count. The report gives the total and the
**capture-only** figure (scenarios without `synthetic = true`).

- **Definition ID**: `KIND|file|name` (`name` = the first argument verbatim: pattern, alias, function,
  event or ticker name); the n-th repeat of a kind and name in one file gets `#n`.
- **Fire recording**: `--coverage` instruments the sandbox copy only (`e2e/ttekit/coverage.py`): every
  definition body starts with `#LINE LOG {<run_dir>/cov.log} {<n>};`, which writes no screen or log
  output, so the verdict and dumps are unchanged. (`#DEBUG` cannot do this: it prints to the tty, has
  no `#EVENT` support and names runtime names, not source definitions.)
- **Claims** (`covers`): `KIND` and the file are literal; `*` is allowed only in the name
  (`'ALIAS|pkg/pkg_command_engine.tin|_command_gate_*'`). Malformed claims fail `scenario.load`;
  `covers` never changes an assert's verdict or identity. Claim only what the assert really checks: the
  definition must have produced the state, command, log line or file the assert reads.
- **Report**: `coverage.md` lists every assert with its claimed and attributed counts (a weak assert
  claiming a whole file stands out), claims matching no definition, `fired_unattributed` (fired but
  unclaimed: the cheapest next asserts) and dead-code candidates (names that occur nowhere else; input
  for review, not proof). `unmapped_dump` means the scanner missed a definition form: fix the scanner.
- **Exemptions** (`e2e/coverage-exempt.tsv`): one row per definition,
  `id<TAB>category<TAB>reason<TAB>unlock_condition`, `#` lines are comments. At most 5% of the
  inventory; an unknown ID, a duplicate or a row over the cap exits 2. Every row needs the
  maintainer's approval.

### Synthetic scenarios

A scenario whose server text is hand-written rather than recorded from a real server sets
`synthetic = true` and a `synthetic_reason` in `[meta]`. Every scenario in this tree is synthetic (the
demo server is fictional), so new server-text behaviour gets a hand-written scenario with both keys
(AGENTS.md Verification 2). Write its text from the `#ACTION` patterns it must hit and from what your
server really sends.

- `synthetic = true` without a non-empty `synthetic_reason` fails `scenario.load` (so `tte run`
  fails); so does a `synthetic_reason` without `synthetic = true`.
- `tte run` prints `[synthetic]` after the name; `verdict.json` has `"synthetic": true` and the reason.
- Claims of a synthetic scenario count toward the total, never toward the capture-only figure. A
  definition counts only through a PASS `[[assert]]` that claims it, so a scenario that only sprays
  sample lines adds nothing.

## One-pass verification (`tte verify`)

```bash
e2e/tte verify                       # AGENTS.md Verification 1: must exit 0
e2e/tte verify demo_login            # focused run (the coverage gate needs every scenario: exit 1)
e2e/tte verify --no-cache --no-warm  # every base run afresh, no background warm-up
```

| Stage | What runs | Gate |
|---|---|---|
| unit | `tte unit` (all tests, real time, `--unit-jobs` default 4), alongside the scenarios | `new failures: 0` |
| scenarios | every scenario once on the working tree, instrumented for coverage (`-j`, `--clock`) | every verdict PASS |
| diff | logical clock only: the same runs as candidates against `--base` (default `HEAD`); base samples from the run cache | no harness error; every change listed for explanation |
| perturb | only with `--perturb K`: every scenario at K seeds; failures rerun on the base at the same seed | no new failure |
| coverage | `tte coverage` over the candidate runs | total ≥ `e2e/coverage-floor` |

Output: `verify-<id>/` in the run root with `verify.md` (gate table, changed scenarios), `verify.json`,
`cand/` (a coverage run directory) and `diff/diff.md`. Exit code 0 = every gate passed (diff changes do
not fail it, but each one needs an explanation), 1 = a gate failed, 2 = harness error. After exit 0 a
niced background `tte cache warm --coverage` (`--warm-jobs`, default 2) fills the cache for the working
tree, so that committing this content leaves `HEAD` with its base samples.

`--clock real` runs unit, the scenarios and coverage only: no diff, no base runs, no warm-up. A
real-time diff stays available by hand: `tte diff --clock real <scenario>`.

## Side-effect diff

```bash
e2e/tte diff                         # all scenarios, working tree vs HEAD
e2e/tte diff --base main demo_login  # other base revision / selected scenarios
e2e/tte diff --no-cache              # base1 and base2 of every scenario afresh
```

Every scenario has base samples on the base revision (its product code, with the current `e2e/`
harness and scenarios, from the run cache where it has them) and one candidate run on the working
tree. A second base sample is taken only on real time where the candidate differs from base1: on the
logical clock repeated runs of one tree are identical, so any difference is a change. `--no-cache`
reruns every base sample. Artifacts are normalised (`<EPOCH>`, `<TIME>`, `<STAMP>`, `<RUN>`, `<PORT>`,
tt++ addresses → `<ADDR>`, the sent-command echo's window count → `<N>`) and compared per facet.
The logical clock starts at wall time, so epochs differ between a cached base and a later run: masking
hides them in text, never in a value computed from one (a hash). Keep absolute times out of a stored
hash, or hash them against another epoch of the same run:

| Facet | Compared as |
|-------|-------------|
| verdict | status and every assert |
| commands, unmatched, external_calls | ordered sequences (insert/delete/replace hunks) |
| tty, session_log | ordered sequences of screen lines (ANSI stripped) / `session.log` lines |
| state | every variable key path of `s1` and `gts` (`s1:Session[READY]`) |
| defs | every top-level definition of `s1` and `gts` (`s1:ALIAS\|CE`) → sha1 of the normalised body; `tte_*` excluded, coverage marker indexes masked |
| state_db | sets of dump lines |
| files | created/modified/deleted files with normalised content |

A `defs` change shows only hashes; read the class dumps (`state_s1/class_*.tin`) of both runs for the
body. Whatever already differs between base samples is **noise** (listed in `diff.json`, never a
change); `[meta] ignore` removes known-volatile state paths. Output: `diff-<id>/diff.md` in the run
root (read this) and `diff.json`; exit 0 = no changes, 1 = changes (explain each one), 2 = harness
error. Example (a hook writing the wrong key):

```
## demo_login — CHANGED (base1=PASS / cand=FAIL)
#### verdict
- `assert: the LOGIN_COMPLETE hook marked the session ready`: `ok` → `FAILED`
#### state
- `s1:Session[READY]`: `1` → `<absent>`
- `s1:Session[ready]`: `<absent>` → `1`
```

### Run cache

`tte diff` and `tte verify` keep PASS runs in a content-addressed cache in the git common directory
(`$(git rev-parse --git-common-dir)/tte-cache/`, shared by every worktree; 8 GiB cap, least recently
used dropped first, `TTE_CACHE_MAX_GB` to change it). The key is what the sandbox can read: the bot
files (git blob hashes, so a working tree and a commit with the same content share a key), the
scenario's `e2e/` inputs (ttekit, harness, its own directory), the tt++ binary, the mode (plain or
coverage) and the clock. Not in the key: `docs/`, `.codex/`, `e2e/coverage-floor`,
`e2e/coverage-exempt.tsv`, `e2e/unit-baseline.json` and similar, so "verify, update docs and the floor,
commit" still hits the cache.

- Only PASS runs whose inputs did not change while they ran are stored; up to four samples per key;
  writes are atomic renames. A base sample is never a run of the same invocation. Cache errors only
  skip the store.
- `e2e/tte cache warm [--coverage] [--ref REV] [name…]` fills entries (logical 1 sample, real 2);
  `e2e/tte cache prune [--max-gb N]`; `e2e/tte cache stats`. Deleting the directory is always safe.

### Housekeeping

Every `run`, `unit`, `diff`, `verify` and `cache` invocation (`e2e/ttekit/housekeep.py`):

- **Stops its own tt++.** Ctrl-C, `kill` and a closed terminal kill every tmux server the process and
  its workers started (each run directory holds `tmux.owner`, the owner's pid).
- **Reaps orphans** at start: a `tte-*` tmux server whose owner is gone; one whose owner is alive is
  never touched. `e2e/tte reap [--dry-run]` does the same by hand.
- **Prunes the run root** at most once an hour in a detached `nice` child: run directories older than
  `TTE_RUNS_KEEP_DAYS` (default 7) days, except one holding a `.keep` file, one whose run id appears in
  a text file under `.trellis/` or `docs/`, and one with a live owner. By hand: `e2e/tte clean
  --older-than DAYS [--sockets]` or `--keep N` (keep the N newest).
- **Keeps Spotlight out**: the run root and the run cache get `.metadata_never_index`; exclude
  `.e2e-runs` from editor file watching too. `TTE_NO_HOUSEKEEP=1` skips reaping and pruning.
