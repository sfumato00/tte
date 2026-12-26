"""Content-addressed cache of scenario runs (task 10-11-verify-fast, design.md §1-2).

A run is a pure function of what goes into its sandbox: the bot files (from a git revision or the
working tree), the working tree's `e2e/` part that the scenario can read, the tt++ binary, the
mode (plain / coverage) and the clock (logical / real: the two never mix, task 10-12-e2e-clock R9).
The key hashes exactly those, so a working-tree run and a run of a commit with the same content
share one entry. Entries hold up to four PASS runs (slots r1..r4: `tte diff`'s
base samples) without the sandbox tree, plus meta.json with the original run directory and repo
root, which `diff.load_facets` needs to normalise embedded absolute paths.

The cache lives in the git common dir, so every worktree of the repository shares it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .sandbox import is_excluded, worktree_files
from .util import REPO_ROOT, run, write_json

CACHE_VERSION = 3  # 3: omit raw state_{s1,gts} dumps (cov_r2.json precomputed), APFS clone put, meta bytes
SLOTS = ("r1", "r2", "r3", "r4")  # r1 / r2 = base1 / base2; more samples sharpen the noise filter
DEFAULT_MAX_GB = 8.0  # ~0.5-1.5 MB an entry without state_{s1,gts}: 3x more revisions cached
# Run-directory parts never cached: the sandbox copy, the shims, and raw per-class state dumps.
_SKIP_TOP = {"tree", "bin", "state_s1", "state_gts"}
# Copied into a sandbox but never read by a run (tt++ reads .tin and the scripts; the harness reads
# e2e/ttekit, e2e/harness, e2e/scenarios, e2e/library). Kept out of the key so that the usual
# "verify, then update docs / coverage-floor, then commit" loop still hits the cache.
NON_INPUT_PREFIXES = ("docs/", ".codex/", ".agents/", ".pi/", ".github/",
                      "e2e/captures/", "e2e/capture-requests/")
NON_INPUT_FILES = ("e2e/coverage-floor", "e2e/coverage-exempt.tsv", "e2e/unit-baseline.json",
                   "tt-v3.code-workspace")


def is_non_input(rel: str) -> bool:
    if rel.startswith(NON_INPUT_PREFIXES) or rel in NON_INPUT_FILES:
        return True
    return rel.endswith(".md") and not rel.startswith("e2e/")  # e2e/library/text/*.md: scenario text


_COMMON_DIR: dict[str, str] = {}  # REPO_ROOT -> git common dir: one `git` per process, not one per lookup


def cache_root() -> Path:
    override = os.environ.get("TTE_CACHE_DIR")
    if override:
        return Path(override)
    repo = str(REPO_ROOT)
    if repo not in _COMMON_DIR:
        _COMMON_DIR[repo] = run(["git", "-C", repo, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"]).stdout.strip()
    return Path(_COMMON_DIR[repo]) / "tte-cache"


# ---------------------------------------------------------------- key

def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _worktree_entry(rel: str) -> tuple[str, str, str] | None:
    path = REPO_ROOT / rel
    if path.is_symlink():
        return rel, "120000", _blob_sha(os.fsencode(os.readlink(path)))
    if not path.is_file():
        return None  # deleted in the working tree but still tracked: not copied either
    mode = "100755" if os.stat(path).st_mode & 0o111 else "100644"
    return rel, mode, _blob_sha(path.read_bytes())


def bot_files(ref: str | None) -> list[tuple[str, str, str]]:
    """(path, mode, blob sha) of the non-`e2e/` files a sandbox of `ref` (None = working tree) gets."""
    out = []
    if ref is None:
        for rel in worktree_files():
            if rel.startswith("e2e/") or is_excluded(rel) or is_non_input(rel):
                continue
            entry = _worktree_entry(rel)
            if entry:
                out.append(entry)
    else:
        raw = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "-z", ref],
                             check=True, capture_output=True).stdout
        for rec in raw.split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            mode, kind, sha = meta.decode().split()
            rel = path.decode("utf-8", "surrogateescape")
            if kind != "blob" or rel.startswith("e2e/") or is_excluded(rel) or is_non_input(rel):
                continue
            out.append((rel, mode, sha))
    return sorted(out)


def _scenario_input(rel: str, scenario: str) -> bool:
    """Is `e2e/<rel>` something a run of `scenario` can read? Conservative: everything under e2e/
    except other scenarios' directories (shared `_*` directories stay), the selftests, caches and the
    workload probe (e2e/probe/: read only by `tte probe workloads`, never by a scenario run)."""
    parts = rel.split("/")
    if parts[1] in ("selftest", "probe") or "__pycache__" in parts or rel.endswith(".pyc"):
        return False
    if parts[1] == "scenarios" and len(parts) > 3:
        return parts[2] == scenario or parts[2].startswith("_")
    return True


def e2e_files(scenario: str, entries: list | None = None) -> list[tuple[str, str, str]]:
    """Inputs of `scenario` under e2e/; `entries` = all_e2e_files() when already computed."""
    if entries is None:
        entries = all_e2e_files()
    return [e for e in entries if _scenario_input(e[0], scenario)]


def all_e2e_files() -> list[tuple[str, str, str]]:
    out = []
    for rel in worktree_files("e2e"):
        if is_excluded(rel) or is_non_input(rel):
            continue
        entry = _worktree_entry(rel)
        if entry:
            out.append(entry)
    return sorted(out)


def _digest(entries) -> str:
    h = hashlib.sha256()
    for rel, mode, sha in entries:
        h.update(f"{mode} {sha} {rel}\0".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def env_digest() -> str:
    from .ttbuild import ttpp_bin
    binary = hashlib.sha256(ttpp_bin().read_bytes()).hexdigest()
    env = f"{binary} py{sys.version_info[0]}.{sys.version_info[1]} {sys.platform}"
    if "TTE_POOL_KEEP" in os.environ:  # sandbox.py passes it to tt++ (TTV3_POOL_KEEP); unset keeps old keys
        env += f" pool={os.environ['TTE_POOL_KEEP']}"
    if "TTE_LOW_LATENCY" in os.environ:
        env += f" low_latency={os.environ['TTE_LOW_LATENCY']}"
    if "TTE_FAST_SQLITE" in os.environ:
        env += f" fast_sqlite={os.environ['TTE_FAST_SQLITE']}"
    from .sandbox import prompt_early_knob
    if prompt_early_knob() is not None:  # sandbox config_local.tin; unset keeps old keys
        env += f" prompt_early={prompt_early_knob()}"
    return hashlib.sha256(env.encode()).hexdigest()


def bot_digest(ref: str | None) -> str:
    return _digest(bot_files(ref))


class Keyer:
    """Keys for one `tte diff` / `tte verify` invocation: hashes each input once (a snapshot).

    `fresh()` re-hashes the working tree; a run is cached only when its key is the same before and
    after it ran (nobody edited the inputs meanwhile), see `key_still_valid`."""

    def __init__(self, mode: str, clock: str):
        self.mode = mode
        self.clock = clock  # required: a run of one clock is never a sample of the other
        self.env = env_digest()
        self._bot: dict[str | None, str] = {}
        self._e2e = all_e2e_files()

    def bot(self, ref: str | None) -> str:
        if ref not in self._bot:
            self._bot[ref] = bot_digest(ref)
        return self._bot[ref]

    def key(self, ref: str | None, scenario: str) -> str:
        return _key(self.mode, self.clock, self.env, self.bot(ref), scenario, _digest(e2e_files(scenario, self._e2e)))

    def valid_now_many(self, items: list[tuple[str | None, str, str]]) -> set[tuple[str | None, str]]:
        """The `(ref, scenario)` items whose inputs still give their key: one re-hash of the
        working tree across the whole batch (`key_still_valid` hashes per call). Revisions (`ref`
        not None) cannot change and reuse `self.bot(ref)`."""
        if not items:
            return set()
        e2e = all_e2e_files()
        bot_wt = bot_digest(None) if any(ref is None for ref, _, _ in items) else ""
        e2e_digests: dict[str, str] = {}
        valid: set[tuple[str | None, str]] = set()
        for ref, scenario, key in items:
            bot = bot_wt if ref is None else self.bot(ref)
            e2e_d = e2e_digests.get(scenario)
            if e2e_d is None:
                e2e_d = e2e_digests[scenario] = _digest(e2e_files(scenario, e2e))
            if _key(self.mode, self.clock, self.env, bot, scenario, e2e_d) == key:
                valid.add((ref, scenario))
        return valid

    def valid_now(self, keys: dict[str, str]) -> set[str]:
        """The scenarios of `keys` ({scenario: working-tree key}) whose working-tree inputs still give
        that key: one re-hash of the tree for all of them (`key_still_valid` re-hashes per call)."""
        return {n for _ref, n in self.valid_now_many([(None, n, k) for n, k in keys.items()])}

    def key_still_valid(self, ref: str | None, scenario: str, key: str) -> bool:
        bot = bot_digest(ref) if ref is None else self.bot(ref)  # a revision cannot change
        return _key(self.mode, self.clock, self.env, bot, scenario, _digest(e2e_files(scenario))) == key


def _key(mode: str, clock: str, env: str, bot: str, scenario: str, e2e: str) -> str:
    parts = [f"v{CACHE_VERSION}", mode, f"clock={clock}", env, bot, scenario, e2e]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


# ---------------------------------------------------------------- store

def _entry_dir(key: str) -> Path:
    return cache_root() / key[:2] / key


def get(key: str, slot: int) -> tuple[Path, dict] | None:
    """(cached run directory, meta) of slot 1..4, or None."""
    d = _entry_dir(key) / SLOTS[slot - 1]
    meta_path = d / "meta.json"
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        return None
    try:
        os.utime(_entry_dir(key))  # LRU
    except OSError:
        pass
    return d, meta


def _copy_run_dir(src: Path, dst: Path) -> int:
    """Copy `src` to `dst` omitting `_SKIP_TOP`, using APFS clonefile(2) on macOS where available.
    Returns total regular-file byte size copied."""
    from .sandbox import _clonefile
    src = Path(src)
    dst.mkdir(parents=True, exist_ok=True)
    total = 0
    for entry in src.iterdir():
        if entry.name in _SKIP_TOP:
            continue
        target = dst / entry.name
        if entry.is_symlink():
            os.symlink(os.readlink(entry), target)
        elif entry.is_dir():
            if not (sys.platform == "darwin" and _clonefile(entry, target)):
                shutil.copytree(entry, target, symlinks=True)
            total += _walk_size(target)
        else:
            if not (sys.platform == "darwin" and _clonefile(entry, target)):
                shutil.copy2(entry, target)
            total += entry.stat().st_size
    return total


def put(key: str, run_dir: Path, verdict: dict, clock: str) -> int | None:
    """Store a finished run in the first free slot; only PASS runs are cached (a flaky TIMEOUT
    would otherwise become the base of every later diff). `clock` = the Keyer's clock (meta.json).
    Returns the slot used, or None."""
    if verdict.get("status") != "PASS":
        return None
    entry = _entry_dir(key)
    if all((entry / s / "meta.json").exists() for s in SLOTS):
        return None
    tmp = entry / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        # Best effort: a full disk or a concurrent prune removing `entry` must never fail a diff.
        try:
            entry.mkdir(parents=True, exist_ok=True)
            nbytes = _copy_run_dir(run_dir, tmp)
            meta = {"key": key, "run_dir": str(Path(run_dir).resolve()),
                    "repo_root": str(REPO_ROOT), "status": verdict.get("status"),
                    "clock": clock, "stored": time.time(), "bytes": 0}
            for _ in range(2):
                meta_text = json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
                meta["bytes"] = nbytes + len(meta_text.encode("utf-8"))
            write_json(tmp / "meta.json", meta)
        except OSError:  # shutil.Error is an OSError
            return None
        for n, slot in enumerate(SLOTS, 1):
            try:
                os.rename(tmp, entry / slot)  # atomic; fails when another process filled the slot
                os.utime(entry)
                return n
            except OSError:
                continue
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def unit_digests() -> tuple[str, str]:
    """(ordinary, whole) digests of the working tree for `tte unit` results (task 12-11-verify-100x D4).

    ordinary: every file a unit test's sandbox holds, i.e. not excluded, not under `UNIT_PRUNE`, not a
    non-input (all three are removed before any test runs). whole: every file the template holds
    before that pruning, which the fixture generators (action_overlap, callback_call_sites,
    name_registry, hook_registry) scan, docs included."""
    from .sandbox import UNIT_PRUNE
    ordinary, whole = [], []
    for rel in worktree_files():
        if is_excluded(rel):
            continue
        entry = _worktree_entry(rel)
        if entry is None:
            continue
        whole.append(entry)
        if is_non_input(rel) or any(rel == p or rel.startswith(p + "/") for p in UNIT_PRUNE):
            continue
        ordinary.append(entry)
    return _digest(ordinary), _digest(whole)


def derived_key(*parts: str) -> str:
    """Key of a result derived from other inputs (a perturbation seed of a run key, a unit test)."""
    return hashlib.sha256("\n".join([f"v{CACHE_VERSION}", *parts]).encode()).hexdigest()


def put_verdict(key: str, verdict: dict, clock: str) -> bool:
    """Store a PASS verdict alone (no run files) under `key`, slot r1 only (task 12-11-verify-100x:
    perturbation runs and unit tests, whose gates read the status alone). True when stored."""
    if verdict.get("status") != "PASS":
        return False
    entry = _entry_dir(key)
    if (entry / SLOTS[0] / "meta.json").exists():
        return False
    tmp = entry / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        try:
            tmp.mkdir(parents=True)
            vp = tmp / "verdict.json"
            write_json(vp, verdict)
            vbytes = vp.stat().st_size
            meta = {"key": key, "status": "PASS", "clock": clock, "stored": time.time(),
                    "verdict_only": True, "bytes": 0}
            for _ in range(2):
                meta_text = json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
                meta["bytes"] = vbytes + len(meta_text.encode("utf-8"))
            write_json(tmp / "meta.json", meta)
            os.rename(tmp, entry / SLOTS[0])
            os.utime(entry)
            return True
        except OSError:  # a full disk, a concurrent store or prune: best effort
            return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def get_verdict(key: str) -> dict | None:
    """The PASS verdict `put_verdict` stored under `key`, or None."""
    hit = get(key, 1)
    if hit is None:
        return None
    try:
        verdict = json.loads((hit[0] / "verdict.json").read_text())
    except (OSError, ValueError):
        return None
    return verdict if isinstance(verdict, dict) and verdict.get("status") == "PASS" else None


def samples(key: str) -> list[tuple[Path, dict]]:
    """Every cached run of `key`, slot order."""
    return [hit for n in range(1, len(SLOTS) + 1) if (hit := get(key, n))]


def _walk_size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _size(path: Path) -> int:
    """Total byte size of an entry directory (O(1) via slot `meta.json` `bytes` field,
    falling back to `_walk_size` when missing)."""
    has_slot = False
    total = 0
    try:
        with os.scandir(path) as it:
            slots = [e for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return 0
    for e in slots:
        if e.name in SLOTS:
            has_slot = True
            try:
                meta = json.loads((Path(e.path) / "meta.json").read_text())
                b = meta.get("bytes")
                if isinstance(b, int):
                    total += b
                    continue
            except (OSError, ValueError):
                pass
            total += _walk_size(Path(e.path))
        elif e.name.startswith(".tmp-"):
            total += _walk_size(Path(e.path))
    return total if has_slot else _walk_size(path)


def prune(max_bytes: int | None = None) -> int:
    """Drop least recently used entries until the cache is below `max_bytes`; returns entries removed."""
    if max_bytes is None:
        max_bytes = int(float(os.environ.get("TTE_CACHE_MAX_GB", DEFAULT_MAX_GB)) * 1024 ** 3)
    root = cache_root()
    if not root.exists():
        return 0
    entries = []
    for p in root.iterdir():
        try:
            entries += [e for e in p.iterdir() if e.is_dir()] if p.is_dir() else []
        except OSError:
            continue
    sized = []
    for e in entries:
        try:  # another process (a concurrent prune) may remove an entry meanwhile
            sized.append((e.stat().st_mtime, _size(e), e))
        except OSError:
            continue
    sized.sort(key=lambda t: t[0])
    total, removed = sum(s for _, s, _ in sized), 0
    for _, size, e in sized:
        if total <= max_bytes:
            break
        shutil.rmtree(e, ignore_errors=True)
        total -= size
        removed += 1
    return removed
