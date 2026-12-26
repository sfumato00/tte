"""Shared helpers: repo paths, run ids, terminal-output cleaning, JSON IO."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = E2E_DIR.parent
RUNS_DIR = REPO_ROOT / ".e2e-runs"

_ANSI_CSI = re.compile(r"\x1b\[[0-9;?>=<!]*[ -/]*[@-~]")
_ANSI_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_OTHER = re.compile(r"\x1b[=>()][0-9A-Za-z]?|\x1b[78cDEHMNOZ]")


def new_run_id(kind: str) -> str:
    return f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def clean_terminal(text: str) -> str:
    """Strip ANSI CSI/OSC sequences and carriage returns from captured tty output."""
    text = _ANSI_OSC.sub("", text)
    text = _ANSI_CSI.sub("", text)
    text = _ANSI_OTHER.sub("", text)
    return text.replace("\r", "")


def read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""


def write_json(path: Path, data, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    body = (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            if compact else json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False))
    tmp.write_text(body + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("check", True)
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, **kw)


def ensure_under(path: Path, root: Path) -> Path:
    """Refuse to operate on paths outside `root` (guards rm/copy targets)."""
    path = path.resolve()
    root = root.resolve()
    if path == root or root not in path.parents:
        raise RuntimeError(f"refusing to touch {path}: not inside {root}")
    return path
