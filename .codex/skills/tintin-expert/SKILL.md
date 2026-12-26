---
name: tintin-expert
description: Write, review, debug, and statically lint TinTin++ (.tin) scripts in tt-v3. Use for any change to .tin files (event bus, hooks, tasks, packages, the game adapter, regression tests). Run tt++ only through the e2e harness `e2e/tte`.
---

# TinTin++ in tt-v3

Hard constraints: the repository's `AGENTS.md`. Architecture, contracts and conventions:
`.trellis/spec/backend/index.md`. TinTin++ is its own scripting language: built-in
commands start with `#`; aliases such as `CE` and `Info` do not. Run `tt++` only through
`e2e/tte` (`docs/e2e-testing.md`); never start it directly or against a real server.
Shell paths below are relative to the repository root; reference links are relative
to this skill. Read only the references relevant to the work.

## Workflow

1. Trace the affected producer, hook subscribers, state consumer, and teardown.
   Read nearby code and relevant references before editing.
2. Make the change using the syntax rules below. Task framework changes follow
   `docs/task-workflow.md`; other contracts are in `.trellis/spec/backend/`.
3. Lint every changed or new `.tin` file explicitly, then review the affected path.
4. Verify at runtime (`docs/e2e-testing.md`): `e2e/tte verify` (unit with `new failures: 0`,
   every scenario with coverage, diff vs `HEAD`, coverage gate) must exit 0; explain every change
   in its `diff.md`.
   A new or changed `#ACTION` pattern is guarded by `tests/action_overlap.test.tin` (one action
   fires per line; overlap and duplicate check, allow-list `tests/fixtures/action_overlap.allow.tsv`;
   see [e2e-testing](../../../docs/e2e-testing.md)).

| Work involves | Read |
|---|---|
| Command syntax, priorities, `#LIST` / `#FORMAT` / `#LINE` options, output commands | [Commands](references/commands.md) |
| Trigger, scope, comparison, event and session semantics (one `#ACTION` per line) | [Runtime facts](references/runtime.md) |
| SQL, shell commands, dynamic keys, server text as data | [Data boundaries](references/data-boundaries.md) |
| Regression tests, the test kit, event injection, timers | [Testing](references/testing.md) |
| Task states, drivers, scheduling, teardown, module contract | `docs/task-workflow.md`, `tasks/abstract/task_base.tin`, example `tasks/task_demo.tin` |
| Server-text `#ACTION`s that publish `Events[…]` | `pkg/event_bus/`, `pkg/hooks/hooks.tin`, and your overlay (example: `demo/overlay.tin`) |
| Subscribing a `pkg/hooks/hooks.tin` fan-out (new leaf, order) | `#NOP {hook-leaf …}` next to the subscriber's `#EVENT`, then `e2e/tte hooks` (never edit the generated blocks; guarded by `tests/hook_registry.test.tin`): [e2e-testing](../../../docs/e2e-testing.md) |

## Syntax to keep in view

- Use uppercase, unabbreviated built-ins: `#VARIABLE`, `#UNVARIABLE`, `#IF`.
- Group arguments with `{…}`. Quotes are for string comparisons, not grouping.
  Assign with `#VARIABLE {name} {value}` or `#LOCAL {name} {value}`;
  calculate with `#MATH {name} {expression}`. Delete with `#UNVARIABLE {name};`.
- End statements with `;`. Write comments as `#NOP {text};`: a bare semicolon
  in an unbraced comment ends it and the remaining text executes.
- `$Var[key]` reads, `@Func{a;b}` calls, `&{Var}` checks existence/size (`0` when
  unset). An existence check does not establish that a value is non-empty or valid.
- Compare with `==` / `!=`, quoting strings: `#IF {"$a" == "$b"} {…};`. The right
  side is a pattern; `===` / `!==` compare literally ([runtime](references/runtime.md)).
  `[=$key]` is a strict-key selector, not a comparison. Use it on reads and writes
  when dynamic keys are literal data, rather than intentional patterns.
- `*list[%*]` iterates keys; `$list[%*]` iterates values.
- Function/alias arguments use `%1`, `%2`, …; `%0` is all arguments.
  Protect a semicolon-bearing single argument with double braces: `@Func{{$payload}}`.
- Load modules with `class_read {name} {./path.tin};` and unload with `class_kill {name};`
  (`pkg/pkg_reload.tin`: the hot reload replays them; lint R023 reports a raw `#CLASS … READ / KILL`) (a task file nests its base with
  `#READ`: [runtime](references/runtime.md#triggers)).
  A body that creates definitions at runtime opens the module's runtime class, `#CLASS {name_rt} {ASSIGN} {…}`
  (lint R024): the reload KILLs `name`, never `name_rt`, and `class_kill {name}` kills both.
  `#LINE {ONESHOT}` supports one-shot action/event handlers. Name timers so
  teardown can cancel them with `#UNTICKER` / `#UNDELAY`.

## Static verification

```bash
bash .codex/skills/tintin-expert/lint.sh path/to/changed.tin
bash .codex/skills/tintin-expert/lint.sh                 # tracked tree vs baseline
bash .codex/skills/tintin-expert/lint.sh --list          # authoritative rule catalogue
bash .codex/skills/tintin-expert/lint.sh --only R002 tasks/
bash .codex/skills/tintin-expert/lint.sh --no-baseline    # include existing findings
bash .codex/skills/tintin-expert/lint.sh --selftest      # verify linter rules
```

Normal success prints `0 new error(s)` and exits 0; inspect new warnings as well.
`baseline.tsv` tracks counts per `(rule, file)`, not finding identities: a fix and
regression within the same pair can cancel out. Read the diff even on a clean run.
The default scan covers tracked `.tin` files only and skips the tool directories
(`.claude/`, `.codex/`) and log directories; pass new files explicitly. Exit 1 means new
ERRORs; 2 means bad invocation.

When changing lint rules, add cases to `selftest/cases.tin` (a path-scoped rule: to
`selftest/<repo path>/cases.tin`, judged as that path, e.g. `.codex/skills/tintin-expert/selftest/tasks/cases.tin`),
regenerate `selftest/expected.txt` with `--update-selftest`, review its diff, and run
`--selftest`. Use `--update-baseline` only for deliberate whole-tree baseline maintenance
after reviewing findings, never to hide a regression. Do not duplicate rule lists or
finding totals in prose.
