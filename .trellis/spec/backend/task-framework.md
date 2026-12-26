# Task Framework

> Short summary for task modules and missions. **[docs/task-workflow.md](../../../docs/task-workflow.md) is the
> authority**; this file only points into it and lists the rules a module author needs first.

## Where things are

| Topic | Section of docs/task-workflow.md | Code |
|---|---|---|
| Files, loader, nested READ rule, halt gate | "Ownership" | `pkg/pkg_task.tin`, `tasks/abstract/task_base.tin` |
| What a generation owns and an end reclaims | "Resource ownership" | `pkg/pkg_task.tin`, `pkg/pkg_command_engine.tin` |
| States, drivers, scheduler, EVENT cycle | "States", "Drivers", "Scheduler data", "EVENT cycle" | `pkg/pkg_task.tin` |
| Room check, walks, callbacks | "Room and travel flow", "Callback contract" | `pkg/pkg_callback.tin` |
| End latch, teardown, replace, missions | "Teardown flow" | `pkg/pkg_task.tin`, `pkg/pkg_mission.tin` |
| Preempt and resume | "Preempt and resume" | `pkg/pkg_preempt.tin` |
| Death, disconnect, halt, watchdog | "Faults" | `pkg/pkg_fault.tin`, `pkg/pkg_death.tin` |
| Module contract, adapter ports | "Task module contract", "Busy probe port", "Game ports" | `demo/overlay.tin` |
| Planner and plans | "Plans and the planner" | `pkg/pkg_planner.tin`, `pkg/pkg_plan.tin` |
| What a change must update and run | "Change checklist" | `tests/` |

Minimal real module: `tasks/task_demo.tin`; `e2e/scenarios/demo_task_pump` runs it end to end. Aborting from a
module: [error-handling.md](./error-handling.md). Server text and `Vitals`:
[architecture-contracts.md](./architecture-contracts.md). File layout: [directory-structure.md](./directory-structure.md).

## Key rules

- `_task_pump` is the only dispatch entry: a module never calls `task_run` directly; a custom clock calls
  `task_external_tick`. `task_run` does one bounded step and returns.
- `task_base.tin` resets `Task`: set `Task[DRIVER]`, `Task[ROOM]`, `Task[DEPENDENCY]` after its `#READ`. Its default
  `IsTaskComplete` is `1`, checked before `task_run`: override it, or the task completes without running.
- Nest task files with `#READ {…}`, never `#CLASS task_module READ` (`tests/task_module_read.test.tin`).
- Never write `Task[STATE] TRAVEL`: set `Task[ROOM]` or call `task_travel {room} {on_arrive} [{on_fail}]`. Arrival
  resumes `SETUP`, so arrival work belongs in `task_setup`. An ending task (`@TaskEnding{}`) starts no walk, except a
  walk that finishes the job (4th argument `{TEARDOWN}`).
- `callback` / `task_travel` targets are alias names the calling file defines or loads; an inline body is rejected.
  Every `Task[DEPENDENCY]` item needs its `pkg/pkg_*.tin` file: a missing one loads nothing, and the module's calls
  into it go to the MUD as text.
- End a task through the latch only: a module writes `Task[STATE]` `ABORT` / `COMPLETE`, the framework calls
  `_task_end`; once ending, a written state is put back.
- A module's timer is `task_delay {name} {command} {seconds}`, never a raw `#DELAY` (lint R014). Only a timer that must
  fire while ending is a raw `#DELAY` inside `#CLASS {task_module} {ASSIGN}`, calling an alias. Name it
  `delay_task_<module>…`.
- What a task cycle queues, arms or walks is its generation's: the first teardown pass withdraws its CE entries,
  cancels its TASK callback and stops its walk; the teardown waits for that walk's STOPPED (deadline bounded).
- `Hooks[…][task]` is the live task's slot (`Task[EVENT_HANDLER]`). A package subscribes with its own leaf (a
  `hook-leaf` line, then `e2e/tte hooks`), never by hand in `pkg/hooks/hooks.tin`.
- Never act in a fight or while busy, and never re-implement that gate in a module: the framework gates every SETUP /
  RUN pass. A fight task declares `Task[COMBAT_GATE] 0`; `@TaskCombatGateSkip{}` skips one pass (for a fight
  task: its setup surrender).
- Stopping the current work for another job goes through the preempt API (`task_preempt` … `task_resume`), never
  `mi off` / `task off`. A preempter reads no module's internal state (lint R018); a module that must not be stopped
  now returns a code from `@TaskPreemptBlocker{}` and may read `Task[PREEMPT_HURRY]`.
- Faults are the framework's: an unexpected death ends the work `DEAD` and resumes it once after the revival, a
  disconnect ends it `DISCONNECTED` and resumes it after the reconnect, a task without progress for `Task[STALL_T]`
  (default 900 s) is warned and at twice that ended `ABORT` `STALL`. A module that owns its death calls
  `fault_claim_death {owner}` from its own dead leaf; a death it causes on purpose is declared first with
  `death_expect {owner} {ttl}`; a quiet-by-design module sets `Task[STALL_T]` (`0` = not watched) or calls
  `task_progress`; before a final quit it calls `fault_no_resume {reason}`.
- A halt (`fault_halt`) refuses every non-typed start until the operator types a start (`mi` / `plan` / `task`) or
  `fault_clear`; stops are never gated.
- Scheduler internals (`Task[RUNNING]`, `Task[REFRESH_DEADLINE]`, `Task[ROOM_SCAN_PENDING]`) are internal to
  `pkg/pkg_task.tin`; traces use `@TaskRefreshInFlight{}`.

## Missions and plans

- `mi <name>` reads `mission_<name>.tin` from the `missions` directory: `Mission[SEQ]` (task specs, `;`-separated),
  optional `Mission[REPEAT]`. A task that refines itself calls `mission_task_replace`, never `task …`.
- `plan <name>` reads `plans/plan_<name>.tin` (planner rules) and excludes an active mission. Planner conditions are
  escaped and resident; one task per round keeps the rules evaluated between rounds.
- Graceful shutdown: `mi shutdown <name>` also reaches an active plan of that name through `Plan[SHUTDOWN_HANDLER]`;
  while the latch is `1`, `plan <name>` is refused like `mi <name>`. A plan's teardown subscriber uses the `[plan]`
  slot of `Events[TASK][TEARDOWN][COMPLETED]`, declared once in `pkg/hooks/hooks.tin` (one plan is loaded at a time).
- A framework change updates docs/task-workflow.md and adds or extends a unit test under `tests/` in the same change.
