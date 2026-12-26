"""Isolated code trees for tt++ runs.

A sandbox tree is a copy of the code under test with its own state root,
freshly built databases and no secrets. tt++ always runs with CWD = tree, so
every CWD-relative path in the bot (./state.conf, ./log, ./db, ./profiles)
resolves inside the sandbox. See design.md §3.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from .util import E2E_DIR, REPO_ROOT, RUNS_DIR, ensure_under, new_run_id, run

# Never copied into a sandbox, whatever git says (secrets, mutable state, runs).
EXCLUDED_DIRS = (
    "profiles/",
    "runs/",  # tracked run files embed real account passwords
    "proxy/",  # tracked proxy inventory embeds proxy credentials; not used by the bot code
    "log/",
    "logs/",
    "state/",
    ".state/",
    ".e2e-runs/",
    ".trellis/",
    ".claude/",
    "third_party/",  # tt++ source; the harness builds it once into the git common dir (ttbuild.py)
)
EXCLUDED_FILES = ("config_local.tin", "state.conf")
EXCLUDED_SUFFIXES = (".db", ".db-wal", ".db-shm")

SHIM_TOOLS = ("curl", "wget", "socat", "ssh", "scp", "sftp", "nc", "ncat", "telnet")

SANDBOX_MARKER = ".tte-sandbox"


@dataclass
class Sandbox:
    run_dir: Path
    tree: Path
    bin_dir: Path
    source: str  # "worktree" or the git revision

    def env(self, **extra: str) -> dict[str, str]:
        """Process environment for anything executed inside the sandbox."""
        # Drop the caller's tmux client vars (TMUX_TMPDIR stays: kill/send_keys must find the
        # same private socket), real state-root overrides and recorder secrets. TTE_PROBE_LOG only
        # through `extra` (tte probe): a caller's stray value never makes a normal run log.
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "TMUX_PANE", "TTE_SECRET", "TTE_REDACT", "TTE_PROBE_LOG")
               and not k.startswith("TTV3_")}
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        if "TTE_POOL_KEEP" in os.environ:  # tt++ pool-release knob (third_party/tintin patch); -1 = stock
            env["TTV3_POOL_KEEP"] = os.environ["TTE_POOL_KEEP"]
        if "TTE_LOW_LATENCY" in os.environ:  # tt++ low-latency-io knob (patch 0006)
            env["TTV3_LOW_LATENCY"] = os.environ["TTE_LOW_LATENCY"]
        if "TTE_FAST_SQLITE" in os.environ:  # tt++ fast-sqlite knob (patch 0007)
            env["TTV3_FAST_SQLITE"] = os.environ["TTE_FAST_SQLITE"]
        env["TTE_SANDBOX"] = "1"
        env["TTE_RUN_DIR"] = str(self.run_dir)
        env.setdefault("TTE_EXTERNAL_LOG", str(self.run_dir / "external_calls.jsonl"))
        env.update(extra)
        return env


def is_excluded(rel: str) -> bool:
    if any(rel == d.rstrip("/") or rel.startswith(d) for d in EXCLUDED_DIRS):
        return True
    if rel in EXCLUDED_FILES:
        return True
    return rel.endswith(EXCLUDED_SUFFIXES)


def worktree_files(prefix: str = "") -> list[str]:
    """Tracked + untracked-not-ignored files of the working tree."""
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-co", "--exclude-standard", "-z", "--", prefix or "."],
        check=True,
        capture_output=True,
    ).stdout
    files = [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]
    return sorted(set(files))


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    else:
        shutil.copy2(src, dst)


def _copy_worktree(tree: Path, prefix: str = "") -> int:
    count = 0
    for rel in worktree_files(prefix):
        if is_excluded(rel):
            continue
        src = REPO_ROOT / rel
        if not src.exists() and not src.is_symlink():
            continue  # deleted in the working tree but still tracked
        _copy_file(src, tree / rel)
        count += 1
    return count


def _extract_ref(tree: Path, ref: str) -> None:
    data = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", ref], check=True, capture_output=True
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = [m for m in tar.getmembers() if not is_excluded(m.name)]
        if sys.version_info >= (3, 12):
            tar.extractall(tree, members=members, filter="tar")
        else:
            tar.extractall(tree, members=members)


def _install_shims(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    template = (E2E_DIR / "harness" / "shim.sh").read_text()
    for tool in SHIM_TOOLS:
        path = bin_dir / tool
        path.write_text(template)
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def prompt_early_knob() -> str | None:
    """`TTE_PROMPT_EARLY` (`0` or `1`): the sandbox's `Config[PROMPT_EARLY]`, for a whole-suite run with the
    early prompt switch on (task 12-13-smart-prompt-adoption). Unset keeps the committed default."""
    value = os.environ.get("TTE_PROMPT_EARLY")
    if value is None or value == "":
        return None
    if value not in ("0", "1"):
        raise SystemExit(f"TTE_PROMPT_EARLY must be 0 or 1, not {value!r}")
    return value


def config_local_text() -> str:
    value = prompt_early_knob()
    if value is None:
        return "#NOP tte sandbox: intentionally empty;\n"
    return f"#NOP tte sandbox: TTE_PROMPT_EARLY;\n#VARIABLE {{Config[PROMPT_EARLY]}} {{{value}}};\n"


def _finalize(sb: Sandbox) -> None:
    tree = sb.tree
    (tree / "state.conf").write_text("# generated by tte\nTTV3_STATE_ROOT=./.state\n")
    (tree / "config_local.tin").write_text(config_local_text())
    (tree / "log").mkdir(exist_ok=True)
    (tree / "profiles").mkdir(exist_ok=True)
    env = sb.env()
    if (tree / "scripts" / "db_init.sh").exists():
        run(["bash", "scripts/db_init.sh"], cwd=tree, env=env)
    if (tree / "scripts" / "monitor_db_init.sh").exists():
        run(["bash", "scripts/monitor_db_init.sh", "db/monitor.db"], cwd=tree, env=env)
    (tree / SANDBOX_MARKER).write_text(f"source={sb.source}\n")


def build(run_dir: Path, ref: str | None = None) -> Sandbox:
    """Create run_dir/tree from the working tree (ref=None) or from a git revision.

    In ref mode `e2e/` is overlaid from the working tree so base and candidate
    runs share the identical harness and scenarios (design.md §3).
    """
    run_dir = ensure_under(run_dir, RUNS_DIR)
    tree = run_dir / "tree"
    if tree.exists():
        raise RuntimeError(f"sandbox tree already exists: {tree}")
    tree.mkdir(parents=True)
    if ref is None:
        _copy_worktree(tree)
        source = "worktree"
    else:
        rev = run(["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", f"{ref}^{{commit}}"]).stdout.strip()
        _extract_ref(tree, rev)
        shutil.rmtree(tree / "e2e", ignore_errors=True)
        _copy_worktree(tree, "e2e")
        source = rev
    sb = Sandbox(run_dir=run_dir, tree=tree, bin_dir=run_dir / "bin", source=source)
    _install_shims(sb.bin_dir)
    _finalize(sb)
    return sb


def _clonefile(src: Path, dst: Path) -> bool:
    """macOS clonefile(2) of a directory tree (APFS copy-on-write); False when unavailable or failed."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        fn = libc.clonefile
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        return fn(os.fsencode(src), os.fsencode(dst), 0) == 0
    except (OSError, AttributeError):
        return False


def clone(sb: Sandbox, run_dir: Path) -> Sandbox:
    """Cheap per-test copy of a finished sandbox (APFS clone on macOS)."""
    run_dir = ensure_under(run_dir, RUNS_DIR)
    run_dir.mkdir(parents=True, exist_ok=True)
    dst = run_dir / "tree"
    if dst.exists():
        raise RuntimeError(f"sandbox tree already exists: {dst}")
    if sys.platform == "darwin":
        # clonefile(2) clones the whole tree in one call: 0.11 s vs 1.5 s for `cp -c -R` at 8 clones in
        # parallel (task 10-21-test-friction research/timing.md); cp, then a plain copy, as fallbacks.
        if not _clonefile(sb.tree, dst):
            shutil.rmtree(dst, ignore_errors=True)
            res = subprocess.run(["cp", "-c", "-R", str(sb.tree), str(dst)], capture_output=True)
            if res.returncode != 0:
                shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(sb.tree, dst, symlinks=True)
    else:
        shutil.copytree(sb.tree, dst, symlinks=True)
    clone_sb = Sandbox(run_dir=run_dir, tree=dst, bin_dir=run_dir / "bin", source=sb.source)
    _install_shims(clone_sb.bin_dir)
    return clone_sb


_OVERLAY_MUTABLE_DIRS = frozenset({".state", "db", "log", "logs", "state", "profiles",
                                     "tasks", "missions", "plans"})
_OVERLAY_MUTABLE_FILES = frozenset({"state.conf", "config_local.tin", SANDBOX_MARKER})


def clone_overlay(sb: Sandbox, run_dir: Path) -> Sandbox:
    """Symlink-overlay clone of a finished sandbox for `tte unit`: mutable state/db/log dirs are
    copied writable, immutable code/test dirs are symlinked to `sb.tree` (removes ~1,800 per-test
    file clones & unlinks per unit test)."""
    run_dir = ensure_under(run_dir, RUNS_DIR)
    run_dir.mkdir(parents=True, exist_ok=True)
    dst = run_dir / "tree"
    if dst.exists():
        raise RuntimeError(f"sandbox tree already exists: {dst}")
    dst.mkdir(parents=True)
    for entry in sb.tree.iterdir():
        target = dst / entry.name
        if entry.name in _OVERLAY_MUTABLE_DIRS and entry.is_dir():
            if not (sys.platform == "darwin" and _clonefile(entry, target)):
                shutil.copytree(entry, target, symlinks=True)
        elif entry.name in _OVERLAY_MUTABLE_FILES and entry.is_file():
            shutil.copy2(entry, target)
        else:
            os.symlink(entry.resolve() if entry.is_symlink() else entry, target)
    clone_sb = Sandbox(run_dir=run_dir, tree=dst, bin_dir=run_dir / "bin", source=sb.source)
    _install_shims(clone_sb.bin_dir)
    return clone_sb


# Removed from a `Templates` tree once it is built and analysed (task 12-10-verify-speedup-2): a scenario run
# reads none of it (the bot names these paths only in comments; the harness reads scenarios, captures and
# rooms from the repository, and needs only e2e/harness and e2e/fakeclock in the tree). They were 2/3 of
# the files every run cloned and deleted. tests/lib stays: scenario setups run tests/lib/type_keys.sh
# (ui_keys*). Checked by running every scenario on a whole and a pruned template: equal facets.
# A `*` entry is a glob. Unit runs keep tests/ (see UNIT_PRUNE).
RUN_PRUNE = ("tests/*.test.tin", "tests/fixtures", "e2e/scenarios", "e2e/captures", "e2e/capture-requests",
             "e2e/library", "e2e/selftest", "e2e/ttekit", "e2e/probe")


# Removed from `tte unit`'s template once the fixture generators (which scan the whole tree) ran: no test
# reads these (tests name them only in comments; `scripts/check_profiles.py`, run by a test, skips e2e/).
# Tests do read tests/ and import e2e/ttekit, which stay.
UNIT_PRUNE = ("e2e/scenarios", "e2e/captures", "e2e/capture-requests", "e2e/library", "e2e/selftest",
              "e2e/probe")


def prune_for_runs(tree: Path, rels: tuple[str, ...] = RUN_PRUNE) -> None:
    """Remove `rels` and every non-input (`prune_non_inputs`) from a finished template tree."""
    tree = Path(tree)
    for rel in rels:
        for p in (sorted(tree.glob(rel)) if "*" in rel else [tree / rel]):
            _remove(p)
    prune_non_inputs(tree)


def _remove(p: Path) -> None:
    p = ensure_under(p, RUNS_DIR)
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


def prune_non_inputs(tree: Path) -> None:
    """Remove every path `runcache.is_non_input` names (docs/, .codex/, `*.md` outside e2e/, the
    floor / exemption / baseline files…) from a template tree, once its analysis (coverage) and
    generators (unit fixtures), which may read them, are done (task 12-11-verify-100x D5). The run
    cache leaves them out of every key because no run reads them; removing them makes that hold by
    construction: a run that needed one fails instead of reusing a result its key does not cover."""
    from .runcache import NON_INPUT_FILES, NON_INPUT_PREFIXES, is_non_input
    tree = Path(tree)
    for rel in NON_INPUT_PREFIXES + NON_INPUT_FILES:
        _remove(tree / rel.rstrip("/"))
    for dirpath, dirnames, filenames in os.walk(tree):
        rel_dir = Path(dirpath).relative_to(tree).as_posix()
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d != "e2e"]  # e2e/**/*.md is scenario text: an input
            rel_dir = ""
        for f in filenames:
            rel = f"{rel_dir}/{f}" if rel_dir else f
            if is_non_input(rel):
                _remove(Path(dirpath) / f)


class Templates:
    """Finished sandboxes of one invocation, one per source (the working tree or a revision), built
    on first use; each run clones one (`from_template`) instead of copying the tree and building the
    databases again (task 11-08-verify-template-sandbox). A run's tree is then the source as it was
    when its template was built, not when the run started.

    `before_build(ref)` runs just before a source is copied: callers that cache runs compute every
    key of that source there, so no key is younger than the copy its runs come from and
    `runcache.Keyer.key_still_valid` still refuses a run whose inputs were edited meanwhile.
    Thread-safe; the first run of a source builds it while the source's other runs wait.

    `coverage`: every template is also analysed and instrumented once (coverage.prepare_template,
    task 11-08-verify-instrument-cache); its runs must be coverage runs, a plain set's plain ones."""

    def __init__(self, before_build=None, coverage: bool = False):
        self.root = RUNS_DIR / new_run_id("tpl")
        self.before_build = before_build
        self.coverage = coverage
        self._lock = threading.Lock()
        self._locks: dict[str | None, threading.Lock] = {}
        self._dirs: dict[str | None, Path] = {}

    def get(self, ref: str | None) -> Path:
        """The template directory (`from_template`) of `ref` (None = the working tree)."""
        with self._lock:
            lock = self._locks.setdefault(ref, threading.Lock())
        with lock:
            if ref not in self._dirs:
                if self.before_build is not None:
                    self.before_build(ref)
                d = self.root / uuid.uuid4().hex[:8]  # a failed build leaves its own directory
                build(d, ref)
                if self.coverage:
                    from .coverage import prepare_template
                    prepare_template(d)  # on the whole tree: the coverage inputs stay what they were
                prune_for_runs(d / "tree")
                self._dirs[ref] = d
            return self._dirs[ref]

    def remove(self) -> None:
        shutil.rmtree(ensure_under(self.root, RUNS_DIR), ignore_errors=True)

    def __enter__(self) -> "Templates":
        return self

    def __exit__(self, *exc) -> None:
        self.remove()


def from_template(template: Path, run_dir: Path) -> Sandbox:
    """A run's sandbox as a clone of a `Templates` directory (same tree, databases and marker as
    `build` of the template's source; shims of its own in run_dir/bin)."""
    template = Path(template)
    marker = (template / "tree" / SANDBOX_MARKER).read_text()
    source = marker.partition("source=")[2].strip()
    sb = Sandbox(run_dir=template, tree=template / "tree", bin_dir=template / "bin", source=source)
    return clone(sb, run_dir)


def remove_tree(sb: Sandbox) -> None:
    shutil.rmtree(ensure_under(sb.tree, RUNS_DIR), ignore_errors=True)
