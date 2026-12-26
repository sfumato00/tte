"""Scenario files (scenario.toml + fragments/) and the server-text codec.

Server text in scenarios is UTF-8 with escapes, converted to wire bytes on
send: `\\xNN` is one raw byte (telnet IAC, ESC for ANSI colours, non-GBK bytes),
`\\n` is a newline, `\\r` a bare CR, `\\t` a tab and `\\\\` a backslash. A
newline (real or `\\n`) is sent as CRLF. Text is encoded in the scenario charset
(`[meta] charset`: `gbk`, the default and the server charset of every capture, or
`utf-8`). See design.md §5 and docs/e2e-testing.md.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .sim import SimSpec
from .util import E2E_DIR

SCENARIOS_DIR = E2E_DIR / "scenarios"

_ESC = re.compile(r"\\(x[0-9a-fA-F]{2}|\\|n|r|t)")
_SIMPLE = {"\\": b"\\", "n": b"\r\n", "r": b"\r", "t": b"\t"}
_IAC_SEQ = re.compile(rb"\xff(?:[\xfb-\xfe].|\xfa.*?\xff\xf0|[\xf0-\xfa]|\xff)", re.S)
CHARSETS = ("gbk", "utf-8")  # [meta] charset values (Python codec names); gbk is the default


# ---------------------------------------------------------------- codec

def encode_text(text: str, codec: str = "gbk") -> bytes:
    """Scenario text → wire bytes (`codec`: a CHARSETS value)."""
    text = text.replace("\r\n", "\n")
    out = bytearray()
    pos = 0
    for m in _ESC.finditer(text):
        out += text[pos:m.start()].replace("\n", "\r\n").encode(codec, "replace")
        tok = m.group(1)
        out += _SIMPLE[tok] if tok in _SIMPLE else bytes([int(tok[1:], 16)])
        pos = m.end()
    out += text[pos:].replace("\n", "\r\n").encode(codec, "replace")
    return bytes(out)


def decode_bytes(data: bytes, codec: str = "gbk") -> str:
    """Wire bytes → scenario text (exact inverse of encode_text with the same codec for captured data)."""
    out: list[str] = []
    pos = 0
    for m in _IAC_SEQ.finditer(data):
        out.append(_decode_plain(data[pos:m.start()], codec))
        out.append("".join(f"\\x{b:02x}" for b in m.group(0)))
        pos = m.end()
    out.append(_decode_plain(data[pos:], codec))
    return "".join(out)


def _decode_plain(seg: bytes, codec: str = "gbk") -> str:
    text = seg.decode(codec, "surrogateescape")
    res: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\r" and text[i + 1:i + 2] == "\n":
            res.append("\n")
            i += 2
            continue
        code = ord(ch)
        if 0xDC80 <= code <= 0xDCFF:  # undecodable byte (surrogateescape)
            res.append(f"\\x{code - 0xDC00:02x}")
        elif ch == "\\":
            res.append("\\\\")
        elif (code < 0x20 and ch != "\t") or code == 0x7F:  # a lone \n too: its \r ended the chunk before
            res.append(f"\\x{code:02x}")
        else:
            res.append(ch)
        i += 1
    decoded = "".join(res)
    if encode_text(decoded, codec) != seg:
        # The decode/encode is not byte-exact for this segment: keep non-ASCII bytes raw.
        decoded = "".join(chr(b) if 0x20 <= b < 0x7F and b != 0x5C else
                          ("\\\\" if b == 0x5C else f"\\x{b:02x}")
                          for b in seg).replace("\\x0d\\x0a", "\n")
    return decoded


# ---------------------------------------------------------------- model

@dataclass
class Chunk:
    text: str
    delay: float = 0.0  # seconds to wait before sending this chunk

    def wire(self, codec: str = "gbk") -> bytes:
        return encode_text(self.text, codec)


@dataclass
class Step:
    index: int
    on: str = ""            # "connect" or ""
    expect: str = ""        # regex matched against one client line (re.search)
    send: list[Chunk] = field(default_factory=list)
    secret: bool = False
    disconnect: bool = False
    label: str = ""
    world_room: str = ""    # [world] room the server moves the character to (answered with its text)

    def matches(self, line: str) -> bool:
        return bool(self.expect) and re.search(self.expect, line) is not None


@dataclass
class Rule:
    expect: str
    send: list[Chunk]
    after_step: int = 0
    times: int = 0  # 0 = unlimited
    used: int = 0


@dataclass
class World:
    """Opt-in stateful room graph (`[world]`, task 10-04-e2e-response-library R3): moves and a bare
    `look` are answered from the current room once `after_step` steps were consumed."""
    rooms: dict           # load_graph() data: start, nodes {id: {key, text}}, edges {id: {dir: id}}
    start: str
    source: str = ""      # e2e/-relative rooms file
    after_step: int = 0
    delay: float = 0.3    # seconds before each room response
    seed: int = 0         # random-road lengths (rooms file `random`): one fixed draw sequence per run


@dataclass
class Scenario:
    name: str
    path: Path
    description: str = ""
    timeout: float = 90.0
    strict: bool = True
    user: str = "e2etest"
    password: str = "E2eTest1"
    cn: str = "测试员"
    setup: str = ""  # tt++ code run after main.tin loads, before `conn`
    steps: list[Step] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    asserts: list[dict] = field(default_factory=list)
    end_after_step: int = 0
    settle: float = 3.0
    end_kill: str = ""  # [end] kill: "" (dump + #END), "session" (tmux kill-session = run.sh) or "segv"
    end_exit: bool = False  # [end] exit = true: tt++ ends by itself (the #END under test); no dump
    ignore: list[str] = field(default_factory=list)  # state key paths excluded from diffs
    world: World | None = None
    synthetic: bool = False  # [meta] synthetic: server text not from a capture (coverage reports it apart)
    synthetic_reason: str = ""  # [meta] synthetic_reason: why no capture can be obtained (required if synthetic)
    serial: bool = False     # [meta] serial: `tte run --all -j N` runs it alone, after the parallel pool
    main: str = ""           # [meta] main: tree-relative entry the harness READs instead of ./main.tin (TTE[MAIN])
    overlay: str = ""        # [meta] overlay: tree-relative game adapter, Config[OVERLAY] before main loads
    charset: str = "gbk"     # [meta] charset: wire codec of the fake MUD (CHARSETS)
    tmux: bool = False       # [meta] tmux: run inside a real tmux pane instead of direct PTY
    sim: SimSpec | None = None  # [sim]: a stateful simulator (sim.py) attached to the fake MUD


class ScenarioError(ValueError):
    pass


def _chunks(value, base: Path, where: str, touched: list[Path] | None = None) -> list[Chunk]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    out: list[Chunk] = []
    for item in items:
        delay = 0.0
        if isinstance(item, dict):
            delay = float(item.get("delay", 0.0))
            if "file" in item:
                item = "@" + item["file"]
            elif "text" in item:
                item = item["text"]
            else:
                raise ScenarioError(f"{where}: chunk table needs 'text' or 'file'")
        if not isinstance(item, str):
            raise ScenarioError(f"{where}: send items must be strings or tables")
        if item.startswith("@"):
            root = SCENARIOS_DIR / "_shared" if item.startswith("@shared/") else base / "fragments"
            frag = (root / (item[len("@shared/"):] if item.startswith("@shared/") else item[1:])).resolve()
            # Inside its root only: the run cache keys a scenario by _shared/ and its own directory.
            if not frag.is_relative_to(root.resolve()):
                raise ScenarioError(f"{where}: fragment {item!r} escapes {root}")
            if not frag.is_file():
                raise ScenarioError(f"{where}: fragment not found: {frag}")
            if touched is not None:
                touched.append(frag)
            item = frag.read_text(encoding="utf-8")
        out.append(Chunk(item, delay))
    return out


# [end] kill (task 11-08-session-end-reason): end tt++ by a signal instead of the state dump + #END.
# "session" = `tmux kill-session` (SIGHUP, the way scripts/run.sh restarts a bot), "segv" = SIGSEGV.
END_KILLS = ("", "session", "segv")

ASSERT_KINDS = {"state", "commands", "unmatched", "session_log", "tty", "tty_raw", "external_calls", "steps", "connections",
                "capture_log", "file", "world", "sim"}

_LOAD_CACHE: dict[Path, tuple[list[tuple[Path, int, int]], Scenario]] = {}


def _stat_sig(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _clone_scenario(sc: Scenario) -> Scenario:
    return Scenario(
        name=sc.name, path=sc.path, description=sc.description, timeout=sc.timeout,
        strict=sc.strict, user=sc.user, password=sc.password, cn=sc.cn, setup=sc.setup,
        steps=[Step(index=s.index, on=s.on, expect=s.expect, send=[Chunk(c.text, c.delay) for c in s.send],
                    secret=s.secret, disconnect=s.disconnect, label=s.label, world_room=s.world_room)
               for s in sc.steps],
        rules=[Rule(expect=r.expect, send=[Chunk(c.text, c.delay) for c in r.send],
                    after_step=r.after_step, times=r.times, used=0) for r in sc.rules],
        asserts=[dict(a) for a in sc.asserts],
        end_after_step=sc.end_after_step, settle=sc.settle, end_kill=sc.end_kill, end_exit=sc.end_exit,
        ignore=list(sc.ignore), world=sc.world, synthetic=sc.synthetic, synthetic_reason=sc.synthetic_reason,
        serial=sc.serial, main=sc.main, overlay=sc.overlay, charset=sc.charset, tmux=sc.tmux, sim=sc.sim,
    )


def load(name_or_path: str | Path) -> Scenario:
    path = Path(name_or_path)
    if not path.suffix:
        path = SCENARIOS_DIR / str(name_or_path) / "scenario.toml"
    elif path.is_dir():
        path = path / "scenario.toml"
    if not path.is_file():
        raise ScenarioError(f"scenario not found: {name_or_path}")
    resolved = path.resolve()
    cached = _LOAD_CACHE.get(resolved)
    if cached is not None:
        deps, sc_cached = cached
        if all(_stat_sig(p) == (m, sz) for p, m, sz in deps):
            return _clone_scenario(sc_cached)
    touched: list[Path] = [path]
    base = path.parent
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    meta = data.get("meta", {})
    sc = Scenario(
        name=meta.get("name", base.name),
        path=path,
        description=meta.get("description", ""),
        timeout=float(meta.get("timeout", 90)),
        strict=bool(meta.get("strict", True)),
        user=meta.get("user", "e2etest"),
        password=meta.get("password", "E2eTest1"),
        cn=meta.get("cn", "测试员"),
        setup=meta.get("setup", ""),
        ignore=list(meta.get("ignore", [])),
    )
    synthetic = meta.get("synthetic", False)
    if not isinstance(synthetic, bool):
        raise ScenarioError(f"{path}: [meta] synthetic must be true or false")
    sc.synthetic = synthetic
    reason = meta.get("synthetic_reason", "")
    if not isinstance(reason, str):
        raise ScenarioError(f"{path}: [meta] synthetic_reason must be a string")
    if synthetic and not reason.strip():
        raise ScenarioError(f"{path}: [meta] synthetic = true needs a non-empty synthetic_reason "
                            "(why no capture can be obtained)")
    if reason.strip() and not synthetic:
        raise ScenarioError(f"{path}: [meta] synthetic_reason is set but synthetic is not true")
    sc.synthetic_reason = reason.strip()
    serial = meta.get("serial", False)
    if not isinstance(serial, bool):
        raise ScenarioError(f"{path}: [meta] serial must be true or false")
    sc.serial = serial
    for key in ("main", "overlay"):
        value = meta.get(key, "")
        if not isinstance(value, str):
            raise ScenarioError(f"{path}: [meta] {key} must be a string (a tree-relative path)")
        # The harness READs it inside the sandbox tree: no absolute path, no `..`.
        if value and (value.startswith("/") or ".." in Path(value).parts):
            raise ScenarioError(f"{path}: [meta] {key} {value!r} escapes the tree")
        setattr(sc, key, value)
    charset = meta.get("charset", "gbk")
    if charset not in CHARSETS:
        raise ScenarioError(f"{path}: [meta] charset must be one of {list(CHARSETS)}, not {charset!r}")
    sc.charset = charset
    use_tmux = meta.get("tmux", False)
    if not isinstance(use_tmux, bool):
        raise ScenarioError(f"{path}: [meta] tmux must be true or false")
    sc.tmux = use_tmux
    for i, raw in enumerate(data.get("step", []), start=1):
        where = f"{path}: step {i}"
        step = Step(index=i, on=raw.get("on", ""), expect=raw.get("expect", ""),
                    send=_chunks(raw.get("send"), base, where, touched), secret=bool(raw.get("secret", False)),
                    disconnect=bool(raw.get("disconnect", False)), label=raw.get("label", ""),
                    world_room=raw.get("world_room", ""))
        if not isinstance(step.world_room, str):
            raise ScenarioError(f"{where}: world_room must be a string (a [world] room id)")
        if bool(step.on) == bool(step.expect):
            raise ScenarioError(f"{where}: exactly one of 'on' or 'expect' is required")
        if step.on and step.on != "connect":
            raise ScenarioError(f"{where}: unknown on={step.on!r}")
        if "delay" in raw and step.send:
            step.send[0].delay += float(raw["delay"])
        _check_regex(step.expect, where)
        sc.steps.append(step)
    for i, raw in enumerate(data.get("rule", []), start=1):
        where = f"{path}: rule {i}"
        if "expect" not in raw:
            raise ScenarioError(f"{where}: 'expect' is required")
        _check_regex(raw["expect"], where)
        sc.rules.append(Rule(expect=raw["expect"], send=_chunks(raw.get("send"), base, where, touched),
                             after_step=int(raw.get("after_step", 0)), times=int(raw.get("times", 0))))
    for i, raw in enumerate(data.get("assert", []), start=1):
        if raw.get("kind") not in ASSERT_KINDS:
            raise ScenarioError(f"{path}: assert {i}: kind must be one of {sorted(ASSERT_KINDS)}")
        if "covers" in raw:
            from .coverage import check_covers
            try:
                check_covers(raw["covers"])
            except ValueError as exc:
                raise ScenarioError(f"{path}: assert {i}: {exc}") from exc
        sc.asserts.append(dict(raw))
    if "world" in data:
        sc.world = _world(data["world"], f"{path}: [world]", touched)
    if "sim" in data:
        sc.sim = _sim(data["sim"], f"{path}: [sim]")
    for step in sc.steps:
        if step.world_room and (sc.world is None or step.world_room not in sc.world.rooms["nodes"]):
            raise ScenarioError(f"{path}: step {step.index}: world_room {step.world_room!r} is not a room "
                                "of the scenario's [world]")
    end = data.get("end", {})
    sc.end_after_step = int(end.get("after_step", len(sc.steps)))
    sc.settle = float(end.get("settle", 3.0))
    kill = end.get("kill", "")
    if kill not in END_KILLS:
        raise ScenarioError(f"{path}: [end] kill must be one of {sorted(k for k in END_KILLS if k)}, not {kill!r}")
    sc.end_kill = kill
    sc.end_exit = end.get("exit", False)
    if not isinstance(sc.end_exit, bool):
        raise ScenarioError(f"{path}: [end] exit must be true or false")
    if sc.end_exit and kill:
        raise ScenarioError(f"{path}: [end] exit and kill exclude each other")
    if not sc.steps:
        raise ScenarioError(f"{path}: no steps")
    if not 0 <= sc.end_after_step <= len(sc.steps):
        raise ScenarioError(f"{path}: end.after_step out of range")
    deps = [(p, *sig) for p in dict.fromkeys(touched) if (sig := _stat_sig(p)) is not None]
    if len(deps) == len(dict.fromkeys(touched)):
        _LOAD_CACHE[resolved] = (deps, _clone_scenario(sc))
    return sc


# A fake MUD [world] rooms file (tte rooms build / export write them; task 10-09-oss-c1-decouple S11 moved
# the check here from rooms.py so a public tree loads [world] scenarios without the MAP toolchain).
def load_graph(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    for k in ("start", "nodes", "edges"):
        if k not in data:
            raise ValueError(f"{path}: rooms file lacks {k!r}")
    for src, out in data["edges"].items():
        for d, dst in out.items():
            if src not in data["nodes"] or dst not in data["nodes"]:
                raise ValueError(f"{path}: edge {src!r} --{d}--> {dst!r} names an unknown node")
    # Random road (task 10-14-kf-to-ty-shanlu-no-lost): one node stands for a run of identical rooms
    # whose length the server draws on each entry; `length` = [min, max] rooms.
    for node, spec in data.get("random", {}).items():
        n = spec.get("length") if isinstance(spec, dict) else None
        if node not in data["nodes"]:
            raise ValueError(f"{path}: random node {node!r} is not a node")
        if (not isinstance(n, list) or len(n) != 2 or not all(isinstance(x, int) for x in n)
                or not 1 <= n[0] <= n[1]):
            raise ValueError(f"{path}: random node {node!r} needs length = [min, max], 1 <= min <= max")
    # Crossing (corridor export, task 10-19-corridor-fill-endpoints design §3): a directed edge walked by
    # its line; the rooms on the way are no nodes.
    for c in data.get("crossings", []):
        if (not isinstance(c, dict) or c.get("from") not in data["nodes"] or c.get("to") not in data["nodes"]
                or " until " not in str(c.get("line", ""))):
            raise ValueError(f"{path}: crossing {c!r} needs from / to nodes and a line '<moves> until <room key>'")
    return data


def _world(raw: dict, where: str, touched: list[Path] | None = None) -> World:
    from .util import E2E_DIR
    rel = raw.get("rooms", "")
    if not rel:
        raise ScenarioError(f"{where}: 'rooms' is required")
    f = (E2E_DIR / rel).resolve()
    # e2e/library/ only: the run cache keys a scenario by library/, not by captures/ or other scenarios.
    if not f.is_relative_to((E2E_DIR / "library").resolve()) or not f.is_file():
        raise ScenarioError(f"{where}: rooms file {rel!r} missing or outside e2e/library/")
    if touched is not None:
        touched.append(f)
    try:
        graph = load_graph(f)
    except (ValueError, KeyError) as exc:
        raise ScenarioError(f"{where}: {exc}") from exc
    start = raw.get("start", graph["start"])
    if start not in graph["nodes"]:
        raise ScenarioError(f"{where}: start {start!r} is not a room of {rel}")
    return World(rooms=graph, start=start, source=rel, after_step=int(raw.get("after_step", 0)),
                 delay=float(raw.get("delay", 0.3)), seed=int(raw.get("seed", 0)))


def _sim(raw: dict, where: str) -> SimSpec:
    from .sim import registry
    name = raw.get("name", "")
    if not isinstance(name, str) or not name:
        raise ScenarioError(f"{where}: 'name' is required")
    known = registry()
    if name not in known:
        raise ScenarioError(f"{where}: unknown simulator {name!r} (known: {sorted(known) or 'none'})")
    params = raw.get("params", {})
    if not isinstance(params, dict):
        raise ScenarioError(f"{where}: params must be a table")
    unknown = set(raw) - {"name", "after_step", "seed", "params"}
    if unknown:
        raise ScenarioError(f"{where}: unknown key(s) {sorted(unknown)}")
    return SimSpec(name=name, after_step=int(raw.get("after_step", 0)), seed=int(raw.get("seed", 0)),
                   params=dict(params))


def _check_regex(pattern: str, where: str) -> None:
    if not pattern:
        return
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ScenarioError(f"{where}: bad regex {pattern!r}: {exc}") from exc


def discover() -> list[str]:
    if not SCENARIOS_DIR.exists():
        return []
    return sorted(p.parent.name for p in SCENARIOS_DIR.glob("*/scenario.toml"))
