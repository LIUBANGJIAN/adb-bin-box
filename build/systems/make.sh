#!/usr/bin/env bash
# make.sh — driver for plain-Makefile packages (stress-ng) and for packages with
# a bespoke, non-autotools `configure` script (zlib).
#
# Behaviour:
#   * if CONFIGURE_COMMAND is set, it is executed first (e.g. zlib's ./configure);
#   * `make` runs MAKE_TARGETS with MAKE_ARGS;
#   * if MAKE_INSTALL_TARGET is empty the install step is skipped — the artifact
#     is then resolved straight out of the build dir (stress-ng).
#
# Requirements: PREFIX, SRC_DIR, BUILD_DIR, JOBS, CONFIGURE_COMMAND,
#               MAKE_TARGETS[], MAKE_ARGS[], MAKE_INSTALL_TARGET, MAKE_INSTALL_VARS[]

set -euo pipefail

driver_artifact_search_dir() { printf '%s' "$BUILD_DIR"; }

# --------------------------------------------------------------------------- #
# Manifest make args may reference the Zig contract                           #
# --------------------------------------------------------------------------- #
# manifest.py emits MAKE_ARGS single-quoted, so a tools.yml entry that writes
# `CC=$CC` arrives here as the four literal characters "$CC" and GNU make would
# end up trying to execute a program called "$CC".  Some upstream Makefiles
# assign the compiler *unconditionally* (busybox: `CC = $(CROSS_COMPILE)gcc`),
# which cannot be redirected from the environment at all — only from the make
# command line — so the expansion has to happen here, where the real value of
# $CC is known (it is set by setup_zig_env, i.e. after manifest.py ran).
#
# This is deliberately a whitelist of the Zig-contract variables plus pure
# parameter substitution: NO eval, so nothing a manifest can say turns into
# arbitrary code here.  Args that contain no '$' (STATIC=1, PCAP=0, ...) pass
# through untouched, and `$` followed by a name that is not in the whitelist is
# left alone -- exactly as before this helper existed.
_TOOLCHAIN_VARS=(
  CC CXX AR RANLIB STRIP NM
  CFLAGS CXXFLAGS LDFLAGS CPPFLAGS
  PREFIX SRC_DIR BUILD_DIR ZIG_TARGET ABI JOBS
)

# replace_bare_token <string> <name> <value>
#
# Replaces `$NAME` only where the name really ends there.  A plain
# `${s/"$NAME"/"$value"}` is WRONG for this job: `$CXX` is a prefix of
# `$CXXFLAGS`, and `$CC` is a prefix of `$CCACHE`, so the naive substitution
# would emit "…clang…FLAGS" (measured).  Requiring a non-identifier character
# after the name makes the result independent of the order the whitelist is
# walked in, which is the only way this stays correct as the list grows.
replace_bare_token() {
  local s="$1" name="$2" value="$3"
  local token="\$$name" out="" head rest
  while [[ "$s" == *"$token"* ]]; do
    head="${s%%"$token"*}"        # everything before the first $NAME
    rest="${s#*"$token"}"         # everything after it
    out+="$head"
    if [[ "$rest" =~ ^[A-Za-z0-9_] ]]; then
      out+="$token"               # part of a longer name -> leave verbatim
    else
      out+="$value"
    fi
    s="$rest"                     # each pass strictly shortens $s: terminates
  done
  printf '%s' "$out$s"
}

expand_make_args() {
  # expand_make_args <dest-array-name> [<arg> ...]
  local -n _expanded="$1"; shift
  _expanded=()
  local arg var needle
  for arg in "$@"; do
    [ -n "$arg" ] || continue
    if [ "${arg#*\$}" != "$arg" ]; then
      for var in "${_TOOLCHAIN_VARS[@]}"; do
        # Braced form first: ${CXX} is self-delimited, so it needs no boundary
        # rule and cannot be confused with ${CXXFLAGS}.
        needle="\${$var}"
        arg="${arg/"$needle"/"${!var-}"}"
        arg="$(replace_bare_token "$arg" "$var" "${!var-}")"
      done
    fi
    _expanded+=("$arg")
  done
}

driver_configure() {
  cd "$BUILD_DIR"
  if [ -n "${CONFIGURE_COMMAND:-}" ]; then
    log "configure: $CONFIGURE_COMMAND"
    bash -c "$CONFIGURE_COMMAND"
  else
    log "no configure step for make-based package"
  fi
}

driver_build() {
  cd "$BUILD_DIR"
  local -a args=()
  expand_make_args args ${MAKE_ARGS[@]+"${MAKE_ARGS[@]}"}
  log "make targets=[${MAKE_TARGETS[*]:-all}] jobs=$JOBS"
  make -j"$JOBS" \
    ${args[@]+"${args[@]}"} \
    ${MAKE_TARGETS[@]+"${MAKE_TARGETS[@]}"}
}

driver_install() {
  cd "$BUILD_DIR"
  if [ -z "${MAKE_INSTALL_TARGET:-}" ]; then
    log "no install target; artifact will be resolved from the build dir"
    return 0
  fi
  local -a args=() vars=()
  expand_make_args args ${MAKE_ARGS[@]+"${MAKE_ARGS[@]}"}
  expand_make_args vars ${MAKE_INSTALL_VARS[@]+"${MAKE_INSTALL_VARS[@]}"}
  log "make $MAKE_INSTALL_TARGET -> prefix=$PREFIX"
  make \
    ${args[@]+"${args[@]}"} \
    ${vars[@]+"${vars[@]}"} \
    "$MAKE_INSTALL_TARGET"
}
