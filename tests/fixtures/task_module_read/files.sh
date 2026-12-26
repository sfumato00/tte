#!/usr/bin/env bash
# Usage: files.sh
# Prints every .tin file under tasks/, sorted, one per line. Used by tests/task_module_read.test.tin.
find ./tasks -name '*.tin' | LC_ALL=C sort
