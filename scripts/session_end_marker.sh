#!/bin/bash
# session_end_marker.sh: why an external script ends a bot's tmux session (task 11-08-session-end-reason).
#
#   session_end_marker.sh write <session> <reason> <by> [detail]
#       Before `tmux kill-session`: write $(ttv3_state_root)/session_end/<session>.reason
#       (one line: reason=… by=… detail=… at=<epoch>). Exit 1 on a bad session name or token.
#   session_end_marker.sh take <session>
#       The bot's crash handler (pkg/pkg_session_end.tin): print the line and remove the file.
#       Prints nothing (exit 0) when the marker is absent, malformed or older than MAX_AGE seconds.
#   session_end_marker.sh read <session>     as take, keeps the file
#   session_end_marker.sh clear <session>    remove the file
#
# Tokens: reason and by [a-z][a-z0-9_]*, detail [A-Za-z0-9_=.:,/-]* (anything else is written empty).
# The session name follows scripts/lib.sh validate_session_name (^[A-Za-z0-9_]+$).

# shellcheck source=scripts/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

MAX_AGE="${TTV3_END_MARKER_MAX_AGE:-600}"
TOKEN_RE='^[a-z][a-z0-9_]*$'
DETAIL_RE='^[A-Za-z0-9_=.:,/-]*$'

usage() {
    echo "usage: $0 write <session> <reason> <by> [detail] | take|read|clear <session>" >&2
    exit 2
}

[ $# -ge 2 ] || usage
cmd="$1"
session="$2"
validate_session_name "$session"
dir="$(ttv3_state_root)/session_end"
file="$dir/$session.reason"

emit() {
    [ -f "$file" ] || return 0
    local line now at
    line="$(head -n 1 "$file" 2>/dev/null || true)"
    if ! [[ "$line" =~ ^reason=[a-z][a-z0-9_]*\ by=[a-z][a-z0-9_]*\ detail=[A-Za-z0-9_=.:,/-]*\ at=([0-9]+)$ ]]; then
        return 0
    fi
    at="${BASH_REMATCH[1]}"
    now="$(date +%s)"
    if [ $((now - at)) -gt "$MAX_AGE" ] || [ $((at - now)) -gt 60 ]; then
        return 0
    fi
    printf '%s\n' "$line"
}

case "$cmd" in
    write)
        [ $# -ge 4 ] || usage
        reason="$3"
        by="$4"
        detail="${5:-}"
        if ! [[ "$reason" =~ $TOKEN_RE ]] || ! [[ "$by" =~ $TOKEN_RE ]]; then
            log "ERROR: session_end_marker: reason and by must match $TOKEN_RE" >&2
            exit 1
        fi
        [[ "$detail" =~ $DETAIL_RE ]] || detail=""
        mkdir -p "$dir"
        tmp="$file.tmp.$$"
        printf 'reason=%s by=%s detail=%s at=%s\n' "$reason" "$by" "$detail" "$(date +%s)" > "$tmp"
        mv -f "$tmp" "$file"
        ;;
    take)
        emit
        rm -f "$file"
        ;;
    read)
        emit
        ;;
    clear)
        rm -f "$file"
        ;;
    *)
        usage
        ;;
esac
