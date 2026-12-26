#!/usr/bin/env bash
# Usage: guard.sh
# Prints every load-time (line-start) #CLASS task_module READ or class_read {task_module} (pkg/pkg_reload.tin) in
# tasks/, one per line as
# FILE:LINE; prints "none" when there is none. A nested READ into the class being read closes the outer READ
# (tests/class_ownership.test.tin ii); task files nest with #READ (case v). Used by tests/task_module_read.test.tin.
out=$(grep -rnE '^(#CLASS[[:space:]]+\{?task_module\}?[[:space:]]+\{?READ|class_read[[:space:]]+\{task_module\})' \
    ./tasks --include='*.tin' | cut -d: -f1,2)
if [ -z "$out" ]; then
    echo none
else
    echo "$out"
fi
