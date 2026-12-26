"""`tte import`: capture (wire JSON lines) → scenario skeleton (design.md §6).

Every client line becomes an ordered step whose server response is the chunks
that followed it, with recorded chunk boundaries kept and gaps > 0.75 s kept as
chunk delays (tt++ PACKET PATCH semantics). Long or multi-line chunks go to
fragment files. The capture account name is replaced with the scenario user.
The result is a starting point: add asserts, loosen expectations, add rules.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .scenario import SCENARIOS_DIR, decode_bytes

PACKET_PATCH = 0.75
REDACTED = b"<REDACTED>"


def _literal(s: str) -> str | None:
    if "'" in s or "\n" in s or len(s) > 70:
        return None
    return f"'{s}'"


def import_capture(capture: Path, name: str, capture_user: str = "", user: str = "e2etest",
                   out_root: Path = SCENARIOS_DIR, force: bool = False) -> Path:
    rows = [json.loads(ln) for ln in capture.read_text(encoding="utf-8").splitlines() if ln.strip()]
    rows = [r for r in rows if r.get("dir") in ("S->C", "C->S") and r.get("hex")]
    out = out_root / name
    if out.exists() and not force:
        raise FileExistsError(f"{out} exists (use --force)")
    (out / "fragments").mkdir(parents=True, exist_ok=True)

    steps: list[dict] = [{"on": "connect", "send": []}]
    last_server_t = None
    for r in rows:
        data = bytes.fromhex(r["hex"])
        if r["dir"] == "S->C":
            step = steps[-1]
            delay = 0.0
            if step["send"] and last_server_t is not None and r["t"] - last_server_t > PACKET_PATCH:
                delay = round(r["t"] - last_server_t, 2)
            text = decode_bytes(data)
            if capture_user:
                text = text.replace(capture_user, user)
            step["send"].append((text, delay))
            last_server_t = r["t"]
        else:
            for raw in data.split(b"\n"):
                raw = raw.rstrip(b"\r")
                if not raw:
                    continue
                if raw == REDACTED:
                    steps.append({"expect": ".+", "secret": True, "send": []})
                    continue
                line = raw.decode("gbk", "replace")
                if capture_user:
                    line = line.replace(capture_user, user)
                steps.append({"expect": f"^{re.escape(line)}$", "send": [], "label": line})
            last_server_t = None

    lines = [
        "# Imported by `tte import` from " + capture.as_posix(),
        "# Review: add [[assert]] entries, relax expectations, add [[rule]]s for background commands.",
        "[meta]",
        f"name = '{name}'",
        "description = ''",
        "timeout = 90",
        "strict = true",
        f"user = '{user}'",
        "",
    ]
    n_frag = 0
    for i, st in enumerate(steps, start=1):
        lines.append("[[step]]")
        if "on" in st:
            lines.append("on = 'connect'")
        else:
            # Literal strings only: a basic string ("…") would turn re.escape's backslashes
            # into (invalid) TOML escapes.
            lines.append(f"expect = '{st['expect']}'" if "'" not in st["expect"]
                         else "expect = '''" + st["expect"] + "'''")
            if st.get("label") and "'" not in st["label"]:
                lines.append(f"label = '{st['label']}'")
            if st.get("secret"):
                lines.append("secret = true")
        items = []
        for text, delay in st["send"]:
            lit = _literal(text)
            if lit is None:
                n_frag += 1
                fname = f"s{i:02d}_{n_frag:03d}.txt"
                (out / "fragments" / fname).write_text(text, encoding="utf-8")
                ref = f"'@{fname}'"
            else:
                ref = lit
            items.append(f"{{ text = {ref}, delay = {delay} }}" if delay and not ref.startswith("'@")
                         else f"{{ file = '{ref[2:-1]}', delay = {delay} }}" if delay else ref)
        if items:
            lines.append("send = [")
            lines += [f"    {it}," for it in items]
            lines.append("]")
        lines.append("")
    lines += ["[end]", f"after_step = {len(steps)}", "settle = 3", ""]
    (out / "scenario.toml").write_text("\n".join(lines), encoding="utf-8")
    return out
