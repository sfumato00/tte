"""`tte gen`: a scenario skeleton from capture row ranges (task 10-04-e2e-response-library R4).

What the first two hand-finished scenarios (a travel walk and a fight) have in common:

- login steps 1-4 from `_shared`, then step 5 on the initiation `hp` that sends a `TTE_GO` marker
  line; `setup` gets a TODO `#ACTION {^TTE_GO$}` that starts the flow under test;
- the initiation commands answered from `_shared` (unless a row range answers them);
- for every `--rows A:B`: commands paired with the server's prompt-terminated responses in order
  (`segment.prompt_pieces`; extra pieces belong to the range's last command, as asynchronous text),
  names substituted; one `[[rule]]` per run of identical answers: a command answered differently
  over time gets `times = <run length>` on every run but the last (e.g. `perform claw`: dodge once,
  then success);
- an optional `[world]` (room graph), and the asserts every scenario carries (`unmatched` and
  `external_calls` empty); the real asserts are written by hand (decision R-D3).
"""

from __future__ import annotations

import re
from pathlib import Path

from .scenario import SCENARIOS_DIR
from .segment import load_rows, parse_rows, parse_subs, prompt_pieces

INITIATION = ["unset no_give", "set mute", "score", "enable", "skills", "i", "hp"]
_SHARED = {"unset no_give": "cmd_unset_no_give.txt", "set mute": "cmd_set_mute.txt", "score": "score.txt",
           "enable": "enable.txt", "skills": "skills.txt", "i": "inventory.txt", "hp": "hp.txt"}
RULE_DELAY = 0.2


def pairs_for(rows: list[dict], a: int, b: int, subs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    cmds, pieces = prompt_pieces(rows, a, b, subs)
    if not cmds:
        return []
    out = [(c, pieces[i] if i < len(pieces) else "") for i, c in enumerate(cmds)]
    if len(pieces) > len(cmds):
        last_cmd, last_text = out[-1]
        out[-1] = (last_cmd, last_text + "".join(pieces[len(cmds):]))
    return out


def runs(pairs: list[tuple[str, str]]) -> list[tuple[str, str, int]]:
    """[(command, text)] → [(command, text, run length)] per command, consecutive equal answers merged,
    commands in order of first appearance."""
    order: list[str] = []
    per: dict[str, list[list]] = {}
    for cmd, text in pairs:
        if cmd not in per:
            order.append(cmd)
            per[cmd] = []
        seq = per[cmd]
        if seq and seq[-1][0] == text:
            seq[-1][1] += 1
        else:
            seq.append([text, 1])
    return [(cmd, text, n) for cmd in order for text, n in per[cmd]]


def _slug(cmd: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", cmd).strip("_").lower()
    return s or "cmd"


def _expect(cmd: str) -> str:
    return "^" + re.escape(cmd).replace("\\ ", " ") + "$"


def _lit(s: str) -> str:
    if "'" in s or "\n" in s:
        raise ValueError(f"cannot write {s!r} as a TOML literal string")
    return f"'{s}'"


def generate(name: str, capture: Path, ranges: list[str], names: list[str], world: str = "", start: str = "",
             out_root: Path = SCENARIOS_DIR, force: bool = False) -> tuple[Path, list[str]]:
    rows = load_rows(capture)
    subs = parse_subs(names)
    pairs: list[tuple[str, str]] = []
    for spec in ranges:
        a, b = parse_rows(spec, len(rows))
        pairs += pairs_for(rows, a, b, subs)
    out = out_root / name
    if (out / "scenario.toml").exists() and not force:
        raise FileExistsError(f"{out}/scenario.toml exists (use --force)")
    frag_dir = out / "fragments"
    frag_dir.mkdir(parents=True, exist_ok=True)

    report: list[str] = []
    files: dict[str, str] = {}  # text -> fragment name
    rules: list[str] = []
    answered = set()
    for cmd, text, n in runs(pairs):
        answered.add(cmd)
        if not text.strip():
            report.append(f"no response in the ranges: {cmd!r}")
            continue
        if text not in files:
            base = _slug(cmd)
            k = sum(1 for f in files.values() if f.rsplit("_", 1)[0] == base) + 1
            files[text] = f"{base}_{k}.txt"
            (frag_dir / files[text]).write_text(text, encoding="utf-8")
        rules.append((cmd, files[text], n))
    # times: every run but the last of the same command
    lines_rules: list[str] = []
    for i, (cmd, frag, n) in enumerate(rules):
        later = any(c == cmd for c, _, _ in rules[i + 1:])
        lines_rules += ["[[rule]]", f"expect = {_lit(_expect(cmd))}"]
        if later:
            lines_rules.append(f"times = {n}")
        lines_rules += [f"send = {{ file = '{frag}', delay = {RULE_DELAY} }}"]
    for cmd in INITIATION:
        if cmd not in answered:
            lines_rules += ["[[rule]]", f"expect = {_lit(_expect(cmd))}",
                            f"send = '@shared/{_SHARED[cmd]}'"]

    # Step 5 answers the initiation hp: with the range's first hp answer if there is one.
    hp_text = next((t for c, t in pairs if c == "hp" and t.strip()), "")
    hp_ref = f"@{files[hp_text]}" if hp_text else "@shared/hp.txt"
    src = capture.as_posix()
    lines = [
        f"# Generated by `tte gen` from {src} rows {', '.join(ranges) or '-'} (names: {', '.join(names) or '-'}).",
        "# Skeleton: write the TTE_GO action in setup, add [[assert]]s, check rules with `times`.",
        "[meta]",
        f"name = '{name}'",
        "description = 'TODO'",
        "timeout = 120",
        "strict = true",
        "setup = '''",
        "#NOP TODO: start the flow under test. Never reuse a bot pattern here.;",
        "#ACTION {^TTE_GO$} {#NOP TODO};",
        "'''",
        "",
        "[[step]]", "on = 'connect'", "send = ['@shared/connect_iac.txt', '@shared/connect_banner.txt']", "",
        "[[step]]", "expect = '^gb$'", "send = '@shared/after_gb.txt'", "",
        "[[step]]", "expect = '^e2etest$'", "send = '@shared/password_prompt.txt'", "",
        "[[step]]", "expect = '.+'", "secret = true", "label = 'password'",
        "send = ['@shared/echo_on.txt', '\\n', '@shared/login_ok.txt']", "",
        "[[step]]", "expect = '^hp$'", "label = 'last initiation command; TTE_GO starts the flow'",
        f"send = ['{hp_ref}', {{ text = 'TTE_GO\\n', delay = 1.0 }}]", "",
    ]
    if world:
        lines += ["[world]", f"rooms = {_lit(world)}"]
        if start:
            lines.append(f"start = {_lit(start)}")
        lines += ["after_step = 4", ""]
    lines += lines_rules + [
        "",
        "# TODO [[assert]]s for the flow (state paths, commands in order, world room/moves).",
        "[[assert]]", "kind = 'unmatched'", "op = 'empty'",
        "[[assert]]", "kind = 'external_calls'", "op = 'empty'", "",
        "[end]", "after_step = 5", "settle = 10", "",
    ]
    (out / "scenario.toml").write_text("\n".join(lines), encoding="utf-8")
    report.insert(0, f"tte gen: wrote {out}/scenario.toml ({len(rules)} rule(s) from {len(pairs)} command(s), "
                     f"{len(files)} fragment(s))")
    return out, report


def run_gen(name: str, capture: str, ranges: list[str], names: list[str], world: str, start: str,
            force: bool) -> int:
    from .scenario import ScenarioError, load
    try:
        out, report = generate(name, Path(capture), ranges, names, world, start, force=force)
        load(out)
    except (ValueError, FileExistsError, ScenarioError) as exc:
        print(f"tte gen: {exc}")
        return 2
    print("\n".join(report))
    return 0
