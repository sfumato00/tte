#!/usr/bin/env bash

set -euo pipefail

fail() {
    printf 'ERROR %s\n' "$1"
    exit 1
}

# trim <file> <lines>: keep the last <lines> lines of a TAIL capture (pkg/pkg_logging.tin writes the
# whole scrollback with #BUFFER WRITE, byte-exact, then trims it here). The file must be a
# <id>.tail.log under log/incidents (or a test base) that prepare created.
if [ "$#" -eq 3 ] && [ "$1" = "trim" ]; then
    file="$2"
    keep="$3"
    [[ "$file" =~ ^[A-Za-z0-9_./][A-Za-z0-9_./-]*\.tail\.log$ ]] || fail "invalid tail path"
    [[ "/${file}/" != *"/../"* ]] || fail "tail path cannot contain parent traversal"
    [[ "$keep" =~ ^[1-9][0-9]*$ ]] || fail "tail lines must be positive"
    [ "$keep" -le 100000 ] || fail "tail lines cannot exceed 100000"
    [ -f "$file" ] && [ ! -L "$file" ] || fail "tail file missing"
    tmp="${file}.tmp"
    [ ! -L "$tmp" ] || fail "tail temp path cannot be a symlink"
    rm -f -- "$tmp"
    (umask 077 && tail -n "$keep" -- "$file" > "$tmp") || { rm -f -- "$tmp"; fail "tail failed"; }
    chmod -- 600 "$tmp"
    mv -f -- "$tmp" "$file"
    [ -s "$file" ] || fail "tail capture is empty"
    printf 'OK\n'
    exit 0
fi

# prepare-state <base_dir> <username> <day>: safely create 0700 <base_dir>/<user>/session and pre-create
# 0600 <user>_<day>.state for incident_write_state (refusing traversal and symlinks).
if [ "$#" -eq 4 ] && [ "$1" = "prepare-state" ]; then
    base_dir="$2"
    username="$3"
    day="$4"
    [ -n "$base_dir" ] || fail "base directory is empty"
    [ "$base_dir" != "/" ] || fail "base directory cannot be root"
    [[ "$base_dir" =~ ^[A-Za-z0-9_./][A-Za-z0-9_./-]*$ ]] || fail "base directory contains unsupported characters"
    [[ "/${base_dir}/" != *"/../"* ]] || fail "base directory cannot contain parent traversal"
    [[ "$username" =~ ^[A-Za-z0-9_-]+$ ]] || fail "invalid username"
    [[ "$day" =~ ^[A-Za-z0-9_-]+$ ]] || fail "invalid day token"
    root="${base_dir%/}/${username}"
    session_dir="${root}/session"
    state_path="${session_dir}/${username}_${day}.state"
    [ ! -L "$base_dir" ] || fail "base directory cannot be a symlink"
    [ ! -L "$root" ] || fail "incident root cannot be a symlink"
    [ ! -L "$session_dir" ] || fail "session directory cannot be a symlink"
    [ ! -L "$state_path" ] || fail "state file cannot be a symlink"
    mkdir -p -- "$session_dir"
    chmod -- 700 "$root" "$session_dir"
    if [ -f "$state_path" ]; then
        chmod -- 600 "$state_path"
    else
        [ ! -e "$state_path" ] || fail "state path is not a regular file"
        install -m 600 -- /dev/null "$state_path"
    fi
    printf 'OK\n'
    exit 0
fi

# prepare: accepts 7 args (current) or legacy 9 args (deprecated <log_keep> <log_max_bytes> ignored for hot-reload compatibility).
if { [ "$#" -ne 7 ] && [ "$#" -ne 9 ]; } || [ "$1" != "prepare" ]; then
    fail "usage: $0 prepare <base_dir> <username> <category> <incident_id> <capture> <buffer_keep> [<log_keep> <log_max_bytes>] | prepare-state <base_dir> <username> <day> | trim <tail_file> <lines>"
fi

base_dir="$2"
username="$3"
category="$4"
incident_id="$5"
capture="$6"
buffer_keep="$7"

[ -n "$base_dir" ] || fail "base directory is empty"
[ "$base_dir" != "/" ] || fail "base directory cannot be root"
[[ "$base_dir" =~ ^[A-Za-z0-9_./][A-Za-z0-9_./-]*$ ]] || fail "base directory contains unsupported characters"
[[ "/${base_dir}/" != *"/../"* ]] || fail "base directory cannot contain parent traversal"
[[ "$username" =~ ^[A-Za-z0-9_-]+$ ]] || fail "invalid username"
[[ "$category" =~ ^[A-Za-z0-9_-]+$ ]] || fail "invalid category"
[[ "$incident_id" =~ ^[A-Za-z0-9_.][A-Za-z0-9_.-]*$ ]] || fail "invalid incident id"
[[ "$capture" =~ ^(BUFFER|TAIL|CONTEXT|LINE)$ ]] || fail "invalid capture policy"
[[ "$buffer_keep" =~ ^[1-9][0-9]*$ ]] || fail "buffer_keep must be positive"
[ "$buffer_keep" -le 100 ] || fail "buffer_keep cannot exceed 100"

root="${base_dir%/}/${username}"
category_dir="${root}/${category}"

[ ! -L "$base_dir" ] || fail "base directory cannot be a symlink"
[ ! -L "$root" ] || fail "incident root cannot be a symlink"
[ ! -L "$category_dir" ] || fail "category directory cannot be a symlink"
mkdir -p -- "$category_dir"
chmod -- 700 "$root" "$category_dir"

if [ "$capture" = "TAIL" ]; then
    tail_path="${category_dir}/${incident_id}.tail.log"
    [ ! -e "$tail_path" ] && [ ! -L "$tail_path" ] || fail "incident tail already exists"
    install -m 600 -- /dev/null "$tail_path"

    tail_keep="${TTV3_INCIDENT_TAIL_KEEP:-$buffer_keep}"
    if [[ "$tail_keep" =~ ^[1-9][0-9]*$ ]] && [ "$tail_keep" -le 1000 ]; then
        tail_files=("${category_dir}"/*.tail.log)
        if [ ! -e "${tail_files[0]}" ]; then
            tail_files=()
        fi
        tail_remove=$((${#tail_files[@]} - tail_keep))
        for ((index = 0; index < tail_remove; index++)); do
            rm -f -- "${tail_files[index]}"
        done
    fi
fi

if [ "$capture" = "BUFFER" ]; then
    meta_path="${category_dir}/${incident_id}.meta.log"
    buffer_path="${category_dir}/${incident_id}.buffer.log"
    char_path="${category_dir}/${incident_id}.char.log"
    [ ! -e "$meta_path" ] && [ ! -L "$meta_path" ] || fail "incident metadata already exists"
    [ ! -e "$buffer_path" ] && [ ! -L "$buffer_path" ] || fail "incident buffer already exists"
    [ ! -e "$char_path" ] && [ ! -L "$char_path" ] || fail "incident char sidecar already exists"
    install -m 600 -- /dev/null "$meta_path"
    install -m 600 -- /dev/null "$buffer_path"
    install -m 600 -- /dev/null "$char_path"

    buffer_files=("${category_dir}"/*.buffer.log)
    if [ ! -e "${buffer_files[0]}" ]; then
        buffer_files=()
    fi
    remove_count=$((${#buffer_files[@]} - buffer_keep))
    for ((index = 0; index < remove_count; index++)); do
        old_buffer="${buffer_files[index]}"
        old_stem="${old_buffer%.buffer.log}"
        rm -f -- "$old_buffer" "${old_stem}.meta.log" "${old_stem}.char.log"
    done
fi

printf 'OK\n'
