# TinTin++ (vendored)

| File | What |
|---|---|
| `tintin-2.02.61.tar.gz` | upstream release, unmodified: `https://github.com/scandum/tintin/archive/refs/tags/2.02.61.tar.gz`, sha256 `aa85517d04ea4129171aa093876729c9ce7dfa4fc894f890bc96283c7b3d0e24` (checked by `scripts/build_tintin.sh`) |
| `patches/0001-release-pooled-free-strings.patch` | give freed pool strings back to malloc |
| `patches/0002-free-broken-loop-tokens.patch` | free the data of a loop token a `#RETURN` left BROKEN |
| `patches/0003-do-not-replay-a-stale-buffer-on-eof.patch` | on a server close process only the bytes of that poll; flush a held tail once |
| `patches/0004-detect-prompt-copy.patch` | `detect_prompt` matches a converted copy, the held tail stays unconverted (upstream 2.02.62) |
| `patches/0005-prompt-whole-line.patch` | `detect_prompt` tests the whole held line, bounded |
| `patches/0006-low-latency-io.patch` | event-driven socket wakeup in `mainloop()`, disable 100 ms idle-socket skip, `TCP_NODELAY`/`TCP_QUICKACK`, boot-time timer seeding and fractional re-arm fix in `src/data.c` under `TTV3_LOW_LATENCY=1` |
| `patches/0007-fast-sqlite-script.patch` | in-process 4-slot cached `libsqlite3` fast-path for `#SCRIPT sqlite3` calls under `TTV3_FAST_SQLITE=1` with `(st_dev, st_ino)`/`S_ISREG` and path-bounds hardening |
| `patches/0008-signal-safe-crash-handling-and-syserr_fatal-fix.patch` | fix `syserr_fatal()` secondary `SIGSEGV`, add `print_stdout` `format(printf)` attribute, fix `"SIGHUB"` → `"SIGHUP"` / `"signal SIGUSR2"`, register `SIGBUS`/`SIGILL`, defer `SIGTERM`/`SIGHUP`/`SIGUSR1`/`SIGUSR2` outside signal context, and add async-signal-safe stderr/backtrace + `alarm(3)` on sync fatal signals |
| `patches/0009-log-enospc-handling-line-log-recursion-and-fd-guards.patch` | propagate `ENOSPC`/`EIO` errors in `logit()` and `buffer_write()` with `strerror(errno)`, break `#LINE LOG` `RECEIVED ERROR` recursion while preserving held `PACKET PATCH` tails, bound `logit()` copies, close idle `line_file`/`next_file` FDs, and add `FD_SETSIZE` guards |
| `patches/0010-info-memory-64-bit-format-and-fast-sqlite-counters.patch` | fix `#INFO MEMORY` 32-bit `%d` overflows (`%lld`/`%zu`) and expose `TTV3_FAST_SQLITE` diagnostic counters in `#INFO MEMORY` |
| `patches/0011-bounds-checked-dynamic-substitute.patch` | refactor `substitute()` onto a bounds-checked output sink (`substitute_core()`, `substitute_n()`, `substitute_str()`, `sub_arg_in_braces_str()`), upgrade `#VARIABLE`/`#LOCAL`/`#CAT`/`#FOREACH`/`#RETURN`/`print_lines` to dynamic `STR_FLAG_LIST` buffers so `>50 KB` values copy losslessly, bound smaller-than-`BUFFER_SIZE` `draw.c`/`mapper.c` callers, and fix `str_alloc_stack()` off-by-one |
| `patches/0012-crash-observability-event-ignore-and-altstack.patch` | clear per-session `LIST_FLAG_IGNORE` on `LIST_EVENT` across all sessions before `SIGHUP` and `SYSTEM CRASH` in `syserr_fatal()`, install a portable `mmap`-backed 512 KB `sigaltstack()` with runtime `SIGSTKSZ` floor and `backtrace()` warm-up, and set `SA_ONSTACK` on fatal and deferred signal handlers |

Vendored so that the test harness (`e2e/tte`) and a deployment build the same binary offline.

## License

TinTin++ is free software under the **GNU General Public License, version 3 or later** (`COPYING` inside the
tarball). This directory (the tarball and the patches, which are derived works of TinTin++) is a separate
component under GPL-3.0-or-later; the rest of this repository is under the license in `/LICENSE`. The bot
scripts only run the client; they do not link against it.

The first three fixes were offered upstream: [scandum/tintin#319](https://github.com/scandum/tintin/pull/319) (0002),
[scandum/tintin#320](https://github.com/scandum/tintin/pull/320) (0001) and
[scandum/tintin#321](https://github.com/scandum/tintin/pull/321) (0003). If upstream merges a fix (possibly
reworked), drop the matching patch at the next tarball bump. 0004 is upstream's own change (2.02.62); 0005 is not
offered upstream yet.

## Why 0001 (pool release)

Stock tt++ keeps every string it ever allocated in its own pool (`src/memory.c`): `str_free` only
flags the entry FREE, nothing is ever `free()`d. Deleted nodes are disposed in `memory_update()`
(`src/update.c`) every 10 pulses, so a burst of input processing inside one window (for example a
crowded room scan that forks a process per line) raises the pool's high-water mark for good. A
long-running bot grew to 85 MB with 27.6 MB of pooled FREE strings against 2.9 MB live.

The patch, applied by `memory_update()` after disposing:

- frees the FREE entries above `TTV3_POOL_KEEP` (env, default 4096; `-1` = stock behaviour) and
  leaves an empty (NULL) slot that a later allocation fills;
- compacts the slot table when at least 65536 slots and more than half of it are empty (at most
  every 10 s; checked only in a `memory_update()` that released something);
- `malloc_trim(0)` on glibc, at most once per second, also only after a release;
- `#INFO MEMORY` skips empty slots and prints `EMPTY LEN`, `RELEASED`, `COMPACTED`, `POOL KEEP`.

## Why 0002 (BROKEN loop tokens)

`parse_script()` (`src/tokenize.c`) marks a `#FOREACH` / `#LOOP` / `#PARSE` token BROKEN
(`type++`) when it enters the last iteration (and on `#BREAK`) and unmarks it at the end of the body.
A `#RETURN` jumps out of the body first, so the token is still BROKEN when `script_driver()` deletes
the script, and `deltoken()` freed `data` (`cpy`, `hlt`, `str`) only for the unbroken types: about
200 bytes of plain malloc per `#RETURN` taken in a last iteration, invisible to `#INFO MEMORY`. Every
"`#FOREACH` … `#IF` match `#RETURN 1`" lookup hits it when the match is the last element.
The patch adds the three BROKEN types to the free branch of `deltoken()`. `WHILE` tokens carry no
`data`; `SWITCH` is never marked. Upstream master (2.02.62) still has the same `deltoken()`.

## Why 0003 (EOF replay)

When `read_buffer_mud()` returns FALSE (server closed), `update_sessions()` (`src/update.c`) called
`readmud(ses)` unconditionally. If the close lands in a later poll than the last data,
`gtd->mud_output_buf` still holds the previous read, whose lines `readmud` cut in place: the first line
of that read went through `RECEIVED LINE`, every `#ACTION`, the screen and the logs a second time, right
before `#SESSION 'x' DIED`. The buffer is global, so with several sessions the line can be another
session's. A newline-less tail held by `PACKET PATCH` was glued to that line instead. The patch runs
`readmud` on EOF only when `gtd->mud_output_len > 0`, then flushes a still-held tail with
`process_more_output(ses, "", FALSE)`: once, as a line, which is what stock does when data and close
share a poll (the DIED message flushes it, `show.c`). Upstream master (2.02.62) has the same code.

## Why 0004 / 0005 (prompt detection)

Both act only while a `#PROMPT` is defined; without one the binary behaves as with 0001–0003. They let a complete
prompt line be processed on arrival instead of after the `PACKET PATCH` hold.

- 0004: stock 2.02.61 `detect_prompt` (`src/net.c`) converts the held tail to UTF-8 in place, and the tail is converted
  again when it is processed, so with a GBK charset any `#PROMPT` garbles every held tail. The patch converts into a
  local buffer, as upstream 2.02.62 does (`src/parse.c`).
- 0005: `readmud` passed only the current read to `detect_prompt`, so `^` anchored at the read: a held partial line
  plus a read `> ` was released as a prompt. The patch tests held tail + read when the join is shorter than
  `BUFFER_SIZE / 2` (the conversion grows GBK 2 bytes into 3); a longer line is held as before. Its first version
  (`prompt-whole-line 1`) could overflow the conversion buffer on a very long GBK line; only `2` and later are safe, and
  a `#PROMPT` belongs only on a binary that carries `prompt-whole-line` 2 or later.

## Why 0006 / 0007 (low-latency I/O & in-process sqlite3)

- 0006 (`low-latency-io 2`): gated on `TTV3_LOW_LATENCY=1` (auto-disabled when `TTE_CLOCK_FILE` is set so logical-clock runs stay deterministic). Replaces `mainloop()`'s sleep `select(0, ...)` with socket/timer-aware `select()`, disables the 100 ms idle-socket/input poll skip, sets `TCP_NODELAY` and re-arms Linux `TCP_QUICKACK` after reads. Version `2` fixes two `src/data.c` timer bugs under `TTV3_LOW_LATENCY=1`: seeds `gtd->utime_next_tick` / `gtd->utime_next_delay` when initially `0` (so boot-time `#DELAY`/`#TICKER` wake on time instead of waiting 100 ms for the first tick sweep) and fixes `(long long) tintoi(arg3) * 1000000` C cast precedence in `update_node_list(LIST_TICKER)` (which truncated fractional re-armed named `#DELAY` to 0 ms).
- 0007 (`fast-sqlite 2`): gated on `TTV3_FAST_SQLITE=1` (auto-disabled when `TTE_CLOCK_FILE` or `TTE_PROBE_LOG` is set). Intercepts exact `#SCRIPT sqlite3` commands in `do_script()` using a 4-slot LRU cache of in-process `libsqlite3` handles, flushing handles before any real `popen`/`system`/`forkpty` child and at exit. Version `2` hardens `ttv3_sql_cache_acquire()`: rejects oversized `db_path`/`cwd` before `snprintf` truncation, verifies `S_ISREG(st.st_mode)` alongside `(st_dev, st_ino)` before reusing or caching a handle, and closes stale slots whenever the target disappears, changes inode/device, or is non-regular.

## Why 0008 / 0009 / 0010 (observability & runtime safety)

- 0008 (`crash-observability 1`): fixes stock `syserr_fatal()` passing `(unsigned char) gtd->screen->cols` to `%s`, annotates `print_stdout` with `format(printf, 3, 4)`, fixes `"SIGHUB"` → `"SIGHUP"` (`src/main.c` + `src/tables.c`) and `"signal SIGUSR2"`, registers `SIGBUS`/`SIGILL`, guards `gtd == NULL`, clears `gtd->level->ignore` before `SIGHUP`/`SYSTEM CRASH`, defers `SIGTERM`/`SIGHUP`/`SIGUSR1`/`SIGUSR2` via `volatile sig_atomic_t` flags polled outside signal context, emits async-signal-safe stderr markers + `backtrace_symbols_fd()` + `alarm(3)` on synchronous fatal signals, and terminates cleanly under default signal disposition.
- 0009 (`log-safety 1`): checks `fputs`/`fflush`/`ferror` in `logit()` (rate-limited once per 10 s per session) and `fprintf`/`ferror`/`fclose` in `buffer_write()` (emitting success only after write + close succeed), includes `strerror(errno)` on `fopen()` failures across `line.c`/`log.c`/`buffer.c`, breaks synchronous `#LINE LOG` → `RECEIVED ERROR` recursion via `ttv3_line_log_err_depth` while suppressing `ses->check_output` flush in `tintin_puts3()`, bounds `logit()` copies into `out[BUFFER_SIZE]`, closes idle `line_file`/`next_file` FDs in `time_update()` after `>1 s` idle, and guards `sock >= 0 && sock < FD_SETSIZE` before `FD_SET` in `update_sessions()` and `wait_on_connect()`.
- 0010 (`diag-counters 1`): fixes `#INFO MEMORY` 32-bit `%d` format mismatches (`%lld` for `long long` totals, `%zu` for `strlen`) and exposes `TTV3_FAST_SQLITE` `HITS`/`MISSES`/`FALLBACKS`/`EVICTIONS`/`SLOTS` counters via `ttv3_fast_sqlite_stats()` printed inside `#INFO MEMORY`.

## Why 0011 / 0012 (bounds-checked dynamic `substitute()` & crash telemetry under `#IGNORE`)

- 0011 (`sub-bounds 1`): stock `substitute()` (`src/substitute.c`) has its overflow guard commented out and writes unconditionally into a fixed `BUFFER_SIZE` (50,000 B) destination, so copying a `>50 KB` variable/table via `#VARIABLE` or `#LOCAL` corrupted adjacent heap metadata. The patch routes all substitution writes through a single bounds-checked output sink (`substitute_core()`) supporting fixed-capacity truncation (`substitute()` / `substitute_n()`, always NUL-terminated, no `show_error()` recursion) and dynamically growing `STR_FLAG_LIST` output (`substitute_str()` / `sub_arg_in_braces_str()`, capped at `INT_MAX / 2`, preserving embedded `\0` length semantics and self-alias safety). `#VARIABLE` (`do_variable`), `#LOCAL` (`do_local`), `#CAT` (`do_cat`), `#FOREACH` (`resetforeachtoken`), `#RETURN` (`handlereturntoken`), and `print_lines` (`src/show.c`) use the dynamic path; `@`-function argument/body expansion uses `STR_FLAG_LIST` buffers; `sub_arg_in_braces()` guards `>= BUFFER_SIZE` inputs off `STR_FLAG_STACK`; `draw.c` and `mapper.c` call `substitute_n(..., sizeof(...), ...)`; and `str_alloc_stack()` fixes its `str_ptr->max <= size` off-by-one.
- 0012 (`crash-obs-altstack 1`): `#IGNORE {EVENTS} {ON}` sets per-session `LIST_FLAG_IGNORE` on `ses->list[LIST_EVENT]`; `0008`'s `syserr_fatal()` cleared only `gtd->level->ignore`, so a crash inside a session with `LIST_FLAG_IGNORE` set skipped `SYSTEM CRASH` dispatch there. The patch adds `ttv3_clear_event_ignore()` clearing both `gtd->level->ignore` and per-session `LIST_FLAG_IGNORE` across `gts` and all sessions before `SIGHUP` and `SYSTEM CRASH`, installs an `mmap`-backed 512 KB `sigaltstack()` (with a runtime `SIGSTKSZ` floor for glibc 2.34+ and `MAP_ANON` fallback on macOS) plus startup `backtrace()` warm-up, and adds `SA_ONSTACK` to fatal and deferred signal handlers.

## Markers

`CLIENT_VERSION` stays `2.02.61`: tt++ sends it to the server (telnet NEW-ENVIRON). Each patch embeds
a string `TTV3-PATCH <name> <n>` instead (`pool-release 1`, `token-free 1`, `eof-replay 1`, `detect-prompt-copy 1`,
`prompt-whole-line 2`, `low-latency-io 2`, `fast-sqlite 2`, `crash-observability 1`, `log-safety 1`, `diag-counters 1`,
`sub-bounds 1`, `crash-obs-altstack 1`); `scripts/build_tintin.sh` fails when a patch adds no marker or the binary lacks one. Only
markers on a patch's added lines count: a description or a context line may quote another patch's marker.

## Build

```bash
scripts/build_tintin.sh <prefix>           # -> <prefix>/bin/tt++ (idempotent, never runs tt++)
scripts/build_tintin.sh --asan <prefix>    # AddressSanitizer variant
```

Needs a C compiler, `make`, `patch` and the pcre2 / gnutls / zlib headers (Debian: `libpcre2-dev`,
`libgnutls28-dev`, `zlib1g-dev`; macOS: brew `pcre2`, `gnutls`, `zlib`).

The harness builds it automatically into `.git/tte-ttpp` (`docs/e2e-testing.md`, "tt++ binary").

## Changing a patch or bumping the version

- A patch is a plain unified diff against the tarball's top directory (`patch -p1`), with a short
  description above the `---` line. Keep its `TTV3-PATCH <name> <n>` marker; bump `<n>` when the
  patch changes behaviour.
- New upstream version: add the new tarball, update `TARBALL`, `TARBALL_SHA256`, `TOP_DIR` in
  `scripts/build_tintin.sh`, rebase each patch onto it (check `memory.c`, `update.c`, `data.c`,
  `tintin.h` upstream changes, and grep `src/` for new users of `memory->list` / `memory->free`: they
  must skip NULL slots), remove the old tarball. Drop a patch that upstream already contains.
- Then: `e2e/tte unit ttpp_pool_release ttpp_token_free`, an ASan build, `e2e/tte verify`.
