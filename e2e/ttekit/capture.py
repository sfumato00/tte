"""Capture files: JSON lines `{"t", "dir", "hex"}` with secrets redacted by value (task
10-09-oss-c1-decouple S11: moved from recorder.py so the public log import needs no recorder).

Every capture is re-scanned after it is written; any surviving secret deletes the file and fails.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

REDACTED = b"<REDACTED>"


def secrets_from_env() -> list[str]:
    values = [os.environ.get("TTE_SECRET", "")]
    values += os.environ.get("TTE_REDACT", "").split("\n")
    return [v for v in (s.strip() for s in values) if v]


def _secret_bytes(secrets: list[str]) -> list[bytes]:
    out: list[bytes] = []
    for s in secrets:
        for enc in ("utf-8", "gbk"):
            try:
                b = s.encode(enc)
            except UnicodeEncodeError:
                continue
            if b not in out:
                out.append(b)
    return sorted(out, key=len, reverse=True)


class Capture:
    def __init__(self, out: Path, secrets: list[str]):
        self.out = out
        self.secrets = _secret_bytes(secrets)
        self.rows: list[dict] = []

    def redact(self, data: bytes) -> bytes:
        for s in self.secrets:
            data = data.replace(s, REDACTED)
        return data

    def add(self, direction: str, data: bytes) -> None:
        self.rows.append({"t": round(time.time(), 3), "dir": direction, "hex": self.redact(data).hex()})

    def save(self) -> None:
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.out.write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")
        leaks = scan_for_secrets(self.out, self.secrets)
        if leaks:
            self.out.unlink(missing_ok=True)
            raise RuntimeError(f"secret survived redaction ({leaks} hit(s)); capture deleted")


def scan_for_secrets(path: Path, secrets: list[bytes]) -> int:
    """Count secret occurrences in a capture, including ones split across chunks."""
    raw = path.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    streams = {"S->C": b"", "C->S": b""}
    for r in rows:
        if r.get("dir") in streams and r.get("hex"):
            streams[r["dir"]] += bytes.fromhex(r["hex"])
    hits = 0
    for s in secrets:
        hits += raw.count(s.hex()) + sum(stream.count(s) for stream in streams.values())
        try:  # plain text in non-wire rows (META / EVENT fields)
            hits += sum(json.dumps(r, ensure_ascii=False).count(s.decode("utf-8"))
                        for r in rows if "hex" not in r)
        except UnicodeDecodeError:
            pass
    return hits
