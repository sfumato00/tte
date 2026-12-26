# Database Guidelines

> SQLite access from TinTin++ through `pkg/pkg_db.tin`.

---

## Overview

No ORM: every `.tin` read and write goes through `pkg/pkg_db.tin` (its header is the live contract), which
forks `sqlite3 -bail` through a blocking `#SCRIPT` (`.timeout` `DB[TIMEOUT_MS]`, 5000 ms). Escaping and shell
traps: `.codex/skills/tintin-expert/references/data-boundaries.md`.

| DB | Path | Wrappers |
|----|------|----------|
| State DB | `DB[STATE_PATH]` = `$Config[STATE_DB]` (`$Config[STATE_ROOT]/state.db`, set by `core/core.tin` after `config_local.tin`; fallback `./.state/state.db` when `pkg/pkg_db.tin` loads outside the boot) | `StateQuery` / `StateExec` / `StateExecTxn` / `StateQueryTxn` / `StateEnsureColumn` |
| An adapter's own databases | `DB[GAME_PATH]`, `DB[MONITOR_PATH]` (defaults set at load; your overlay points them at its files) | `GameQuery` / `GameExec` / `GameExecTxn`, `MonitorQuery` / `MonitorExec` / `MonitorExecTxn` |

The demo uses no database of its own. `sqlite3` creates the state DB on first write; `pkg/pkg_db.tin`
creates its `lease` table at load (`CREATE TABLE IF NOT EXISTS`, one `Warn` on failure). The path is captured
at load: a test sets `Config[STATE_DB]` before the READ, or `DB[STATE_PATH]` directly.

---

## Query Patterns

### Calling convention

- Pass SQL as **one double-braced argument**: `@StateQuery{{$sql}}`, `@StateExecTxn{{$stmts}}`. tt++ splits
  function arguments on `;` at brace depth 0 after substitution; the extra brace layer protects the SQL.
- Every interpolated value goes through `@SqlEscape{}`. It doubles `'` and **strips braces** with a `Warn`
  (unbalanced braces from MUD text would truncate the statement).
- `*Exec` takes **one statement, no trailing `;`**. `*ExecTxn` takes a **semicolon-terminated** list with
  **no `BEGIN` / `COMMIT`**: `_DbExecTxn` builds `BEGIN IMMEDIATE;$stmts COMMIT;`.
- `StateQueryTxn` takes the same list and returns the rows of its `SELECT`s: a write and its read back in
  **one fork** and one transaction (`UPDATE …; SELECT changes();`). Failure: empty, `_DbRc` non-zero, nothing
  committed. Use it instead of an `Exec` + `Query` pair whenever the read must see this write (claims,
  leases). `changes()` needs sqlite ≥ 3.16; `RETURNING` is not used.
- Callers never write `BEGIN` / `COMMIT` / `PRAGMA`. The one column check is
  `@StateEnsureColumn{table;column;decl}`: it reads `pragma_table_info('<table>')` (the read-only table-valued
  form, inside `pkg/pkg_db.tin`) and runs `ALTER TABLE … ADD COLUMN` when the column is missing.

### Results and failure

- `*Exec` / `*ExecTxn` return `1` on success and `0` on failure. On failure `_DbRun` has already logged
  `Error {[db] sqlite3 rc=...}` plus the failing SQL. Callers branch on the return value and add a
  caller-level `Warn` that says what was lost ([error-handling.md](./error-handling.md)
  "Return-code helpers").
- `*Query` returns a list of `|`-separated rows. **Zero rows is not an error.** On failure it returns empty
  and sets the global `_DbRc` to non-zero; callers that must tell "no data" from "query failed" check `_DbRc`
  right after the call.
- Scalar lookups read `$_r[1]` (`COALESCE(...,0)` for a missing row). Iterate rows with
  `#FOREACH {$rows[%*]}` and `#LIST {parts} {EXPLODE} {|}`, safe only when no column can contain `|`.

### Shared `_DbOut` / `_DbRc` globals

`_DbRun` writes `_DbOut` (list of rows) and `_DbRc` as globals. A hook can fire between a caller's query and
its read of those globals, so prefer no SQL in a hook leaf at all (a per-sample record belongs in a
`#LINE LOG` file). A hook that must call `*Exec` / `*Query` saves `_DbOut[1..n]` and `_DbRc` before the call
and restores them after, by index with `#VARIABLE {_DbOut[i]}` (`#LIST ADD` splits its argument on `;`).

### Batching and cost

Every call is a synchronous fork that **blocks every session in the process** (up to `DB[TIMEOUT_MS]`).

- Batch writes **per event, not per row**: `#CAT` the statements into one local, then one `*ExecTxn`.
- Do not query per cell on a hot path: pull a snapshot once and walk it in memory.
- Do not accumulate unbounded SQL: tens of KB overflow tt++ string buffers and crash the session; flush in
  chunks of a fixed row count.

### Leases

`lease` (state DB) holds one row per resource: `holder`, `token`, `until_epoch` (live while `> now`). Every
epoch is the bot's `@Epoch{}`, never sqlite time, so test and e2e clocks hold.

| Function | Returns |
|---|---|
| `@DbLeaseAcquire{resource;holder;ttl}` | the new token when the resource was free (the same holder again does not win; ttl 0 never wins), else empty |
| `@DbLeaseHold{resource;holder;ttl}` | takes a free resource or renews the holder's own lease (token kept); the token, else empty |
| `@DbLeaseRelease{resource;holder;token}` | frees by token when given, else by holder; 1 ran / 0 DB failure |
| `@DbLeaseBreak{resource}` | frees whoever holds it; 1 / 0 |
| `@DbLeaseFree{resource}` | 1 free, 0 held **or read failed** (fail closed) |

Resource names belong to their holders: give each kind a `<prefix>:`, documented with its owner.

---

## Naming Conventions

- Tables and columns `snake_case`, indexes `idx_<table>_<purpose>`. Wrappers `<Db><Verb>` (`StateExecTxn`),
  helpers `Db<Get|Is|...><Thing>` (`DbLeaseFree`), `_Db*` internal; domain helpers live with their owner.

---

## Common Mistakes

- Calling `sqlite3` from `.tin` code outside `pkg/pkg_db.tin` (test fixture setup excepted).
- Single-braced SQL (`@StateExec{$sql}`): the first `;` in the substituted SQL splits the argument and
  truncates the statement.
- Forgetting `@SqlEscape{}` on MUD-sourced text (player names, room ids, item keys).
- `BEGIN` / `COMMIT` in an `*ExecTxn` list, or a missing trailing `;`; treating zero rows as a failure.
