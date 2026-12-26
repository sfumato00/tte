# Command reference (what tt-v3 actually uses)

Paths are relative to the repository root. The core syntax rules are in
[SKILL.md](../SKILL.md); trigger, scope and session semantics are in [runtime](runtime.md).
Facts marked *probe* were observed with tt++ 2.02.61 through `e2e/tte unit`.
Everything else here is backed by the cited repository code.

```tintin++
#VARIABLE {n} {v}   #LOCAL {n} {v}   #UNVARIABLE {n}   #MATH {n} {expr}   #CAT {n} {more}
#IF {c} {then} {else}   #ELSEIF {c} {…}   #ELSE {…}
#SWITCH {"$v"} { #CASE {"a"} {…}; #DEFAULT {…}; }
#WHILE {c} {…}   #LOOP {1} {5} {i} {…}   #FOREACH {$l[%*]} {v} {…}   #BREAK   #CONTINUE
#FUNCTION {Name} { #RETURN {$x}; }        call: @Name{a1;a2}
#ALIAS {name} {body} {priority}           args: %1 %2 …, %0 = all
#ACTION {^pattern$} {body} {priority}     captures: %1 %2 …, wildcard %*
#EVENT {VARIABLE UPDATED Path[Key]} {…}   #UNEVENT {…}
#TICKER {name} {…} {secs}   #UNTICKER {name}   #DELAY {name} {…} {secs}   #UNDELAY {name}
#CLASS {n} {READ|OPEN|CLOSE|KILL|ASSIGN|WRITE} {./path.tin | body}
#LIST {l} {ADD|SIZE|EXPLODE|DELETE|COLLAPSE|GET|INSERT|TOKENIZE|REVERSE|INDEXATE|ORDER|CREATE} {arg}
#FORMAT {out} {%s|%d|%l|%u|%g|%p|%L|%M|%T|%U|%t|%a} {args}
#REPLACE {var} {pattern} {replacement}    #PARSE {str} {ch} {…}
#SCRIPT {var} {shell}   #SYSTEM {shell}
#LINE {ONESHOT|IGNORE|GAG|QUIET|LOG|LOGMODE|JSON} {…}
#SHOW {text}   #SHOWME {text}   #ECHO {text}   #GAG {pat}   #SUBSTITUTE {pat} {repl}
#NOP {comment};   #END {\};
```

## Comments

- `#NOP {…};` with braces is the safe form; a braced `#NOP` may span several lines
  (the multi-line headers of `pkg/pkg_task.tin`, `tests/class_ownership.test.tin`). The
  unbraced-`;` trap is in [SKILL.md](../SKILL.md); lint R002 does not flag an unbraced
  comment whose tail starts with `#` (`#NOP a (b); #END x;` executes `#END x`): such a tail
  is read as a command the author meant to run.

## Control flow and loops

- `#FOREACH {*l[%*]} {k}` iterates keys (`*info[CLASSES][]` in `pkg/pkg_task.tin`);
  `#FOREACH {$l[%*]} {v}` iterates values (`pkg/pkg_death.tin` walks
  `$GamePort[DEATH_ROOMS][%*]`). Mixing them up silently iterates the wrong thing.
- `#RETURN` sets the caller-visible `result`: a `#LOCAL {result}` in an alias is overwritten by
  the `#RETURN` of any function called later in the same alias (lint R012).

## Priorities

- The third argument of `#ALIAS` / `#ACTION` is a priority. When two alias patterns
  match the same input, the lower number wins; an alias without one behaves as 5
  (*probe*: it lost to priority 4 and beat priority 6). `tasks/abstract/task_base.tin`
  gives the default task aliases (`task_setup`, `task_run`, `task_teardown`) `{9}`.
- The same priority argument decides which single `#ACTION` fires on a line where several
  patterns match: [runtime](runtime.md#triggers). The overlay's server-text actions
  (`demo/overlay.tin`) set no priority or `1`.
- `tasks/abstract/task_base.tin` also passes `{9}` to `#FUNCTION`; its effect is not
  established, so do not copy it as a priority.

## Classes

- `#CLASS {name} {READ} {./path.tin}` loads a module (module code goes through `class_read` / `class_kill`,
  `pkg/pkg_reload.tin`, which run these); `KILL` removes everything in the
  class (`_task_load` in `pkg/pkg_task.tin` kills the previous `task_module` before reading the
  next); `ASSIGN {body}` creates the body's triggers and timers in that class, so the next `KILL`
  removes them too (`task_delay` in `pkg/pkg_task.tin`) and substitutes `$` / `@` in the body
  when it runs (use OPEN … CLOSE for fire-time tests: [runtime](runtime.md)); `WRITE` saves the
  class (`e2e/harness/entry.tin` state dump). Full state dumps: [runtime](runtime.md).

## Lists and formatting

- `#LIST … INDEXATE {field}` + `ORDER` (+ `REVERSE`) order a table of records by a field
  (`Planner[RULES]` in `pkg/pkg_planner.tin`); ORDER compares numbers numerically
  (120 > 20 > 9 > 5, noted in the module header).
  `EXPLODE` splits a string on a separator into a list.
- `#FORMAT`: `%U` epoch in microseconds (16 digits) and `%T` epoch in seconds (10 digits)
  (*probe*; `pkg/pkg_datetime.tin`); `%t` takes a strftime format as the argument
  (`pkg/pkg_datetime.tin`; the epoch argument trap: [runtime](runtime.md)); `%M` is metric, not
  milliseconds (*probe*: `1234567` → `1.23M`); `%L` is the length (`SqlEscape`,
  `pkg/pkg_db.tin`); `%a` turns a character code into the character (`#FORMAT {esc} {%a} {27}`,
  `tests/cmd_printable.test.tin`).

## Output

- `#SHOW` / `#SHOWME` output passes through triggers: `#SHOWME {line}` fires a matching
  `#ACTION`, which is how tests drive patterns (`tests/action_overlap.test.tin`). `#ECHO`
  output does not (*probe*). `pkg/pkg_print.tin` wraps `#SHOW` in `#LINE IGNORE` for that reason.
- Colour tags of the log aliases (`pkg/pkg_print.tin`): `<cfa>` Info, `<fca>` Warn,
  `<faa>` Error, `<acf>` Debug, `<ded>` System. Call the aliases instead of embedding tags
  (`.trellis/spec/backend/logging-guidelines.md`).

## `#LINE`

- `#LINE ONESHOT {#ACTION …}` makes the trigger created inside fire only once (*probe*: a
  second matching line did not fire it). Use it to await one reply.
- `#LINE QUIET` wraps the optional `config_local.tin` read (`core/core.tin`) and the
  `#UNDELAY`s of delays that may not be pending (`pkg/pkg_session.tin`, `pkg/pkg_connect.tin`).
  It is not what makes the read optional: tt++ keeps running after a missing file anyway
  ([runtime](runtime.md)).
- `#LINE LOG {file} {text}` appends a row with the trigger arguments written back verbatim;
  `#LINE LOGMODE RAW {…}` keeps colour codes (`pkg/pkg_capture.tin`,
  [data boundaries](data-boundaries.md#server-text-in-trigger-arguments)).

## Shell and patterns

- `#SCRIPT` / `#SYSTEM` substitution, list results and quoting:
  [data boundaries](data-boundaries.md#shell-and-substitution-traps).
- Literal braces in `#REPLACE` patterns: [data boundaries](data-boundaries.md#shell-and-substitution-traps).
