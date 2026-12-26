#!/bin/sh
# tte sandbox shim: installed as curl/wget/socat/ssh/... on the sandbox PATH.
# Records the attempted call to $TTE_EXTERNAL_LOG (JSON lines) and refuses it,
# so sandboxed tt++ code can never reach the network and every attempt is a
# visible side effect in the run artifacts.
name=$(basename "$0")
log=${TTE_EXTERNAL_LOG:-/dev/null}
python3 - "$log" "$name" "$@" <<'PY' 2>/dev/null || printf '{"tool":"%s","argv":"<unencodable>"}\n' "$name" >> "$log"
import json, os, sys, time
log, name, args = sys.argv[1], sys.argv[2], sys.argv[3:]
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"t": round(time.time(), 3), "tool": name, "argv": args,
                         "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
PY
echo "tte sandbox: '$name' is blocked (recorded in external_calls.jsonl)" >&2
exit 126
