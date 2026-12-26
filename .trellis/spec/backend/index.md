# Backend Development Guidelines

> Conventions for the tt-v3 TinTin++ engine (`.tin` code, SQLite through one package, shell helpers).

---

## Overview

The repo is a single TinTin++ code base; there is no frontend layer. These files own the engine's
architecture, contracts and conventions, with real symbol and file examples. `docs/task-workflow.md`
(task framework) and `docs/e2e-testing.md` (harness) stay authoritative for their topics; when a spec
file disagrees with one of them, the doc wins, so fix the spec. `AGENTS.md` restates the hard
constraints and links here.

Load the tintin-expert skill (`.codex/skills/tintin-expert/SKILL.md`) before editing or reviewing any
`.tin` file: tt++ syntax, gotchas and lint live there (a few probed traps:
[quality-guidelines.md](./quality-guidelines.md)).

---

## Guidelines Index

| Guide | Description |
|-------|-------------|
| [Architecture Contracts](./architecture-contracts.md) | Event bus → hooks → `Char[State]`, hook registry, `CE` / `cmd_transient`, Vitals ledger, the engine / overlay seam (`GamePort`, game ports), mandatory boundaries |
| [Task Framework](./task-framework.md) | Short summary; the authority is `docs/task-workflow.md` |
| [Directory Structure](./directory-structure.md) | Layout, load paths, where new code goes, naming |
| [Database Guidelines](./database-guidelines.md) | `pkg/pkg_db.tin` wrappers, `@SqlEscape`, `*ExecTxn`, the state DB, leases |
| [Error Handling](./error-handling.md) | Return codes, guards, named timeouts, task aborts, faults, tt++ system errors |
| [Logging Guidelines](./logging-guidelines.md) | Console levels and the hold gate, incidents, data logs |
| [Quality Guidelines](./quality-guidelines.md) | The gates, tt++ traps lint misses, review checklist |

Thinking guides, including the tt++ e2e verification guide, are in
[../guides/index.md](../guides/index.md).

---

**Language**: All documentation should be written in **English**.
