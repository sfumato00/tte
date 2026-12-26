"""Read a JSON-lines journal for the .tin unit tests (run with python3 -I).

  jsonl_check.py valid <path>                 -> "OK <lines>" | "BAD <lineno>" | "MISSING"
  jsonl_check.py count <path> <kind>          -> number of lines of that kind
  jsonl_check.py get <path> <kind> <key>...   -> last line of that kind, values joined by "|"
                                                  (absent key: MISSING; no such line: NONE)
  jsonl_check.py probe <path> <kind> <key>    -> "OK" when the value equals PROBE, else "MISMATCH <repr>"

Strict json.loads: a raw control character inside a string is a failure, as for
python3 -m json.tool.
"""
import json
import sys

# The text tests/event_journal.test.tin builds with #FORMAT %a: every character that
# @JsonStr{} escapes, plus text tt++ would substitute if it were read a second time.
PROBE = 'pre "q" \\ {u} $foo $Test[x] %1 @Epoch{} a\tb\nc\rd \x1b[1m 中文 ;#SHOWME INJ end'


def lines(path):
    with open(path, encoding="utf-8") as fh:
        return [ln for ln in fh.read().split("\n") if ln != ""]


def main(argv):
    mode, path = argv[0], argv[1]
    try:
        rows = lines(path)
    except FileNotFoundError:
        print("MISSING")
        return
    if mode == "valid":
        for n, ln in enumerate(rows, 1):
            try:
                if not isinstance(json.loads(ln), dict):
                    raise ValueError
            except ValueError:
                print("BAD %d" % n)
                return
        print("OK %d" % len(rows))
        return
    parsed = []
    for ln in rows:
        try:
            parsed.append(json.loads(ln))
        except ValueError:
            continue
    kind = argv[2]
    hits = [d for d in parsed if d.get("kind") == kind]
    if mode == "count":
        print(len(hits))
    elif mode == "get":
        if not hits:
            print("NONE")
            return
        last = hits[-1]
        print("|".join(str(last.get(k, "MISSING")) for k in argv[3:]))
    elif mode == "probe":
        value = hits[-1].get(argv[3]) if hits else None
        print("OK" if value == PROBE else "MISMATCH %r" % (value,))


if __name__ == "__main__":
    main(sys.argv[1:])
