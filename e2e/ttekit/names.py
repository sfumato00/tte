"""Name registry fixture for tests/name_registry.test.tin (task 10-23-fh-guardrails, R2).

tt++ names are global: a second `#EVENT` / `#ALIAS` / `#FUNCTION` / `#DELAY` / `#TICKER` with the
same name replaces the first, and a class KILL of either definer can remove it
(references/runtime.md). Lint works per file, so it cannot see two files sharing a name. `tte unit`
calls `write_fixture` on the sandbox tree when `name_registry` is among the selected tests. This
module owns text only: it lists the collisions; the test compares them with its allow-list.

Categories (one fixture table each):
- EVENT: one `#EVENT` name defined in 2+ files.
- TIMER: one named `#DELAY` (three arguments) or `#TICKER` name defined in 2+ files.
- ALIAS: one `#ALIAS` or `#FUNCTION` name (separate namespaces: `ALIAS x` and `FUNCTION x` do not
  collide) defined in 2+ files, at least one of them under pkg/ core/ api/.
- LEAF_UNSUB: a `Hooks[...]` key published (`#VARIABLE` / `#MATH` write) that nobody subscribes to.
- LEAF_UNPUB: a `Hooks[...]` key subscribed (`#EVENT {VARIABLE UPDATED Hooks[...]}` or a literal
  `Task[EVENT_HANDLER]` value) that nobody publishes.
- NESTED: a pkg/ file with a top-level `#CLASS X READ` into a class X it is itself read into, followed
  by other top-level statements: they land outside X and survive `#CLASS X KILL`
  (tests/class_ownership.test.tin case ii).
- TASK_LEAF: an `#EVENT {VARIABLE UPDATED Hooks[...][task]}` defined outside pkg/pkg_task.tin and tasks/.
  `Hooks[...][task]` is the live task's slot (`Task[EVENT_HANDLER]`): tt++ keeps one `#EVENT` per name,
  so a package subscribing there is replaced by the task handler and removed with it by the task
  module KILL. A package subscribes with its own leaf (task 10-23-fh-task-lifecycle E15).

Exclusions, each counted in the fixture (`NR[n][...]`):
- dynamic: a name with `$`, `@` or `%` (runtime value). A dynamic publish `Hooks[A][B][$x]` covers
  every subscriber of `Hooks[A][B][...]` and makes `Hooks[A][B]` a group key.
- alternatives: a name whose every definer is under the same one of tasks/, missions/, plans/. One
  task module / mission / plan is loaded at a time and replaces the previous one, so module-local
  repeats (and a module overriding its abstract base) are by design.
- contract: the task module contract, every name tasks/abstract/task_base.tin defines.
- group: a published key with published (or dynamically published) child keys: a broadcast point for
  the leaves below it (run scripts and tests subscribe there).
- task leaf: a published `Hooks[...][task]` key with no subscriber: the framework's slot for the live
  task (`Task[EVENT_HANDLER]`, task modules); unused while no module needs it.

Scope: pkg/ core/ api/ tasks/ missions/ plans/, main.tin, config.tin; never runs/, profiles/,
tests/. The self-check runs the same build on tests/fixtures/name_registry/ (a mini tree with one
planted hit per category) into `NRSELF[...]`.

Generated file (sandbox only, `tests/generated/` is gitignored):
tests/generated/name_registry.fixture.tin.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path

from .actions import _next_arg, _skip_statement, read_tin, scan_definitions, tt_escape

SCOPE_DIRS = ("pkg", "core", "api", "tasks", "missions", "plans")
SCOPE_FILES = ("main.tin", "config.tin")
ALIAS_OWNER_DIRS = ("pkg/", "core/", "api/")
ALT_GROUPS = ("tasks/", "missions/", "plans/")
CONTRACT_REL = "tasks/abstract/task_base.tin"
SELF_ROOT_REL = "tests/fixtures/name_registry"
FIXTURE_REL = "tests/generated/name_registry.fixture.tin"
CATEGORIES = ("EVENT", "TIMER", "ALIAS", "LEAF_UNSUB", "LEAF_UNPUB", "NESTED", "TASK_LEAF")
TASK_LEAF_OWNERS = ("pkg/pkg_task.tin", "tasks/")

_DYNAMIC_RE = re.compile(r"[$@%]")
_SUB_PREFIX = "VARIABLE UPDATED "
# A class load, raw (`#CLASS X READ F`) or through the reload engine's wrapper (`class_read {X} {F}`,
# pkg/pkg_reload.tin, task 12-10-hot-reload-engine): group 1 the class, group 2 the file.
_CLASS_READ_RE = re.compile(r"(?:#CLASS\s+\{?([^\s{};]+)\}?\s+\{?READ\}?|class_read\s+\{([^\s{};]+)\})"
                            r"\s+\{?\s*([^\s{};]+)\s*\}?", re.I)


def _class_read(stmt: str):
    """(class, file) of a top-level class load statement, else None."""
    m = _CLASS_READ_RE.match(stmt)
    return (m.group(1) or m.group(2), m.group(3)) if m else None
_CMD_RE = re.compile(r"#([A-Za-z]+)")
_PKG_FILE_RE = re.compile(r"^pkg/pkg_([A-Za-z0-9_]+)\.tin$")


@dataclass
class Hit:
    name: str
    sites: list[str]  # file:line, source order

    @property
    def files(self) -> list[str]:
        return sorted({s.rsplit(":", 1)[0] for s in self.sites})


@dataclass
class Registry:
    hits: dict[str, list[Hit]] = field(default_factory=lambda: {c: [] for c in CATEGORIES})
    counts: dict[str, int] = field(default_factory=lambda: {
        "files": 0, "definitions": 0, "dynamic": 0, "alternatives": 0, "contract": 0, "group": 0,
        "task_leaf": 0, "published": 0, "subscribed": 0})


def scope_files(root: Path) -> list[Path]:
    out = []
    for d in SCOPE_DIRS:
        base = root / d
        if base.is_dir():
            out += sorted(base.rglob("*.tin"))
    out += [root / f for f in SCOPE_FILES if (root / f).is_file()]
    return out


def _line_of(text: str):
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    return lambda pos: bisect.bisect_right(starts, pos)


def _top_statements(text: str):
    """(offset, statement text) of every top-level statement (tt++ ends one at `;` or at a newline
    not followed by a `{` line)."""
    i, n = 0, len(text)
    while i < n:
        if text[i] in " \t\r\n;":
            i += 1
            continue
        end = _skip_statement(text, i, 0)
        if end <= i:  # a stray `}` at top level
            end = i + 1
        yield i, text[i:end]
        i = end


def _group(text: str, span: tuple[int, int] | None) -> str:
    return text[span[0]:span[1]].strip() if span else ""


def _has_third(text: str, d) -> bool:
    """A third argument follows the braced body (`#DELAY {name} {body} {time}` / `... $t`)."""
    if d.third is not None:
        return True
    if d.body is None:
        return False
    p = _next_arg(text, d.body[1] + 1, d.nested)
    return p < len(text) and text[p] not in ";}\n"


def _alt_group(files: list[str]) -> bool:
    return any(all(f.startswith(g) for f in files) for g in ALT_GROUPS)


def _dynamic_prefix(key: str) -> str:
    """`Hooks[A][B][$x]` -> `Hooks[A][B]`: the literal part before the first dynamic segment."""
    cut = _DYNAMIC_RE.search(key).start()
    return key[:key.rfind("[", 0, cut)]


def build(root: Path) -> Registry:
    root = Path(root)
    reg = Registry()
    files = scope_files(root)
    reg.counts["files"] = len(files)
    texts = {p.relative_to(root).as_posix(): read_tin(p) for p in files}

    contract = set()
    if CONTRACT_REL in texts:
        contract = {(d.kind, d.name.strip()) for d in scan_definitions(texts[CONTRACT_REL], CONTRACT_REL)
                    if d.kind in ("ALIAS", "FUNCTION")}

    names: dict[str, dict[str, list[str]]] = {"EVENT": {}, "TIMER": {}, "ALIAS": {}}
    pub: dict[str, list[str]] = {}
    sub: dict[str, list[str]] = {}
    dyn_pub: set[str] = set()
    task_leaf: dict[str, list[str]] = {}  # Hooks[...][task] key -> subscriber sites outside the framework
    class_of: dict[str, set[str]] = {}  # file -> classes it is read into

    for rel, text in texts.items():
        kinds = ("ALIAS", "FUNCTION", "EVENT", "TICKER", "DELAY", "VARIABLE", "MATH")
        for d in scan_definitions(text, rel, kinds):
            name = d.name.strip()
            site = f"{rel}:{d.line}"
            if d.kind in ("VARIABLE", "MATH"):
                if name == "Task[EVENT_HANDLER]" and d.kind == "VARIABLE":
                    value = _group(text, d.body)
                    if value.startswith("Hooks["):
                        if _DYNAMIC_RE.search(value):
                            reg.counts["dynamic"] += 1
                        else:
                            sub.setdefault(value, []).append(site)
                    continue
                if not name.startswith("Hooks["):
                    continue
                if _DYNAMIC_RE.search(name):
                    reg.counts["dynamic"] += 1
                    dyn_pub.add(_dynamic_prefix(name))
                    continue
                pub.setdefault(name, []).append(site)
                continue
            if d.kind == "DELAY" and not _has_third(text, d):
                continue  # `#DELAY {seconds} {command}`: unnamed
            reg.counts["definitions"] += 1
            if _DYNAMIC_RE.search(name):
                reg.counts["dynamic"] += 1
                continue
            if d.kind == "EVENT":
                names["EVENT"].setdefault(name, []).append(site)
                if name.startswith(_SUB_PREFIX + "Hooks["):
                    key = name[len(_SUB_PREFIX):]
                    sub.setdefault(key, []).append(site)
                    if key.endswith("[task]") and not rel.startswith(TASK_LEAF_OWNERS):
                        task_leaf.setdefault(key, []).append(site)
            elif d.kind in ("DELAY", "TICKER"):
                names["TIMER"].setdefault(f"{d.kind} {name}", []).append(site)
            else:
                if (d.kind, name) in contract:
                    reg.counts["contract"] += 1
                    continue
                names["ALIAS"].setdefault(f"{d.kind} {name}", []).append(site)
        for _, stmt in _top_statements(text):
            cr = _class_read(stmt)
            if cr and not _DYNAMIC_RE.search(cr[0] + cr[1]):
                target = cr[1][2:] if cr[1].startswith("./") else cr[1]
                class_of.setdefault(target, set()).add(cr[0])

    # EVENT / TIMER / ALIAS: one name in 2+ files.
    for cat, table in names.items():
        for name, sites in sorted(table.items()):
            hit = Hit(name, sites)
            if len(hit.files) < 2:
                continue
            if _alt_group(hit.files):
                reg.counts["alternatives"] += 1
                continue
            if cat == "ALIAS" and not any(f.startswith(ALIAS_OWNER_DIRS) for f in hit.files):
                continue
            reg.hits[cat].append(hit)

    # Hooks leaves: publish <-> subscribe.
    reg.counts["published"], reg.counts["subscribed"] = len(pub), len(sub)
    groups = {k for k in pub if k in dyn_pub or any(o.startswith(k + "[") for o in pub)}
    for key in sorted(pub):
        if key in sub:
            continue
        if key in groups:
            reg.counts["group"] += 1
            continue
        if key.endswith("[task]"):
            reg.counts["task_leaf"] += 1
            continue
        reg.hits["LEAF_UNSUB"].append(Hit(key, pub[key]))
    for key in sorted(sub):
        if key in pub or any(key.startswith(p + "[") for p in dyn_pub):
            continue
        reg.hits["LEAF_UNPUB"].append(Hit(key, sub[key]))

    # TASK_LEAF: a package (or mission / plan) subscribing the live task's slot.
    for key in sorted(task_leaf):
        reg.hits["TASK_LEAF"].append(Hit(key, task_leaf[key]))

    # NESTED: a pkg/ file reads a class it is itself read into, then defines more at top level.
    for rel, text in texts.items():
        if not rel.startswith("pkg/"):
            continue
        own = set(class_of.get(rel, ()))
        if m := _PKG_FILE_RE.match(rel):
            own.add(m.group(1))
        line_of = _line_of(text)
        reads, after = [], 0
        for pos, stmt in _top_statements(text):
            cr = _class_read(stmt)
            if cr:
                if cr[0] in own:
                    reads.append(f"{rel}:{line_of(pos)}")
                continue
            w = _CMD_RE.match(stmt)
            if w and w.group(1).lower() == "nop":
                continue
            if reads:
                after += 1
        if reads and after:
            reg.hits["NESTED"].append(Hit(rel, reads))
    return reg


def _var(name: str, value: str | int) -> str:
    return f"#VARIABLE {{{name}}} {{{tt_escape(str(value))}}};"


def render_registry(reg: Registry, var: str) -> list[str]:
    lines = [_var(f"{var}[ok]", 1), _var(f"{var}[error]", "")]
    lines += [_var(f"{var}[n][{k}]", v) for k, v in reg.counts.items()]
    for cat in CATEGORIES:
        lines.append(_var(f"{var}[n][{cat}]", len(reg.hits[cat])))
        for k, hit in enumerate(reg.hits[cat], start=1):
            lines.append(_var(f"{var}[{cat}][{k}][name]", hit.name))
            lines.append(_var(f"{var}[{cat}][{k}][files]", " ".join(hit.files)))
            lines.append(_var(f"{var}[{cat}][{k}][sites]", ", ".join(hit.sites)))
    return lines


def render_error(var: str, message: str) -> list[str]:
    return [_var(f"{var}[ok]", 0), _var(f"{var}[error]", message)]


def write_fixture(root: Path) -> Path:
    """Write the fixture into a sandbox tree. Never raises for generator problems: an error becomes
    a fixture that makes name_registry FAIL with the error text."""
    root = Path(root)
    lines = ["#NOP {Generated by e2e/ttekit/names.py for tests/name_registry.test.tin. Do not edit or commit.};"]
    for var, base in (("NR", root), ("NRSELF", root / SELF_ROOT_REL)):
        try:
            lines += render_registry(build(base), var)
        except Exception as exc:  # noqa: BLE001 - any failure must reach the test, not break tte unit
            lines += render_error(var, f"name registry generator ({var}): {type(exc).__name__}: {exc}")
    fixture = root / FIXTURE_REL
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_bytes(("\n".join(lines) + "\n").encode("utf-8", "surrogateescape"))
    return fixture
