#!/usr/bin/env python3
"""Best-effort snapshot of a mud-broker session's upstream ring buffer via Unix control socket.

Connects to mud-broker's NDJSON control socket, requests a one-shot `tap` with `encoding="raw"`
and `--replay <bytes>`, captures the `attached` metadata and initial `replay` payload, closes
the socket immediately, and writes a mode-0600 JSON snapshot under `--out-dir`.

Pure stdlib, game-agnostic, never raises secrets via argv, and designed to fail fast (<1.5s)
without disrupting the live MUD session.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import socket
import sys
import tempfile
from pathlib import Path

SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SAFE_DIR_RE = re.compile(r"^[A-Za-z0-9_./][A-Za-z0-9_./-]*$")
PROXY_CRED_RE = re.compile(r"(proxy=)([^\s\"']+)", re.IGNORECASE)
AUTH_HDR_RE = re.compile(r"(Authorization:\s*)([^\r\n]+)", re.IGNORECASE)

DEFAULT_SOCK_CANDIDATES = (
    "/run/mud-broker/broker.sock",
    "/tmp/mud-broker.sock",
)
CONTROL_SOCK_TOML_RE = re.compile(r'^\s*control_sock\s*=\s*"([^"]+)"')


def _socks_from_broker_configs() -> list[str]:
    found: list[str] = []
    cfg_paths = (
        Path.home() / ".config" / "mud-broker" / "broker.toml",
        Path("/etc/mud-broker/broker.toml"),
    )
    for cfg in cfg_paths:
        try:
            with cfg.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    m = CONTROL_SOCK_TOML_RE.match(line)
                    if m:
                        found.append(m.group(1).strip())
                        break
        except OSError:
            continue
    return found


def resolve_sock(explicit: str) -> str | None:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_sock = os.environ.get("MUD_BROKER_SOCK", "").strip()
    if env_sock:
        candidates.append(env_sock)
    candidates.extend(_socks_from_broker_configs())
    candidates.extend(DEFAULT_SOCK_CANDIDATES)
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def validate_out_dir(raw: str) -> Path:
    cleaned = raw.rstrip("/")
    if not cleaned or cleaned == "/":
        raise ValueError("empty or root out_dir")
    if ".." in Path(cleaned).parts:
        raise ValueError("traversal in out_dir")
    if not SAFE_DIR_RE.match(cleaned):
        raise ValueError("unsafe characters in out_dir")
    p = Path(cleaned)
    if p.is_symlink():
        raise ValueError(f"symlink out_dir: {p}")
    if not p.is_absolute():
        cur = Path(".")
        for part in p.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"symlink component in out_dir: {cur}")
    return p


def redact_text(text: str) -> str:
    text = PROXY_CRED_RE.sub(r"\1<REDACTED>", text)
    text = AUTH_HDR_RE.sub(r"\1<REDACTED>", text)
    return text


def redact_bytes(data: bytes) -> bytes:
    data = re.sub(rb"(?i)(proxy=)([^\s\"'\r\n]+)", rb"\1<REDACTED>", data)
    data = re.sub(rb"(?i)(Authorization:\s*)([^\r\n]+)", rb"\1<REDACTED>", data)
    return data


def sanitize_session_meta(meta: object) -> object:
    if not isinstance(meta, dict):
        return meta
    out = {}
    for k, v in meta.items():
        lk = str(k).lower()
        if any(tok in lk for tok in ("pass", "secret", "token", "auth")):
            out[k] = "<REDACTED>"
        elif isinstance(v, str) and "proxy=" in v.lower():
            out[k] = redact_text(v)
        elif isinstance(v, dict):
            out[k] = sanitize_session_meta(v)
        else:
            out[k] = v
    return out


def fetch_ring(sock_path: str, session_id: str, replay: int, timeout_s: float) -> tuple[dict | None, bytes]:
    req = json.dumps(
        {
            "cmd": "tap",
            "id": session_id,
            "encoding": "raw",
            "replay": replay,
        }
    ).encode("utf-8") + b"\n"

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout_s)
        s.connect(sock_path)
        s.sendall(req)

        buf = b""
        attached_meta: dict | None = None
        raw_bytes = b""

        def next_line() -> bytes | None:
            nonlocal buf
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    return None
                buf += chunk
                if len(buf) > max(replay * 3, 1024 * 1024):
                    raise ValueError("control response exceeded safety cap")
            line, buf = buf.split(b"\n", 1)
            return line

        line1 = next_line()
        if line1 is None:
            raise RuntimeError("empty response from broker control socket")
        msg1 = json.loads(line1.decode("utf-8", errors="replace"))
        if msg1.get("ok") is False:
            raise RuntimeError(f"broker rejected tap: {msg1.get('error', 'unknown')}")
        if msg1.get("type") != "attached":
            raise RuntimeError(f"unexpected first tap message: {msg1.get('type')}")
        attached_meta = msg1.get("session")

        # If replay is non-empty, mud-broker immediately writes one `data` line right after `attached`.
        # Use a short read timeout for the second line so an empty ring buffer returns quickly.
        s.settimeout(min(timeout_s, 0.35))
        try:
            line2 = next_line()
        except TimeoutError:
            line2 = None

        if line2:
            msg2 = json.loads(line2.decode("utf-8", errors="replace"))
            if msg2.get("type") == "data" and isinstance(msg2.get("b64"), str):
                raw_bytes = base64.b64decode(msg2["b64"])

        return attached_meta, raw_bytes


def main() -> int:
    ap = argparse.ArgumentParser(description="Snapshot mud-broker session ring buffer to JSON.")
    ap.add_argument("--session", required=True, help="Broker session id")
    ap.add_argument("--out-dir", required=True, help="Output directory for snapshot JSON")
    ap.add_argument("--sock", default="", help="Optional broker Unix socket path")
    ap.add_argument("--replay", type=int, default=65536, help="Trailing ring bytes to request")
    ap.add_argument("--timeout", type=float, default=1.5, help="Socket timeout in seconds")
    ap.add_argument("--encoding", default="utf-8", help="Preview decoding encoding")
    args = ap.parse_args()

    if not SESSION_RE.match(args.session):
        print("dump_err=invalid_session_id")
        return 1

    replay = max(1, min(args.replay, 262144))

    try:
        out_dir = validate_out_dir(args.out_dir)
    except ValueError as exc:
        print(f"dump_err=invalid_out_dir:{exc}")
        return 1

    sock_path = resolve_sock(args.sock.strip())
    if not sock_path:
        print("dump_err=sock_not_found")
        return 1

    try:
        meta, raw = fetch_ring(sock_path, args.session, replay, max(0.2, min(args.timeout, 5.0)))
    except Exception as exc:  # noqa: BLE001
        print(f"dump_err={type(exc).__name__}:{exc}")
        return 1

    clean_raw = redact_bytes(raw)
    tail_bytes = clean_raw[-16384:]
    try:
        decoded_tail = redact_text(tail_bytes.decode(args.encoding, errors="replace"))
    except LookupError:
        decoded_tail = redact_text(tail_bytes.decode("utf-8", errors="replace"))

    now = dt.datetime.now(dt.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    payload = {
        "v": 1,
        "captured_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session_id": args.session,
        "sock": sock_path,
        "broker_session": sanitize_session_meta(meta),
        "replay_bytes_len": len(clean_raw),
        "raw_b64": base64.b64encode(clean_raw).decode("ascii"),
        "decoded_tail_encoding": args.encoding,
        "decoded_tail": decoded_tail,
    }

    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = out_dir / f"{stamp}_{args.session}_ring.json"
    fd, tmp_name = tempfile.mkstemp(prefix=".ring_", suffix=".tmp", dir=str(out_dir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    print(f"dump_file={target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
