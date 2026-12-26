# mud-broker

`mud-broker` is a persistent, game-agnostic asynchronous Rust (`tokio`) TCP connection broker for MUD clients. It decouples long-lived upstream MUD TCP sessions from local client process lifecycles so clients can restart, upgrade, or hand off live sessions without dropping upstream server slots.

## Features

- **Single static-friendly binary** (`mud-broker serve` + `mud-broker ctl`), pure Rust with zero C library dependencies.
- **Multi-session persistent TCP relay** over loopback (`127.0.0.1:<port>`) with `TCP_NODELAY`, immediate write flush, and configurable upstream TCP keepalive (`idle=30s, interval=10s` default).
- **Native upstream dialers & hot-reloadable pools**: direct TCP (including local port forwarders), HTTP CONNECT (optional Basic Auth), SOCKS5 (RFC 1928 + RFC 1929 Username/Password), named proxy profiles, plus generic hot-reloadable `proxy_chain` / `forwarder` pools (`round_robin` / `least_conn`, per-node `max_conns`, passive circuit breaker, RAII leases, and transparent `routes`). Reloading via `mud-broker ctl reload` or `SIGHUP` validates completely before swapping and never drops live TCP sessions (removed nodes stay in `draining` until their last session closes). Proxy credentials are stored in a redacted `SecretString` and are never logged or exposed via status/pool APIs.
- **Strict safety invariants**:
  - **Upstream EOF never auto-reconnects**: when the remote MUD closes TCP, the broker immediately closes the session, forwards EOF to any attached client, notifies `tap` observers (`reason="upstream_eof"`), and removes the session.
  - **Pre-auth detach never persists**: if a client disconnects before the session becomes `Ready`, upstream TCP is closed immediately.
  - **Bounded Detached TTL & 256 KiB ring buffer**: when a `Ready` session's client disconnects, upstream TCP remains open for `ttl` seconds (default `60s`) while continuously draining upstream bytes into a circular buffer; expiry shuts down upstream TCP automatically.
  - **Hot client preemption**: attaching to an already-attached `Ready` session with a matching target cleanly disconnects the old client and transfers the live upstream socket without interruption. Attaching with a mismatched target is rejected with `TARGET_MISMATCH` unless `replace=1` is passed.
  - **Zero backpressure from observers**: `tap` consumers read from a bounded broadcast channel and receive `{"type":"lagged","dropped":N}` if slow, never stalling live upstream↔client forwarding.
  - **Telnet MCCP protection & clean text decoding**: `block_mccp = true` (default) actively declines upstream `IAC WILL <85|86|87>` offers with `IAC DONT` and rewrites any client `IAC DO <85|86|87>` to `IAC DONT` so re-attaching clients, `ready_patterns`, and `tap` never hit mid-stream zlib deflate state. Non-`raw` `tap` (`gb18030`/`utf8`) and `ready_patterns` strip Telnet IAC sequences (such as `IAC GA`) before decoding so control bytes cannot byte-shift multi-byte GB18030 text, while raw TCP relay and `tap --encoding raw` remain untouched.
  - **Zero-delay MSS tail-line coalescing**: `mss_coalesce_ms = 250` (default; `0` disables) detects saturated upstream TCP reads (`>= 1024` bytes) that end mid-line without `\n` or Telnet `IAC GA`/`IAC EOR`, dispatches all complete lines immediately, and briefly holds only the trailing fragment (`<= 512` bytes) so it merges with the next TCP segment in a single local write. Short packets (`< 1024` bytes, such as login prompts) and newline/`IAC GA`-terminated packets always forward with 0 ms latency.

## Quick Start

Build and test:

```bash
cargo build --release
cargo test
```

Run the daemon:

```bash
cp broker.example.toml broker.toml
./target/release/mud-broker serve --config broker.toml
```

Or run with CLI overrides (`--listen` overrides `listen_addr` in `broker.toml`):

```bash
./target/release/mud-broker serve \
  --listen 127.0.0.1:17700 \
  --control-sock /tmp/mud-broker.sock \
  --default-ttl 60 \
  --ring-bytes 262144
```

Key `broker.toml` fields (see `broker.example.toml` for all options):

- `listen_addr`: local TCP attach listener address (default `"127.0.0.1:17700"`, bind loopback only)
- `control_sock`: Unix domain socket path for `ctl` / `tap` (mode `0600`)
- `block_mccp`: decline Telnet MCCP1/2/3 (`85`/`86`/`87`) negotiation to keep streams uncompressed across re-attach (default `true`)
- `mss_coalesce_ms`: max milliseconds to hold a short trailing fragment (`<= 512` bytes) after a saturated upstream TCP read (`>= 1024` bytes) to heal MSS-split lines without delaying short prompts (default `250`, `0` disables)
- `display_encoding`: default text encoding for `ready_patterns`, `tap`, and `send` (`"gb18030"` or `"utf8"`)
- `pools_file`: optional path to an external pools & routes TOML file (relative paths resolve against `broker.toml`'s directory), merged with inline `[pools.<name>]` / `[routes.<name>]` tables and hot-reloaded on `ctl reload` / `SIGHUP`

## Client TCP Attach Protocol (`127.0.0.1:<port>`)

After connecting to the TCP attach listener, a client sends one printable-ASCII line (max 4096 bytes, 5 s handshake timeout):

```text
BROKER ATTACH v1 id=<session_id> host=<host> port=<port> [proxy=<url_or_profile>] [ttl=<secs>] [replay=<bytes>] [replace=<0|1>]
```

- `id`: `^[A-Za-z0-9_.-]{1,64}$`
- `host`: upstream hostname or IP address
- `port`: `1..=65535`
- `proxy`: optional `profile:<name>`, `pool:<name>`, `http://[user:pass@]host:port`, or `socks5://[user:pass@]host:port`. When omitted, `(host, port)` is matched against configured `[routes.<name>]` `match_addr` entries before falling back to direct TCP.
- `ttl`: optional per-session detach TTL in seconds (clamped to `[1, max_ttl_secs]`)
- `replay`: optional trailing bytes to replay from the ring buffer on re-attach (default `0`)
- `replace`: optional `0` (default) or `1` (close existing upstream and dial fresh through the target/route/pool)

Broker replies with one ASCII line before entering bidirectional pass-through (with `block_mccp = true`, Telnet MCCP1/2/3 offers are declined with `IAC DONT` while all other bytes pass through verbatim):

- Fresh upstream dialed:
  ```text
  @BROKER OK FRESH session=<id> upstream=<host>:<port>\r\n
  ```
- Re-attached to existing live upstream (followed immediately by up to `min(replay, buffered)` bytes):
  ```text
  @BROKER OK ATTACHED session=<id> uptime=<secs> detached=<secs> buffered=<bytes>\r\n
  ```
- Error (followed immediately by broker closing client TCP):
  ```text
  @BROKER ERR <CODE> <short_ascii_reason>\r\n
  ```
  Error codes: `BAD_REQUEST`, `HANDSHAKE_TIMEOUT`, `UNKNOWN_PROXY_PROFILE`, `UNKNOWN_POOL`, `POOL_EXHAUSTED`, `UPSTREAM_DIAL_FAILED`, `TARGET_MISMATCH`, `SESSION_LIMIT`.

### Ready Gate Rules

A session becomes `Ready` via any of:
1. Explicit control call: `mud-broker ctl mark-ready <id>`.
2. Configured `ready_patterns` substrings (decoded via `display_encoding`) matching upstream rx output.
3. Fallback heuristic when `ready_patterns` is empty and `ready_heuristic = true`: `tx_bytes > 0 && uptime >= ready_min_secs` (default `5s`; `ready_min_secs = 0` marks ready immediately on first `tx_bytes > 0`).

If a new `ATTACH` arrives while an existing session with matching target is still `PreAuth`, the broker closes the unauthenticated upstream cleanly and dials a fresh session (`@BROKER OK FRESH`) so a stalled pre-login client cannot poison re-attach.

## Unix Domain Socket Control & Tap API

The control socket is created with mode `0600` and speaks newline-delimited JSON (NDJSON). Use `mud-broker ctl` or connect directly:

```bash
mud-broker ctl --sock /tmp/mud-broker.sock ping
mud-broker ctl --sock /tmp/mud-broker.sock list
mud-broker ctl --sock /tmp/mud-broker.sock pools
mud-broker ctl --sock /tmp/mud-broker.sock reload
mud-broker ctl --sock /tmp/mud-broker.sock status bot_alpha
mud-broker ctl --sock /tmp/mud-broker.sock mark-ready bot_alpha
mud-broker ctl --sock /tmp/mud-broker.sock send bot_alpha "look" --encoding gb18030
mud-broker ctl --sock /tmp/mud-broker.sock tap bot_alpha --encoding gb18030 --replay 4096
mud-broker ctl --sock /tmp/mud-broker.sock close bot_alpha --reason stop
```

Supported NDJSON commands:

| `cmd` | Parameters | Reply |
|---|---|---|
| `ping` | — | `{"ok":true,"version":"0.1.0","sessions":N,"uptime_s":U}` |
| `list` | — | `{"ok":true,"sessions":[...]}` |
| `pools` | — | `{"ok":true,"generation":G,"reloaded_at":E,"pools":[...],"routes":[...]}` |
| `reload` | — | `{"ok":true,"generation":G,"pools":N,"routes":M}` or `{"ok":false,"error":"..."}` |
| `status` | `id` | `{"ok":true,"session":{...}}` or `{"ok":false,"error":"not_found"}` |
| `close` | `id`, optional `reason` | `{"ok":true,"closed":true\|false}` (idempotent when missing) |
| `mark_ready` | `id` | `{"ok":true}` or `{"ok":false,"error":"not_found"}` |
| `send` | `id`, `data` or `data_b64`, optional `encoding`, optional `newline` | `{"ok":true,"bytes":N}` |
| `tap` | `id`, optional `encoding` (`utf8`\|`gb18030`\|`raw`), optional `replay` | Stream of `attached`, `data`, `lagged`, `closed` NDJSON frames |

## systemd Deployment

An example unit file is provided in `systemd/mud-broker.service`:

```bash
sudo install -m 0755 target/release/mud-broker /usr/local/bin/mud-broker
sudo install -d -m 0700 /etc/mud-broker
sudo install -m 0600 broker.example.toml /etc/mud-broker/broker.toml
sudo install -m 0644 systemd/mud-broker.service /etc/systemd/system/mud-broker.service
sudo systemctl daemon-reload
sudo systemctl enable --now mud-broker
```
