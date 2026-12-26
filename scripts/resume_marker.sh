#!/bin/bash
# resume_marker.sh: atomic ResumeCkpt v1 checkpoint helper for rollout auto-resume.
#
#   resume_marker.sh path  [--root <dir>] <session>
#       Print $(ttv3_state_root)/resume/<session>.tin (or <dir>/resume/<session>.tin).
#   resume_marker.sh clear [--root <dir>] <session>
#       Remove the session's resume checkpoint file (idempotent, exit 0).
#   resume_marker.sh write [--root <dir>] <session> [KEY=VALUE ...]
#       Validate ResumeCkpt v1 fields (from KEY=VALUE args, or KEY=VALUE lines on stdin when
#       no extra args are given) and atomically write $(STATE_ROOT)/resume/<session>.tin
#       with mode 0600 (temp file + mv, zero state.db touches). Exits 1 on invalid input.
#   resume_marker.sh read  [--root <dir>] <session> [--now <epoch>] [--with-expired]
#       Validate the checkpoint file (strict v1 schema, safe SPEC prefix, no control chars or
#       '#' metacommands, TTL check against --now or current epoch) and print KEY=VALUE lines.
#       Prints nothing (exit 0) when absent, expired, or invalid (unless --with-expired is
#       passed, which prints EXPIRED=1 / INVALID=1 status lines for an existing stale/bad file).
#
# Session ID regex: ^[A-Za-z0-9_.-]{1,64}$ (rejecting '.', '..', and any '..' substring).

# shellcheck source=scripts/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SESSION_RE='^[A-Za-z0-9_.-]{1,64}$'
SPEC_RE='^(mi [A-Za-z0-9_]+|plan [a-z0-9_]+|task [A-Za-z0-9_]+( [A-Za-z0-9_]+){0,3})$'
SPEC_STOP_RE='^(mi|plan|task) (off|end|shutdown)( |$)'
SHUTDOWN_RE='^([A-Z0-9_]{1,32}=[01](,[A-Z0-9_]{1,32}=[01])*)?$'
EXTRA_RE='^([A-Z0-9_]{1,32}=[A-Za-z0-9_:.,/-]*(\|[A-Z0-9_]{1,32}=[A-Za-z0-9_:.,/-]*)*)?$'
FAULT_CODE_RE='^[A-Z0-9_]{0,64}$'
EPOCH_RE='^(0|[1-9][0-9]{0,11})$'
TTL_RE='^[1-9][0-9]{0,6}$'
CUR_RE='^[0-9]{0,4}$'
LINE_KV_RE='^    \{([A-Z0-9_]+)\} \{([^{}]*)\}$'
MAX_FILE_BYTES=16384

usage() {
    echo "usage: $0 path|clear|write|read [--root <dir>] <session> [...]" >&2
    exit 2
}

validate_resume_session() {
    local name="$1"
    if ! [[ "$name" =~ $SESSION_RE ]] || [ "$name" = "." ] || [ "$name" = ".." ] || [[ "$name" == *".."* ]] || [[ "$name" == -* ]]; then
        log "ERROR: resume_marker: invalid session id '$name'" >&2
        exit 1
    fi
}

validate_root_dir() {
    local r="$1"
    if [ -z "$r" ] || [[ "$r" == *"'"* ]] || [[ "$r" == *".."* ]] || has_ctrl "$r"; then
        log "ERROR: resume_marker: invalid state root" >&2
        exit 1
    fi
}

has_ctrl() {
    local v="$1"
    case "$v" in
        *$'\x01'*|*$'\x02'*|*$'\x03'*|*$'\x04'*|*$'\x05'*|*$'\x06'*|*$'\x07'*|*$'\x08'*|*$'\x09'*|*$'\x0a'*|*$'\x0b'*|*$'\x0c'*|*$'\x0d'*|*$'\x0e'*|*$'\x0f'*|*$'\x10'*|*$'\x11'*|*$'\x12'*|*$'\x13'*|*$'\x14'*|*$'\x15'*|*$'\x16'*|*$'\x17'*|*$'\x18'*|*$'\x19'*|*$'\x1a'*|*$'\x1b'*|*$'\x1c'*|*$'\x1d'*|*$'\x1e'*|*$'\x1f'*|*$'\x7f'*)
            return 0 ;;
    esac
    return 1
}

has_forbidden_meta() {
    local v="$1"
    if has_ctrl "$v"; then
        return 0
    fi
    case "$v" in
        *'#'*|*';'*|*'{'*|*'}'*|*'$'*|*'@'*|*"'"*|*'"'*|*'\'*|*'`'*)
            return 0 ;;
    esac
    return 1
}

validate_spec() {
    local spec="$1"
    local allow_empty="$2"
    if [ -z "$spec" ]; then
        [ "$allow_empty" = "1" ] && return 0
        return 1
    fi
    if has_forbidden_meta "$spec"; then
        return 1
    fi
    if ! [[ "$spec" =~ $SPEC_RE ]]; then
        return 1
    fi
    if [[ "$spec" =~ $SPEC_STOP_RE ]]; then
        return 1
    fi
    return 0
}

reset_fields() {
    F_VER="1"
    F_SAVED_AT=""
    F_TTL="900"
    F_SOURCE="transition"
    F_KIND="idle"
    F_SPEC=""
    F_MISSION_CURRENT=""
    F_MISSION_REPEAT="0"
    F_SHUTDOWN=""
    F_FAULT_CODE=""
    F_FAULT_REASON=""
    F_FAULT_WORK=""
    F_FAULT_AT=""
    F_FAULT_BLOCK=""
    F_POLICY="ok"
    F_EXTRA=""
}

assign_field() {
    local k="$1" v="$2"
    case "$k" in
        VER)             F_VER="$v" ;;
        SAVED_AT)        F_SAVED_AT="$v" ;;
        TTL)             F_TTL="$v" ;;
        SOURCE)          F_SOURCE="$v" ;;
        KIND)            F_KIND="$v" ;;
        SPEC)            F_SPEC="$v" ;;
        MISSION_CURRENT) F_MISSION_CURRENT="$v" ;;
        MISSION_REPEAT)  F_MISSION_REPEAT="$v" ;;
        SHUTDOWN)        F_SHUTDOWN="$v" ;;
        FAULT_CODE)      F_FAULT_CODE="$v" ;;
        FAULT_REASON)    F_FAULT_REASON="$v" ;;
        FAULT_WORK)      F_FAULT_WORK="$v" ;;
        FAULT_AT)        F_FAULT_AT="$v" ;;
        FAULT_BLOCK)     F_FAULT_BLOCK="$v" ;;
        POLICY)          F_POLICY="$v" ;;
        EXTRA)           F_EXTRA="$v" ;;
        *)               return 1 ;;
    esac
    return 0
}

validate_all_fields() {
    [ "$F_VER" = "1" ] || return 1
    [[ "$F_SAVED_AT" =~ $EPOCH_RE ]] || return 1
    [[ "$F_TTL" =~ $TTL_RE ]] || return 1
    case "$F_SOURCE" in
        transition|drain) ;;
        *) return 1 ;;
    esac
    case "$F_KIND" in
        mission|plan|task|idle) ;;
        *) return 1 ;;
    esac
    if [ "$F_KIND" = "idle" ]; then
        [ -z "$F_SPEC" ] || return 1
    else
        validate_spec "$F_SPEC" 0 || return 1
        case "$F_KIND" in
            mission) [[ "$F_SPEC" == mi\ * ]] || return 1 ;;
            plan)    [[ "$F_SPEC" == plan\ * ]] || return 1 ;;
            task)    [[ "$F_SPEC" == task\ * ]] || return 1 ;;
        esac
    fi
    [[ "$F_MISSION_CURRENT" =~ $CUR_RE ]] || return 1
    case "$F_MISSION_REPEAT" in
        ""|0|1) ;;
        *) return 1 ;;
    esac
    [[ "$F_SHUTDOWN" =~ $SHUTDOWN_RE ]] || return 1
    [[ "$F_FAULT_CODE" =~ $FAULT_CODE_RE ]] || return 1
    if [ -n "$F_FAULT_REASON" ]; then
        if [ "${#F_FAULT_REASON}" -gt 256 ] || has_forbidden_meta "$F_FAULT_REASON"; then
            return 1
        fi
    fi
    validate_spec "$F_FAULT_WORK" 1 || return 1
    if [ -n "$F_FAULT_AT" ] && ! [[ "$F_FAULT_AT" =~ $EPOCH_RE ]]; then
        return 1
    fi
    case "$F_FAULT_BLOCK" in
        ""|0|1) ;;
        *) return 1 ;;
    esac
    case "$F_POLICY" in
        ok|halt_aftermath|halt_manual) ;;
        *) return 1 ;;
    esac
    [[ "$F_EXTRA" =~ $EXTRA_RE ]] || return 1
    return 0
}

emit_kv() {
    printf 'VER=%s\n' "$F_VER"
    printf 'SAVED_AT=%s\n' "$F_SAVED_AT"
    printf 'TTL=%s\n' "$F_TTL"
    printf 'SOURCE=%s\n' "$F_SOURCE"
    printf 'KIND=%s\n' "$F_KIND"
    printf 'SPEC=%s\n' "$F_SPEC"
    printf 'MISSION_CURRENT=%s\n' "$F_MISSION_CURRENT"
    printf 'MISSION_REPEAT=%s\n' "$F_MISSION_REPEAT"
    printf 'SHUTDOWN=%s\n' "$F_SHUTDOWN"
    printf 'FAULT_CODE=%s\n' "$F_FAULT_CODE"
    printf 'FAULT_REASON=%s\n' "$F_FAULT_REASON"
    printf 'FAULT_WORK=%s\n' "$F_FAULT_WORK"
    printf 'FAULT_AT=%s\n' "$F_FAULT_AT"
    printf 'FAULT_BLOCK=%s\n' "$F_FAULT_BLOCK"
    printf 'POLICY=%s\n' "$F_POLICY"
    printf 'EXTRA=%s\n' "$F_EXTRA"
}

[ $# -ge 2 ] || usage
cmd="$1"
shift

root_override=""
if [ "${1:-}" = "--root" ]; then
    [ $# -ge 3 ] || usage
    root_override="$2"
    validate_root_dir "$root_override"
    shift 2
fi

[ $# -ge 1 ] || usage
session="$1"
shift
validate_resume_session "$session"

if [ -n "$root_override" ]; then
    dir="$root_override/resume"
else
    dir="$(ttv3_state_root)/resume"
fi
file="$dir/$session.tin"

case "$cmd" in
    path)
        [ $# -eq 0 ] || usage
        printf '%s\n' "$file"
        ;;
    clear)
        [ $# -eq 0 ] || usage
        rm -f "$file"
        ;;
    write)
        reset_fields
        if [ $# -gt 0 ]; then
            for kv in "$@"; do
                case "$kv" in
                    *=*)
                        k="${kv%%=*}"
                        v="${kv#*=}"
                        assign_field "$k" "$v" || { log "ERROR: resume_marker: unknown field '$k'" >&2; exit 1; }
                        ;;
                    *)
                        log "ERROR: resume_marker: expected KEY=VALUE, got '$kv'" >&2
                        exit 1
                        ;;
                esac
            done
        else
            while IFS= read -r kv || [ -n "$kv" ]; do
                kv="${kv%$'\r'}"
                [ -n "$kv" ] || continue
                case "$kv" in
                    *=*)
                        k="${kv%%=*}"
                        v="${kv#*=}"
                        assign_field "$k" "$v" || { log "ERROR: resume_marker: unknown field '$k'" >&2; exit 1; }
                        ;;
                    *)
                        log "ERROR: resume_marker: malformed stdin line" >&2
                        exit 1
                        ;;
                esac
            done
        fi
        [ -n "$F_SAVED_AT" ] || F_SAVED_AT="$(date +%s)"
        [ -n "$F_MISSION_REPEAT" ] || F_MISSION_REPEAT="0"
        if ! validate_all_fields; then
            log "ERROR: resume_marker: checkpoint validation failed" >&2
            exit 1
        fi
        if [ -L "$dir" ]; then
            log "ERROR: resume_marker: resume directory must not be a symlink" >&2
            exit 1
        fi
        mkdir -p "$dir"
        chmod 700 "$dir" 2>/dev/null || true
        old_umask="$(umask)"
        umask 077
        tmp="$(mktemp "$dir/.${session}.tmp.XXXXXX")"
        trap 'rm -f "$tmp"' EXIT
        {
            printf '#VARIABLE {ResumeCkpt} {\n'
            printf '    {VER} {%s}\n' "$F_VER"
            printf '    {SAVED_AT} {%s}\n' "$F_SAVED_AT"
            printf '    {TTL} {%s}\n' "$F_TTL"
            printf '    {SOURCE} {%s}\n' "$F_SOURCE"
            printf '    {KIND} {%s}\n' "$F_KIND"
            printf '    {SPEC} {%s}\n' "$F_SPEC"
            printf '    {MISSION_CURRENT} {%s}\n' "$F_MISSION_CURRENT"
            printf '    {MISSION_REPEAT} {%s}\n' "$F_MISSION_REPEAT"
            printf '    {SHUTDOWN} {%s}\n' "$F_SHUTDOWN"
            printf '    {FAULT_CODE} {%s}\n' "$F_FAULT_CODE"
            printf '    {FAULT_REASON} {%s}\n' "$F_FAULT_REASON"
            printf '    {FAULT_WORK} {%s}\n' "$F_FAULT_WORK"
            printf '    {FAULT_AT} {%s}\n' "$F_FAULT_AT"
            printf '    {FAULT_BLOCK} {%s}\n' "$F_FAULT_BLOCK"
            printf '    {POLICY} {%s}\n' "$F_POLICY"
            printf '    {EXTRA} {%s}\n' "$F_EXTRA"
            printf '};\n'
        } > "$tmp"
        chmod 600 "$tmp"
        mv -f "$tmp" "$file"
        trap - EXIT
        umask "$old_umask"
        ;;
    read)
        now_override=""
        with_expired=0
        while [ $# -gt 0 ]; do
            case "$1" in
                --now)
                    [ $# -ge 2 ] || usage
                    now_override="$2"
                    [[ "$now_override" =~ $EPOCH_RE ]] || { log "ERROR: resume_marker: invalid --now" >&2; exit 1; }
                    shift 2
                    ;;
                --with-expired)
                    with_expired=1
                    shift
                    ;;
                *)
                    usage
                    ;;
            esac
        done
        if [ -L "$file" ]; then
            [ "$with_expired" -eq 1 ] && printf 'INVALID=1\n'
            exit 0
        fi
        [ -f "$file" ] || exit 0
        # Reject oversized files or embedded NUL bytes before parsing.
        fbytes="$(wc -c < "$file" | tr -d ' ')"
        nonul="$(LC_ALL=C tr -d '\000' < "$file" | wc -c | tr -d ' ')"
        if [ "$fbytes" -le 0 ] || [ "$fbytes" -gt "$MAX_FILE_BYTES" ] || [ "$fbytes" -ne "$nonul" ]; then
            [ "$with_expired" -eq 1 ] && printf 'INVALID=1\n'
            exit 0
        fi
        reset_fields
        F_VER=""
        F_SAVED_AT=""
        F_TTL=""
        F_SOURCE=""
        F_KIND=""
        F_POLICY=""
        line_no=0
        closed=0
        bad=0
        while IFS= read -r line || [ -n "$line" ]; do
            line="${line%$'\r'}"
            line_no=$((line_no + 1))
            if [ "$line_no" -eq 1 ]; then
                if [ "$line" != '#VARIABLE {ResumeCkpt} {' ]; then
                    bad=1
                    break
                fi
                continue
            fi
            if [ "$closed" -eq 1 ]; then
                [ -z "$line" ] || { bad=1; break; }
                continue
            fi
            if [ "$line" = '};' ]; then
                closed=1
                continue
            fi
            if ! [[ "$line" =~ $LINE_KV_RE ]]; then
                bad=1
                break
            fi
            k="${BASH_REMATCH[1]}"
            v="${BASH_REMATCH[2]}"
            if ! assign_field "$k" "$v"; then
                bad=1
                break
            fi
        done < "$file"
        if [ "$bad" -ne 0 ] || [ "$closed" -ne 1 ] || ! validate_all_fields; then
            [ "$with_expired" -eq 1 ] && printf 'INVALID=1\n'
            exit 0
        fi
        if [ -n "$now_override" ]; then
            now="$now_override"
        else
            now="$(date +%s)"
        fi
        age=$((10#$now - 10#$F_SAVED_AT))
        if [ "$age" -gt "$F_TTL" ] || [ $((10#$F_SAVED_AT - 10#$now)) -gt 60 ]; then
            if [ "$with_expired" -eq 1 ]; then
                printf 'EXPIRED=1\n'
                printf 'KIND=%s\n' "$F_KIND"
                printf 'SPEC=%s\n' "$F_SPEC"
                printf 'SOURCE=%s\n' "$F_SOURCE"
                printf 'POLICY=%s\n' "$F_POLICY"
                printf 'AGE=%s\n' "$age"
            fi
            exit 0
        fi
        emit_kv
        ;;
    *)
        usage
        ;;
esac
