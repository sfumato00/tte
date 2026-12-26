# Data boundaries

Paths in this reference are relative to the repository root.

## Database calls

The database rules (SQL only through `pkg/pkg_db.tin`, escape every interpolated value,
`*ExecTxn` instead of `BEGIN` / `COMMIT` / `PRAGMA`, return codes, batching) are owned by
`.trellis/spec/backend/database-guidelines.md`. This section covers only the tt++ argument
mechanics behind them.

- Why SQL goes in one double-braced argument (`@StateQuery{{$sql}}`): function
  arguments are split on `;` after substitution, and the extra brace layer protects
  embedded semicolons. The callee reads `%1` normally.
- Why `SqlEscape` (`pkg/pkg_db.tin`) strips braces: unbalanced braces cannot
  survive brace-wrapped argument passing.
- Escape into a `#LOCAL` first, then interpolate the local into the query, as every
  call site does (the `DbLease*` functions in `pkg/pkg_db.tin`):

```tintin++
#LOCAL {key} {@SqlEscape{$item_key}};
#LOCAL {rows} {@StateQuery{{SELECT name,count FROM item_count WHERE item_key='$key'}}};
#LOCAL {row} {};
#FOREACH {$rows[%*]} {row} {
    #LOCAL {parts} {$row};
    #LIST {parts} {EXPLODE} {|};
    #NOP {Inspect and validate fields before consuming the row};
};
```

## Literal keys and canonical identities

SQL escaping and TinTin++ variable lookup are separate interpretation boundaries.
Use strict keys on both sides when server text, a database field, a config value,
or a function argument becomes a literal nested key:

```tintin++
#VARIABLE {_Cache[COUNT][=$item_key][=$owner]} {$count};
#LOCAL {count} {$_Cache[COUNT][=$item_key][=$owner]};
```

An empty bare index selects the whole table (*probe*): with `$k` empty, `&{T[$k]}` is the
row count (true) and `$T[$k]` expands every row, so a lookup by an unknown key can run or
send a whole table. `&{T[=$k]}` is 0 and `$T[=$k]` empty there, and equal to the bare lookup
for a real key (spaces and punctuation included). A write `T[=$k]` with `$k` empty creates a
`""` row (other rows untouched): guard writes keyed by a possibly empty key, and test
`"$k" == ""` first where an unknown key needs its own answer.

Keep intentional pattern/index selectors distinct from data keys. A strict-match
warning about replacing `\` with `=` calls for checking the consumer's selectors
and tracing the unexpected byte back to its source, not blindly replacing data.

Before server text becomes canonical state or a database key, strip known server
formatting sequences, trim it, and reject empty values or residual ESC bytes. Do this at
ingestion-to-state boundaries. Do not silently remove unknown escapes: they may indicate
protocol drift. Validate row shape and identity fields before loading persisted rows into a
variable tree as well. Captures of an `#ACTION` whose pattern does not start with `~` are
already colour-stripped ([runtime](runtime.md#triggers)): there the check is defensive, and
an ESC can reach state only through a `~` pattern, persisted rows, or other non-trigger text.

An event that triggers a failing snapshot scan may only reveal older corruption.
Trace the failing read back through persistence and capture boundaries; do not
assume the latest event produced the malformed value.

## Server text in trigger arguments

Trigger arguments (`%0`, `%1`, …) are substituted in a secured form (`}` → `\x7D`,
`;` → `\;`, `$` → `\$`), and `#LINE LOG {file} {… %0}` writes the original text back
verbatim (`#LINE LOGMODE RAW {…}` also keeps colour codes). Server text logged this way
never executes (the `S` / `P` rows of `pkg/pkg_capture.tin`).
Never copy `%0` into code that re-parses it: `#SYSTEM`, `#SCRIPT`, `#{session} {…}`.

## Shell and substitution traps

When maintaining an existing `#SCRIPT` / `#SYSTEM` wrapper (live example: `_DbRun` in
`pkg/pkg_db.tin`):

- Write `2>&1` and `$?`, never `2>&&1` or `$$?` (lint R003). TinTin++ substitutes its own
  variables before handing the command to the shell; unmatched shell forms pass
  through. Choose shell variable names that cannot collide with TinTin++ variables.
  Shell control syntax (`if … then … fi`, `&&`, `||`, `2>/dev/null`) works verbatim
  (the state-root `#SCRIPT` in `core/core.tin`, the `ExpectFile*` helpers in `tests/lib/kit.tin`).
- `#SCRIPT` produces a list, one element per output line. A scalar-returning
  function returns `$result[1]`; returning `$result` leaks the list form `{1}{value}`
  to the caller (lint R006). A multi-row query returns/iterates the whole list.
- Brace-wrapping protects TinTin++ argument boundaries, not shell syntax. Quote
  interpolated shell arguments with `_DbShellQuote` (`pkg/pkg_db.tin`).
- Literal braces in `#REPLACE` patterns use hex with ONE backslash: `\x7B` and
  `\x7D`. A doubled backslash matches nothing (lint R011). See `SqlEscape` in
  `pkg/pkg_db.tin` for the actual pattern spelling.
