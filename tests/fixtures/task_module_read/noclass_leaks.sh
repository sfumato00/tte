#!/usr/bin/env bash
# Usage: noclass_leaks.sh DUMP.tin SOURCE.tin...
# Prints FILE:KIND:NAME for every #ALIAS / #FUNCTION / #TICKER / #EVENT defined at line start in a SOURCE.tin
# that DUMP.tin (a tt++ #WRITE of the definitions outside any class) also defines; prints "none" when there
# is none. Used by tests/task_module_read.test.tin (tt++ #SCRIPT text cannot hold a literal $).
dump=$1
shift
for src in "$@"; do
    sed -nE 's/^#(ALIAS|FUNCTION|TICKER|EVENT)[[:space:]]+(\{([^}]*)\}|([^[:space:];{]+)).*/\1 \3\4/p' "$src" | sort -u |
    while read -r kind name; do
        [ -z "$name" ] && continue
        if grep -qF "#$kind {$name}" "$dump"; then
            echo "$src:$kind:$name"
        fi
    done
done > "$dump.leaks"
if [ -s "$dump.leaks" ]; then
    cat "$dump.leaks"
else
    echo none
fi
