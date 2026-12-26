# Task Workflow

The authoritative specification of the task framework: `pkg/pkg_task.tin` and the resident packages around it
(`pkg/pkg_callback.tin`, `pkg/pkg_preempt.tin`, `pkg/pkg_death.tin`, `pkg/pkg_fault.tin`, `pkg/pkg_mission.tin`,
`pkg/pkg_plan.tin`, `pkg/pkg_planner.tin`).

> Maintenance rule: every change to task states, drivers, scheduling, refresh, cooldown, room/travel handling,
> teardown, preempt / fault handling or the task-module contract updates this document and adds or extends a unit
> test under `tests/` in the same change ("Change checklist").

## Ownership

- `pkg/pkg_task.tin` is the whole framework: state machine, drivers, scheduler, refresh, the travel hand-off,
  teardown and the public task helpers. Modules are policy only; they never run a competing loop.
- `tasks/abstract/task_base.tin` holds the default module contract; `tasks/task_demo.tin` is the smallest real module.
- `task a` loads `task_a.tin` from the tasks directory, `task a b` the file `task_a_b.tin` in subdirectory `a`,
  `task a b c` the file `task_a_b_c.tin` in `a/b`. `Task[NAME]` is `a_b_c`, `Task[MODULE]` `task_a_b_c`,
  `Task[SPEC]` the words (`task $Task[SPEC]` reloads it). A parameterised module is the exception: when `a_b` is in
  `GamePort[TASK_PARAM]`, `task a b c` reads `task_a_b.tin` in `a` (`Task[NAME]` `a_b`) and writes `Task[ARG]` `c`
  after the READ (the module checks it in `IsTaskConditionValid` or later); `task a b` loads the same module without it.

The loader (`_task_load`) KILLs and re-reads class `task` (every `Task[…]` default starts fresh), KILLs class
`task_module`, reads `task_base.tin` into it, then the module. No alias or function of the previous task leaks.

- `task_base.tin` starts with `#VARIABLE {Task} {}`: a module sets its `Task[…]` keys after its
  `#READ {./tasks/abstract/task_base.tin}`, as `tasks/task_demo.tin` does.
- Nest `task_base`, an abstract module or another task file with `#READ {…}`, never `#CLASS task_module READ`: a nested
  READ into the class being read closes the outer READ, and every name defined after it outlives the teardown KILL
  (`tests/class_ownership.test.tin` cases ii and v; `tests/task_module_read.test.tin` guards every task file).

Halt gate: while `@FaultHalted{}` is `1` ("Halt"), `_task_load` (after its name and `TaskReplacing` checks, so every
load: typed, mission, planner, preempt, resume), `mi <name>` and `plan_start` call `fault_start_refused {<what>}` and
return before they load or stop anything; `planner_eval` returns silently. Stops (`task off`, `mi off`,
`mi shutdown`, `plan off`) and views are not gated. The compare is literal, so without `pkg/pkg_fault.tin` (a unit
test) the gate is open.

## Resource ownership

What a task starts belongs to its generation (`Task[GEN]`), so an end reclaims exactly that and nothing of the next
task, a walk in flight or the operator. The owner context `OwnCtx` (class `command_engine`) is `T<gen>` (a task),
`W<walk>` (a walk), `D<seq>` (a revive walk), `C<seq>` (a leave-combat probe loop) or empty; whoever sets it restores
the caller's value before returning.

| Sets `OwnCtx` | To | Around |
|---|---|---|
| `_task_guarded`, `_task_delay_fire`, `_callback_fire` (TASK callback) | `T<gen>` | a setup / run / probe cycle, a `task_delay` command, a TASK callback's alias |
| `_command_engine_drain` | the entry's owner | an owned entry it runs |
| the adapter's walker | `W<walk>` | the moves of a walk |
| `_death_walk_queue` / `CombatAndBusyCheck` | `D<seq>` / `C<seq>` | the revive walk's probe and stop entry / one wait loop's probes |
| `_task_load`, `_task_teardown_begin`, `_task_teardown`, `_death_walk_go` | empty | the replace, every teardown pass, the unload, the end publish; the revive walk's callback arm |

`task_teardown` runs with no context: what it queues (a surrender, a probe) is unowned and survives the end.

| Resource | Owner record | Reclaimed |
|---|---|---|
| CE entry | `Command[COMMAND][OWNER][n]`, 1:1 with `QUEUE` (`-` unowned), stamped from `OwnCtx` | `_command_withdraw {T<gen>}` at the first teardown pass and at the end publish; the drain drops an entry of a dead gen or walk (Debug) |
| Callback | `Callback[OWNER]` `TASK` + `Callback[GEN]`; a bare `callback` inside `T<gen>` becomes TASK | first teardown pass (live gen only); a TASK callback of a dead gen is dropped when it fires |
| Walk | `Travel[WALK]`, `Travel[GEN]` (written by the adapter) | first pass stops it gracefully, the teardown waits for STOPPED (deadline bounded); a replace does not wait |
| `task_delay` | class `task_module_rt` (a hot reload never KILLs it) | teardown and replace `class_kill {task_module}`, which kills it too; skipped while ending |
| Package delay | its package class (`#CLASS <pkg> {ASSIGN} {#DELAY …}`) | `killm` / the dependency KILL |
| Dependency and extras | `Task[DEPENDENCY]`, `Task[DEP_EXTRA]` | the unload, except resident classes |

Publish contract: when `Events[TASK][TEARDOWN][COMPLETED]` fires for gen G there is no TASK callback of G, no `T<G>`
CE entry, no `task_delay` of G and no walk with `Travel[GEN] == G`, except after `REPLACED`, where the old walk may
still be stopping (the successor's room check waits in `BUSY`).

Pitfall: `#CLASS X ASSIGN {…}` expands the variables and functions of its argument when it runs, so a `#DELAY` written
inside it has its checks fixed at arm time; a value read at fire time belongs in an alias the delay calls.

## Data flow diagram

```mermaid
flowchart LR
    Clock[Pump wake task_pump_wake] -->|TICK| Pump{{_task_pump}}
    OwnClock[External wake task_ext_wake] -->|task_external_tick| Pump
    Pump <--> State[(Task scheduler state)]
    Pump -->|EVENT driver is due| Refresh[_task_request_refresh]
    Refresh -->|REFRESH_PROBE port plus STATE_UPDATE_FUNCTION| Commands[Command engine]
    Commands --> Mud[MUD server]
    Mud -->|text| Ingest["Adapter #ACTIONs"]
    Ingest --> Events[(Events namespace)]
    Events --> Fanout[Hook fan-out]
    Fanout --> Handler[(Task EVENT_HANDLER)]
    Handler -->|_task_receive_event: EVENT| Pump
    Fanout --> RoomScan[ROOM_SCAN COMPLETE]
    RoomScan -->|debounce: ROOM_SCAN| Pump
    Pump -->|fresh RUN cycle| Guards[Condition, completion, gates, room]
    Guards -->|continue| Run[task_run]
    Run --> Commands
    Run -->|task_one_time_delay| State
    Pump -->|fresh EVENT during cooldown| Probe{IsTaskComplete}
    Probe -->|yes| Stop
    Guards -->|room mismatch| Callback[Travel callback]
    Callback -->|arrival or failure| Pump
    Guards -->|complete or abort| Stop[STOPPING]
    Stop --> Teardown[task_teardown once]
    Teardown --> Wait{IsTaskTearDownComplete}
    Wait -->|no: refresh, retry| Pump
    Wait -->|yes| Done[(Events TASK TEARDOWN COMPLETED)]
```

MUD text is ingested by `#ACTION`, fanned out through `Events` and `Hooks`, and only then consumed by the framework
([architecture-contracts](../.trellis/spec/backend/architecture-contracts.md)).

## States

| State | Value | Meaning |
|---|---:|---|
| `ABORT` | 0 | Transitional terminal result (`_task_end`). The next pump enters `STOPPING`. |
| `SETUP` | 1 | Obtain state, validate condition and room, then call `task_setup`. |
| `RUN` | 2 | Driver-specific cycles through the unified pump. |
| `COMPLETE` | 3 | Transitional successful result (`_task_end`). The next pump enters `STOPPING`. |
| `TRAVEL` | 4 | A task-owned callback (`task_travel`) owns progress; predicates are not polled. |
| `STOPPING` | 5 | `task_teardown` once, then wait for teardown completion, at most `Task[TEARDOWN_TIMEOUT]` s. Once the teardown started, a module's write of another state is put back (one Warn). |

Terminal handling runs before cooldown, KO, combat, busy or refresh checks, so `task off` is never trapped behind
stale state. The end is latched (`Task[ENDING]`, first request wins) and the pump reads the latch before `STATE`, so a
module that writes `RUN` or `TRAVEL` over a requested end cannot resurrect the task.

```mermaid
stateDiagram-v2
    [*] --> SETUP: task name
    SETUP --> RUN: condition valid and room ready
    SETUP --> TRAVEL: room mismatch
    SETUP --> ABORT: invalid condition or route failure
    TRAVEL --> SETUP: arrival, travel failure or stop
    RUN --> TRAVEL: room mismatch
    RUN --> COMPLETE: IsTaskComplete equals 1
    RUN --> ABORT: condition invalid or task off
    ABORT --> STOPPING
    COMPLETE --> STOPPING
    RUN --> STOPPING: replace (sync, REPLACED, also from SETUP or TRAVEL)
    STOPPING --> STOPPING: teardown not complete
    STOPPING --> [*]: teardown complete or deadline (TIMEOUT)
```

## Drivers

`Task[DRIVER]` holds one of `$TASK_DRIVERS[…]`; the default (`task_base.tin`) is `EVENT`.

| Driver | Clock | Refresh | Use |
|---|---|---|---|
| `EVENT` | pump wake, the matching hook, completed room scans | the wake at the refresh due requests a snapshot; `Task[EVENT_HANDLER]` re-enters as `EVENT`; a pending room scan as `ROOM_SCAN` | tasks driven by server state |
| `LOCAL` | pump wake (`TICK`) | none; no KO / combat / busy gates | local coordinators; `tasks/task_demo.tin` |
| `EXTERNAL` | a task-owned ticker calling `task_external_tick` | none; predicates, room handling, cooldown and re-entry protection still apply | tasks with their own cadence |

An `EVENT` task defines `Task[EVENT_HANDLER]` (the `Hooks[…][task]` key of a fan-out the adapter publishes) and
`Task[STATE_UPDATE_FUNCTION]` (the `;`-separated refresh commands); a missing one ends the load `ABORT` `CONFIG`.
Optional (task `12-11-task-zero-idle` M1):
- `Task[STATE_UPDATE_SLOW]`: commands sent before `STATE_UPDATE_FUNCTION` only when stale: never answered,
  `Command[STATE_GEN]` moved since their answer, or older than `Task[SLOW_MAX_AGE]` (300 s). `Cmd` adds 1 to
  `Command[STATE_GEN]` for a sent command with arguments whose first word is a key of `GamePort[STATE_CHANGING]`;
  the adapter may add 1 on its own change lines. A bare listing never counts.
- `Task[REFRESH_PROBE]`: `1` (default) sends the refresh probe every refresh, `0` never, `AUTO` only while
  `Char[State][busy]` or `[combat]` is 1 or in a room where the adapter published WORLD NO_COMBAT
  (`TaskProbeRoom[<Env[room_key]>]`).
`task_external_ticker_start` turns on the external wake (`#DELAY {task_ext_wake}`, class `task_module_rt`):
`Task[CONTEXT][FREQUENCY]` s (default 1) after the last tick, not before the cooldown, only in `SETUP` / `RUN`;
`task_external_ticker_stop` turns it off. An `EXTERNAL` task whose cadence is the rate limiter may set
`Task[MIN_RUN_INTERVAL]` `0`.

For `EVENT` and `EXTERNAL`, setup and run delay 30 s on KO (`Char[State][ko]`), then the combat gate
(`@_task_combat_gated{SETUP|RUN}`) decides; `LOCAL` bypasses both. `Hooks[state_updated][busy][task]` also extends a
non-`LOCAL` task's cooldown by 1 s whenever `Char[State][busy]` becomes 1.

- A gated task (`Task[COMBAT_GATE]` `1`, the default) never acts in a fight or while busy. When `@CombatSuspected{}`
  (`core/functions.tin`: `Char[State][combat]` / `[busy]`, or a kill attempt since the last free round) is 1, the
  pass starts `CombatAndBusyCheck {T<gen>}` (`GamePort[SURRENDER]` when a fight is suspected, then
  `GamePort[BUSY_PROBE]`, each round until a whole free round), sets `Task[GATE_WAIT]` and returns. Setup gates before
  the condition; run after the condition and completion (a finished task still ends), before the room check.
- While `Task[GATE_WAIT]` the pump sends no refresh and runs no pass (a matching event in `RUN` still probes
  completion). The free round clears it and calls `task_force_refresh`.
- `Task[COMBAT_GATE_CAP]` (60 s) counts from the first gate of one fight (`Task[GATE_SINCE]`). Past it the task ends
  `ABORT` `COMBAT` only while `Char[State][combat]` is 1; busy, KO or a kill attempt alone waits again (the watchdog
  bounds it). A ghost is never suspected; `@TaskCombatGateSkip{}` returning `1` skips the gate for a pass.
- A fight task declares `Task[COMBAT_GATE] 0`: setup sends `GamePort[SURRENDER]` and `task_delayed` in combat (not when
  its `@TaskCombatGateSkip{}` is `1`: it leaves the fight itself), delays 1 s while busy; run, after the room check, sends `GamePort[BUSY_NUDGE]` and delays 1 s while busy, else runs.
- The first teardown pass cancels the wait (`CombatAndBusyCheckCancel {T<gen>}`). The probes are owned by `C<seq>`, so
  a wait is no task progress for the watchdog.

## Scheduler data

| Variable | Default | Responsibility |
|---|---:|---|
| `Task[NEXT_RUN_AT]` / `Task[MIN_RUN_INTERVAL]` | `0` / `1` | The action cooldown; its length when a cycle set none. |
| `Task[NEXT_REFRESH_AT]` / `Task[POLL_INTERVAL]` | `0` / `2` | Next `EVENT` snapshot poll; the poll interval. |
| `Task[REFRESH_DEADLINE]` / `Task[REFRESH_TIMEOUT]` | `0` / `5` | A refresh is in flight while `@Epoch{}` is below the deadline (`@TaskRefreshInFlight{}`, coalesces requests); a matching event resets it, else it lapses after the timeout, unless the response ledger has not closed the refresh's own lines (`Task[REFRESH_UPTO]`) and had no resync since the send (`Task[REFRESH_RESYNCS]`): then it moves to the ledger's quiet point. |
| `Task[REFRESH_SPENT]` | `0` | A room-scan cycle ran while a refresh was in flight ("EVENT cycle"). |
| `Task[ROOM_SCAN_DEBOUNCE]` / `Task[ROOM_SCAN_PENDING]` | `0.1` / `0` | Trailing-edge delay of a scan burst; a published scan not yet seen by a cycle. |
| `Task[ENDING]`, `Task[END_REASON]`, `Task[RESULT]` | empty | The end latch (first wins), its reason, the result `task_teardown` reads ("Teardown flow"). |
| `Task[FAULT_END]` | unset | `DEAD` / `DISCONNECTED` requested after another end: the teardown skips its waits. |
| `Task[TEARDOWN_STARTED]`, `Task[TEARDOWN_AT]`, `Task[TEARDOWN_TIMEOUT]` | `0`, `0`, `120` | First pass ran; its epoch; the deadline (a module may set its own). |
| `Task[WALK_STOP]` | `0` | A graceful stop of the task's walk is pending; the `[task]` STOPPED subscriber clears it. |
| `Task[TEARDOWN_WALK]` / `Task[FINISH_WALK]` | unset | Callback token of a teardown walk / a job-finishing walk. |
| `Task[SPEC]`, `Task[GEN]` | at load | The load spec; the load number (`TaskGen` + 1, kept in class `task_gen`, which nothing KILLs). |
| `Task[ARG]` | unset | The argument of a parameterised module (`GamePort[TASK_PARAM]`), written after the READ. |
| `Task[DEP_EXTRA][<dep>]` | unset | Classes the `loadm` of `<dep>` created besides its own (class snapshot before / after); KILLed with it. |
| `Task[GATE_REDRIVE]` | unset | `0`: no refresh when the server throttle reopens. |
| `Task[STALL_T]` | unset | Watchdog threshold; `0` = not watched; unset = `Fault[STALL_T]` (900). |
| `Task[RUNNING]` | `0` | Re-entry guard, owned by `_task_guarded` alone. |

`Task[RUNNING]`, `Task[REFRESH_DEADLINE]` and `Task[ROOM_SCAN_PENDING]` are internal; traces use
`@TaskRefreshInFlight{}`. Driver validity (`@_task_config_valid{}`) and room readiness (`@_task_room_ready{}`) are
function results, not state. The `EVENT_HANDLER` `#EVENT` lives in class `task_module_rt`, so the teardown's `class_kill {task_module}` removes it.

**Resident classes.** `@_TaskKeepClass{<cls>}` is 1 for a key of `TASK_KEEP_CLASSES` (the engine classes
`core/core.tin` and `main.tin` READ, plus `overlay`, `callback`, `task_gen`, `task_module`, and the hot reload engine's
`reload` and `entry`) or of `TASK_KEEP_EXTRA`, which the overlay defines for the classes it adds. A resident dependency
or extra is never KILLed (Debug). Loads and KILLs go through `class_read` / `class_kill` (`pkg/pkg_reload.tin`).
`TASK_KEEP_EXTRA` must belong to class `overlay`: every load re-reads class `task`, which resets `TASK_KEEP_CLASSES`
and any key written into it from outside. A package asks `@TaskListsDependency{<pkg>}` (1 only while a live task's
`Task[DEPENDENCY]` lists `<pkg>`), never reads `Task` itself.

**Cooldown.** `task_one_time_delay {s}` controls only `NEXT_RUN_AT`: a positive delay extends and never shortens it,
zero or negative clears it. Refresh scheduling never overwrites it and a completion probe never clears it.
`task_delayed` is `task_one_time_delay {@GetSafeDelay{}}`.

**Room scans.** Every `Hooks[ROOM_SCAN][COMPLETE]` is a new published snapshot, whatever produced it, except transit
rooms of a pipelined walk (`@TravelTransit{}` is `1`): `_task_receive_room_scan` ignores transit scans so they do not
clear an active cooldown, and `_task_receive_event` ignores transit events when `Task[EVENT_HANDLER]` is
`Hooks[ROOM_SCAN][COMPLETE][task]` (`@TravelTransit{}`) or `Hooks[ROOM_UPDATE][COMPLETE][task]` (`@TravelTransit{1}`).
For an `EVENT`
task in `SETUP` / `RUN` (not ending) the framework marks a scan pending and resets one trailing-edge delay; when it
expires, a still-pending scan clears the cooldown and enters the pump as `ROOM_SCAN`, on the published `Room` / `Env`
state (no refresh commands; an in-flight refresh is left alone). A cycle the `EVENT_HANDLER` runs first consumes the
pending scan, so a burst adds at most one cycle; a wake that finds a cycle running retries after the debounce.

**Projected pressure.** Before an `EVENT` snapshot the framework adds the rolling command history, the CE queue, the
refresh probe and every `Task[STATE_UPDATE_FUNCTION]` command; at 80% of `Command[THROTTLE][MAX]` it backs off
(`task_delayed`), so refreshes never overtake queued actions.

**`task_force_refresh`** wakes an `EVENT` task in `SETUP` / `RUN`: it clears the cooldown, invalidates an in-flight
snapshot, makes the refresh due and re-enters the pump; it never runs `task_run` on cached state. Debounce bursts (a
named `task_delay`) before calling it.

**Server throttle re-drive.** A throttle close clears the CE queue (`pkg/pkg_command_engine.tin`) and publishes
`Events[SYSTEM][THROTTLE_CLOSED]` `{CLOSES}{SIZE}{OWNERS}` (the owner tags of the dropped entries). At
`Events[SYSTEM][THROTTLE_REOPENED]` each owner reads its own tag: the adapter's walker its `W<walk>`, then `[death]` a
revive walk's cleared stop entry (`D<seq>`: one Warn, home without it), then `[task]` calls `task_force_refresh` for
the live task whose `T<gen>` was cleared (Info), unless it is ending or sets `Task[GATE_REDRIVE] 0`. `LOCAL` /
`EXTERNAL` tasks get nothing. `e2e/scenarios/demo_ce_throttle` exercises the close and reopen.

### Pump wake (task `12-11-task-zero-idle` M2)

No 1 Hz pump ticker: `_task_pump` runs one pass, then `_task_arm` arms `#DELAY {task_pump_wake}` (class
`task_module_rt`) for `@_TaskWakeDue{}`: the next second while tearing down or ending; none in a gate wait, `TRAVEL`
or an `EXTERNAL` `RUN` (a hook pumps); else `NEXT_RUN_AT`, for `EVENT` also `NEXT_REFRESH_AT` (in `RUN`) and a refresh
in flight. A due already past re-arms 1 s. Re-arm points: every pass, `task_one_time_delay`, a `Task[STATE]` written
outside a pass (`VARIABLE UPDATED Task[STATE]`, owned by `pkg_task.tin`). `ticker_task_wake_guard` (30 s) Warns and
runs a pass whose armed second passed 3 s ago with no pass since. `TaskWake[OFF]` `1` (unit tests) arms nothing.
The CE drain has no ticker either: `_command_drain_arm` arms `#DELAY {ce_drain_wake}` for the next pulse when a queued
entry fits the bucket, else when the oldest history entry leaves (`epoch + T + 1`, which also keeps the keepalive's
EMPTY cadence) or the ledger's quiet resync is due; at least one pulse. `CommandWake[OFF]` `1` (unit tests) arms nothing.

### Cost counters (task `12-11-task-zero-idle` M0)

Measurement only: no command, no pass and no timing depend on them.

- `TaskCost[*]` (global, not in `Task`, so the end row can still read them after the teardown unsets `Task`):
  - Reset at every load (`_task_apply_defaults`). For a replaced task, the reset comes after its end row.
  - Written as one `task_cost` journal row (`EventLog`, `log/events/<login>.jsonl`):
    - at the end (`_task_publish_end`, `final` 1, `end_result` the published result)
    - every `TASK_COST_FLUSH_T` (1800) s while live (`Config[TASK_COST_FLUSH_T]` overrides it; `w5_fault_watchdog_stall` uses 10) (`final` 0; delay `task_cost_flush` in class `task_module_rt`); each such row opens a new window
- Pump passes:
  - `pass`: every `_task_pump` call on a live task
  - `idle` is the sum of the `idle_*` classes, each a pass that did no work:
    - `idle_running`: re-entry
    - `idle_gate`: gate wait without an event
    - `idle_cooldown`: cooldown without an event
    - `idle_not_due`: EVENT RUN before `NEXT_REFRESH_AT`
    - `idle_source`: a LOCAL / EXTERNAL pass from another source
    - `idle_travel`
    - `idle_in_flight` / `idle_backoff`: a refresh request that sent nothing
    - `idle_teardown`: a teardown pass that is not complete and sends no refresh
  - `probe`: a pass that only probed completion
- Refreshes:
  - `refresh_sent`, `refresh_cmds` (with the probe)
  - `refresh_resent`: sent while the previous one was never answered
  - `refresh_keepalive`: a due refresh that waited for the keepalive on its way instead of sending
  - `refresh_read`: the matching event came while one was in flight
  - The pass a read refresh feeds is one of:
    - `refresh_acted`: it issued a command, changed `Task[STATE]`, or ended / replaced the task
    - `refresh_polled`: it decided to wait
    - `refresh_unread`: idle, or the task was in neither SETUP nor RUN
  - `event_rx`: every matching event
- Session counters of the command engine, as deltas over the row's window:
  - `issued`: `Command[ISSUED]`, CE calls plus accepted `cmd_transient` batches
  - `dropped`: `Command[DROPPED]`, rejected `cmd_transient` batches
  - `drain` / `drain_idle`: `Command[DRAIN][N]` / `[IDLE]`, drain runs and those that sent, evacuated and resynced
    nothing (M2: the drain runs from a wake armed only when there is work, `_command_drain_arm`)
  - `keepalive`: `Command[KEEPALIVE_N]`, keepalives queued, `pkg/pkg_sig.tin`

## EVENT cycle

1. The wake at the refresh due calls `_task_request_refresh` once: the refresh is marked in flight and `cmd_transient` sends the
   refresh probe (`GamePort[REFRESH_PROBE]`, when set and `Task[REFRESH_PROBE]` asks for it), the stale
   `Task[STATE_UPDATE_SLOW]` items and `Task[STATE_UPDATE_FUNCTION]`.
2. The matching hook calls `_task_receive_event`, which clears the in-flight marker and calls `_task_pump {EVENT}`. No match
   by the timeout: resend, unless the response ledger is on, has not closed the refresh's own lines and had no resync since
   (the server is still answering earlier commands): the refresh stays in flight until the ledger's quiet point.
3. A due `SETUP` cycle runs the gates, `IsTaskConditionValid` and the room check, then `task_setup`; the state moves to
   `RUN` unless the module changed it. `SETUP` never calls `IsTaskComplete`. When `task_setup` issued no command
   (`Command[ISSUED]` unchanged) and set no delay, the same pass runs the first `RUN` cycle on that snapshot (F4).
4. A due `RUN` cycle evaluates `IsTaskConditionValid` and `IsTaskComplete` once on that snapshot, then the combat gate
   and `Task[ROOM]`, and calls `task_run` once; `task_run` may extend the cooldown, else `MIN_RUN_INTERVAL` applies.
5. During cooldown a matching event performs only the completion probe (no condition, no `task_run`, the cooldown
   stays): a finished task ends at once, an unfinished one is protected from duplicate commands.

A room-scan cycle runs the same guards from the published room snapshot; it is the only ambient event that may clear
an existing cooldown.

The keepalive (`GamePort[KEEPALIVE]`, `pkg/pkg_sig.tin`) is skipped while `@TaskRefreshHas{<keepalive>}` is 1: a live
`EVENT` task whose `STATE_UPDATE_FUNCTION` holds it has a refresh in flight (a refresh only due keeps the keepalive:
its one `hp` answer is a cheaper snapshot the task takes as its event). Conversely a refresh that comes due while the
keepalive is on its way (its ledger place `Command[KEEPALIVE_SEQ]` not closed, no resync since) sends nothing when it
holds that command: in flight for 1 s, held while the ledger has not answered the keepalive (`refresh_keepalive`); no
event after that, a resync or the ledger off: the whole refresh.

One policy cycle per requested snapshot: a room-scan cycle that starts while a refresh is in flight sets
`Task[REFRESH_SPENT]`; that refresh's event then enters the pump as `SPENT` (in `RUN` it only probes completion, in
`SETUP` nothing). The cooldown cannot guarantee this: `@Epoch{}` counts whole seconds, so a 1-second cooldown set at
x.99 ends at x+1.00, between two answers of one refresh.

## Room and travel flow

The walker, the room identity and the location probe are game ports: the engine calls them by name and the overlay
defines them ("Game ports"; `Travel[…]` is their state contract). Before `task_setup` or `task_run`, a set
`Task[ROOM]` is checked:

- Ready when `@IsRoomEqualToCurrentRoom{$Task[ROOM]}` is 1 and `@LocNeedsProbe{}` is 0.
- Unknown room (`Env[room_key]` unset or empty, e.g. after login before the first room): wait 1 s, no `look`, never
  walk from an empty start.
- Another walk or callback holds the slot (`Travel[started]` or `@CallbackArmed{}`): wait 1 s.
- Else `task_travel {room} {_task_resume_from_travel} {_task_resume_from_travel}`, which enters `TRAVEL` only if this
  call left its own callback armed (`@CallbackLastArm{}` == `@CallbackToken{}`).
- A walk refused at start asks `@TravelBanUntil{src;dest}` ("Game ports"). Above 0 (only the walker's temporary edge
  bans cut the route): the task stays in `SETUP` and waits until that epoch, `Task[NOROUTE] {SRC}{UNTIL}{WAITS}`, one
  Warn; each re-check (at most 60 s) calls `task_progress` and walks nothing while the character is still in `SRC`.
  After the expiry it walks again; a further distinct ban after `TASK_NOROUTE[BAN_WAITS]` (1) waits is
  `fault_halt {NO_ROUTE}`. `0` (no route at all): the task ends `ABORT` `NO_ROUTE` and `TaskNoRoute {SRC}{DEST}{AT}`
  is recorded; the same src → dest again within `TASK_NOROUTE[REPEAT_T]` (600 s) is `fault_halt {NO_ROUTE}`, for
  every selector. Arrival in the task room drops `Task[NOROUTE]`.

Arrival, and equally a walk that ends elsewhere (timeout, unreachable, LOST), returns the task to `SETUP` with fresh
run and refresh clocks; `SETUP` re-checks, so a failed walk is retried. A stopped walk (`Events[TRAVEL][STOPPED]`)
drops the callback without an alias, and `Hooks[TRAVEL][STOPPED][task]` resumes a task in `TRAVEL` the same way. An
ending task (`@TaskEnding{}`) starts no walk, except a teardown walk ("Task module contract").

| Wait (`TASK_ROOM_WAIT`) | While | Warn once | Ends the task |
|---|---|---:|---|
| `UNKNOWN` | `Env[room_key]` unset or empty | 30 s | 120 s: `ABORT` `ROOM_UNKNOWN` |
| `BUSY` | `Travel[started]` or `@CallbackArmed{}` | 60 s | 300 s: `ABORT` `ROOM_BUSY` |

A known room key resets `UNKNOWN`; a ready room and entering `TRAVEL` reset both. A reader that indexes a table by the
room key uses `[=$Env[room_key]]`: an empty bare index reads the whole table.

Teardown and replace: the first teardown pass, and a replacing load, cancel a pending callback of the live task's
generation (`_task_cancel_travel`; anyone else's callback is never touched). If that callback's walk is live, it asks
for a graceful stop (`travel_stop {task}`) and sets `Task[WALK_STOP]`. After `task_teardown` it also stops a walk of the
generation that no TASK callback covers (`Travel[GEN] == Task[GEN]`), except the teardown walk (a stop already
pending, `Travel[STOP]`, is not asked again but still waited for). While `WALK_STOP` is 1 and the walk is live the teardown is not complete; the deadline
hard-stops it (`travel_abort {task_timeout}`, `loc_probe`). A replace does not wait: the successor waits in `BUSY`.

### Callback contract (`pkg/pkg_callback.tin`)

```
callback {room} {on_arrive} [{on_fail}]   arm, or run now when already settled there
callback_cancel                           drop the pending callback, run nothing
@CallbackArmed{}                          1 while a callback is pending
@CallbackToken{} / @CallbackLastArm{}     pending token / token armed by the last call (0: none)
```

- `on_arrive` / `on_fail` must be **defined alias names** (else an Error). tt++ expands every `$var` of a braced
  argument when the caller's line runs, at every depth, so an inline body would carry departure-time values.
- `on_arrive` runs only when the walk ends in the target room and against a published room: while a scan is in flight
  (class `GamePort[SCAN_CLASS]` loaded) it waits for `Hooks[ROOM_SCAN][COMPLETE][callback]`, at most 30 s (then a
  failure).
- One callback at a time: a new one is refused while a walk runs or a scan wait is pending, else it replaces the
  pending one. A walk refused at start arms nothing.
- A walk that ends elsewhere (or LOST) runs `on_fail`; without one the callback is dropped with an Error.
- The slot is cleared before an alias runs, so the alias may arm the next callback; it is no class member, so
  `loadm callback` keeps it. An alias whose class was killed meanwhile is dropped with an Error, never sent. A TASK
  callback of a dead generation is dropped (Debug); one of the live generation runs inside `T<gen>`.
- A stopped walk (`Events[TRAVEL][STOPPED]` with this callback's token) drops the callback: neither alias runs.

## Teardown flow

Every end goes through `_task_end {result} {reason}`: the first request sets `Task[ENDING]`, `Task[END_REASON]`,
`Task[RESULT]` and `STATE` `ABORT` / `COMPLETE`; later requests, or any once the teardown started, change nothing.
`task off` / `task end` request `COMPLETE MODULE` when the task already reached `COMPLETE`, else `ABORT OFF`. A
module's own write of `ABORT` / `COMPLETE` is latched by the next pump (`MODULE`). `@TaskEnding{}` is 1 from the latch
to the unload; an ending task starts no work (`task_travel` except a teardown walk, `task_delay`,
`task_external_ticker_start`, the travel resume, the room-scan wake; `mission_task_replace` refuses with a Warn).

| `RESULT` | Raised by | `REASON` |
|---|---|---|
| `COMPLETE` | a run or completion probe, a module write, `task off` honouring a `COMPLETE` | empty or `MODULE` |
| `ABORT` | `_task_end`, the logic watchdog, `fault_halt` | `OFF`, `CONFIG`, `CONDITION:<value>`, `NO_ROUTE`, `ROOM_UNKNOWN`, `ROOM_BUSY`, `COMBAT`, `STATE`, `MODULE`, `STALL`, `HALT:<code>` |
| `REPLACED` | `_task_load` over a live task | the previous latch or empty |
| `PREEMPTED` | `task_preempt` | the preempting owner |
| `TIMEOUT` | the teardown deadline | the result it overrode |
| `DEAD` / `DISCONNECTED` | `_task_preempt_force` from the fault package | `FAULT`, `HALT:REPEAT_DEATH`, `HALT:REPEAT_PK_DEATH` / `LINK` |

`task_teardown` reads the final `Task[RESULT]` (not `TIMEOUT`, which comes later). `PREEMPTED`, `DEAD` and
`DISCONNECTED` are `ABORT` states: modules see `Task[STATE]` `ABORT`.

- **First pass** (`_task_teardown_begin`, once): sets `TEARDOWN_STARTED` / `TEARDOWN_AT`, withdraws the generation's CE
  entries (what has not gone out never goes out), cancels the combat wait, cancels the task callback and stops its walk,
  calls `task_teardown` once, then stops a bare walk of the generation.
- **Waiting:** module, handler and dependencies stay loaded while `IsTaskTearDownComplete` is not `1` (or a
  `WALK_STOP` is pending), up to `Task[TEARDOWN_TIMEOUT]`. An `EVENT` task keeps sending coalesced refreshes every
  `POLL_INTERVAL`, so a cleanup command can be observed. Past the deadline: an Error, a walk the task owns is
  hard-stopped (`travel_abort {task_timeout}`, `loc_probe`), its callback cancelled, result `TIMEOUT`.
- **Fault ends** (`DEAD`, `DISCONNECTED`): the first pass runs, but no module or `WALK_STOP` wait: the walk is
  hard-stopped (`travel_abort {dead|disconnected}`), no teardown walk, the end is published in the same pump. A fault end
  requested while another result is latched keeps that result but sets `Task[FAULT_END]`, with the same skips.
- **Unload and publish:** KILL the dependencies (with their extras), cancel the pump wake and turn the external wake off,
  KILL `task_module`, re-read `task_base.tin`, withdraw the generation's CE entries once more, then publish
  `Events[TASK][TEARDOWN][RESULT]`, `[NAME]`, `[GEN]`, `[REASON]` and last `[COMPLETED]`, whose fan-out
  (`pkg/hooks/hooks.tin`) runs `[mission]`, `[planner]`, `[preempt]` in that order.

**Replace.** `task <name>` over a live task (any state), inside `_task_load`: (1) a missing name, or a load from a
`REPLACED` subscriber (`TaskReplacing`), is refused with an Error; (2) the old task is latched `REPLACED` and, unless its
teardown started, its first pass runs with its module loaded, without waiting for `IsTaskTearDownComplete`; (3) the new
module is read, a dependency only the old task listed is KILLed, one both list stays with its extras; (4) Info, then the
old end is published before the new task's dependencies, handler and first pump. A `REPLACED` subscriber never loads a
task.

| Subscriber | `COMPLETE` / `ABORT` / `TIMEOUT` | `PREEMPTED` / `DEAD` / `DISCONNECTED` | `REPLACED` |
|---|---|---|---|
| `[mission]` | next step when `NAME` = `Mission[ACTIVE_TASK]` | ignored (the mission was unloaded first) | returns: the successor took over |
| `[planner]` | evaluates 0.1 s later | suspended (the plan was stopped) | returns |
| `[preempt]` | the holder's generation: CLEAN 0.1 s later | CLEAN (fault ends: only for the forced hold) | abandon, no resume |

**Missions** (`pkg/pkg_mission.tin`). `mi <name>` reads `mission_<name>.tin` from the `missions` directory into class
`mission_module`; it defines `Mission[SEQ]` (`;`-separated task specs) and optionally `Mission[REPEAT]`. `mission_run`
records the started `Task[NAME]` in `Mission[ACTIVE_TASK]`; `[mission]` accepts only an end whose `NAME` matches it,
clears it and defers `mission_run` 0.1 s (`mission_unload` cancels that). `Mission[FILE]` records the file read
(`mi $Mission[FILE]` restarts it; a module may set its own `Mission[NAME]`). Plan and mission exclude each other. A
module that refines itself after a server event calls `mission_task_replace <spec>`, never `task <spec>`: the active
marker moves to the replacement only when the replaced task owned it.

**Failure budget.** Per round (one pass over `Mission[SEQ]`), `ABORT` and a `TIMEOUT` of an `ABORT` are failures; any
other end resets `Mission[ABORT_ROUNDS]`. A repeating mission whose round had ends and only failures counts up; at
`MissionControl[ABORT_ROUND_LIMIT]` (3) it logs an Error naming the last round and calls `mission_end` instead of the
next round (else armed 3 s later). Every `mi <name>` starts afresh.

### Preempt and resume (`pkg/pkg_preempt.tin`)

A preempter stops the current work, runs its own job once the character stands still, then restarts what it stopped.
The package is resident (class `preempt`, its delays in `preempt_rt`), so the preempter's own task load keeps the hold and its delays. A preempter
never reads a module's internal state (lint R018): it asks `@TaskPreemptRefusal{}`, and a module says why it cannot be
stopped now with `@TaskPreemptBlocker{}`. `tests/fixtures/task_preempt/task_tpx.tin` is a minimal blocking module.

**Hold.** One holder, in `Preempt` (holders may read `[OWNER]`, `[STAGE]`, `[OWN_GEN]`). `STAGE` is `TEARDOWN` (waiting
for `Preempt[GEN]` to end), `CLEAN`, or a stage the holder names; each stage restarts `SINCE` with a TTL (default
300 s). A hold whose stage outlived its TTL while `OWN_GEN` is not live is stale; only `task_preempt_reap` acts on it.

| Call | Effect |
|---|---|
| `@TaskPreemptRefusal{owner}` | Pure: `''`, `HALTED` (first), `DRAINING` (a pre-restart drain holds the work, `@DrainLatched{}`; never to owner `drain`), `HELD`, `FOREIGN_CHECK` (another owner's `CombatAndBusyCheck`; the live task's gate and its walk's pause do not count), `FOREIGN_WALK` (a walk or callback with no live task), `BLOCKED:<code>`. |
| `task_preempt_reap` | Drops a stale hold: Warn, `on_abandon {STALE}`; its record is kept for the next preempt. |
| `task_preempt_refused {owner} {code}` | `BLOCKED:*` with a live module sets `Task[PREEMPT_HURRY]` to the owner. |
| `task_preempt {owner} {reason} {on_clean} {on_refused} {on_abandon}` | Refused: `on_refused {code}`, nothing stops. Else: take the record, hold (`TEARDOWN`), latch the live task `PREEMPTED`, cancel a pending mission round, `mission_unload` / `plan_stop`, one synchronous `_task_pump {PREEMPT}` (the first pass runs now). Idle: CLEAN 0.1 s later. |
| `preempt_stage {owner} {stage} [{ttl}]` | Name a stage. |
| `task_preempt_run {owner} {spec}` | Run the holder's task: `STAGE RUN`, `task <spec>`, `OWN_GEN` = its `Task[GEN]`. |
| `task_resume {owner} [{fallback}]` | Release; the record (else `fallback`) runs 0.1 s later, outside any fan-out. |
| `task_preempt_release {owner}` | Drop hold and record, no resume. |

- **Record** (first match): `mi $Mission[FILE]`, `mi $Mission[NAME]`, `plan $Plan[NAME]`, `task $Task[SPEC]` of a live
  task not already ending, a cancelled resume's record, a reaped record; else none (idle stays idle).
- **Latch first:** `mi off` would add a second end request (`task off`), so the preempt calls `mission_unload` itself
  after the `PREEMPTED` latch.
- **CLEAN:** the `[preempt]` subscriber sees the end of `Preempt[GEN]` (not `REPLACED`) and arms `delay_preempt_clean`
  0.1 s later; it waits while a walk is live (each second, at most 90 s), publishes `Events[TASK][CLEAN]`
  `{OWNER}{GEN}{RESULT}{SEQ}` (idle: `RESULT` `IDLE`) and runs `on_clean`. A `REPLACED` end of `GEN` or `OWN_GEN`:
  Warn, release, `on_abandon {REPLACED}`. A `DEAD` / `DISCONNECTED` end is clean only for a forced hold.
- **Forced hold:** `_task_preempt_force {owner} {result} {reason} {on_clean}` (the fault package) cannot be refused; a
  holder other than `owner` is abandoned first (its record carried on), and a walk with no live task is aborted.
- **Resume guard:** `_task_preempt_resume` runs nothing when a task, mission or plan is live by then (one Info).

## Faults (`pkg/pkg_fault.tin`)

The fault package handles what no module asked for: an unexpected death, a dropped link, a task without progress. It is
resident (class `fault`), stops work only through the forced hold as holder `fault`, reads no module state and never
quits. Defaults (`Fault[…]`): `REPEAT_T` 1800, `REVIVE_T` 120, `SETTLE_T` 2, `STALL_T` 900, `WATCH_T` 30, `STALE_T`
300, `REPEAT_HALT` 1, `PK_REPEAT_T` 3600, `PK_REPEAT_N` 3. `STAGE` is `''`, `DEAD` (forced end, waiting for CLEAN), `REVIVE`, `SETTLE` or `HALT`. Kept in
`gts` too (a reconnected `s1` copies `gts`): `FaultLastDeath`, `FaultPkDeaths` (the epochs of the pk deaths within
`PK_REPEAT_T`, a `;` list), `FaultResumed {SPEC}{AT}`,
`FaultResume {SPEC}{AT}{GHOST}` and the halt marker `FaultHalt {CODE}{REASON}{WORK}{AT}`.

The death leaves subscribe the adapter's state fan-outs: its dead fan-out must end with `[death]` then `[fault]` (after
any module leaf that claims a death), its revived fan-out with `[death]`. Without them (the demo world has no deaths)
the death handling never runs.

### Death

- A module that handles its death itself calls `fault_claim_death {owner}` from its dead leaf (before `[fault]`); a
  running emergency exit (`@EmergencyExitActive{}`, optional adapter port, asked only behind `&{Quit[EMERGENCY]}`)
  counts as a claim. Claimed: Debug, nothing else.
- `death_expect {owner} {ttl} [{context}]` declares the next death within `ttl` s (1..600, else 120) planned; the
  `[death]` leaf consumes it (`@DeathPlanned{}`). Not a claim: an unclaimed planned death takes the path below with an
  Info, without the `FaultLastDeath` stamp and the repeat check.
- Unclaimed: Warn, the work ends `DEAD` `FAULT` (forced end), the CE queue is cleared. At CLEAN the fault starts
  `death_walk {fault} {_fault_walk_result} {$Fault[REVIVE_T]}`; no revival re-plans once, then `FAILED` →
  `fault_halt {REVIVE_TIMEOUT}`. `REVIVED`: wait `SETTLE_T`, stamp `FaultResumed`, `task_resume {fault}` (the stopped
  work runs once). A result or settle outside its stage Warns and resumes nothing.
- A second unclaimed, unplanned death within `REPEAT_T` (also across a reconnect) halts as a ghost
  (`fault_halt {REPEAT_DEATH} {DEAD}`), except while work listed in `GamePort[REPEAT_DEATH_OK]` (`Plan[NAME]`, else
  `Task[NAME]`) runs, or with `Fault[REPEAT_HALT] 0`: then it is stamped and revived like the first.
- A pk death (a kill by another character or an NPC that `pkg/pkg_mortem.tin` attributes) is unclaimed, unplanned
  and counted apart: the mortem dead leaf, before `[fault]`, calls `fault_note_pk_death {attacker}`. It never reads
  or writes `FaultLastDeath`, so it neither counts toward `REPEAT_T` nor halts `REPEAT_DEATH`. Its epoch joins
  `FaultPkDeaths` (entries younger than `PK_REPEAT_T` kept); below `PK_REPEAT_N` in the window: Warn and the path
  above (forced end `DEAD` `FAULT`, revive, resume once). The `PK_REPEAT_N`-th halts as a ghost
  (`fault_halt {REPEAT_PK_DEATH} {DEAD}`), giving way like a repeat death to `GamePort[REPEAT_DEATH_OK]` work and to
  `Fault[REPEAT_HALT] 0` (revived and resumed). While halted (any code, `GHOST` too) a pk death is neither counted
  nor revived: `fault_halt` again with the marker's code.

**Stuck recovery.** `@FaultRecovering{}` is 1 while `STAGE` is `DEAD` / `REVIVE` / `SETTLE`. A stage that never moves
on (the game revived the character before CLEAN, a lost settle timer) is given up by `fault_reap_stale`, only when
the character is alive with no revive walk (`@DeathInProgress{}` 0) and the stage is `STALE_T` old: settle timer
cancelled, Warn, the fault's hold and record dropped, `STAGE` cleared. A watcher module's guard tick calls it.

### Death and revive (`pkg/pkg_death.tin`)

```
death_expect {owner} {ttl} [{context}]            the next death within ttl is planned
death_walk {owner} {on_result} {timeout} [{stop}] start the revive walk (Death[WALK])
death_walk_resume                                 the stop's work went out: walk home from here
death_walk_cancel {owner}                         drop owner's walk, callback, D<seq> entries, timer; no callback
revive                                            operator: re-plan a running walk; none: death_walk {operator} {} {120}
@DeathPlanned{} / @DeathInProgress{}              declared owner of this death / 1 while dead or walking
```

- Rooms are ports: `GamePort[DEATH_ROOMS]` (death-world map nodes), `[DEATH_HOME]` (the target), `[DEATH_STOP]` (where
  a pending `stop` entry is queued, first plan only). A missing one: phase `STUCK`, one Warn. Refused (Warn) unless
  `Char[State][dead]` is 1 or the room is a death-world node; another owner's running walk is cancelled first.
- `on_result` (an alias or `''`) gets `{REVIVED}` / `{FAILED}`; an undefined one Warns, never reaches the MUD.
  `timeout` per try, `0` = no timer and no resend.
- Phases `WAIT_ROOM` / `WAIT_SCAN` / `TRAVEL` / `STOP` / `STUCK`. The first plan queues `GamePort[BUSY_PROBE]`, then
  arms a `callback` (no owner: no task teardown cancels it) from a death-world node. A re-plan (timer, `on_fail` at most
  3 per try, a throttle reopen, `revive`) drops the stop. The revived leaf drops the walk's callback and `D<seq>`
  entries; a foreign walk is never touched. `Death` state is `s1` only.

### Disconnect and reconnect

- The `[fault]` leaf, last in `SESSION DISCONNECTED`, runs in the dying `s1`: with work running it ends it
  `DISCONNECTED` `LINK` and writes `FaultResume` through `#{gts}` (`GHOST` inside the death cycle: not resumed); a drop
  while dead or walking also writes the halt marker `GHOST`.
- No record when `Fault[NO_RESUME]` is set: `fault_no_resume {reason}` before a final quit or an emergency exit, or
  `HALT:<code>` while halted.
- The `[fault]` leaf of `INITIATION COMPLETE` looks at the record 5 s later (a startup script's own start wins); it is
  consumed once, not resumed when `GHOST`, older than 600 s, other work runs, or the same work was fault-resumed within
  `REPEAT_T` (loop guard). `Events[INITIATION][COMPLETE]` comes from the adapter's login module
  (`GamePort[LOGIN_MODULE]`); without one nothing is resumed. Halted: it restores the `s1` mirror, logs one Error, drops
  the record.

### Halt

`fault_halt {code} [{result}] [{reason}]` (codes `REPEAT_DEATH`, `REPEAT_PK_DEATH`, `REVIVE_TIMEOUT`, `STALL`, `NO_ROUTE`; the DISCONNECTED leaf writes `GHOST`)
writes the marker `FaultHalt` in `s1` and `gts` (it survives every reconnect of the process, not a new process), ends
the work `<result>` (`ABORT`, `DEAD` for a ghost) `HALT:<code>` through the forced end, unloads mission / plan, cancels
the revive walk and settle timer, resumes nothing, logs one Error and stays online, idle. `{reason}` sets `FaultHalt[REASON]`
when given; halted and idle, a repeat halt (a pk death while halted) with no `{reason}` only warns and keeps the marker's `REASON`.

While halted every selector start is refused ("Ownership"; the preempt refusal is `HALTED`), with one Warn per `<what>`
per `s1`, then Debug. Stops, walks, `revive` and custom aliases are not gated. Only the operator ends a halt:

- A typed start: `#EVENT {RECEIVED INPUT}` (`pkg/event_bus/event_bus.tin`, terminal lines only, before the line runs)
  publishes `Events[INPUT][TYPED]` = `@InputHead{line}` (the first verb, plus its first argument for `mi` / `mission` /
  `plan` / `task`). `[fault]` clears when that verb has an argument other than `off` / `end` / `shutdown` (Warn); then
  the line passes the gate. Scripts, delays, tickers and server text never pass through it.
- `fault_clear` (Info). Both clear the marker (`s1`, `gts`), `STAGE` `HALT`, `STALLS`, `NO_RESUME` `HALT:*` and
  `Fault[REFUSED]`; `Fault[HALT]` keeps the last code.

### Logic watchdog

`#TICKER {fault_watchdog}` (every `Fault[WATCH_T]`; `fault_watchdog_arm` re-arms) runs `_fault_watch`. It counts only
while the live task is in `RUN` or `SETUP`, not ending, not KO or dead, with `Task[STALL_T]` (unset: `Fault[STALL_T]`)
above 0. Progress is a change of `Task[GEN] | Task[STATE] | Env[room_key] | <experience in Vitals> | Fault[PROGRESS] |
@CommandTaskSent{}`: a new task, state, room or experience; an entry of `T<Task[GEN]>` the CE drain ran;
`task_progress`. The EVENT refresh (`cmd_transient`), unowned or walk entries and dropped entries do not count.

| Quiet time | Action |
|---|---|
| first counted tick | stamp only (`Fault[PROGRESS_AT]`) |
| ≥ `STALL_T` | Warn, `cmd_transient {look}`, `task_force_refresh`, once per quiet stretch |
| ≥ 2 × `STALL_T` | Warn, `_task_end {ABORT} {STALL}`, `Fault[STALLS]` + 1 |
| third `STALL` of one selector run | `fault_halt {STALL}` |

`Fault[STALLS]` resets on a `COMPLETE` end and when the selector (`mi …` / `plan …`) changes. A module quiet by design
sets `Task[STALL_T]` (`0` = not watched) or calls `task_progress`. Tests: `tests/fault_watchdog.test.tin`.

## Task module contract

| Symbol | Default (`task_base.tin`) | Purpose |
|---|---|---|
| `task_setup` / `task_teardown` | no-op | Initialise; start cleanup (idempotent at the MUD-command level). |
| `task_run` | Warn | One bounded unit of policy. |
| `IsTaskConditionValid` | `1` | Setup / run may continue; any other value ends `ABORT` `CONDITION:<value>`. |
| `IsTaskComplete` | `1` | Successful completion during `RUN`. |
| `IsTaskTearDownComplete` | `1` | The framework may unload. |
| `TaskPreemptBlocker` | `''` | A code (`A-Z0-9_`) while the task must not be preempted (`BLOCKED:<code>`). Pure. |
| `TaskCombatGateSkip` | undefined (`0`) | `1`: skip the combat gate this pass; for a fight task, the setup surrender. Pure. |
| `Task[DRIVER]`, `[ROOM]`, `[DEPENDENCY]` | `EVENT`, unset, unset | "Drivers"; where the task acts; packages `loadm`ed at load and KILLed after teardown (each needs its `pkg/pkg_*.tin` file). |
| `Task[COMBAT_GATE]`, `[STALL_T]`, `[GATE_REDRIVE]`, `[TEARDOWN_TIMEOUT]` | `1`, unset, unset, `120` | "Scheduler data". |

A module may call `task_one_time_delay`, `task_delayed`, `task_force_refresh`, `task_travel`, `task_delay`,
`task_external_ticker_start` / `_stop`, `task_print_error`, `task_progress`, `fault_claim_death {owner}` (its dead
leaf), `death_expect {owner} {ttl}` and `fault_no_resume {reason}` (before a final quit).

**Trap: the default `IsTaskComplete` is 1**, and `_task_execute` checks it before `task_run`: a module that does not
override it completes on its first `RUN` pass without running. `tasks/task_demo.tin` shows the minimal shape: `LOCAL`
driver, a `task_run` that sends its command once through `CE`, and an `IsTaskComplete` that compares the answer counter
the adapter's `#ACTION` publishes (`Events[DEMO][WOUND]`) with the value seen at the send, so an earlier answer never
completes a later task. `e2e/scenarios/demo_task_pump` runs it: SETUP → RUN → COMPLETE → teardown → end published.

- `task_run` returns promptly; long waits use `task_one_time_delay`, an event or a callback. Never call `task_run`
  directly (`_task_pump` is the only dispatch entry); custom clocks call `task_external_tick`.
- Never write `Task[STATE] TRAVEL`: set `Task[ROOM]` or call `task_travel {room} {on_arrive} [{on_fail}]`. Arrival work
  belongs in `task_setup`; `Hooks[TRAVEL][COMPLETE]` fires for every walk ending, so never act on it.
- End through the latch: write `Task[STATE]` `ABORT` / `COMPLETE`, or let a predicate decide.
- A gated module never re-implements the combat / busy gate; a fight task declares `Task[COMBAT_GATE] 0`.
- `Hooks[…][task]` is the live task's slot (`Task[EVENT_HANDLER]`). A package subscribes a fan-out with its own leaf:
  a `hook-leaf` line next to its `#EVENT {VARIABLE UPDATED Hooks[…][<package>]}`, then `e2e/tte hooks`, which writes
  the fan-out blocks of `pkg/hooks/hooks.tin` (never edited by hand; [Hook registry](e2e-testing.md#hook-registry),
  `tests/hook_registry.test.tin`).

A module's own timer is `task_delay {name} {command} {seconds}`, not a raw `#DELAY` (lint R014). It lives in class
`task_module` (teardown and replace KILL it; `#UNDELAY {name}` cancels it); a pending one of the same name is cancelled
first (tt++ re-arms a pending `#DELAY` with its seconds truncated); it is not armed, and does nothing when due, while
the task ends; `command` runs in `T<gen>` and is fixed when armed, so a value read at fire time belongs in an alias it
calls. Name it `delay_task_<module>…`: a name shared with a package delay lets each cancel the other. A timer that must
fire while the task ends stays a raw `#DELAY` inside `#CLASS {task_module} {ASSIGN} {…}`, calling an alias.

`task_teardown` also runs when another `task <name>` replaces the module (it may read `Task[RESULT]` `REPLACED`). It
starts no new work, with one exception, a walk that finishes the job: `task_travel {room} {on_arrive} {on_fail}
{TEARDOWN}` from an ending task arms it without leaving `STOPPING` (`Task[TEARDOWN_WALK]`); `IsTaskTearDownComplete`
may wait for it, the deadline hard-stops it, a replace cancels it. The same argument on a running task marks it
`Task[FINISH_WALK]`: if the task ends while it is under way, the first pass keeps it as the teardown walk. Fault ends
refuse and spare neither.

### Busy probe port

The engine sends game commands it does not know; the overlay sets them in `GamePort` (class `overlay`, resident, so no
engine re-READ resets it; the engine never defines `GamePort`).

| Port | Demo (`demo/overlay.tin`) | Contract | Sent / read by |
|---|---|---|---|
| `BUSY_PROBE` | `status` | harmless, always answered with a prompt; its answers carry the throttle-probe answer and the un-busy events | the CE throttle probe, every `CombatAndBusyCheck` round, the revive walk's first plan |
| `SURRENDER` | unset | ends a fight; harmless outside one | `CombatAndBusyCheck` when a fight is suspected; a fight task's setup in combat |
| `REFRESH_PROBE` | unset | answered in a fight too; counted in the projected pressure | every task refresh, first |
| `BUSY_NUDGE` | unset | harmless while busy | a busy fight task's run pass |
| `KEEPALIVE` | unset | harmless, answered | queued when the CE queue empties (`pkg/pkg_sig.tin`) |
| `LOGIN_PREFIX` | unset | the login prompt's first answer | sent bare before the username (`pkg/pkg_session.tin`) |
| `ECHO_HIDE` | unset | a text, not a command | `@SAFT_CHECK{}` (`pkg/pkg_helper.tin`): a command containing it is not echoed |
| `DEATH_ROOMS` / `DEATH_HOME` / `DEATH_STOP` | unset | map room ids | the revive walk |
| `SCAN_CLASS` | unset | the class a room scan runs in while in flight | the callback's scan wait, the revive walk's `WAIT_SCAN` |
| `REPEAT_DEATH_OK` | unset | table of plan / task names | the repeat-death check |
| `KILL_INCIDENT_TASKS` | unset | table of task names | the kill-attempt incident (`pkg/pkg_log.tin`) |
| `TASK_PARAM` | unset | table of `<a>_<b>` task names | the task loader: `task a b <arg>` reads `task_a_b.tin` with `Task[ARG]` |
| `LOGIN_MODULE` | unset | a package `loadm`ed at every login; it publishes `Events[INITIATION][COMPLETE]` | `pkg/pkg_session.tin` |

- `core/core.tin` logs one Error after the overlay load when `BUSY_PROBE` is unset or empty
  (`tests/overlay_load.test.tin` OV-5, OV-6). Without it every site sends nothing: the throttle gate stays closed until
  the session ends, a `CombatAndBusyCheck` owner waits for its timeout, the revive walk waits for a scan.
- Any other port unset: its site sends nothing and the rest goes on (no `SURRENDER`: a suspected fight probes bare; no
  `REFRESH_PROBE`: the state commands alone; no `BUSY_NUDGE` / `KEEPALIVE`: nothing, the delay stays; no
  `LOGIN_PREFIX`: username and password alone; no `LOGIN_MODULE`: `Events[INITIATION][COMPLETE]` stays 0; no
  `SCAN_CLASS`: no scan is ever in flight; no `REPEAT_DEATH_OK`: every repeat death halts; no `KILL_INCIDENT_TASKS`:
  never an incident; no `TASK_PARAM`: every three-word load reads the three-word path; no `ECHO_HIDE`: every command is echoed). Tests: `tests/sig_keepalive.test.tin` SK-2..SK-4,
  `tests/echo_hide.test.tin` EH-1..EH-3.

### Game ports

The engine walks, aborts walks and asks where it is by name; the adapter defines those names and the engine defines no
default: a redefined name keeps the class that defined it first
([runtime](../.codex/skills/tintin-expert/references/runtime.md), `tests/class_ownership.test.tin` case vi), so a default
in a re-READ engine file (`pkg/pkg_task.tin` at every load) would take the adapter's body back.

| Port | Kind | Demo stub | Contract | Engine callers |
|---|---|---|---|---|
| `travel_ensure` | alias | no-op | load the walker if needed; idempotent | `_callback_arm`, `_callback_travel` |
| `@Travel{from;to}` | function | `0` | start a walk; `1` = started (an empty path completes inside the call), else refused | `_callback_travel` |
| `@TravelBanUntil{from;to}` | function | `0` | `0` unless temporary edge bans alone cut `from → to`; then the epoch the earliest of them on the ban-free route expires; no incident, no walk | the task room check (a refused walk) |
| `@IsRoomEqualToCurrentRoom{room}` | function | `0` | `1` when standing in `room` | callback arm and arrival, the task room check |
| `@LocNeedsProbe{}` | function | `0` | `1` when the room cannot be told from its twins yet | callback arm and scan wait, the task room check |
| `drain_hint_pin {node}` | alias | no-op | place the room on the node a drained process left in its marker (the next process's first room scan), when this room can be that node | the `drain_hint` subscriber (`pkg/pkg_drain.tin`) |
| `@DrainRoom{}` | function | `{KIND}{NONE}{NODE}{}{WALK}{0}` | the pre-restart drain's room verdict: `READY` (one look tells the room), `HINT` (a twin the walk told apart), `PARK` (`NODE` = where to walk first), `NONE`; `WALK` 1 while a walk runs | `drain` (`pkg/pkg_drain.tin`) |
| `travel_stop {by}` | alias | no-op | graceful stop, ends with `Events[TRAVEL][STOPPED]` | `_task_teardown_begin`, `_task_cancel_travel` |
| `travel_abort {by}` | alias | no-op | immediate stop | the teardown deadline, fault ends, the forced hold |
| `travel_unload` | alias | no-op | drop the walk state without moving | the revive walk's drop |
| `loc_probe` | alias | no-op | ask the server where the character is | the teardown deadline |
| `@TravelStopping{}` | function | `0` | `1` while a stop is pending | the `ROOM_BUSY` Warn |
| `@TravelTransit{[1]}` | function | `0` | `1` while a pipelined walk still has moves beyond the scanned room (`1` threshold for `ROOM_UPDATE COMPLETE`) | `_task_receive_event`, `_task_receive_room_scan` |

With the demo stubs nothing walks: a `callback` logs its Error and is dropped, and a task with `Task[ROOM]` ends `ABORT`
(`ROOM_UNKNOWN` while no room key is known, else `NO_ROUTE`); demo tasks set no `Task[ROOM]`.

- **Optional data port `UiPort`** (task `12-02-ui-hud-panels`): `UiPort[HUD1]` / `UiPort[HUD2]` name an alias that sets
  `Ui[SEC][hud1]` / `Ui[SEC][hud2]` to one row of text from state (a game's character and location rows).
  `pkg/pkg_ui.tin` runs it on its 1 s tick only behind `&{UiPort[…]}`; the alias must not print, send or write game
  state. Unset (the demo overlay) leaves the row out: the HUD is the engine's task line alone. Data, not a name: the
  engine sets `UiPort` to `{}` at load when unset, so it is not in the boot check.
- **Boot check:** after the overlay load `core/core.tin` looks every port up (`#INFO … SAVE`) and logs one Error naming
  each missing one (an undefined alias would go to the MUD as text, an undefined function stays literal); it leaves no
  state (`tests/overlay_load.test.tin` OV-7, OV-8; `tests/fixtures/overlay_load/ports.tin` defines all nine).
- **State contract:** the adapter writes `Travel[…]`, the engine only reads it: `Travel[started]` `1` while a walk runs,
  `Travel[GEN]` the task generation that started it, `Travel[WALK]` the walk number (tag `W<n>`), `Travel[STOP]` while a
  stop is pending, `Travel[DEST]` (logged). `models/state_global.tin` initialises `Travel` empty. The walker publishes
  `Events[TRAVEL][COMPLETE]`, `Events[TRAVEL][STOPPED]` (`{SEQ}{CALLBACK}{REASON}`) and `Exception[TRAVEL][LOST]`.
- **Guards:** the engine calls `travel_stop`, `travel_abort`, `travel_unload` and `loc_probe` only behind
  `$Travel[started] == "1"`.
- **Optional port:** `@EmergencyExitActive{}`, called only behind `&{Quit[EMERGENCY]}` (created by the same adapter
  module), so it is not in the boot check.

### Mission graceful shutdown

`mi shutdown <name>` asks a repeating mission to wind down. `pkg/pkg_mission.tin` owns the mechanism; the overlay fills
the registry. A mission is registered when its process-lifetime latch `MissionControl[SHUTDOWN][<NAME>]` (upper-cased,
`#FORMAT %u`) exists; the overlay initialises it to `0`, the engine defines none (`MissionControl` is in the resident
class `mission`). Unregistered: one Error. Registered: the latch becomes `1`; with the mission active the runner calls
`Mission[SHUTDOWN_HANDLER]`, else with the plan of that name active `Plan[SHUTDOWN_HANDLER]` (missing: Error), else one
Info. While the latch is `1`, `mi <name>` logs one Info and returns before `mission_load`, and `plan <name>` logs one
Info and returns before the file check (both after the halt gate), so the session stays connected and idle.

### Plans and the planner

- `pkg/pkg_planner.tin` (`loadm planner`): `planner_add_rule {<prio>} {<cond>} {<action>}`, `planner on|off|run|clear`.
  Highest priority first, one action per evaluation, none while `Task[NAME]` exists or while halted; re-plans on
  `planner on|run`, the 2 s ticker and 0.1 s after a teardown (not `REPLACED`); `COOLDOWN` (5 s) spaces fired actions.
  One task per round keeps higher rules evaluated between rounds. Escape conditions (`{\$Var[x] < 80}`, `{\@Fn{}}`) or
  they freeze at add time; condition functions must be resident.
- `plan <name>` (`pkg/pkg_plan.tin`) checks the name (`^[a-z0-9_]+$`) and `plans/plan_<name>.tin`, stops a mission and
  the old plan, `task off`, reads the file into class `plan_module` (a placeholder `Task[NAME]` blocks the planner during
  the READ, `tests/class_ownership.test.tin` iii) and evaluates at once. `plan off` undoes it.

## Change checklist

1. Update `pkg/pkg_task.tin` (or the resident package concerned) and this document, diagrams included.
2. Add or extend a unit test under `tests/` for the new invariant (kit: `tests/lib/kit.tin`,
   [testing](../.codex/skills/tintin-expert/references/testing.md)).
3. A change to what a task owns or reclaims (CE owner, callback gen, walk gen, `task_delay`, dependency KILL,
   `TASK_KEEP_CLASSES`) updates "Resource ownership" and keeps the publish contract; a new end kind adds a `RESULT` row
   and a subscriber column.
4. A preempt change updates "Preempt and resume"; a preempter reads no module state (lint R018).
5. A fault / death change (claims, declarations, `fault_no_resume`, progress signals, `Task[STALL_T]`) updates "Faults"
   and runs `e2e/tte unit fault_watchdog`.
6. A port change updates "Busy probe port" / "Game ports" and `demo/overlay.tin`, and runs `e2e/tte unit overlay_load`.
7. A new or moved fan-out leaf is a `hook-leaf` line plus `e2e/tte hooks`, never a hand edit; an order the framework
   relies on is a constraint with its reason. Run `e2e/tte hooks --check` and `e2e/tte unit hook_registry`.
8. A new or changed task file: `e2e/tte unit task_module_read class_ownership`.
9. Lint each changed `.tin` file (`bash .codex/skills/tintin-expert/lint.sh <file>`), then `e2e/tte verify` (unit tests,
   every scenario including `demo_task_pump`, diff, coverage; never tt++ directly, [e2e-testing](e2e-testing.md)). A
   change to `#DELAY` / `#TICKER` / whole-second comparisons runs `e2e/tte verify --perturb 2`.
