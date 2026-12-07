#!/usr/bin/env bash
# test_package_versions.sh — offline test for `package.sh --versions`.
#
# Contract under test: a `version: latest` tool must be labelled with the
# version that was ACTUALLY BUILT (the map produced once by
# `generate_matrix.py --resolve-versions`), and packaging must FAIL LOUDLY
# rather than ever write "latest" into an archive name.
#
# Linux only: package.sh uses `find -printf` and asserts the POSIX execute bit
# inside the archive, neither of which is meaningful on Windows/Git-Bash.
#
# Run:  bash build/tests/test_package_versions.sh

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
PKG="$REPO_ROOT/build/package/package.sh"

if [ "$(uname -s)" != "Linux" ]; then
  echo "SKIP: package.sh's full path (find -printf / tar exec bit) needs Linux ($(uname -s))"
  exit 0
fi

fail=0
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# --- a fake dist/: one busybox (latest) + one pinned tool -------------------
mkdir -p "$tmp/dist/busybox/arm64-v8a" "$tmp/dist/busybox/x86_64" \
         "$tmp/dist/curl/arm64-v8a"
for abi in arm64-v8a x86_64; do
  printf '#!/bin/sh\necho "BusyBox v9.9.9"\n' > "$tmp/dist/busybox/$abi/busybox"
  chmod +x "$tmp/dist/busybox/$abi/busybox"
done
printf '#!/bin/sh\necho "curl 8.22.0"\n' > "$tmp/dist/curl/arm64-v8a/curl"
chmod +x "$tmp/dist/curl/arm64-v8a/curl"

cat > "$tmp/resolved-versions.json" <<'JSON'
{
  "busybox": {
    "source": "index",
    "version": "9.9.9"
  }
}
JSON

# --- 1) with the map: the REAL version must be in the name ------------------
"${PYTHON:-python3}" -c "import yaml" 2>/dev/null || {
  echo "SKIP: pyyaml not installed"; exit 0; }

bash "$PKG" --dist "$tmp/dist" --out "$tmp/out" --version 1.0.0 \
     --versions "$tmp/resolved-versions.json" --clean >"$tmp/log" 2>&1 || {
  echo "FAIL: packaging with --versions exited non-zero"; cat "$tmp/log" >&2; exit 1; }

expect_file() {
  if [ -f "$1" ]; then
    echo "ok   $(basename "$1")"
  else
    echo "FAIL missing: $1" >&2
    fail=1
  fi
}
expect_file "$tmp/out/busybox-9.9.9-android.tar.gz"
expect_file "$tmp/out/curl-8.22.0-android.tar.gz"

if grep -q '"version": "9.9.9"' "$tmp/out/manifest.json"; then
  echo "ok   manifest.json reports 9.9.9 for busybox"
else
  echo "FAIL manifest.json does not carry the resolved version" >&2
  cat "$tmp/out/manifest.json" >&2
  fail=1
fi

if grep -q '"version": "latest"' "$tmp/out/manifest.json"; then
  echo "FAIL manifest.json still says 'latest'" >&2
  fail=1
else
  echo "ok   manifest.json contains no 'latest'"
fi

if grep -q "version : 9.9.9" \
     <(tar -xzOf "$tmp/out/busybox-9.9.9-android.tar.gz" ./README.txt); then
  echo "ok   README.txt inside the archive reports 9.9.9"
else
  echo "FAIL archive README.txt does not report the resolved version" >&2
  fail=1
fi

# --- 2) without the map: it must refuse, and must not invent a name --------
if bash "$PKG" --dist "$tmp/dist" --out "$tmp/out2" --version 1.0.0 \
       >"$tmp/log2" 2>&1; then
  echo "FAIL: packaging without --versions succeeded (it must fail)" >&2
  fail=1
elif grep -q "declares version: latest but no resolved version was supplied" "$tmp/log2"; then
  echo "ok   missing --versions fails with the documented message"
else
  echo "FAIL: failed, but without the expected diagnostic" >&2
  cat "$tmp/log2" >&2
  fail=1
fi

if compgen -G "$tmp/out2/*latest*" >/dev/null; then
  echo "FAIL: an archive named after 'latest' was produced" >&2
  fail=1
else
  echo "ok   no 'latest' archive was produced"
fi

printf '\n%s done\n' "$(basename "$0")"
if [ "$fail" -ne 0 ]; then
  echo "FAILED" >&2
  exit 1
fi
echo "PASSED"
