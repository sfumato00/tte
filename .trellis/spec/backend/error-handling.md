# Error Handling

> TinTin++ has no exceptions. Failures are return values, state transitions, events, and log lines.

---

## Overview

| Failure kind | Mechanism | Example |
|--------------|-----------|---------|
| A helper call failed (DB, shell) | Callee returns `1`/`0` and logs `Error`; caller branches and adds a `Warn` describing what was lost | `_DbRun` / `*Exec` in `pkg/pkg_db.tin` |
| A query failed vs. returned nothing | Check `_DbRc` right after the call | `_DbExec` (`pkg/pkg_db.tin`) |
| Bad argument to an alias or function | `Error {…usage…}`, then `#RETURN` (a function returns its failure value) | `loadm` with no name (`pkg/pkg_modules.tin`), `@DbLeaseRelease{}` without holder or token |
| A task cannot proceed | `task_print_error`, then set `Task[RESULT]` + `Task[STATE]` to `ABORT` | the pump latches it (`_task_end {ABORT} {MODULE}`, `pkg/pkg_task.tin`) |
| A server reply never arrives | Named `#DELAY` timeout, cancelled with `#UNDELAY` on the success path | `delay_connection_timeout` (`pkg/pkg_session.tin`) |
| tt++ itself errors or crashes | `#EVENT {SYSTEM ERROR}` / `{SYSTEM CRASH}` / `{READ ERROR}` → `Events[SYSTEM][…][SEQ]` → `Hooks[SYSTEM][…][monitoring]` → `IncidentRecord` | `pkg/event_bus/event_bus_system.tin`, `pkg/pkg_log.tin` |
| Unexpected death, disconnect, stalled task | The fault package ("Faults" below) | `pkg/pkg_fault.tin`, `docs/task-workflow.md` "Faults" |

---

## Patterns

### Return-code helpers: the callee logs, the caller decides

```tintin++
#LOCAL ok {@StateExecTxn{{$stmts}}};
#IF {!$ok} {
    #NOP {StateExecTxn already logged the sqlite error. The batch is lost, not half-applied.};
    Warn {[my_module] failed to persist the batch for $key};
};
```

- Do not log the low-level error twice: the caller's `Warn` says **what was lost**, with the caller's tag,
  and a `#NOP` states the consequence and the recovery ("lost, not half-applied", "re-probed next time").
- Prefer degrading (skip this cycle, retry on the next event) over aborting the bot. When a dependency is
  mandatory, block explicitly and say so in the `Warn` (the lease table check in `pkg/pkg_db.tin` warns that
  lease holders will not dispatch).

### Timeouts with named delays

- Name every delay you may need to cancel, `#UNDELAY` it before re-arming (`#LINE QUIET {#UNDELAY {name}}`:
  re-arming a pending name truncates fractional seconds), and `#UNDELAY` it on the success path
  (`delay_connection_timeout`: armed on `SESSION CONNECTED`, cancelled by the login prompt).
- The timeout body re-checks that its request is still the active one (`_command_gate_probe` returns at once
  once the gate is open), so a late timer cannot act on another request; the completion alias is idempotent
  (`_command_gate_open` returns early when the gate is not closed).
- A delay a package arms at runtime belongs to its class (`#CLASS <pkg> {ASSIGN} {…}`), so `killm` and a
  task teardown remove it (lint `R014` in `tasks/`); a `#DELAY` body never writes `Task[STATE]` (lint
  `R015`: it would end whichever task is live when it fires).

### Task failures

A task module that cannot proceed logs and sets the framework state; the pump turns it into the end latch
(the first end request wins). What follows: `docs/task-workflow.md` "Teardown flow",
[task-framework.md](./task-framework.md).

```tintin++
task_print_error {cannot configure $what: $reason};
#VARIABLE {Task[RESULT]} {ABORT};
#VARIABLE {Task[STATE]} {$TASK_STATES[ABORT]};
#RETURN;
```

### Faults

`pkg/pkg_fault.tin` (resident) handles what no module owns (`docs/task-workflow.md` "Faults"):
- **Unclaimed death**: the work ends `DEAD`, the shared revive walk runs (`death_walk`, `pkg/pkg_death.tin`)
  and the work resumes once. A repeat within `Fault[REPEAT_T]` (1800 s) halts, unless it was declared with
  `death_expect`, the running plan / task is in `GamePort[REPEAT_DEATH_OK]`, or `Fault[REPEAT_HALT]` is 0. A
  module that owns its death calls `fault_claim_death`; it never revives or resumes an unclaimed one itself.
- **Disconnect**: the work ends `DISCONNECTED` with a resume record, resumed once 5 s after the next
  `Events[INITIATION][COMPLETE]`; mark a final quit with `fault_no_resume {reason}` first.
- **Logic watchdog**: no progress for `STALL_T` (900 s; `Task[STALL_T]` per module, 0 = not watched) → one
  `Warn`, `look` and a refresh; twice that → `ABORT STALL`; the third stall of one run halts until an operator
  starts work or types `fault_clear`. A module that progresses invisibly calls `task_progress`
  (`tests/fault_watchdog.test.tin`).

---

## Common Mistakes

- Treating zero rows as an error, or ignoring `_DbRc` when the difference matters.
- Logging the same failure at both callee and caller with `Error`.
- An unnamed `#DELAY` used as a timeout: it cannot be cancelled, so it fires after success.
- Reading a variable that may be unset without an `&{…}` guard (`#IF {&{Task[DEPENDENCY]}}`; what `&{Var}`
  proves: [quality-guidelines.md](./quality-guidelines.md) "tt++ traps lint does not catch").
- Using MUD-sourced text as a file path, or unescaped in SQL / shell ([database-guidelines.md](./database-guidelines.md),
  `.codex/skills/tintin-expert/references/data-boundaries.md`).
- `#RETURN {$x}` where `$x` came from `#SCRIPT`: that returns the list form; return `$x[1]` (lint `R006`).
