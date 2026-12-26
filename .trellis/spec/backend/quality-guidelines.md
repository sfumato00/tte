# Quality Guidelines

> The gates and where their rules live, tt++ traps that pass lint, and the review checklist.

---

## Overview

This file does not restate rules that have an owner elsewhere:
- Safety (tt++ only through `e2e/tte`: sandbox copy, fake credentials, localhost fake MUD) and the
  verification steps: `AGENTS.md` and `docs/e2e-testing.md` (detail, incl. `e2e/unit-baseline.json`, the
  run cache and what `diff` cannot see).
- Lint usage, `--list` and the per-`(rule, file)` baseline counts: `.codex/skills/tintin-expert/SKILL.md`
  "Static verification"; syntax rules: its "Syntax to keep in view".
- Writing tests (kit, stubs, characterization tests before refactors, no unit tests for configuration
  files): `.codex/skills/tintin-expert/references/testing.md`.
- What the gates cannot see: [../guides/e2e-verification-guide.md](../guides/e2e-verification-guide.md).

---

## Gates (every `.tin` change)

- `e2e/tte verify` exits 0. One pass: `tte unit` (`new failures: 0` against `e2e/unit-baseline.json`; never
  add entries to make a change pass), every scenario in `e2e/scenarios/` with coverage on the logical clock,
  `tte diff` against `HEAD`, and the coverage gate against `e2e/coverage-floor` (raise it when coverage
  rises, never lower it; exemptions in `e2e/coverage-exempt.tsv` stay ≤ 5% and need approval per entry).
  Read `verdict.json` of any non-PASS run and explain every change `diff.md` reports.
- Timing-related changes (`#DELAY` / `#TICKER` / `@Epoch` / whole-second comparisons, the command engine,
  packet patch, `#SCRIPT` / `#SYSTEM`, a scenario's delays, the e2e clock) run `e2e/tte verify --perturb 2`.
- New server-text behaviour gets a scenario. The `demo_*` scenarios are hand-written: `synthetic = true` plus
  `synthetic_reason` ("Synthetic scenarios" in `docs/e2e-testing.md`).
- Lint every changed `.tin` file explicitly, new files included:
  `bash .codex/skills/tintin-expert/lint.sh path/to/file.tin`. Exit 0 = no new ERRORs against
  `.codex/skills/tintin-expert/baseline.tsv`; review the WARNs. Never refresh the baseline to pass.
- A fan-out change: `e2e/tte hooks`, then `tte unit` (`hook_registry`). A new `#ACTION`: the overlap test
  (`action_overlap`, [architecture-contracts.md](./architecture-contracts.md)).

---

## tt++ traps lint does not catch

Lint rules are listed by `bash .codex/skills/tintin-expert/lint.sh --list`; do not copy that list here.
Related traps owned elsewhere: `;` splitting function arguments (skill "Syntax to keep in view"; SQL:
[database-guidelines.md](./database-guidelines.md)), the one-backslash hex escape in `#REPLACE`
(`.codex/skills/tintin-expert/references/data-boundaries.md`), trigger, scope and session semantics
(`.codex/skills/tintin-expert/references/runtime.md`). Traps that pass lint:

- `&{Var}` checks existence or size only; it does not prove the value is non-empty or valid. Measured on a
  scalar (tt++ 2.02.61): unset → `0`, set to `{}` → `1`, set to `{mi fight}` → `2`. Use `&{Var} == 0` for
  "default only when unset" (an explicit empty override then survives a module reload; the `Command[GATE]`
  defaults in `pkg/pkg_command_engine.tin` do this), and `"$Var" != ""` for "has a value" **only when the
  variable is known to be defined**.
- An **unset** variable is not substituted: `"$Var[KEY]"` stays the literal text `$Var[KEY]`, so
  `"$Var" != ""` is TRUE for an unset variable. Guard with `&{Var}` first (`&{GamePort[X]} &&
  "$GamePort[X]" != ""`, as every port reader does), or define the variable at module load.
- `#RETURN` stores its value in a variable named `result`, and that write lands in a caller's
  `#LOCAL result`: an alias with `#LOCAL result {%3}` that then calls an `@Function` directly in its own
  body finds `$result` replaced. Never name a local `result` (lint `R012` rejects it).
- A called `@Function` sees its caller's `#LOCAL`s, and a `#FOREACH … {var}` loop variable is written as a
  global that outlives the function unless `var` is declared `#LOCAL` first. A function that reads a
  variable it never declares "works" only through its callers: pass every input as an argument.
- An `#IF {"$a" != "$b"}` string compare is unreliable when a value contains braces. Compare
  `#FORMAT … {%L}` lengths instead (`SqlEscape` in `pkg/pkg_db.tin`).
- Alias arguments are substituted when the calling line is parsed, so a `$var` or `@Func{}` passed as text
  to store for later is **frozen** at call time. Store live expressions escaped (`\$var`, `\@Func{}`) and
  substitute them at use with `#LINE SUBSTITUTE {VARIABLES;ESCAPES}` (`planner_eval`,
  `pkg/pkg_planner.tin`).
- A server reply that arrives right after the prompt can be glued to it (`> ` + the reply on one line). A
  `^%*…` trigger then captures the prompt as part of the subject, and a trigger anchored on the reply's first
  word misses the line. Don't rely on one event per command in a burst; prefer an idempotent reaction or a
  later re-query.
- Any output while tt++ holds a newline-less server tail (`PACKET PATCH`) first flushes that tail; inside
  `#LINE IGNORE` the tail is processed with every `#ACTION` and event off. Print through `pkg/pkg_print.tin`
  only ([logging-guidelines.md](./logging-guidelines.md) "Console levels"). A plain `#SHOWME` / `#ECHO`
  flushes the tail with triggers on, but **nested** inside the caller: the tail's actions and hook fan-out
  run before the caller's next command.
- Timer checks in unit tests (named `#DELAY` blocks, real time): one-shots due in the same pass fire in
  **name** order, not due order, and a delay counts from tt++'s clock when it was created; re-arming a
  pending one truncates fractional seconds. A check after a production delay waits longer and is named
  `zz_<test>_<step>`; a step that must run before it waits less and is named `aa_<test>_<step>`; repeating
  timers are checked per event, never as a count in a window. Rules: `docs/e2e-testing.md` "Timers in unit
  tests".

---

## Code review checklist

- [ ] Event pipeline, hooks, `Char[State]`, `CE`, Vitals ledger, `GamePort` / game ports instead of game
      literals in engine files: [architecture-contracts.md](./architecture-contracts.md).
- [ ] SQL: [database-guidelines.md](./database-guidelines.md).
- [ ] Task-framework changes come with the `docs/task-workflow.md` update and an extended test:
      [task-framework.md](./task-framework.md).
- [ ] Failures: callee logs, caller decides; named delays cancelled on success
      ([error-handling.md](./error-handling.md)).
- [ ] Logging level, tags, redaction and incident policy: [logging-guidelines.md](./logging-guidelines.md).
- [ ] A new `#EVENT` / hook leaf has exactly one handler per name and its `hook-leaf` declaration; generated
      blocks are regenerated, not edited.
- [ ] All gates were run, and their output was read, not only their exit codes.
- [ ] Comments (`#NOP`) explain *why* and the consequence of failure, at the density of `pkg/pkg_db.tin` and
      `pkg/pkg_command_engine.tin`.
