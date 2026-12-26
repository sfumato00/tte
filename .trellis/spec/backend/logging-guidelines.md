# Logging Guidelines

> Console output, incident evidence, and file logs.

---

## Overview

There are three separate channels. Pick the one that matches what the output is for:

| Channel | API | Lands in | Use for |
|---------|-----|----------|---------|
| Console | `Info` / `Warn` / `Error` / `Debug` / `System` (`pkg/pkg_print.tin`) | tt++ screen (and the session capture) | Operator-visible progress and problems |
| Incidents | `IncidentRecord` (`pkg/pkg_logging.tin`) | a `kind=incident` journal line + evidence files under `Incident[BASE_DIR]` (default `log/incidents`) | Evidence for death, kill attempt, crash and system-error events |
| Event journal | `EventLog {kind} {SEV} {name;…}` (`pkg/pkg_eventlog.tin`) | `log/events/<login>.jsonl`, one JSON line per event | Discrete events of one character; read with `scripts/logq timeline` |
| Data logs | `Log {msg} {level} {file}` (`pkg/pkg_logging.tin`; without a file: a `kind=log` journal line) or `#LINE LOG` from the owning package | files under `log/` (e.g. the opt-in capture log of `pkg/pkg_capture.tin`) | Structured or raw streams a package owns |

---

## Console levels

`pkg/pkg_print.tin` prefixes each message with a timestamp (`@OutputPrefix{}`) and a coloured `[Info]` /
`[Warn]` / `[Error]` / `[Debug]` / `[System]` tag, and shows it with `#LINE IGNORE {#SHOW …}` so the output
never re-triggers actions.

**Hold gate.** `config.tin` sets `PACKET PATCH` 0.75: tt++ holds a newline-less server tail (the prompt) for
that long. Any output first flushes that tail, and a flush inside `#LINE IGNORE` processes it with every
`#ACTION` and event off (the prompt action never fires). So between the `PACKET PATCH` event and the tail's
`RECEIVED LINE` the five aliases queue the already formatted line (call-time timestamp), and
`_print_release` shows the queue there, before the tail's actions. A log line can therefore appear up to
one window after its timestamp, ahead of the prompt line it preceded. Releases: `RECEIVED LINE`
(`pkg/pkg_capture.tin`), the `Hooks[SESSION][DISCONNECTED][print]` leaf (first in its fan-out), and the next
log call once the hold is older than `_PrintHold[MAX_US]` (2 s). Not held, the aliases are byte-identical to
a plain `#LINE IGNORE {#SHOW {$msg}}` (`tests/print_hold.test.tin`).

- Never print logic output inside `#LINE IGNORE` other than through these aliases: it would swallow a held
  tail again. The one other user, the timestamp reprint in `CATCH PROCESSED LINE`
  (`pkg/event_bus/event_bus.tin`), runs while tt++ processes a line, when no tail is held. The `[CMD]` echo
  of `SEND OUTPUT` and any raw `#SHOWME` / `#ECHO` are not gated: they flush the tail with triggers on,
  nested inside the caller ([runtime facts](../../../.codex/skills/tintin-expert/references/runtime.md)).
- Never pass a message through another alias argument: it would be substituted a second time (`$x`,
  `@f{}`, `%1` in the text would expand).

| Level | Use when | Example |
|-------|----------|---------|
| `Info` | Normal progress the operator wants to see | the throttle reopen `Info {[throttle] server accepts commands again after $paused s, …}` (`pkg/pkg_command_engine.tin`) |
| `Warn` | Something was skipped, lost, or degraded, but the bot keeps running | `Warn {[throttle] server throttle: CE queue cleared, sends paused, …}` |
| `Error` | An operation failed or a precondition is missing | `Error {[db] sqlite3 rc=$rc db=$db :: $_DbOut}` (`pkg/pkg_db.tin`) |
| `Debug` | Tracing. `pkg_print` has no level filter, so every `Debug` is shown. Gate high-volume traces on hot paths on `$Config[DEBUG]` or leave them commented out (`#NOP Debug {…}`) | the CE stale-entry drop `Debug {[CE] …}` (`pkg/pkg_command_engine.tin`) |

Format conventions:
- Start the message with a bracketed source tag: `[module]` or `[alias_name]` (`[db]`, `[throttle]`,
  `[CE]`, `[fault]`). Task modules use `task_print_error {msg}`, which prefixes `[$Task[MODULE]]`.
- Operator-facing text and diagnostic text may be in different languages; match the surrounding module.
- Include the values needed to act on it (`rc`, the key, the waited seconds).
- Use the `pkg_print` aliases for new logic-code output, not `#ECHO` / `#SHOWME` (the test kit's selftest uses
  `#SHOWME` deliberately).

Tests silence or record console output with the kit's log stub (`Test[log][Error][count]`, …); see
`.codex/skills/tintin-expert/references/testing.md`.

---

## Event journal

`EventLog {kind} {SEV} {name;name;…}` (`pkg/pkg_eventlog.tin`, task `11-08-event-journal`) appends
`{"v":1,"ts":…,"epoch":…,"us":…,"login":…,"kind":…,"sev":…,"name":"value",…}` to
`log/events/<login>.jsonl` (`EventLog[DIR]`, default `./log/events/`).

- A new discrete event of a character is an `EventLog` line (or an `IncidentRecord`, which writes one). `kind`, `SEV` and the names are static tokens (`[a-z][a-z0-9_]*`,
  `[A-Z]+`); a bad one drops the line with a `Warn`.
- Pass values by **variable name**: put each value in a `#LOCAL` named after its field and list the
  names. An alias argument would substitute MUD text a second time (`$x`, `@f{}`), and a table element
  cannot hold an unbalanced brace (`#ERROR: GET BRACED ARGUMENT: UNMATCHED BRACE`, the value becomes
  `{}{}`); a scalar `#LOCAL` can. `@JsonStr{name}` follows the same rule and returns text for a
  `#LINE LOG` (it escapes `$` too: tt++ substitutes a function result once more).
- `Log {msg} {level}` without a file writes kind `log`; its message still goes through an alias
  argument, so MUD text belongs in `EventLog`.

---

## Incidents

Monitoring runs on hooks like any other consumer (`Hooks[KILL][ATTEMPT][monitoring]`,
`Hooks[SYSTEM][ERROR][monitoring]`, `Hooks[SYSTEM][CRASH][monitoring]`, `pkg/pkg_log.tin`), and then:

```tintin++
IncidentRecord {system_error} {TinTin system error} {name=… operation=… code=…};
```

Each cause needs a registered policy with all three fields in `pkg/pkg_logging.tin`:

```tintin++
#VARIABLE {Incident[Policy][example][SEVERITY]} {WARN};
#VARIABLE {Incident[Policy][example][CAPTURE]} {CONTEXT};
#VARIABLE {Incident[Policy][example][CATEGORY]} {example};
```

- `CAPTURE`: `BUFFER` writes the full scrollback and metadata, `TAIL` the last `Incident[TAIL_LINES]` (200)
  scrollback lines, `CONTEXT` adds runtime state to the journal line, `LINE` writes only the event. `SEVERITY` picks the console level of the one-line notice.
- Cause and category are static, filename-safe tokens (`^[A-Za-z0-9_]+$`). An unsafe or unknown cause is
  recorded under the `unclassified` policy with a `Warn`. Dynamic text goes only in the summary or detail
  arguments and never into a path.
- Paths are prepared by `scripts/incident_files.sh`, which validates every component and prunes old files
  (`Incident[BUFFER_KEEP]` 20 buffers) and trims `TAIL` captures. Do not hand-build paths from MUD text.
- New automated callers use `IncidentRecord`. `buffer_dump [cause] [detail]` is an operator escape hatch that
  forces a full capture.
- Bot code declares a planned death with `death_expect {owner} {seconds} {detail}` (`pkg/pkg_death.tin`);
  `incident_cancel_expected_death` drops an expected-death mark.
- Full-buffer captures can contain credentials. Treat the incident directory as sensitive
  (`tests/incident_logging.test.tin`).

---

## Common Mistakes

- Using `Error` for an expected, recoverable condition, or `Info` for a lost write.
- Leaving an ungated `Debug` in a hot path (an action that fires per line, a ticker).
- Logging inside `#ACTION` instead of in the hook consumer that owns the event.
- Printing with a raw `#LINE IGNORE {#SHOW …}` (or a wrapper alias around the `pkg_print` aliases) instead of
  `Info` / `Warn` / …: it bypasses the hold gate and swallows a held prompt (a bare `> ` line without the
  timestamp prefix in the session log).
- Adding a new incident cause without all three `Incident[Policy]` fields.
- Putting MUD-sourced text into a log path.
- Passing a field value to `EventLog` / `@JsonStr{}` as an argument or through a table element instead
  of a scalar variable named by the field.
- Printing a sent command without `@CmdRedact{{$cmd}}` (`pkg/pkg_helper.tin`). A line equal to
  `$Profile[password]` must show as `<REDACTED>`; the `[CMD]` echo, the capture log and the CE refusal /
  stale-entry logs use it (`tests/cmd_redact.test.tin`).
