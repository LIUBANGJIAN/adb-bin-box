#!/usr/bin/env bash
# test_make_args.sh — offline unit test for build/systems/make.sh.
#
# Guards one specific contract: a tools.yml `make.args` entry may reference the
# Zig-contract variables ($CC, $AR, ...), and the driver must substitute them
# with the real values before handing the args to make.
#
# Why it matters: busybox's Makefile assigns `CC = $(CROSS_COMPILE)gcc`
# unconditionally, so the only way to build it with zig is `make CC=<zig cc ...>`
# on the command line. manifest.py emits MAKE_ARGS single-quoted, so without
# this expansion make would receive the literal string "$CC" and every compile
# would fail with a confusing error.
#
# Run:  bash build/tests/test_make_args.sh

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
DRIVER="$REPO_ROOT/build/systems/make.sh"

[ -f "$DRIVER" ] || { echo "missing driver: $DRIVER" >&2; exit 1; }

# shellcheck source=/dev/null
. "$DRIVER"

# The real values setup_zig_env would have exported by the time the driver runs.
CC="/opt/zig/zig cc -target aarch64-linux-musl"
CXX="/opt/zig/zig c++ -target aarch64-linux-musl"
AR="/usr/bin/llvm-ar"
RANLIB="/usr/bin/llvm-ranlib"
STRIP="/usr/bin/llvm-strip"
NM="/usr/bin/llvm-nm"
CFLAGS="-O2 -fPIC"
CXXFLAGS="-O2 -fPIC"
LDFLAGS="-static -L/w/prefix/arm64-v8a/lib"
CPPFLAGS="-I/w/prefix/arm64-v8a/include"
PREFIX="/w/prefix/arm64-v8a"
SRC_DIR="/w/src/busybox/arm64-v8a"
BUILD_DIR="/w/src/busybox/arm64-v8a"
ZIG_TARGET="aarch64-linux-musl"
ABI="arm64-v8a"
JOBS=4

fail=0
case_no=0

# check <label> <expected-joined-by-|> <arg>...
check() {
  local label="$1" expected="$2"
  shift 2
  case_no=$((case_no + 1))
  local -a got=()
  expand_make_args got "$@"
  local actual
  actual="$(printf '%s|' "${got[@]+"${got[@]}"}")"
  actual="${actual%|}"
  if [ "$actual" = "$expected" ]; then
    printf 'ok   %s\n' "$label"
  else
    printf 'FAIL %s\n      expected: %s\n      actual  : %s\n' \
      "$label" "$expected" "$actual" >&2
    fail=1
  fi
}

# --- the case that makes busybox buildable at all ---------------------------
check "bare \$CC form" \
  "CC=$CC|AR=$AR|SKIP_STRIP=y" \
  'CC=$CC' 'AR=$AR' 'SKIP_STRIP=y'

# --- ${VAR} form must work too ----------------------------------------------
check "braced \${VAR} form" \
  "V=$ZIG_TARGET|CFLAGS=$CFLAGS" \
  'V=${ZIG_TARGET}' 'CFLAGS=${CFLAGS}'

# --- a value containing spaces stays ONE argv element -----------------------
check "spaces survive as a single arg" \
  "CC=$CC" \
  'CC=$CC'
case_no=$((case_no + 1))
spaced=()
expand_make_args spaced 'CC=$CC'
if [ "${#spaced[@]}" -eq 1 ]; then
  printf 'ok   spaced value is not word-split\n'
else
  printf 'FAIL spaced value was word-split into %d args\n' "${#spaced[@]}" >&2
  fail=1
fi

# --- every documented variable ----------------------------------------------
check "full whitelist" \
  "a=$CC|b=$CXX|c=$AR|d=$RANLIB|e=$STRIP|f=$NM|g=$CFLAGS|h=$CXXFLAGS|i=$LDFLAGS|j=$CPPFLAGS|k=$PREFIX|l=$SRC_DIR|m=$BUILD_DIR|n=$ZIG_TARGET|o=$ABI|p=$JOBS" \
  'a=$CC' 'b=$CXX' 'c=$AR' 'd=$RANLIB' 'e=$STRIP' 'f=$NM' \
  'g=$CFLAGS' 'h=$CXXFLAGS' 'i=$LDFLAGS' 'j=$CPPFLAGS' \
  'k=$PREFIX' 'l=$SRC_DIR' 'm=$BUILD_DIR' 'n=$ZIG_TARGET' 'o=$ABI' 'p=$JOBS'

# --- existing entries (stress-ng / nethogs / horst) must be untouched -------
check "literal args unchanged" \
  "STATIC=1|NCURSES_LIBS=-lncursesw|VERSION=0.8.7|PCAP=0|WEXT=1|DEBUG=0" \
  'STATIC=1' 'NCURSES_LIBS=-lncursesw' 'VERSION=0.8.7' 'PCAP=0' 'WEXT=1' 'DEBUG=0'

# --- unknown variables are left alone (and never expanded to empty) ---------
check "unknown var kept verbatim" \
  'UNK=$NOPE|MIXED=pre-$NOPE-post' \
  'UNK=$NOPE' 'MIXED=pre-$NOPE-post'

# --- boundary rule: a shorter name must not eat a longer one ----------------
# (This is the regression that made `CXXFLAGS` expand as "<cxx value>FLAGS".)
check "longer whitelist name not eaten by its own prefix" \
  "X=$CXXFLAGS" \
  'X=$CXXFLAGS'
check "non-whitelisted longer name kept verbatim" \
  'Y=$CCACHE' \
  'Y=$CCACHE'
check "token delimited by punctuation still expands" \
  "Z=pre-$CC.POST" \
  'Z=pre-$CC.POST'

# --- empty entries are dropped (they would become a bare "" argv to make) ---
check "empty arg dropped" \
  'A=1|B=2' \
  'A=1' '' 'B=2'

# --- nothing to do ----------------------------------------------------------
check "no args -> no args" \
  '' 

printf '\n%s: %d case(s)\n' "$(basename "$0")" "$case_no"
if [ "$fail" -ne 0 ]; then
  echo "FAILED" >&2
  exit 1
fi
echo "PASSED"
