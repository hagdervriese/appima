"""Direct HTTP(S) download URL and HTML download-page provider."""

from __future__ import annotations

import fnmatch
import hashlib
import html
import platform
import re
import urllib.parse
from pathlib import Path

from appima.core.downloader import fetch_text, head_request
from appima.core.models import AppRecord, ProviderError, ReleaseInfo
from appima.providers.base import (
    SourceProvider,
    extract_version_from_filename,
    normalize_version,
)

_PACKAGE_EXTENSIONS = (
    ".appimage",
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".txz",
    ".tar.bz2",
    ".tbz2",
    ".zip",
)
_NON_LINUX_HINTS = (
    "win32",
    "win64",
    "windows",
    "macos",
    "darwin",
    "osx",
    "-mac-",
    "_mac_",
    "/mac/",
    ".dmg",
    ".exe",
    ".msi",
    ".pkg",
    ".deb",
    ".rpm",
    "source",
)
_ABS_URL_RE = re.compile(r'https?://[^\s"\'<>`]+', re.IGNORECASE)
_HREF_RE = re.compile(r'href\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_PATH_VERSION_RE = re.compile(
    r"(?:^|[^0-9])v?(\d+\.\d+(?:\.\d+)?(?:[-.](?:alpha|beta|rc|pre|dev|nightly|post)[0-9A-Za-z.]*)?)(?:[^0-9]|$)",
    re.IGNORECASE,
)


def _fingerprint(etag: str, last_modified: str) -> str:
    token = f"{etag}|{last_modified}".strip("|")
    if not token:
        return "unknown"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]


def _host_arch_tokens() -> tuple[tuple[str, ...], tuple[str, ...]]:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return (
            ("x86_64", "amd64", "x64", "x86-64", "linux-x64"),
            ("aarch64", "arm64", "linux-arm", "armv7", "armhf", "i386", "i686", "riscv64"),
        )
    if machine in ("aarch64", "arm64"):
        return (
            ("aarch64", "arm64", "linux-arm"),
            ("x86_64", "amd64", "x64", "x86-64", "linux-x64", "i386", "i686", "riscv64"),
        )
    return ((), ())


def _is_supported_package_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    low_path = parsed.path.lower()
    if not any(low_path.endswith(ext) for ext in _PACKAGE_EXTENSIONS):
        return False
    low_full = url.lower()
    if any(bad in low_full for bad in _NON_LINUX_HINTS):
        return False
    return True


def extract_version_from_url(url: str, filename: str = "") -> str:
    """Extract a release version from filename or, failing that, URL path segments."""
    parsed = urllib.parse.urlparse(url)
    fname = filename or urllib.parse.unquote(Path(parsed.path).name)
    from_name = extract_version_from_filename(fname)
    if from_name:
        return from_name

    # Scan path segments in reverse (e.g. /2.42.0-6194469217894400/linux-x64/Antigravity.tar.gz)
    segments = [urllib.parse.unquote(seg) for seg in parsed.path.split("/") if seg]
    for seg in reversed(segments[:-1] if len(segments) > 1 else segments):
        match = _PATH_VERSION_RE.search(seg)
        if match:
            return normalize_version(match.group(1))
    return ""


def extract_download_links_from_html(html_text: str, base_url: str) -> list[str]:
    """Find unique Linux AppImage / portable archive URLs embedded in an HTML page."""
    raw_candidates: list[str] = []
    for match in _HREF_RE.findall(html_text):
        unescaped = html.unescape(match).strip()
        if unescaped:
            raw_candidates.append(urllib.parse.urljoin(base_url, unescaped))
    for match in _ABS_URL_RE.findall(html_text):
        unescaped = html.unescape(match).rstrip(".,);]")
        if unescaped:
            raw_candidates.append(unescaped)

    seen: set[str] = set()
    links: list[str] = []
    for cand in raw_candidates:
        if cand not in seen and _is_supported_package_url(cand):
            seen.add(cand)
            links.append(cand)
    return links


def select_download_link(urls: list[str], asset_pattern: str = "") -> str:
    """Pick the best matching Linux package link for the current architecture."""
    if not urls:
        raise ProviderError("No Linux AppImage or portable archive link found on this page.")

    if asset_pattern.strip():
        pat = asset_pattern.strip().lower()
        matched = [
            u
            for u in urls
            if fnmatch.fnmatch(u.lower(), pat)
            or fnmatch.fnmatch(Path(urllib.parse.urlparse(u).path).name.lower(), pat)
        ]
        if not matched:
            raise ProviderError(
                f"No download link matched pattern {asset_pattern!r} on the page."
            )
        return matched[0]

    appimages = [u for u in urls if urllib.parse.urlparse(u).path.lower().endswith(".appimage")]
    pool = appimages or urls
    linux_pool = [u for u in pool if "linux" in u.lower()]
    if linux_pool:
        pool = linux_pool

    preferred, excluded = _host_arch_tokens()
    for u in pool:
        low = u.lower()
        if any(tok in low for tok in preferred):
            return u
    neutral = [u for u in pool if not any(tok in u.lower() for tok in excluded)]
    return neutral[0] if neutral else pool[0]


class DirectUrlProvider(SourceProvider):
    """Handles direct HTTP(S) package URLs as well as HTML download pages."""

    provider_id = "direct_url"

    def matches_source(self, source: str) -> bool:
        low = source.strip().lower()
        return low.startswith("http://") or low.startswith("https://")

    def resolve_latest(
        self,
        source: str,
        asset_pattern: str = "",
        current: AppRecord | None = None,
    ) -> ReleaseInfo:
        url = source.strip()
        if not self.matches_source(url):
            raise ProviderError(f"Not a valid HTTP(S) URL: {source!r}")

        head = head_request(url)
        release_url = url

        # If the user gave an HTML download page (e.g. https://antigravity.google/download),
        # discover the matching Linux package link automatically.
        if head.content_type in ("text/html", "application/xhtml+xml"):
            page_html = fetch_text(head.final_url)
            links = extract_download_links_from_html(page_html, head.final_url)
            if not links:
                raise ProviderError(
                    f"No Linux .AppImage or portable archive download link found on {head.final_url}."
                )
            chosen_url = select_download_link(links, asset_pattern=asset_pattern)
            head = head_request(chosen_url)

        filename = head.filename
        version = extract_version_from_url(head.final_url, filename=filename)

        if not version:
            # If the URL is a stable "latest" link, track ETag / Last-Modified changes
            if head.etag or head.last_modified:
                version = f"rev-{_fingerprint(head.etag, head.last_modified)}"
            else:
                version = "unknown"

        return ReleaseInfo(
            provider=self.provider_id,
            version=version,
            download_url=head.final_url,
            filename=filename,
            etag=head.etag,
            last_modified=head.last_modified,
            size_bytes=head.content_length,
            release_url=release_url,
            asset_pattern=asset_pattern,
        )
