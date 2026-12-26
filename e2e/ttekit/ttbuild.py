"""The tt++ binary of every harness run: the patched build of third_party/tintin/.

tc1 runs the same build (scripts/build_tintin.sh), so unit tests and scenarios exercise the
binary production uses (task 10-20-ttpp-pool-free). `TTE_TTPP=<path>` overrides it, e.g. a stock
tt++ for comparison or an ASan build. Otherwise the build goes to
`<git common dir>/tte-ttpp/<build-id>/`, once per input set, shared by every worktree.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import os
import subprocess
from pathlib import Path

from .util import REPO_ROOT, run

SRC_DIR = REPO_ROOT / "third_party" / "tintin"
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_tintin.sh"
MARKER = b"TTV3-PATCH pool-release"


def build_inputs() -> list[Path]:
    """Files whose bytes define the build: tarball, patches (name order), the build script."""
    return [*sorted(SRC_DIR.glob("*.tar.gz")), *sorted((SRC_DIR / "patches").glob("*.patch")),
            BUILD_SCRIPT]


def build_id() -> str:
    h = hashlib.sha256()
    for p in build_inputs():
        h.update(f"{p.relative_to(REPO_ROOT)}\0".encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def build_root() -> Path:
    common = run(["git", "-C", str(REPO_ROOT), "rev-parse", "--path-format=absolute",
                  "--git-common-dir"]).stdout.strip()
    return Path(common) / "tte-ttpp"


def is_patched(binary: Path) -> bool:
    """The patch embeds a marker string (CLIENT_VERSION stays stock: tt++ sends it to the server)."""
    try:
        return MARKER in binary.read_bytes()
    except OSError:
        return False


@functools.lru_cache(maxsize=None)
def ttpp_bin() -> Path:
    """Path of the tt++ to run; builds the patched one on first use (locked against parallel runs)."""
    override = os.environ.get("TTE_TTPP")
    if override:
        path = Path(override).expanduser().resolve()
        if not os.access(path, os.X_OK):
            raise RuntimeError(f"TTE_TTPP={override}: not an executable file")
        return path
    prefix = build_root() / build_id()[:16]
    binary = prefix / "bin" / "tt++"
    if binary.exists():
        return binary
    prefix.parent.mkdir(parents=True, exist_ok=True)
    with open(prefix.parent / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not binary.exists():
            print(f"tte: building patched tt++ into {prefix} (once per source change)", flush=True)
            res = subprocess.run(["bash", str(BUILD_SCRIPT), str(prefix)], capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"building tt++ failed ({BUILD_SCRIPT.name}):\n{res.stderr[-3000:]}")
    return binary
