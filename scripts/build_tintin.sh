#!/usr/bin/env bash

# Build the patched tt++ from the vendored source (third_party/tintin/).
# Usage: build_tintin.sh [--asan] <prefix>
#   Installs <prefix>/bin/tt++ and <prefix>/.build-id. Offline: the upstream tarball is
#   checked against its pinned sha256, then patches/*.patch are applied in name order.
#   A prefix whose .build-id matches (tarball + patches + this script + flags) is left as is.
#   Never executes tt++ (AGENTS.md); the build is identified by its embedded marker strings: every
#   patch adds one ("TTV3-PATCH <name> <n>") and the binary must contain each of them.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_DIR="$BASE_DIR/third_party/tintin"
TARBALL="$SRC_DIR/tintin-2.02.61.tar.gz"
TARBALL_SHA256="aa85517d04ea4129171aa093876729c9ce7dfa4fc894f890bc96283c7b3d0e24"
TOP_DIR="tintin-2.02.61"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >&2
}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$@" | awk '{print $1}'
    else
        shasum -a 256 "$@" | awk '{print $1}'
    fi
}

ASAN=0
if [ "${1:-}" = "--asan" ]; then
    ASAN=1
    shift
fi
if [ "$#" -ne 1 ]; then
    echo "usage: $0 [--asan] <prefix>" >&2
    exit 2
fi
PREFIX="$1"
case "$PREFIX" in
    /*) ;;
    *) PREFIX="$PWD/$PREFIX" ;;
esac

actual="$(sha256 "$TARBALL")"
if [ "$actual" != "$TARBALL_SHA256" ]; then
    log "Error: $TARBALL sha256 $actual, expected $TARBALL_SHA256"
    exit 1
fi

shopt -s nullglob
PATCHES=("$SRC_DIR"/patches/*.patch)
shopt -u nullglob

BUILD_ID="$( {
    echo "$TARBALL_SHA256 asan=$ASAN"
    sha256 "${BASH_SOURCE[0]}"
    for p in "${PATCHES[@]+"${PATCHES[@]}"}"; do
        sha256 "$p"
    done
} | sha256 /dev/stdin)"

if [ -x "$PREFIX/bin/tt++" ] && [ "$(cat "$PREFIX/.build-id" 2>/dev/null)" = "$BUILD_ID" ]; then
    echo "$PREFIX/bin/tt++"
    exit 0
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/build_tintin.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

tar -xzf "$TARBALL" -C "$WORK"
for p in "${PATCHES[@]+"${PATCHES[@]}"}"; do
    log "patch $(basename "$p")"
    patch -d "$WORK/$TOP_DIR" -p1 --quiet < "$p"
done

CPPFLAGS="${CPPFLAGS:-}"
LDFLAGS="${LDFLAGS:-}"
CFLAGS="${CFLAGS:--O2}"
TTV3_SQLITE_LIBS="${TTV3_SQLITE_LIBS:--lsqlite3}"
if [ "$(uname -s)" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    BREW="$(brew --prefix)"
    CPPFLAGS="-I$BREW/include $CPPFLAGS"
    LDFLAGS="-L$BREW/lib $LDFLAGS"
fi
CPPFLAGS="-DTTV3_HAVE_SQLITE3 $CPPFLAGS"
if [ "$ASAN" -eq 1 ]; then
    CFLAGS="-O1 -g -fno-omit-frame-pointer -fsanitize=address"
    LDFLAGS="-fsanitize=address $LDFLAGS"
fi

log "configure + make in $WORK"
(
    cd "$WORK/$TOP_DIR/src"
    CPPFLAGS="$CPPFLAGS" LDFLAGS="$LDFLAGS" CFLAGS="$CFLAGS" ./configure >"$WORK/configure.log" 2>&1 \
        || { tail -30 "$WORK/configure.log" >&2; exit 1; }
    # src/Makefile.in does `CFLAGS += ...` and ignores CPPFLAGS: hand both in through the env.
    # Pass TTV3_SQLITE_LIBS via LIBSOCKS (trailing after $(OFILES) $(LIBS)) with -lpthread -ldl -lm
    # so both static libsqlite3.a archives and shared -lsqlite3 resolve cleanly under GNU ld and macOS ld.
    CFLAGS="$CFLAGS $CPPFLAGS" LIBSOCKS="$TTV3_SQLITE_LIBS -lpthread -ldl -lm" \
        make -j"$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)" >"$WORK/make.log" 2>&1 \
        || { tail -30 "$WORK/make.log" >&2; exit 1; }
)

BIN="$WORK/$TOP_DIR/src/tt++"
# Only the markers a patch adds count: on its added lines ('+', not the '+++' file header). Its commit message and
# context lines may quote another patch's marker (0005's context shows 0004's), which must not stand in for its own.
for p in "${PATCHES[@]+"${PATCHES[@]}"}"; do
    markers="$(grep -E '^\+([^+]|$)' "$p" | grep -o 'TTV3-PATCH [a-z-]* [0-9]*' || true)"
    if [ -z "$markers" ]; then
        log "Error: $(basename "$p") adds no 'TTV3-PATCH <name> <n>' marker"
        exit 1
    fi
    while IFS= read -r marker; do
        if ! grep -aq "$marker" "$BIN"; then
            log "Error: built binary lacks the patch marker '$marker' ($(basename "$p"))"
            exit 1
        fi
    done <<<"$markers"
done

mkdir -p "$PREFIX/bin"
cp "$BIN" "$PREFIX/bin/.tt++.$$"
mv -f "$PREFIX/bin/.tt++.$$" "$PREFIX/bin/tt++"
echo "$BUILD_ID" > "$PREFIX/.build-id"
log "installed $PREFIX/bin/tt++ (build $BUILD_ID, asan=$ASAN)"
echo "$PREFIX/bin/tt++"
