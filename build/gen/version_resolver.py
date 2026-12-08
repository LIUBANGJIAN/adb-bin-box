#!/usr/bin/env python3
"""version_resolver.py — turn ``version: latest`` into a concrete version.

Why this file exists
--------------------
A manifest entry may say ``version: latest`` because the upstream project is
still moving (busybox gets a stable release every year or so, and a pinned
number silently rots).  The build, however, must never guess: it needs a
*concrete* version string to expand ``source.url`` and to label the artifact.

So resolution happens exactly once per build run, before any job starts
(``generate_matrix.py --resolve-versions``), and the result is carried into the
build and packaging steps as data.  ``fallback_version`` is mandatory for a
``latest`` entry and is the *only* permitted way out of a failed lookup: a
manifest that says "latest" must never silently build some other version.

Providers
---------
``index``
    Scrape a plain directory listing (busybox.net publishes no API and no
    GitHub releases — github.com/mirror/busybox is a stale mirror whose newest
    tag is 1_36_1).  ``pattern`` must capture the version in group 1, e.g.
    ``busybox-(\\d+\\.\\d+\\.\\d+)\\.tar\\.bz2``.  Anchoring the pattern on the
    *file name* is what excludes ``-rc/-pre`` snapshots for free: in
    ``busybox-1.39.0-pre1.tar.bz2`` the version is not followed by ``.tar.bz2``,
    so it never matches.

``github``
    ``GET /repos/{repo}/releases/latest`` (which already excludes drafts and
    prereleases), then ``/tags`` as a fallback -- that path *does* include
    prereleases, so tags carrying ``-rc/-beta/-alpha/-pre/-dev`` are skipped.
    A tag is not a version (``curl-8_22_0`` is 8.22.0), so it is normalised.

Failure handling
----------------
Every failure path ends in ``fallback_version`` plus a loud ``::warning::``
annotation on stderr (never stdout: a ``--resolved-out`` run writes JSON there
and an annotation mixed into it would corrupt the file).

The network is only touched through ``fetch``, which is injectable, so the unit
tests in ``build/tests/`` run fully offline.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

LATEST = "latest"

PROVIDER_INDEX = "index"
PROVIDER_GITHUB = "github"
PROVIDERS = (PROVIDER_INDEX, PROVIDER_GITHUB)

SOURCE_INDEX = "index"
SOURCE_GITHUB_RELEASE = "github:releases/latest"
SOURCE_GITHUB_TAGS = "github:tags"
SOURCE_FALLBACK = "fallback"
SOURCE_PINNED = "pinned"

DEFAULT_TIMEOUT = 20

# A single dropped connection must not demote a `latest` tool to its fallback.
# busybox.net is intermittently unreachable from GitHub runners: run
# 47958645679 failed the lookup with "HTTP 0" while the same URL answered 200
# three out of three from a normal host in the same minute.  The bash side
# (`fetch_source`) already retries three times, but the resolver did not, so one
# blip silently changed *how* the version was decided even though the artifact
# came out right.
#
# Only transient failures are retried.  A 404 or a 403 means the manifest is
# wrong (bad URL, renamed directory), and repeating it would just burn seconds
# before the same fatal error.
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = (1.0, 3.0)  # seconds slept before attempt 2 and attempt 3

# A version is one or more dotted numbers ("1.38.0", "1.38", "2024.86").
VERSION_RE = re.compile(r"\d+(?:\.\d+)+")
CLEAN_VERSION_RE = re.compile(r"^[vV]?\d+(?:\.\d+)+$")
PRERELEASE_RE = re.compile(r"[-._](rc|beta|alpha|pre|dev)\d*", re.IGNORECASE)

GITHUB_RELEASES_LATEST_URL = "https://api.github.com/repos/{repo}/releases/latest"
GITHUB_TAGS_URL = "https://api.github.com/repos/{repo}/tags?per_page=100"

# fetch(url, headers, timeout) -> (status, body); status 0 == transport failure
Fetch = Callable[[str, Dict[str, str], float], Tuple[int, str]]

# Indirection so the offline tests can neutralise the backoff without threading
# a `sleep` keyword through every public entry point.
_SLEEP: Callable[[float], None] = time.sleep


class ResolutionError(RuntimeError):
    """Resolution failed and no ``fallback_version`` was supplied."""


@dataclass(frozen=True)
class Resolved:
    """A concrete version plus the evidence of where it came from."""

    version: str
    source: str


# --------------------------------------------------------------------------- #
# Version helpers                                                             #
# --------------------------------------------------------------------------- #
def version_key(version: str) -> Tuple[int, ...]:
    """Sort key for dotted numeric versions (``1.38.0`` -> ``(1, 38, 0)``).

    Returns an empty tuple for anything unparseable, which sorts lowest; the
    caller never compares an unparseable candidate against a real one because
    candidates are filtered by ``VERSION_RE`` first.
    """
    parts = re.findall(r"\d+", str(version))
    return tuple(int(part) for part in parts)


def is_prerelease(text: Any) -> bool:
    """True for strings carrying an ``-rc/-beta/-alpha/-pre/-dev`` marker."""
    return bool(PRERELEASE_RE.search(str(text)))


def normalize_version(text: Any, version_regex: Optional[str] = None) -> Optional[str]:
    """Extract a version out of a tag or release name, or ``None``.

    ``curl-8_22_0`` -> ``8.22.0``; ``v7.2`` -> ``7.2``.  ``version_regex``
    replaces the default pattern entirely.
    """
    if text is None:
        return None
    value = str(text).strip()
    if not value:
        return None
    value = value.replace("_", ".")
    match = re.search(version_regex or VERSION_RE.pattern, value)
    return match.group(0) if match else None


def clean_version(text: Any, version_regex: Optional[str] = None) -> Optional[str]:
    """Return the version when ``text`` is nothing but a version, else ``None``.

    A release ``name`` of ``"8.22.0"`` is clean; ``"Release 8.22.0 - fixes"``
    is not, and the caller should normalise the tag instead.
    """
    if text is None:
        return None
    value = str(text).strip().replace("_", ".")
    if version_regex:
        match = re.fullmatch(version_regex, value)
        return match.group(0) if match else None
    match = CLEAN_VERSION_RE.match(value)
    return match.group(0).lstrip("vV") if match else None


def pick_highest(versions: Iterable[str]) -> Optional[str]:
    """Return the highest dotted-numeric version, or ``None`` when empty."""
    candidates = [v for v in versions if v and VERSION_RE.fullmatch(str(v))]
    if not candidates:
        return None
    return max(candidates, key=version_key)


# --------------------------------------------------------------------------- #
# Network (the only place it is touched)                                      #
# --------------------------------------------------------------------------- #
def _headers() -> Dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "adb-bin-box-version-resolver",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        # Never logged, not even at debug level.
        headers["Authorization"] = "Bearer %s" % token
    return headers


def _default_fetch(url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, str]:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            return status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""
    except Exception:  # URLError, socket.timeout, OSError, ...
        return 0, ""


def warn(message: str) -> None:
    """Log a warning and surface it as a GitHub annotation (stderr, see module doc)."""
    sys.stderr.write("VERSION RESOLVER: %s\n" % message)
    sys.stderr.write("::warning::%s\n" % message)


def _request(
    fetch: Fetch, url: str, headers: Dict[str, str], timeout: float
) -> Tuple[int, str, Optional[str]]:
    """Fetch, turning a raising session into a transport failure (status 0)."""
    try:
        status, body = fetch(url, dict(headers), timeout)
    except Exception as exc:  # a broken session must not crash the build
        return 0, "", "request raised %s" % type(exc).__name__
    return int(status), body or "", None


def _is_transient(status: int, transport_error: Optional[str]) -> bool:
    """True when repeating the very same request could plausibly succeed."""
    if transport_error is not None or status == 0:
        return True
    return status == 429 or 500 <= status < 600


def _request_retry(
    fetch: Fetch,
    url: str,
    headers: Dict[str, str],
    timeout: float,
    *,
    attempts: int = RETRY_ATTEMPTS,
    backoff: Tuple[float, ...] = RETRY_BACKOFF,
) -> Tuple[int, str, Optional[str]]:
    """``_request`` with bounded retries on transient failures.

    Returns the last ``(status, body, error)`` triple, so callers keep their
    existing ``status == 0`` / ``status == 200`` branching unchanged: exhausting
    the retries looks exactly like a single failed attempt did before.
    """
    attempts = max(1, int(attempts))
    last: Tuple[int, str, Optional[str]] = (0, "", "no attempt made")
    for index in range(attempts):
        status, body, error = _request(fetch, url, headers, timeout)
        if not _is_transient(status, error):
            return status, body, error
        last = (status, body, error)
        if index + 1 < attempts:
            delay = backoff[min(index, len(backoff) - 1)] if backoff else 0.0
            # Plain stderr, not warn(): an intermediate retry is not a finding.
            # Only the final failure earns the ::warning:: annotation.
            sys.stderr.write(
                "VERSION RESOLVER: %s: attempt %d/%d failed (%s); retrying in %.0fs\n"
                % (url, index + 1, attempts, error or ("HTTP %d" % status), delay)
            )
            if delay > 0:
                _SLEEP(delay)
    return last


def _parse_json(body: str) -> Any:
    try:
        return json.loads(body)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Providers                                                                   #
# --------------------------------------------------------------------------- #
def _index_versions(body: str, pattern: str) -> List[str]:
    """Every version captured by ``pattern`` in a directory listing."""
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise ResolutionError("version_source.pattern is not a valid regex: %s" % exc)
    versions: List[str] = []
    for match in regex.finditer(body):
        value = match.group(1) if regex.groups else match.group(0)
        if not value:
            continue
        value = value.strip()
        if is_prerelease(value):
            continue
        versions.append(value)
    return versions


def resolve_index(
    url: str,
    pattern: str,
    *,
    fetch: Optional[Fetch] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Resolved:
    """Resolve the newest stable version listed at ``url``."""
    status, body, transport_error = _request_retry(
        fetch or _default_fetch, url, _headers(), timeout
    )
    if transport_error or status == 0:
        # status 0 without an exception is the default fetch's way of saying the
        # connection never produced a response; both mean "retried and still down".
        raise ResolutionError(
            "index %s: %s after %d attempt(s)"
            % (url, transport_error or "connection failed (HTTP 0)", RETRY_ATTEMPTS)
        )
    if status != 200:
        raise ResolutionError("index %s: HTTP %d" % (url, status))
    version = pick_highest(_index_versions(body, pattern))
    if not version:
        raise ResolutionError(
            "index %s: no stable version matched %r" % (url, pattern)
        )
    return Resolved(version, SOURCE_INDEX)


def _from_release(body: str, version_regex: Optional[str]) -> Optional[str]:
    data = _parse_json(body)
    if not isinstance(data, dict):
        return None
    # `name` when it is nothing but a version, otherwise the tag (tag != version).
    return clean_version(data.get("name"), version_regex) or normalize_version(
        data.get("tag_name"), version_regex
    )


def _from_tags(body: str, version_regex: Optional[str]) -> Optional[str]:
    data = _parse_json(body)
    if not isinstance(data, list):
        return None
    best: Optional[str] = None
    for entry in data:
        tag = entry.get("name") if isinstance(entry, dict) else None
        if not tag or is_prerelease(tag):
            continue
        version = normalize_version(tag, version_regex)
        if version and (best is None or version_key(version) > version_key(best)):
            best = version
    return best


def resolve_github(
    repo: str,
    *,
    version_regex: Optional[str] = None,
    fetch: Optional[Fetch] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Resolved:
    """Resolve the newest version of a GitHub repo (release, else tags)."""
    if not repo:
        raise ResolutionError("github provider needs a 'repo' (owner/name)")
    session = fetch or _default_fetch
    headers = _headers()

    status, body, transport_error = _request_retry(
        session, GITHUB_RELEASES_LATEST_URL.format(repo=repo), headers, timeout
    )
    reasons: List[str] = []
    if transport_error:
        reasons.append("releases/latest: %s" % transport_error)
    elif status == 200:
        version = _from_release(body, version_regex)
        if version:
            return Resolved(version, SOURCE_GITHUB_RELEASE)
        reasons.append("releases/latest: 200 but no parseable version/tag")
    elif status == 404:
        reasons.append("releases/latest: 404 (repo has no published release)")
    elif status == 0:
        reasons.append("releases/latest: transport failure")
    else:
        reasons.append("releases/latest: HTTP %d" % status)

    status, body, transport_error = _request_retry(
        session, GITHUB_TAGS_URL.format(repo=repo), headers, timeout
    )
    if transport_error:
        reasons.append("tags: %s" % transport_error)
    elif status == 200:
        version = _from_tags(body, version_regex)
        if version:
            return Resolved(version, SOURCE_GITHUB_TAGS)
        reasons.append("tags: no eligible (non-prerelease) tag")
    elif status == 0:
        reasons.append("tags: transport failure")
    else:
        reasons.append("tags: HTTP %d" % status)

    raise ResolutionError("%s: %s" % (repo, "; ".join(reasons)))


# --------------------------------------------------------------------------- #
# Public entry point                                                          #
# --------------------------------------------------------------------------- #
_CACHE: Dict[Tuple[Any, ...], Resolved] = {}


def clear_cache() -> None:
    """Drop the process-level cache (used by the offline unit tests)."""
    _CACHE.clear()


def resolve_tool(spec: Dict[str, Any], fetch: Optional[Fetch] = None,
                 timeout: float = DEFAULT_TIMEOUT) -> Resolved:
    """Resolve one normalised tool spec.

    A pinned tool short-circuits with ``SOURCE_PINNED`` and touches no network.
    A ``latest`` tool resolves through its declared provider; if that fails, the
    mandatory ``fallback_version`` is used and the failure is reported loudly.
    """
    version = str(spec.get("version", ""))
    if version != LATEST:
        return Resolved(version, SOURCE_PINNED)

    fallback = spec.get("fallback_version")
    feed = spec.get("version_source") or {}
    provider = str(feed.get("type") or "")
    repo = str(spec.get("repo") or "")
    version_regex = spec.get("version_regex")
    tool_id = str(spec.get("id") or "?")

    key = (provider, feed.get("url"), feed.get("pattern"), repo, version_regex, fallback)
    if key in _CACHE:
        return _CACHE[key]

    try:
        if provider == PROVIDER_INDEX:
            url = feed.get("url")
            pattern = feed.get("pattern")
            if not url or not pattern:
                raise ResolutionError(
                    "version_source type 'index' needs both 'url' and 'pattern'"
                )
            resolved = resolve_index(str(url), str(pattern), fetch=fetch, timeout=timeout)
        elif provider == PROVIDER_GITHUB:
            resolved = resolve_github(repo, version_regex=version_regex,
                                      fetch=fetch, timeout=timeout)
        else:
            raise ResolutionError(
                "unsupported version_source.type %r (known: %s)"
                % (provider, ", ".join(PROVIDERS))
            )
    except ResolutionError as exc:
        if not fallback:
            raise ResolutionError(
                "tool %r: cannot resolve the latest version (%s) and no "
                "fallback_version was given" % (tool_id, exc)
            ) from exc
        warn(
            "tool %r: latest version not resolved (%s); using "
            "fallback_version=%s" % (tool_id, exc, fallback)
        )
        resolved = Resolved(str(fallback), SOURCE_FALLBACK)

    _CACHE[key] = resolved
    return resolved


def resolve_manifest(manifest: Any, fetch: Optional[Fetch] = None,
                     timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Dict[str, str]]:
    """Resolve every ``latest`` tool in a loaded ``Manifest``.

    Returns ``{tool_id: {"version", "source"}}`` for the tools that actually
    needed resolution (pinned tools are omitted: nothing was resolved for them).
    Resolution happens once per tool, not once per ABI, and is cached per
    provider key -- so four ABIs and (for busybox) four separate HTTP hits
    collapse into one.
    """
    resolved: Dict[str, Dict[str, str]] = {}
    for tool in manifest.enabled_tools():
        if str(tool.get("version")) != LATEST:
            continue
        result = resolve_tool(tool, fetch=fetch, timeout=timeout)
        resolved[str(tool["id"])] = {
            "version": result.version,
            "source": result.source,
        }
    return resolved


# --------------------------------------------------------------------------- #
# CLI (handy for local builds; CI uses generate_matrix.py)                    #
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="version_resolver.py",
        description="Resolve 'version: latest' entries of tools.yml.",
    )
    parser.add_argument("--tools", default="tools.yml", help="path to tools.yml")
    parser.add_argument("--deps", default="deps.yml", help="path to deps.yml")
    parser.add_argument("--out", default=None, help="write the JSON map here")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from manifest import ManifestError, load_manifest  # noqa: E402  (path shim)

    # deps.yml is optional here: this CLI is also run from outside the repo
    # root, where a relative "deps.yml" simply does not exist.  generate_matrix
    # makes the same guard -- keeping the two consistent matters because
    # version_resolver is the file you reach for when debugging a 'latest' entry.
    deps_path = args.deps if args.deps and os.path.exists(args.deps) else None

    try:
        manifest = load_manifest(args.tools, deps_path)
        resolved = resolve_manifest(manifest, timeout=args.timeout)
    except ManifestError as exc:
        sys.stderr.write("VERSION RESOLVER: %s\n" % exc)
        return 1
    except ResolutionError as exc:
        sys.stderr.write("VERSION RESOLVER: %s\n" % exc)
        return 1
    except OSError as exc:  # unreadable --tools path, permissions, ...
        sys.stderr.write("VERSION RESOLVER: %s\n" % exc)
        return 1

    text = json.dumps(resolved, indent=2, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        sys.stderr.write("wrote %d resolved version(s) to %s\n" % (len(resolved), args.out))
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
