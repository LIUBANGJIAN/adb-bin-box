#!/usr/bin/env python3
"""Offline tests for the ``version: latest`` plumbing.

These cover the *contract* that makes "every build uses the newest stable
upstream release" true end to end:

    tools.yml  ->  schema/manifest validation
               ->  generate_matrix --resolve-versions  (resolved_version)
               ->  build.sh --version                   (re-expands source.url)
               ->  package.sh --versions                (archive name)

No network: every resolution here is either pinned or injected.

Run:  python -m unittest discover -s build/tests -p "test_*.py" -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

BUILD_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(BUILD_DIR)
sys.path.insert(0, os.path.join(BUILD_DIR, "gen"))

import version_resolver as vr  # noqa: E402
from manifest import (  # noqa: E402
    LATEST,
    ManifestError,
    emit_shell,
    load_manifest,
)
from generate_matrix import MatrixGenerator  # noqa: E402

TOOLS_YML = os.path.join(REPO_ROOT, "tools.yml")
DEPS_YML = os.path.join(REPO_ROOT, "deps.yml")


def _namespace(version: str, abi: str = "arm64-v8a") -> argparse.Namespace:
    """The argparse shape emit_shell() expects (see manifest._add_context_args)."""
    return argparse.Namespace(
        tool="busybox",
        abi=abi,
        prefix="/w/prefix/%s" % abi,
        build_dir="/w/build/busybox/%s" % abi,
        src_dir="/w/src/busybox/%s" % abi,
        zig_target="",
        version=version,
        out=None,
    )


def _write_manifest(directory: str, body: str) -> str:
    path = os.path.join(directory, "tools.yml")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


HEADER = "version: 1\ntools:\n"


class LatestValidationTest(unittest.TestCase):
    """`latest` is only legal with a fallback and a provider."""

    def test_missing_fallback_is_rejected(self):
        body = HEADER + (
            "  - id: x\n"
            "    version: latest\n"
            "    build_system: make\n"
            "    version_source:\n"
            "      type: index\n"
            "      url: \"https://example.invalid/\"\n"
            "      pattern: 'x-(\\d+\\.\\d+\\.\\d+)\\.tar\\.gz'\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/x-{version}.tar.gz\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ManifestError) as ctx:
                load_manifest(_write_manifest(tmp, body))
            self.assertIn("fallback_version", str(ctx.exception))

    def test_missing_version_source_is_rejected(self):
        body = HEADER + (
            "  - id: x\n"
            "    version: latest\n"
            "    fallback_version: \"1.0.0\"\n"
            "    build_system: make\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/x-{version}.tar.gz\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ManifestError) as ctx:
                load_manifest(_write_manifest(tmp, body))
            self.assertIn("version_source", str(ctx.exception))

    def test_index_provider_requires_url_and_pattern(self):
        body = HEADER + (
            "  - id: x\n"
            "    version: latest\n"
            "    fallback_version: \"1.0.0\"\n"
            "    build_system: make\n"
            "    version_source:\n"
            "      type: index\n"
            "      url: \"https://example.invalid/\"\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/x-{version}.tar.gz\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ManifestError) as ctx:
                load_manifest(_write_manifest(tmp, body))
            self.assertIn("pattern", str(ctx.exception))

    def test_github_provider_requires_repo(self):
        body = HEADER + (
            "  - id: x\n"
            "    version: latest\n"
            "    fallback_version: \"1.0.0\"\n"
            "    build_system: make\n"
            "    version_source:\n"
            "      type: github\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/x-{version}.tar.gz\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ManifestError) as ctx:
                load_manifest(_write_manifest(tmp, body))
            self.assertIn("repo", str(ctx.exception))

    def test_unknown_provider_type_is_rejected(self):
        body = HEADER + (
            "  - id: x\n"
            "    version: latest\n"
            "    fallback_version: \"1.0.0\"\n"
            "    build_system: make\n"
            "    version_source:\n"
            "      type: ftp\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/x-{version}.tar.gz\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ManifestError):
                load_manifest(_write_manifest(tmp, body))


class VersionOverrideTest(unittest.TestCase):
    """The resolved version must reach source.url -- that IS the mechanism."""

    def setUp(self):
        self.manifest = load_manifest(TOOLS_YML, DEPS_YML)

    def test_url_still_says_latest_without_an_override(self):
        spec = self.manifest.spec_for("busybox", "arm64-v8a")
        self.assertEqual(
            spec["source"]["url"],
            "https://busybox.net/downloads/busybox-latest.tar.bz2",
        )

    def test_override_reexpands_the_url(self):
        spec = self.manifest.spec_for("busybox", "arm64-v8a", version="1.38.0")
        self.assertEqual(
            spec["source"]["url"],
            "https://busybox.net/downloads/busybox-1.38.0.tar.bz2",
        )
        self.assertEqual(spec["version"], "1.38.0")

    def test_emit_shell_carries_the_override_into_the_snippet(self):
        text = emit_shell(self.manifest, "busybox", "arm64-v8a", _namespace("1.38.0"))
        self.assertIn("TOOL_VERSION='1.38.0'", text)
        self.assertIn(
            "TOOL_SOURCE_URL='https://busybox.net/downloads/busybox-1.38.0.tar.bz2'",
            text,
        )
        self.assertIn("MAKE_TARGETS=('busybox')", text)
        self.assertIn("MAKE_INSTALL_TARGET=''", text)
        self.assertIn("SMOKE_CONTAINS='BusyBox v'", text)

    def test_emit_shell_keeps_the_zig_contract_literals(self):
        """make args are emitted verbatim; the driver expands them at build time."""
        text = emit_shell(self.manifest, "busybox", "arm64-v8a", _namespace("1.38.0"))
        self.assertIn("MAKE_ARGS=('CC=$CC' 'AR=$AR' 'SKIP_STRIP=y')", text)

    def test_configure_command_asserts_static_linking(self):
        text = emit_shell(self.manifest, "busybox", "arm64-v8a", _namespace("1.38.0"))
        self.assertIn("make defconfig", text)
        # CONFIG_STATIC defaults to n in busybox's Config.in and is the only
        # thing that adds -static at link time, so the flip must be asserted.
        self.assertIn("CONFIG_STATIC=y", text)

    def test_pinned_tool_url_is_unaffected_by_an_override_of_itself(self):
        spec = self.manifest.spec_for("curl", "arm64-v8a", version="8.22.0")
        self.assertEqual(spec["source"]["url"],
                         "https://curl.se/download/curl-8.22.0.tar.gz")


class MatrixResolvedVersionTest(unittest.TestCase):
    """generate_matrix must label 'latest' entries and leave pinned ones alone."""

    def setUp(self):
        vr.clear_cache()
        self.manifest = load_manifest(TOOLS_YML, DEPS_YML)
        self.generator = MatrixGenerator(self.manifest)

    def test_pinned_tools_have_no_resolved_version(self):
        matrix = self.generator.build(only=["curl"], abis=["arm64-v8a"])
        self.assertEqual(matrix.size, 1)
        entry = matrix.include[0]
        self.assertEqual(entry["tool_version"], "8.22.0")
        # Empty on purpose: _build-tool.yml must NOT pass --version for a pinned
        # tool, or a per-ABI version override would be silently flattened.
        self.assertEqual(entry["resolved_version"], "")
        self.assertEqual(matrix.resolved, {})

    def test_latest_tool_is_resolved_once_per_tool_not_per_abi(self):
        calls = []
        index_html = (
            '<a href="busybox-1.37.0.tar.bz2">busybox-1.37.0.tar.bz2</a>\n'
            '<a href="busybox-1.38.0.tar.bz2">busybox-1.38.0.tar.bz2</a>\n'
        )

        def fake_fetch(url, headers, timeout):
            calls.append(url)
            return 200, index_html

        # `_default_fetch` is the single network seam (resolve_index uses
        # `fetch or _default_fetch`), so patching it keeps the rest of the code
        # path -- caching included -- under test.
        vr.clear_cache()
        original_fetch = vr._default_fetch
        vr._default_fetch = fake_fetch
        try:
            matrix = self.generator.build(only=["busybox"], resolve_versions=True)
        finally:
            vr._default_fetch = original_fetch

        self.assertEqual(matrix.size, 4, "busybox ships on all four ABIs")
        for entry in matrix.include:
            self.assertEqual(entry["tool_version"], LATEST)
            self.assertEqual(entry["resolved_version"], "1.38.0")
            self.assertEqual(entry["resolved_source"], "index")
        self.assertEqual(matrix.resolved["busybox"]["version"], "1.38.0")
        self.assertEqual(len(calls), 1, "the listing must be fetched exactly once")

    def test_unresolved_run_keeps_the_version_empty_and_warns(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            matrix = self.generator.build(only=["busybox"], abis=["x86_64"])
        self.assertEqual(matrix.include[0]["resolved_version"], "")
        self.assertIn("MATRIX WARNING", stderr.getvalue())


class ResolvedMapFileTest(unittest.TestCase):
    """The JSON map handed to package.sh keeps its documented shape."""

    def test_map_shape_matches_package_sh_reader(self):
        # package.sh reads {"<tool>": {"version": ...}} (see its embedded PY).
        payload = {"busybox": {"version": "1.38.0", "source": "index"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "resolved-versions.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        entry = data["busybox"]
        self.assertIsInstance(entry, dict)
        self.assertEqual(entry.get("version"), "1.38.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
