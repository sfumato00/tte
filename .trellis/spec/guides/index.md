# Thinking Guides

> **Purpose**: catch the "didn't think of that" bugs before they ship. The rules live in
> [../backend/index.md](../backend/index.md) and the docs they link to; these guides are checklists
> that point there.

## Available Guides

| Guide | Purpose | When to Use |
|-------|---------|-------------|
| [E2E Verification Guide](./e2e-verification-guide.md) | Runtime verification loop and tt++ traps | Any `.tin` change; writing scenarios or harness code |

## Quick Reference: Thinking Triggers

- [ ] You add or change an `#ACTION`, an `Events[…]` key or a `Hooks[…][<subscriber>]` key
- [ ] Server text ends up in SQL, a `#SCRIPT` call or a variable key
- [ ] Code reads `Char[State]` or `Vitals` and acts on it
- [ ] A module may run without `core/core.tin` (a test, `loadm`, `Task[DEPENDENCY]`)
- [ ] You change a constant or default (throttle, task defaults, timeouts)

→ Read the owner in [../backend/](../backend/index.md), then the [E2E Verification Guide](./e2e-verification-guide.md).

## Verifying AI review findings

- [ ] "Input can be malicious": check the source. Server text and other players' names and lines
  are untrusted (see `@SqlEscape`); the repo's own config files are not.
- [ ] "Missing validation": is the value already cleaned at ingestion, upstream of this code?
- [ ] "Behaviour change": read the code comments and the owner spec. Is it intentional?
- [ ] "Bug in a test": mentally delete the feature. Does the test still pass? Then it is tautological.

## Pre-Modification Rule (CRITICAL)

> **Before changing ANY value or name, search for it first.**

```bash
git grep -nP 'Command\[THROTTLE\]' -- '*.tin' '*.md'
```

Use `git grep -P` or `rg`, not `grep -r .` (git-ignored `log/` and `.e2e-runs` hold copies of the
code) and not `git grep -E` (no `\s` / `\b` there).
