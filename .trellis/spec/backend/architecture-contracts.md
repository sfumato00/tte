# Architecture Contracts

> The runtime pipeline every `.tin` change must respect: server text → events → hooks → state, commands
> through `CE`, optimistic Vitals through the ledger, game specifics through the overlay's ports.

---

## Overview

This file owns the event pipeline, the hook registry, `CE`, the Vitals ledger and the engine / overlay seam;
`AGENTS.md` restates the hard rules. Logging: [logging-guidelines.md](./logging-guidelines.md); tasks:
[task-framework.md](./task-framework.md); tt++ syntax and lint: `.codex/skills/tintin-expert/SKILL.md`.

---

## Event pipeline

```text
MUD line
  -> #ACTION (the game adapter)                 writes Events[...] only
  -> #EVENT {VARIABLE UPDATED Events[...]}      fans out to Hooks[...][<subscriber>]   (pkg/hooks/)
  -> #EVENT {VARIABLE UPDATED Hooks[...][...]}  the subscriber reacts; a state hook writes Char[State][...]
```

tt++ events that are not server text (session, input, output, tt++ errors) are published the same way by
`pkg/event_bus/event_bus.tin` and `pkg/event_bus/event_bus_system.tin`. The command engine publishes its own
engine-state `Events`: `Events[COMMAND][LIMIT_REACHED]` (a dropped `cmd_transient` batch),
`Events[SYSTEM][THROTTLE_CLOSED]` and `Events[SYSTEM][THROTTLE_REOPENED]` ("Server throttle gate").
Example (`demo/overlay.tin` → `pkg/hooks/hooks.tin` → `pkg/pkg_command_engine.tin`):

```tintin++
#ACTION {^...the server's too-fast line...$} {
    #VARIABLE {Events[SYSTEM][THROTTLE]} {1};
};

#NOP {hook-fanout Events[SYSTEM][THROTTLE] 1};
#EVENT {VARIABLE UPDATED Events[SYSTEM][THROTTLE]} {
    #VARIABLE Hooks[SYSTEM][THROTTLE] 1;
    #VARIABLE Hooks[SYSTEM][THROTTLE][command_engine] 1;
};

#NOP {hook-leaf Events[SYSTEM][THROTTLE] Hooks[SYSTEM][THROTTLE][command_engine] 20};
#EVENT {VARIABLE UPDATED Hooks[SYSTEM][THROTTLE][command_engine]} {
    _command_gate_close;
};
```

tt++ 2.02.61 raises `VARIABLE UPDATED` only for the base name and the written path (`Char[State][busy]`
fires `…Char` and `…Char[State][busy]`, never `…Char[State]`): react to the hook or the written path.

**A server line can arrive twice at link loss (tt++ 2.02.61).** When the server's close lands in a later
pulse than its last data, tt++ runs its stale read buffer once more before `SESSION DISCONNECTED`: the first
line of the previous read goes through `RECEIVED LINE` and every `#ACTION` again. Hooks must stay idempotent,
and counters or durable writes on a line the server sends right before closing must tolerate a repeat.
Patch 0003 (`third_party/tintin/`) fixes it; the rule holds for any stock binary.

Rules:
- **`#ACTION` only publishes `Events[...]`.** It never writes `Char[State]`, never branches on game logic,
  never sends commands. Lint `R007` warns when an `#ACTION` outside `pkg/event_bus/` writes `Char[State]`.
- **Server-text actions belong to the game adapter.** `demo/overlay.tin` defines its few patterns inline; a
  larger adapter keeps them in pattern files under `pkg/event_bus/` that its overlay READs as class
  `event_bus` (`pkg/pkg_event_bus.tin` loads only the engine part).
- **One `#ACTION` fires per line**, so check a new pattern for overlap with the existing ones
  ([runtime facts](../../../.codex/skills/tintin-expert/references/runtime.md)).
  `tests/action_overlap.test.tin` replays samples of every `#ACTION` under `pkg/`, `tasks/`, `core/` and
  `missions/`: a pattern that repeats another fails, and so does an overlap with no row pinning its winner in
  `tests/fixtures/action_overlap.allow.tsv` (hand samples: `tests/fixtures/action_overlap.samples.tsv`;
  `docs/e2e-testing.md` "`#ACTION` overlap detector"). `demo/` is not scanned.
- **A module never re-defines a pattern another file owns.** A second `#ACTION` with the same pattern
  replaces the first one's body while the class that defined it first keeps ownership, so the copy silences
  every other subscriber and `#CLASS <module> KILL` does not remove it. Subscribe instead: give the module its
  own `Hooks[<path>][<module>]` leaf ("Hook registry").
- **One key, one subscriber.** tt++ keeps one `#EVENT` per name, so a second `#EVENT` on the same hook key
  replaces the first. `[task]` is the live task's slot (`Task[EVENT_HANDLER]`, owned by `pkg/pkg_task.tin`
  and the task module): a package needs its own key, or the task handler replaces it and the task module's
  KILL removes it. The same holds for core names: defining `#EVENT {SESSION DISCONNECTED}` or a core hook name
  in a module replaces the core body; add a `[<module>]` leaf to the fan-out instead.
- **Typed input** is the one raw input event: `#EVENT {RECEIVED INPUT}` (`pkg/event_bus/event_bus.tin`)
  publishes `Events[INPUT][TYPED]` = `@InputHead{line}` (the first command's verb; for `mi` / `mission` /
  `plan` / `task` also its first argument; `<REDACTED>` when it equals the profile password), never the line,
  which can carry a secret. tt++ fires it only for a line typed at the terminal. Never define another
  `#EVENT {RECEIVED INPUT}`: subscribe to the variable.
- **Raw server-output events have one handler each.** `RECEIVED LINE` and `RECEIVED PROMPT` live in
  `pkg/pkg_capture.tin` (`RECEIVED LINE` also ends the console hold of `pkg/pkg_print.tin`; both set `Line[TAIL]`,
  1 while the line is a newline-less tail, which an `#ACTION` ending in a bare number must not read), `PACKET PATCH`
  in `pkg/pkg_print.tin`; `CATCH PROCESSED LINE`, `SEND OUTPUT` and `SESSION *` in
  `pkg/event_bus/event_bus.tin`. Never add a second handler for any of these names.
- **Canonical character state** (`Char[State][*]`) is written only in hook handlers, never in an `#ACTION`
  and never in a module's alias (lint `R016` warns outside `pkg/event_bus/` and `tests/`).
- **Hooks are idempotent.** The same value can be written again; a handler must give the same result.
  When repeats must stay distinguishable, publish a sequence counter (`Events[SYSTEM][ERROR][SEQ]` in
  `pkg/event_bus/event_bus_system.tin`) or a counter the consumer compares (`Events[DEMO][WOUND]` in
  `demo/overlay.tin`, read by `tasks/task_demo.tin`). Fan-out is synchronous on the same line, so a
  subscriber reads the values the action stored with no added delay.
- Variable names are case-sensitive: `Events`, never `EVENTS` (lint `R008`).

### Hook registry

`pkg/hooks/hooks.tin` holds the engine's fan-outs. The leaf block of each fan-out is **generated**: never
edit it by hand.

- The line directly above each fan-out `#EVENT` is its marker, `#NOP {hook-fanout <source> <value>};`
  (lint `R019` errors on a fan-out under `pkg/hooks/` without one).
- A subscriber declares its leaf in its own file, next to its `#EVENT`:
  `#NOP {hook-leaf <source> <key> <order>[ first][ last][ after:<ref>,…][ before:<ref>,…][ -- <reason>]};`.
  Constraints are checked assertions on the orders, never a sort, and each needs a reason. A ref ending in
  `?` (`after:travel?`) is checked only when that key is declared.
- `e2e/tte hooks` writes every marked block from the declarations, sorted by order
  (`e2e/ttekit/hooks.py`). `tte unit` regenerates its check (`tests/hook_registry.test.tin`): a stale or
  hand-edited block, or a declaration error, fails there with the fix in the message.
- Declarations are read from `pkg/`, `core/`, `tasks/`, `missions/`, `plans/`, `api/`, `main.tin` and
  `config.tin`. Framework keys (bare keys, `[task]` slots, dynamic owner leaves, keys subscribed only outside
  the scanned tree) are declared in the fan-out file itself. An adapter's own event sources get their own
  fan-out file `pkg/hooks/*.tin` (the generator takes them in name order after `hooks.tin`; your overlay READs
  it); a source has one fan-out across all.
- Guards (`#IF … #RETURN` prologues, such as the `Events[INITIATION][COMPLETE]` 1-only fan-out), `#SWITCH`
  and comments stay hand-written.

### Accumulating scanners (allowed exception)

A game adapter may need `#ACTION`s that accumulate data across lines (a room listing, an inventory, a status
block). Such a scanner may accumulate, but it must not branch or send: it publishes once the block ends
(usually at the next prompt) and the subscribers act. A scanner class that is READ per block and KILLed at
its publish must not own anything that has to outlive one block. Keep a cached value until its block is
complete, then reset and derive it in the same publish step: a header that clears a derived value lets
anything running in between (a task cycle, a hook) read the half-parsed state.

---

## Sending commands: `CE`

- MUD commands go through `CE {cmd1;cmd2}` (`pkg/pkg_command_engine.tin`), the default path. It only appends
  to `Command[COMMAND][QUEUE]`; the drain (`_command_engine_drain`, run from
  `#DELAY {ce_drain_wake}` that `_command_drain_arm` arms when there is work; unit tests call it directly) dispatches the
  queue under `Command[THROTTLE]` (`T` seconds, `MAX` commands; set in `core/core.tin`). So a command is
  **not sent yet** when `CE` returns, and when the bucket is full it **waits in the queue**.
- `CE {#3 n}` queues three `n`. The prefix needs at least one digit (`#%+1..d`).
- A `CE` body holds MUD commands and aliases only. It is split on `;` and run later, so tt++ control flow
  cannot live in it: put `#IF` outside and call `CE` inside each branch. `CE` refuses any other `#`-command
  with an `Error`. An alias must not `CE` a command with its own name: the drain re-enters it and loops.
- The one sanctioned alternative is `cmd_transient {cmd1;cmd2}`. It is **not** exempt from the throttle: it
  sends at once through `Cmd`, which records the commands in `Command[HISTORY]`, and when the batch does not
  fit under `Command[THROTTLE][MAX]` (or the gate is closed) it **drops the whole batch** and sets
  `Events[COMMAND][LIMIT_REACHED]` (the `Warn` shows only with `$Config[DEBUG]` 1). Use it when a command is
  only worth sending now (the task refresh probe, a busy nudge); use `CE` when it must go out eventually.
- Lines that must reach the server together go into one bot alias queued through `CE`. When it drains, the
  alias sends them in one `Cmd {a;b}` call if the bucket has room for all of them (`HISTORY[SIZE] + n <
  THROTTLE[MAX]`), otherwise it re-queues itself. The drained alias counts 1 in the history itself.
- **Stale aliases.** `CE` remembers the first word of an entry that starts with `_` and is a defined alias at
  that moment (`Command[QUEUED_ALIAS]`). If that alias no longer exists when the entry drains (`task off` or a
  replacing load killed `task_module`), the drain drops it with a `Debug` instead of sending the name to the
  MUD as text. Other text starting with `_` (a password) was never an alias and goes out unchanged.
  `_command_alias_defined` is an exact, quiet `#ALIAS {name}` lookup (identifiers only).
- **Owners.** Every queued entry has an owner, `Command[COMMAND][OWNER][n]`, aligned 1:1 with `QUEUE`
  (`-` = none), stamped from `OwnCtx`: `T<gen>` inside a task cycle, `W<walk>` for a walk's moves, `D<seq>`
  for the revive walk (`pkg/pkg_death.tin`), `C<seq>` for one leave-combat loop (`CombatAndBusyCheck`,
  `core/functions.tin`). A `#N` expansion and a nested `CE` inherit it; the drain runs an owned entry inside
  its owner and drops an entry of a dead task generation or walk (`Debug`). Only `CE`, the drain,
  `command_clear_queue`, the gate close and `_command_withdraw {owner}` edit the two lists. Whoever sets
  `OwnCtx` restores the caller's value. The drain counts the live task's entries (`@CommandTaskSent{}`), the
  logic watchdog's "own command" progress (`docs/task-workflow.md` "Resource ownership", "Faults").
- **Resident classes** (`@_TaskKeepClass{}`: the engine's `TASK_KEEP_CLASSES` in `pkg/pkg_task.tin` plus
  `TASK_KEEP_EXTRA`, which your overlay sets in class `overlay`; the engine never defines it because every
  task load re-reads class `task`) are never KILLed by a task end. A package `#DELAY` / `#TICKER` armed at
  runtime goes in its runtime class (`#CLASS <pkg>_rt {ASSIGN} {…}`, lint R024) so `killm` removes it
  and a hot reload keeps it pending. `ASSIGN` expands variables
  and functions of its argument as it runs: a check that must happen when the timer fires belongs in an alias
  the timer calls.
- `Command[HISTORY][SIZE]` is always the sum of `cnt` over `Command[HISTORY][QUEUE]`; only `Cmd`,
  `_evacate_history` and `_command_gate_open` write it. The drain writes 0 on every pass while the history is
  empty: that write is the keepalive (`Events[COMMAND][EMPTY]` → `pkg/pkg_sig.tin` sends
  `GamePort[KEEPALIVE]` when set). Code that sets the history (tests included) sets the queue and SIZE
  together (`tests/command_engine_idle.test.tin`).
- **Bare sends.** Anything sent outside `CE` / `cmd_transient` (`#SEND`, a bare command in an alias body)
  bypasses the throttle, `Command[HISTORY]` and the gate, so the bot can exceed the server's rate limit. The
  login answers in `pkg/pkg_session.tin` are bare by design (`GamePort[LOGIN_PREFIX]`, username, password on
  the login prompt; `y` on the take-over prompt): a credential must not be trimmed, split on `;`, refused for
  a leading `#` or held for the next drain, and the gate is open there (reset on `SESSION CONNECTED`).
- A word that is no alias goes to the MUD as text: log through `Warn`, never through an undefined alias.

### Server throttle gate

A MUD that refuses commands beyond its bucket answers with a "too fast" line and pauses for a few seconds;
sending more does not shorten the pause. The adapter publishes that line as `Events[SYSTEM][THROTTLE]` and
the probe's answer as `Events[SYSTEM][THROTTLE_PROBE_ANSWER]` (both in `demo/overlay.tin`). The gate
(`pkg/pkg_command_engine.tin`):

- **Close** on the first throttle line (`[command_engine]` leaf → `_command_gate_close`):
  `Command[GATE][CLOSED]` 1, the CE queue cleared once, `Events[SYSTEM][THROTTLE_CLOSED]`
  `{CLOSES}{SIZE}{OWNERS}` (the distinct owner tags it cleared), one `Warn`, the probe starts. Later throttle
  lines are no-ops.
- **Close counter**: `Command[GATE][CLOSES]` (per session, never reset), read with `@CommandGateCloses{}`. A
  flow that records it when it queues a sequence knows a close cleared the sequence when it has moved. A
  sequence queued while closed is held, not cleared. `command_clear_queue` outside a close does not move it;
  to detect any clear, check that a marker entry is still queued with `@CommandQueued{<entry>}`.
- **While closed** (`@CommandGateOpen{}` 0): `CE` requests are held (appended, not drained),
  `cmd_transient` batches dropped (`LIMIT_REACHED`), direct `Cmd` calls dropped except the probe
  (`Command[GATE][PROBING]`).
- **Probe**: `GamePort[BUSY_PROBE]` through `Cmd` every `Command[GATE][PROBE_T]` (2) s, a self-re-arming
  named `#DELAY {command_gate_probe}`; it never gives up while connected; one `Warn` after
  `Command[GATE][WARN_T]` (30) s. Without the port nothing is probed and the gate stays closed until the
  session ends.
- **Reopen** on any probe answer: history emptied (the bucket restarts from 0), probe stopped, one `Info`
  with the pause length, then `Events[SYSTEM][THROTTLE_REOPENED]` once. Its subscribers (`[death]`, `[task]`)
  each read only their own tag in `Events[SYSTEM][THROTTLE_CLOSED][OWNERS]` and re-drive themselves
  (`docs/task-workflow.md` "Faults"). While the gate is open, the answer subscriber is a single early return:
  keep subscribers of frequent lines cheap and publish a separate event for the rare transition.
- **Reset** on `SESSION CONNECTED` / `DISCONNECTED`: open, no probe, no `Info`.
- **Dropped callbacks**: clearing the queue also drops bot aliases queued through `CE`. There is no generic
  save-and-replay (an owner tag says whose an entry was, not how to redo it); each owner re-drives itself from
  its tag, the close counter or a marker entry. A command the server refused after it was sent is not seen by
  any queue-based recovery.

---

## Optimistic Vitals: the ledger

`Vitals[...]` holds the canonical values from the adapter's last status parse. Right after a module queues a
command that costs or gains something it may predict the change, only through `pkg/pkg_vitals_ledger.tin`:

```tintin++
vitals_spend KEY 50;    #NOP Vitals[KEY] -= 50;
vitals_gain  KEY 10;
vitals_set   KEY VALUE; #NOP stored verbatim, not evaluated;
```

Never write `Vitals[...]` directly. Lint `R020` (ERROR) allows `#VARIABLE` / `#MATH` / `#LIST` / `#FORMAT` /
`#CAT` / `#REPLACE` / `#UNVARIABLE` on `Vitals` only in the ledger, the adapter's canonical parser file the
rule exempts (`bash .codex/skills/tintin-expert/lint.sh --list`), `models/` and `tests/`
(`tests/vitals_ledger.test.tin`).

---

## Engine and overlay

`core/core.tin` READs the file `Config[OVERLAY]` names once, as the resident class `overlay`, after every
engine module. The overlay READs its own modules under their own class names. Contract
(`docs/task-workflow.md` "Busy probe port", "Game ports"; `tests/overlay_load.test.tin`):

- **`OverlayLoaded`** is its last line. Unset after the READ (missing or truncated file) → one `Error`,
  never a silent fallback. An unset `Config[OVERLAY]` is an `Error` too.
- **`GamePort[BUSY_PROBE]`** is required: a harmless command the server always answers. Unset → one
  `Error`; the throttle gate then never reopens and `CombatAndBusyCheck` never sees a free round.
- **Game ports**: the aliases `travel_ensure`, `travel_abort`, `travel_stop`, `travel_unload`, `loc_probe`, `drain_hint_pin` and
  the functions `@Travel{}`, `@TravelStopping{}`, `@TravelBanUntil{}`, `@IsRoomEqualToCurrentRoom{}`, `@LocNeedsProbe{}`, `@DrainRoom{}`. The engine
  calls them by name and defines no default (a redefined name keeps the class that defined it first, so a
  default in a re-READ engine file would take the adapter's body back). A missing alias would go to the MUD
  as text and a missing function stays literal, so a loaded overlay that lacks any of them is one `Error`
  naming each. Optional, not checked: `@EmergencyExitActive{}` (read by `pkg/pkg_fault.tin` only behind
  `&{Quit[EMERGENCY]}`).
- **`TASK_KEEP_EXTRA`**: the classes your overlay adds that no task end may KILL.
- **Optional `GamePort` keys** (unset or empty = the engine does nothing for it):

| Key | Read by | Use |
|-----|---------|-----|
| `KEEPALIVE` | `pkg/pkg_sig.tin` | command queued when the history empties |
| `LOGIN_PREFIX` | `pkg/pkg_session.tin` | answer sent before the username (e.g. an encoding choice) |
| `LOGIN_MODULE` | `pkg/pkg_session.tin` | `loadm` target after every login |
| `SURRENDER` | `pkg/pkg_task.tin`, `core/functions.tin` | sent before the busy probe when a fight is suspected |
| `REFRESH_PROBE` | `pkg/pkg_task.tin` | the task refresh's first command (`cmd_transient`) |
| `BUSY_NUDGE` | `pkg/pkg_task.tin` | `cmd_transient` while a fight task (`Task[COMBAT_GATE] 0`) is busy |
| `ECHO_HIDE` | `pkg/pkg_helper.tin` | a sent command containing it is not echoed |
| `KILL_INCIDENT_TASKS` | `pkg/pkg_log.tin` | task names during which a kill attempt is an incident |
| `TASK_PARAM` | `pkg/pkg_task.tin` | `<a>_<b>` task names whose `task a b <arg>` reads `task_a_b.tin` with `Task[ARG]` |
| `REPEAT_DEATH_OK` | `pkg/pkg_fault.tin` | plan / task names whose repeat death does not halt |
| `DEATH_ROOMS`, `DEATH_HOME`, `DEATH_STOP` | `pkg/pkg_death.tin` | the revive walk's start nodes, target and stop room |
| `SCAN_CLASS` | `pkg/pkg_callback.tin`, `pkg/pkg_death.tin` | the class loaded while a room scan is in flight |

`demo/overlay.tin` is the minimal adapter: the server charset, the login / welcome / prompt / throttle /
probe-answer `#ACTION`s that publish `Events`, `GamePort[BUSY_PROBE]`, no-op stubs for the nine game ports
(`@Travel{}` 0 refuses every walk; no room is ever current, so a task with `Task[ROOM]` ends ABORT) and `OverlayLoaded`. A real adapter
keeps the same shape, usually split into files it READs.

---

## Other mandatory boundaries

| Concern | Go through | Spec |
|---------|-----------|------|
| SQL | `pkg/pkg_db.tin` wrappers | [database-guidelines.md](./database-guidelines.md) |
| Console output | `Info` / `Warn` / `Error` / `Debug` (`pkg/pkg_print.tin`); never a raw `#LINE IGNORE {#SHOW …}`, which swallows a held prompt | [logging-guidelines.md](./logging-guidelines.md) |
| Incidents and evidence | `IncidentRecord` (`pkg/pkg_logging.tin`) | [logging-guidelines.md](./logging-guidelines.md) |
| Loading and unloading a module (task 12-10-hot-reload-engine) | `class_read {class} {file} [{optional}]` / `class_kill {class}` (`pkg/pkg_reload.tin`), never a raw `#CLASS … READ / KILL` (lint R023; exempt: the engine, `tests/`, `e2e/probe/`, the entry bootstrap line). The hot reload replays what `class_read` recorded; state that must survive it: `state_init {Path} {default}`; a start command at the top of an entry file: `#IF {!@ReloadActive{}}`; a body that creates a delay / ticker / event / variable at runtime opens the module's runtime class `#CLASS {<class>_rt} {ASSIGN} {…}` (lint R024, task 12-10-hot-reload-runtime-classes): the reload never KILLs an `*_rt` class, `class_kill` kills it with its base | `pkg/pkg_reload.tin`, `tests/reload_engine.test.tin`, `tests/reload_runtime.test.tin` |
| Task lifecycle | `pkg/pkg_task.tin`; `_task_pump` is the only dispatch entry, never call `task_run` directly | [task-framework.md](./task-framework.md) |
| Starting a plan or mission | `plan <name>` / `mission <name>`; they exclude each other | [task-framework.md](./task-framework.md) |
| Game commands, rooms, classes, names | `GamePort[...]` and the game ports of your overlay, never a literal in an engine file | "Engine and overlay" above |
| Unexpected death, disconnect, stalled task | the fault package (`pkg/pkg_fault.tin`); a module claims its own death with `fault_claim_death`, declares a planned one with `death_expect` (`pkg/pkg_death.tin`) and marks a final quit with `fault_no_resume`; never its own revive or resume of an unclaimed death | [error-handling.md](./error-handling.md), `docs/task-workflow.md` "Faults" |
| Login-time startup that needs the room | `Hooks[INITIATION][COMPLETE][startup]`, not `Hooks[SESSION][LOGIN_COMPLETE]`: `LOGIN_COMPLETE` fires before the room is known, and every login resets `Events[INITIATION][COMPLETE]` to 0 until the adapter sets it 1 | `pkg/hooks/hooks.tin` |

---

## Common Mistakes

- Writing `Char[State][...]` inside an `#ACTION` "because it is simpler".
- Copying a pattern into a module, or defining one inside an alias body, "to react directly": it replaces
  the owner's body for every other subscriber. Same for an `#EVENT` with a core handler's name.
- Editing a generated fan-out block in `pkg/hooks/hooks.tin` instead of declaring a `hook-leaf` and running
  `e2e/tte hooks`.
- A hook handler that is not idempotent (a counter incremented on every write without a sequence guard).
- Writing `Vitals[...]` directly after queuing a command instead of using `vitals_spend`.
- `#SEND` / raw command text instead of `CE {…}`; `cmd_transient` for a command that must not be lost.
- Blaming a change for a timing difference seen in a streak of runs. Consecutive runs start at almost the
  same fraction of a second, so anything that compares whole-second `@Epoch{}` values flips in streaks;
  compare the run phases of base and candidate, or use `e2e/tte verify --perturb 2`
  ([../guides/e2e-verification-guide.md](../guides/e2e-verification-guide.md)).
