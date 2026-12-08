#!/usr/bin/env python3
"""Offline unit tests for build/gen/version_resolver.py.

Everything here runs WITHOUT touching the network: the resolver only ever
reaches out through its injectable ``fetch`` callable, so each test supplies its
own canned transport (including transport failures).

Run:  python -m unittest discover -s build/tests -p "test_*.py" -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gen"))

import version_resolver as vr  # noqa: E402

# The resolver sleeps between retries.  Failures are deliberately exercised
# below, so without this the suite would spend seconds doing nothing.
# RetryTest installs its own recorder where the delays themselves are asserted.
vr._SLEEP = lambda _seconds: None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# A directory listing shaped like https://busybox.net/downloads/ — it must
# yield the newest STABLE release and nothing else.
INDEX_HTML = """
<html><body><pre>
<a href="busybox-1.35.0.tar.bz2">busybox-1.35.0.tar.bz2</a>
<a href="busybox-1.36.0.tar.bz2">busybox-1.36.0.tar.bz2</a>
<a href="busybox-1.36.1.tar.bz2">busybox-1.36.1.tar.bz2</a>
<a href="busybox-1.37.0.tar.bz2">busybox-1.37.0.tar.bz2</a>
<a href="busybox-1.38.0.tar.bz2">busybox-1.38.0.tar.bz2</a>
<a href="busybox-1.39.0-pre1.tar.bz2">busybox-1.39.0-pre1.tar.bz2</a>
<a href="busybox-1.39.0-rc2.tar.bz2">busybox-1.39.0-rc2.tar.bz2</a>
<a href="busybox-1.38.0.tar.gz">busybox-1.38.0.tar.gz</a>
<a href="busybox-1.38.0.tar.sign">busybox-1.38.0.tar.sign</a>
</pre></body></html>
"""

BUSYBOX_PATTERN = r"busybox-(\d+\.\d+\.\d+)\.tar\.bz2"


def make_fetch(routes, calls=None):
    """Build a fake ``fetch`` from a {url: (status, body)} map.

    ``routes`` may map a URL to an exception instance to simulate a raising
    transport.  Unknown URLs are a 404, i.e. "not there", never a silent 200.
    """

    def fetch(url, headers, timeout):
        if calls is not None:
            calls.append(url)
        result = routes.get(url, (404, ""))
        if isinstance(result, Exception):
            raise result
        return result

    return fetch


def latest_spec(**overrides):
    """A normalised-style spec for a ``version: latest`` tool."""
    spec = {
        "id": "busybox",
        "version": vr.LATEST,
        "fallback_version": "1.38.0",
        "repo": "mirror/busybox",
        "version_source": {
            "type": "index",
            "url": "https://busybox.net/downloads/",
            "pattern": BUSYBOX_PATTERN,
        },
    }
    spec.update(overrides)
    return spec


class VersionHelperTest(unittest.TestCase):
    def test_version_key_orders_numerically_not_lexically(self):
        self.assertLess(vr.version_key("1.9"), vr.version_key("1.10"))
        self.assertLess(vr.version_key("1.37.2"), vr.version_key("1.38.0"))
        self.assertEqual(vr.version_key("1.38.0"), (1, 38, 0))
        self.assertEqual(vr.version_key("nonsense"), ())

    def test_is_prerelease(self):
        for text in ("1.39.0-pre1", "1.39.0-rc2", "1.39.0-beta", "1.40.0-alpha1",
                     "2.0.0-dev3"):
            self.assertTrue(vr.is_prerelease(text), text)
        for text in ("1.38.0", "v1.38.0", "2024.86", "8.22.0"):
            self.assertFalse(vr.is_prerelease(text), text)

    def test_normalize_and_clean_version(self):
        self.assertEqual(vr.normalize_version("curl-8_22_0"), "8.22.0")
        self.assertEqual(vr.normalize_version("v7.2"), "7.2")
        self.assertEqual(vr.clean_version("8.22.0"), "8.22.0")
        self.assertEqual(vr.clean_version("v1.38.0"), "1.38.0")
        # A release *name* that is more than a version is not a version.
        self.assertIsNone(vr.clean_version("Release 8.22.0 - fixes"))
        self.assertEqual(
            vr.normalize_version("Release 8.22.0 - fixes"), "8.22.0"
        )

    def test_pick_highest_ignores_non_versions(self):
        self.assertEqual(
            vr.pick_highest(["1.9", "1.10", "", None, "not-a-version"]), "1.10"
        )
        self.assertIsNone(vr.pick_highest([]))


class IndexProviderTest(unittest.TestCase):
    def test_directory_listing_picks_newest_stable(self):
        versions = vr._index_versions(INDEX_HTML, BUSYBOX_PATTERN)
        # Each release appears twice in a real listing (href + link text), so
        # the capture is a multiset; only the top pick matters.
        self.assertEqual(
            set(versions),
            {"1.35.0", "1.36.0", "1.36.1", "1.37.0", "1.38.0"},
        )
        # The anchored pattern is what keeps -pre/-rc out; assert it explicitly.
        self.assertNotIn("1.39.0-pre1", versions)
        self.assertNotIn("1.39.0-rc2", versions)
        self.assertEqual(vr.pick_highest(versions), "1.38.0")

    def test_resolve_index_success(self):
        calls = []
        resolved = vr.resolve_index(
            "https://busybox.net/downloads/",
            BUSYBOX_PATTERN,
            fetch=make_fetch(
                {"https://busybox.net/downloads/": (200, INDEX_HTML)}, calls
            ),
        )
        self.assertEqual(resolved.version, "1.38.0")
        self.assertEqual(resolved.source, vr.SOURCE_INDEX)
        self.assertEqual(calls, ["https://busybox.net/downloads/"])

    def test_resolve_index_http_error(self):
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_index(
                "https://busybox.net/downloads/",
                BUSYBOX_PATTERN,
                fetch=make_fetch({"https://busybox.net/downloads/": (404, "")}),
            )

    def test_resolve_index_transport_failure(self):
        for status in (0, 502, 403):
            with self.assertRaises(vr.ResolutionError):
                vr.resolve_index(
                    "https://busybox.net/downloads/",
                    BUSYBOX_PATTERN,
                    fetch=make_fetch(
                        {"https://busybox.net/downloads/": (status, "")}
                    ),
                )

    def test_resolve_index_raising_transport_is_not_an_exception_leak(self):
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_index(
                "https://busybox.net/downloads/",
                BUSYBOX_PATTERN,
                fetch=make_fetch(
                    {"https://busybox.net/downloads/": RuntimeError("boom")}
                ),
            )

    def test_resolve_index_page_without_matches(self):
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_index(
                "https://busybox.net/downloads/",
                BUSYBOX_PATTERN,
                fetch=make_fetch(
                    {"https://busybox.net/downloads/": (200, "<html>empty</html>")}
                ),
            )

    def test_bad_pattern_is_reported(self):
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_index(
                "https://busybox.net/downloads/",
                "busybox-(unclosed",
                fetch=make_fetch(
                    {"https://busybox.net/downloads/": (200, INDEX_HTML)}
                ),
            )


class RetryTest(unittest.TestCase):
    """A single blip must not demote a `latest` tool to its fallback.

    Regression guard for run 47958645679, where the index lookup answered
    ``HTTP 0`` on the first (and only) attempt from a GitHub runner while the
    same URL was 200 three out of three elsewhere.  The build still produced
    1.38.0 via `fallback_version`, but only by luck: the fallback happened to
    equal the current release, so a stale fallback would have shipped an old
    binary with no visible symptom beyond a warning.
    """

    URL_INDEX = "https://busybox.net/downloads/"

    def setUp(self):
        self._real_sleep = vr._SLEEP
        vr._SLEEP = lambda _seconds: None

    def tearDown(self):
        vr._SLEEP = self._real_sleep

    @staticmethod
    def flaky_fetch(sequence, calls=None):
        """Answer with ``sequence[i]`` per call, repeating the last entry."""
        state = {"i": 0}

        def fetch(url, headers, timeout):
            if calls is not None:
                calls.append(url)
            item = sequence[min(state["i"], len(sequence) - 1)]
            state["i"] += 1
            if isinstance(item, Exception):
                raise item
            return item

        return fetch

    def test_transport_blip_is_retried_then_resolved(self):
        calls = []
        delays = []
        vr._SLEEP = delays.append
        resolved = vr.resolve_index(
            self.URL_INDEX,
            BUSYBOX_PATTERN,
            fetch=self.flaky_fetch([(0, ""), (0, ""), (200, INDEX_HTML)], calls),
        )
        self.assertEqual(resolved.version, "1.38.0")
        self.assertEqual(resolved.source, vr.SOURCE_INDEX)
        self.assertEqual(len(calls), 3, "all three attempts must be used")
        self.assertEqual(delays, [1.0, 3.0], "backoff between attempts")

    def test_raising_transport_is_retried(self):
        resolved = vr.resolve_index(
            self.URL_INDEX,
            BUSYBOX_PATTERN,
            fetch=self.flaky_fetch(
                [RuntimeError("tls handshake"), (200, INDEX_HTML)]
            ),
        )
        self.assertEqual(resolved.version, "1.38.0")

    def test_server_error_is_retried(self):
        resolved = vr.resolve_index(
            self.URL_INDEX,
            BUSYBOX_PATTERN,
            fetch=self.flaky_fetch([(503, ""), (200, INDEX_HTML)]),
        )
        self.assertEqual(resolved.version, "1.38.0")

    def test_404_is_never_retried(self):
        calls = []
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_index(
                self.URL_INDEX,
                BUSYBOX_PATTERN,
                fetch=self.flaky_fetch([(404, ""), (200, INDEX_HTML)], calls),
            )
        self.assertEqual(len(calls), 1, "a wrong URL must fail fast, not burn 4s")

    def test_exhausted_retries_report_the_attempt_count(self):
        calls = []
        with self.assertRaises(vr.ResolutionError) as ctx:
            vr.resolve_index(
                self.URL_INDEX,
                BUSYBOX_PATTERN,
                fetch=self.flaky_fetch([(0, "")], calls),
            )
        self.assertEqual(len(calls), vr.RETRY_ATTEMPTS)
        self.assertIn("after 3 attempt(s)", str(ctx.exception))

    def test_github_release_lookup_is_retried(self):
        body = json.dumps({"name": "8.22.0", "tag_name": "curl-8_22_0"})
        calls = []
        resolved = vr.resolve_github(
            "curl/curl",
            fetch=self.flaky_fetch([(0, ""), (200, body)], calls),
        )
        self.assertEqual(resolved.source, vr.SOURCE_GITHUB_RELEASE)
        self.assertEqual(len(calls), 2, "retried once, never reached /tags")


class GithubProviderTest(unittest.TestCase):
    URL_RELEASE = "https://api.github.com/repos/curl/curl/releases/latest"
    URL_TAGS = "https://api.github.com/repos/curl/curl/tags?per_page=100"

    def test_release_latest_wins(self):
        body = json.dumps({"name": "8.22.0", "tag_name": "curl-8_22_0"})
        resolved = vr.resolve_github(
            "curl/curl", fetch=make_fetch({self.URL_RELEASE: (200, body)})
        )
        self.assertEqual(resolved.version, "8.22.0")
        self.assertEqual(resolved.source, vr.SOURCE_GITHUB_RELEASE)

    def test_release_name_with_prose_falls_back_to_tag(self):
        body = json.dumps({"name": "Release 8.22.0 - fixes", "tag_name": "curl-8_22_0"})
        resolved = vr.resolve_github(
            "curl/curl", fetch=make_fetch({self.URL_RELEASE: (200, body)})
        )
        self.assertEqual(resolved.version, "8.22.0")

    def test_tags_fallback_skips_prereleases(self):
        tags = json.dumps([
            {"name": "7.9.0"},
            {"name": "1.40.0-pre1"},
            {"name": "7.10.0"},
        ])
        resolved = vr.resolve_github(
            "curl/curl",
            fetch=make_fetch({self.URL_RELEASE: (404, ""), self.URL_TAGS: (200, tags)}),
        )
        self.assertEqual(resolved.version, "7.10.0")
        self.assertEqual(resolved.source, vr.SOURCE_GITHUB_TAGS)

    def test_both_paths_failing(self):
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_github(
                "curl/curl",
                fetch=make_fetch({self.URL_RELEASE: (500, ""), self.URL_TAGS: (500, "")}),
            )

    def test_missing_repo(self):
        with self.assertRaises(vr.ResolutionError):
            vr.resolve_github("", fetch=make_fetch({}))


class ResolveToolTest(unittest.TestCase):
    def setUp(self):
        vr.clear_cache()

    def test_pinned_tool_never_touches_the_network(self):
        calls = []
        spec = {"id": "curl", "version": "8.22.0"}
        resolved = vr.resolve_tool(spec, fetch=make_fetch({}, calls))
        self.assertEqual(resolved.version, "8.22.0")
        self.assertEqual(resolved.source, vr.SOURCE_PINNED)
        self.assertEqual(calls, [])

    def test_latest_tool_resolves_through_its_provider(self):
        calls = []
        resolved = vr.resolve_tool(
            latest_spec(),
            fetch=make_fetch(
                {"https://busybox.net/downloads/": (200, INDEX_HTML)}, calls
            ),
        )
        self.assertEqual(resolved.version, "1.38.0")
        self.assertEqual(resolved.source, vr.SOURCE_INDEX)
        self.assertEqual(len(calls), 1)

    def test_resolution_is_cached_per_provider_key(self):
        calls = []
        fetch = make_fetch({"https://busybox.net/downloads/": (200, INDEX_HTML)}, calls)
        first = vr.resolve_tool(latest_spec(), fetch=fetch)
        second = vr.resolve_tool(latest_spec(), fetch=fetch)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1, "the listing must be fetched exactly once")

    def test_failed_lookup_falls_back_and_warns(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            resolved = vr.resolve_tool(
                latest_spec(),
                fetch=make_fetch({"https://busybox.net/downloads/": (503, "")}),
            )
        self.assertEqual(resolved.version, "1.38.0")
        self.assertEqual(resolved.source, vr.SOURCE_FALLBACK)
        message = stderr.getvalue()
        self.assertIn("::warning::", message)
        self.assertIn("fallback_version=1.38.0", message)

    def test_failed_lookup_without_fallback_is_fatal(self):
        spec = latest_spec()
        del spec["fallback_version"]
        # No fallback means there is no legal exit: the error must escape, with
        # the reason attached (a build must never invent a version).
        with self.assertRaises(vr.ResolutionError) as ctx:
            vr.resolve_tool(
                spec, fetch=make_fetch({"https://busybox.net/downloads/": (503, "")})
            )
        self.assertIn("no fallback_version", str(ctx.exception))

    def test_unknown_provider_falls_back(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            resolved = vr.resolve_tool(
                latest_spec(version_source={"type": "ftp", "url": "x", "pattern": "y"}),
                fetch=make_fetch({}),
            )
        self.assertEqual(resolved.version, "1.38.0")
        self.assertEqual(resolved.source, vr.SOURCE_FALLBACK)
        self.assertIn("unsupported version_source.type", stderr.getvalue())

    def test_index_without_url_or_pattern_falls_back(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            resolved = vr.resolve_tool(
                latest_spec(version_source={"type": "index", "url": None, "pattern": None}),
                fetch=make_fetch({}),
            )
        self.assertEqual(resolved.source, vr.SOURCE_FALLBACK)

    def test_warning_never_goes_to_stdout(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            vr.resolve_tool(
                latest_spec(),
                fetch=make_fetch({"https://busybox.net/downloads/": (503, "")}),
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("::warning::", stderr.getvalue())


class ResolveManifestTest(unittest.TestCase):
    class _Stub:
        def __init__(self, tools):
            self._tools = tools

        def enabled_tools(self):
            return self._tools

    def setUp(self):
        vr.clear_cache()

    def test_only_latest_entries_are_reported(self):
        manifest = self._Stub([
            {"id": "curl", "version": "8.22.0"},
            latest_spec(),
        ])
        calls = []
        resolved = vr.resolve_manifest(
            manifest,
            fetch=make_fetch({"https://busybox.net/downloads/": (200, INDEX_HTML)}, calls),
        )
        self.assertEqual(sorted(resolved), ["busybox"])
        self.assertEqual(resolved["busybox"]["version"], "1.38.0")
        self.assertEqual(len(calls), 1)

    def test_all_pinned_manifest_resolves_to_nothing(self):
        resolved = vr.resolve_manifest(
            self._Stub([{"id": "curl", "version": "8.22.0"}]), fetch=make_fetch({})
        )
        self.assertEqual(resolved, {})


class CliTest(unittest.TestCase):
    def test_all_pinned_manifest_writes_empty_map_without_network(self):
        tools_yaml = (
            "version: 1\n"
            "tools:\n"
            "  - id: echo\n"
            "    version: \"1.0\"\n"
            "    build_system: make\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/echo-{version}.tar.gz\"\n"
        )
        deps_path = os.path.join(REPO_ROOT, "deps.yml")
        with tempfile.TemporaryDirectory() as tmp:
            tools_path = os.path.join(tmp, "tools.yml")
            out_path = os.path.join(tmp, "resolved.json")
            with open(tools_path, "w", encoding="utf-8") as handle:
                handle.write(tools_yaml)
            with contextlib.redirect_stderr(io.StringIO()):
                code = vr.main(
                    ["--tools", tools_path, "--deps", deps_path, "--out", out_path]
                )
            self.assertEqual(code, 0)
            with open(out_path, "r", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {})

    def test_missing_deps_file_is_tolerated(self):
        """--deps is optional: the CLI must also work outside the repo root."""
        tools_yaml = (
            "version: 1\n"
            "tools:\n"
            "  - id: echo\n"
            "    version: \"1.0\"\n"
            "    build_system: make\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/echo-{version}.tar.gz\"\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tools_path = os.path.join(tmp, "tools.yml")
            out_path = os.path.join(tmp, "resolved.json")
            with open(tools_path, "w", encoding="utf-8") as handle:
                handle.write(tools_yaml)
            with contextlib.redirect_stderr(io.StringIO()):
                code = vr.main(
                    [
                        "--tools", tools_path,
                        "--deps", os.path.join(tmp, "no-such-deps.yml"),
                        "--out", out_path,
                    ]
                )
            self.assertEqual(code, 0)

    def test_invalid_manifest_exits_1(self):
        # An unknown build_system is a structural error and must be a clean
        # exit 1, not a traceback.
        broken = (
            "version: 1\n"
            "tools:\n"
            "  - id: broken\n"
            "    version: \"1\"\n"
            "    build_system: nosuchsystem\n"
            "    source:\n"
            "      type: tarball\n"
            "      url: \"https://example.invalid/b-{version}.tar.gz\"\n"
        )
        deps_path = os.path.join(REPO_ROOT, "deps.yml")
        with tempfile.TemporaryDirectory() as tmp:
            tools_path = os.path.join(tmp, "tools.yml")
            with open(tools_path, "w", encoding="utf-8") as handle:
                handle.write(broken)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    vr.main(["--tools", tools_path, "--deps", deps_path]), 1
                )

    def test_unreadable_tools_path_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    vr.main(["--tools", os.path.join(tmp, "absent.yml")]), 1
                )


class RepoToolEntryTest(unittest.TestCase):
    """The repository's own busybox entry must be resolvable and self-consistent."""

    def setUp(self):
        vr.clear_cache()
        sys.path.insert(0, os.path.join(REPO_ROOT, "build", "gen"))
        from manifest import load_manifest

        self.manifest = load_manifest(
            os.path.join(REPO_ROOT, "tools.yml"), os.path.join(REPO_ROOT, "deps.yml")
        )

    def test_busybox_declares_latest_with_provider_and_fallback(self):
        tool = self.manifest.tool("busybox")
        self.assertEqual(tool["version"], vr.LATEST)
        self.assertTrue(tool["fallback_version"])
        self.assertEqual(tool["version_source"]["type"], "index")
        self.assertIn("busybox.net/downloads", tool["version_source"]["url"])

    def test_busybox_resolves_from_the_real_pattern(self):
        tool = self.manifest.tool("busybox")
        resolved = vr.resolve_tool(
            tool,
            fetch=make_fetch(
                {tool["version_source"]["url"]: (200, INDEX_HTML)}
            ),
        )
        self.assertEqual(resolved.version, "1.38.0")
        self.assertEqual(resolved.source, vr.SOURCE_INDEX)

    def test_busybox_pattern_is_anchored_on_the_published_archive_name(self):
        pattern = self.manifest.tool("busybox")["version_source"]["pattern"]
        # Must match the URL the manifest will actually fetch ...
        url = self.manifest.tool("busybox")["source"]["url"]
        self.assertIn(".tar.bz2", url)
        self.assertTrue(vr.re.search(pattern, INDEX_HTML))
        # ... and must NOT match the formats busybox.net does not publish.
        self.assertIsNone(vr.re.search(pattern, "busybox-1.39.0.tar.gz"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
