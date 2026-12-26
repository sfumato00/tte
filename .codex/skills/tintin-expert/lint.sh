#!/usr/bin/env bash
# tt++ static linter for tt-v3.
#
# Static half of verification; the runtime half is the e2e harness `e2e/tte`
# (docs/e2e-testing.md), the only sanctioned way to execute tt++.
# It encodes the traps that have actually broken this codebase.
#
# Usage:
#   bash .codex/skills/tintin-expert/lint.sh                  # whole tree vs baseline
#   bash .codex/skills/tintin-expert/lint.sh pkg/pkg_db.tin   # specific files
#   bash .codex/skills/tintin-expert/lint.sh --only R002 tasks/
#   bash .codex/skills/tintin-expert/lint.sh --no-baseline    # every finding, raw
#   bash .codex/skills/tintin-expert/lint.sh --update-baseline
#   bash .codex/skills/tintin-expert/lint.sh --list           # rule catalogue
#
# Baseline: findings already present when the baseline was cut are recorded in
# baseline.tsv as a COUNT per (rule, file).  A count going up -- or a new
# (rule, file) pair -- is a NEW finding and exits 1, even in a file that was
# already dirty.  Comparing bare totals cannot do this: one fix plus one
# regression leaves the total unchanged.
#
# Exit: 0 = no new ERRORs, 1 = at least one (WARNs never fail the run),
#       2 = bad invocation.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
BASELINE="$HERE/baseline.tsv"

ONLY=""
BASELINE_MODE="compare"

die() { echo "lint: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --list)
            LIST_RULES=1 exec perl "$HERE/lint.pl" </dev/null
            ;;
        --selftest)
            # Lint the fixtures and diff against the recorded expectation, so a
            # rule change that breaks another rule cannot land unnoticed.
            # selftest/cases.tin holds the general cases; selftest/<repo path>/
            # holds the cases of path-scoped rules (lint.pl scope_path).
            cd "$(cd "$HERE/../../.." && pwd)" || die "cannot cd to repo root"
            rel=".codex/skills/tintin-expert/selftest"
            got=$(find "$rel" -name '*.tin' -type f | LC_ALL=C sort \
                  | ONLY="" BASELINE="" BASELINE_MODE="off" perl "$HERE/lint.pl" \
                  | sed -e "s|^$rel/cases.tin:||" -e "s|^$rel/||")
            if printf '%s\n' "$got" | diff -u "$HERE/selftest/expected.txt" - >/dev/null 2>&1; then
                echo "lint --selftest: OK"
                exit 0
            fi
            echo "lint --selftest: FAILED (- expected, + actual)" >&2
            printf '%s\n' "$got" | diff -u "$HERE/selftest/expected.txt" - >&2
            exit 1
            ;;
        --update-selftest)
            cd "$(cd "$HERE/../../.." && pwd)" || die "cannot cd to repo root"
            rel=".codex/skills/tintin-expert/selftest"
            find "$rel" -name '*.tin' -type f | LC_ALL=C sort \
                | ONLY="" BASELINE="" BASELINE_MODE="off" perl "$HERE/lint.pl" \
                | sed -e "s|^$rel/cases.tin:||" -e "s|^$rel/||" > "$HERE/selftest/expected.txt"
            echo "lint: selftest expectation refreshed"
            exit 0
            ;;
        --only)
            [ $# -ge 2 ] || die "--only needs a rule id, e.g. --only R002"
            ONLY="$2"; shift 2
            ;;
        --no-baseline)   BASELINE_MODE="off";    shift ;;
        --update-baseline) BASELINE_MODE="update"; shift ;;
        -h|--help)       sed -n '2,23p' "$0"; exit 0 ;;
        --) shift; break ;;
        -*) die "unknown option $1 (try --help)" ;;
        *) break ;;
    esac
done

# A partial scan must never rewrite the baseline: every pair it did not visit
# would silently vanish from the record.
if [ "$BASELINE_MODE" = "update" ]; then
    [ $# -eq 0 ] || die "--update-baseline scans the whole tree; drop the explicit targets so the baseline stays complete"
    [ -z "$ONLY" ] || die "--update-baseline covers every rule; drop --only so the baseline stays complete"
fi

cd "$ROOT" || die "cannot cd to $ROOT"

# Collect .tin files.
#
# Default is the whole tree minus generated/secret/vendored trees.  The old
# hardcoded directory list silently skipped the ~26 top-level entry points
# (main.tin, run*.tin, server.tin, ...) that SKILL.md itself documents, and
# would skip any new directory too.  A denylist fails safe; an allowlist did not.
if [ $# -gt 0 ]; then
    FILES=$(
        for t in "$@"; do
            if [ -d "$t" ]; then
                find "$t" -name '*.tin' -type f
            elif [ -f "$t" ]; then
                printf '%s\n' "$t"
            else
                echo "lint: no such target: $t" >&2
            fi
        done | sort -u
    )
elif git rev-parse --git-dir >/dev/null 2>&1; then
    # Tracked files only.  This is what makes baseline.tsv portable: a plain
    # find also picks up machine-local and scratch .tin (config_local.tin,
    # .state/, temp.tin, test.tin), which differ per checkout and would show
    # up as "new findings" on someone else's machine.  git ls-files gives the
    # same set in every clone and honours .gitignore for free.
    # .trellis/: task artifacts (probes, throwaway research tests of archived tasks), never loaded by the bot; a
    # whole-tree run is the ops deploy agent's gate (docs/ops-agent.md), so it covers what ships.
    FILES=$(
        git ls-files -- '*.tin' \
            | grep -Ev '^(\.claude/|\.codex/|\.trellis/|runs/|profiles/|logs?/)' \
            | sort -u
    )
else
    FILES=$(
        find . -name '*.tin' -type f \
            -not -path './.git/*' \
            -not -path './.claude/*' \
            -not -path './.codex/*' \
            -not -path './.trellis/*' \
            -not -path './runs/*' \
            -not -path './profiles/*' \
            -not -path './log/*' \
            -not -path './logs/*' \
            -not -path './node_modules/*' \
            | sed 's|^\./||' | sort -u
    )
fi

[ -n "$FILES" ] || die "no .tin files matched"

# Only readable regular files -- a live session can delete a .tin mid-scan.
FILES=$(printf '%s\n' "$FILES" | while IFS= read -r f; do [ -r "$f" ] && printf '%s\n' "$f"; done)

printf '%s\n' "$FILES" | ONLY="$ONLY" BASELINE="$BASELINE" BASELINE_MODE="$BASELINE_MODE" \
    perl "$HERE/lint.pl"
