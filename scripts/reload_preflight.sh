#!/usr/bin/env bash
# Hot reload preflight (task 12-10-hot-reload-engine, design.md §6): run by pkg/pkg_reload.tin (#SCRIPT) before a
# reload changes anything. For every file argument: it exists, and its braces and /* */ comments balance the way
# tt++ 2.02.61 read_file counts them (src/files.c: braces at any level, a comment opens only at brace level 0; such a
# file would define nothing, probe P4b). An argument "?path" is optional: skipped while the file is missing.
#
# Output (stdout, one line each): "PREFLIGHT FAIL <path> <reason>" per bad file, then "PREFLIGHT OK <n>" or
# "PREFLIGHT BAD <n> <bad>". Paths, counts and reasons only: never a line of file content (profiles hold passwords,
# R7), never a lint of a profile. Exit 0 when every file passed, 1 otherwise.
set -u

python3 -I - "$@" <<'PY'
import os
import sys

checked = 0
bad = 0
for arg in sys.argv[1:]:
    optional = arg.startswith("?")
    path = arg[1:] if optional else arg
    if not path:
        continue
    if not os.path.isfile(path):
        if optional:
            continue
        print(f"PREFLIGHT FAIL {path} missing")
        bad += 1
        continue
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        print(f"PREFLIGHT FAIL {path} unreadable")
        bad += 1
        continue
    checked += 1
    lvl = com = 0
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        nxt = data[i + 1] if i + 1 < n else 0
        if com == 0:
            if c == 0x7B:
                lvl += 1
            elif c == 0x7D:
                lvl -= 1
            elif c == 0x2F and lvl == 0 and nxt == 0x2A:
                com += 1
                i += 2
                continue
        else:
            if c == 0x2F and nxt == 0x2A:
                com += 1
                i += 2
                continue
            if c == 0x2A and nxt == 0x2F:
                com -= 1
                i += 2
                continue
        i += 1
    if lvl:
        print(f"PREFLIGHT FAIL {path} braces {lvl:+d}")
        bad += 1
    elif com:
        print(f"PREFLIGHT FAIL {path} comments {com:+d}")
        bad += 1

if bad:
    print(f"PREFLIGHT BAD {checked} {bad}")
    sys.exit(1)
print(f"PREFLIGHT OK {checked}")
PY
