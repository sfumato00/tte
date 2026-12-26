#!/bin/bash
# drain_marker.sh: the bot's answer to a pre-restart drain (task 11-19-graceful-restart-drain).
#
#   drain_marker.sh path <session>    print $(ttv3_state_root)/drain/<session>
#   drain_marker.sh clear <session>   create the directory, remove the marker (run.sh, before it sends `drain`)
#   drain_marker.sh read <session>    print the result token (READY | TIMEOUT | NOT_CONNECTED | UNLOCATED |
#                                     DEFERRED:<blocker>) when the marker's first line is well formed and not older
#                                     than MAX_AGE seconds; prints nothing (exit 0) otherwise
#
# The bot (pkg/pkg_drain.tin) writes the marker with one #SYSTEM (temp file + mv): line 1
# `result=<R> by=<by> at=<epoch>` (or `result=DEFERRED blocker=<B> by=<by> at=<epoch>` in rollout mode),
# line 2 `node=<room node>` (raw text, read back by the bot only). The session name follows
# scripts/lib.sh validate_session_name (^[A-Za-z0-9_]+$).

# shellcheck source=scripts/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

MAX_AGE="${TTV3_DRAIN_MARKER_MAX_AGE:-900}"
LINE_RE='^result=(READY|TIMEOUT|NOT_CONNECTED|UNLOCATED) by=[a-z][a-z0-9_]* at=([0-9]+)$'
DEFERRED_RE='^result=DEFERRED blocker=([A-Z0-9_]+) by=[a-z][a-z0-9_]* at=([0-9]+)$'

usage() {
    echo "usage: $0 path|clear|read <session>" >&2
    exit 2
}

[ $# -eq 2 ] || usage
cmd="$1"
session="$2"
validate_session_name "$session"
dir="$(ttv3_state_root)/drain"
file="$dir/$session"

case "$cmd" in
    path)
        printf '%s\n' "$file"
        ;;
    clear)
        mkdir -p "$dir"
        rm -f "$file"
        ;;
    read)
        [ ! -L "$file" ] && [ -f "$file" ] || exit 0
        line="$(head -n 1 "$file" 2>/dev/null | tr -d '\r' || true)"
        if [[ "$line" =~ $LINE_RE ]]; then
            result="${BASH_REMATCH[1]}"
            at="${BASH_REMATCH[2]}"
        elif [[ "$line" =~ $DEFERRED_RE ]]; then
            result="DEFERRED:${BASH_REMATCH[1]}"
            at="${BASH_REMATCH[2]}"
        else
            exit 0
        fi
        now="$(date +%s)"
        if [ $((10#$now - 10#$at)) -gt "$MAX_AGE" ] || [ $((10#$at - 10#$now)) -gt 60 ]; then
            exit 0
        fi
        printf '%s\n' "$result"
        ;;
    *)
        usage
        ;;
esac
