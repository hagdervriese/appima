"""Tests for provider URL parsing, asset selection, and version comparison."""

from __future__ import annotations

import http.server
import threading
import unittest
from unittest.mock import patch

from appima.core.models import ProviderError
from appima.providers.base import (
    extract_version_from_filename,
    is_newer_version,
    normalize_version,
)
from appima.providers.direct_url import (
    DirectUrlProvider,
    extract_download_links_from_html,
    extract_version_from_url,
    select_download_link,
)
from appima.providers.github import (
    find_checksum_asset_url,
    parse_github_repo,
    select_appimage_asset,
)


class ProviderTests(unittest.TestCase):
    def test_parse_github_repo(self) -> None:
        self.assertEqual(
            parse_github_repo("https://github.com/obsidianmd/obsidian-releases"),
            ("obsidianmd", "obsidian-releases"),
        )
        self.assertEqual(
            parse_github_repo("https://github.com/owner/repo/releases/latest"),
            ("owner", "repo"),
        )
        self.assertEqual(parse_github_repo("owner/repo"), ("owner", "repo"))
        # Direct binary download URL should not be hijacked as a repo URL
        self.assertIsNone(
            parse_github_repo(
                "https://github.com/owner/repo/releases/download/v1.0/App.AppImage"
            )
        )

    def test_version_comparison(self) -> None:
        self.assertEqual(normalize_version("v1.2.3"), "1.2.3")
        self.assertEqual(normalize_version("release-2.0"), "2.0")
        self.assertTrue(is_newer_version("1.9.0", "1.10.0"))
        self.assertTrue(is_newer_version("v1.2.3", "v1.2.4"))
        self.assertFalse(is_newer_version("1.10.0", "1.9.0"))
        self.assertFalse(is_newer_version("v1.2.3", "1.2.3"))
        self.assertTrue(is_newer_version("rev-aaaa1111", "rev-bbbb2222"))
        self.assertEqual(
            extract_version_from_filename("MyTool-2.4.1-x86_64.AppImage"), "2.4.1"
        )

    def test_select_appimage_asset_prefers_host_arch(self) -> None:
        assets = [
            {"name": "Tool-1.0-arm64.AppImage", "browser_download_url": "https://x/arm64"},
            {"name": "Tool-1.0-x86_64.AppImage.zsync", "browser_download_url": "https://x/zsync"},
            {"name": "Tool-1.0-x86_64.AppImage", "browser_download_url": "https://x/x86_64"},
            {"name": "SHA256SUMS", "browser_download_url": "https://x/sums"},
        ]
        with patch("platform.machine", return_value="x86_64"):
            chosen = select_appimage_asset(assets)
            self.assertEqual(chosen["name"], "Tool-1.0-x86_64.AppImage")

        with patch("platform.machine", return_value="aarch64"):
            chosen_arm = select_appimage_asset(assets)
            self.assertEqual(chosen_arm["name"], "Tool-1.0-arm64.AppImage")

        chosen_pat = select_appimage_asset(assets, asset_pattern="*arm64*")
        self.assertEqual(chosen_pat["name"], "Tool-1.0-arm64.AppImage")

        with self.assertRaises(ProviderError):
            select_appimage_asset([{"name": "notes.txt", "browser_download_url": "x"}])

    def test_find_checksum_asset_url(self) -> None:
        assets = [
            {"name": "Tool-1.0.AppImage", "browser_download_url": "https://x/app"},
            {"name": "Tool-1.0.AppImage.sha256", "browser_download_url": "https://x/app.sha256"},
            {"name": "SHA256SUMS", "browser_download_url": "https://x/SHA256SUMS"},
        ]
        self.assertEqual(
            find_checksum_asset_url(assets, "Tool-1.0.AppImage"),
            "https://x/app.sha256",
        )
        self.assertEqual(
            find_checksum_asset_url(assets[:1] + assets[2:], "Tool-1.0.AppImage"),
            "https://x/SHA256SUMS",
        )

    def test_url_path_version_and_html_download_page_discovery(self) -> None:
        self.assertEqual(
            extract_version_from_url(
                "https://storage.googleapis.com/antigravity-public/antigravity-hub/2.42.0-6194469217894400/linux-x64/Antigravity.tar.gz"
            ),
            "2.42.0",
        )

        sample_html = """
        <html><body>
          <a href="https://example.com/2.42.0/win64/Antigravity.zip">Windows</a>
          <a href="https://example.com/2.42.0/macos/Antigravity.dmg">macOS</a>
          <a href="https://example.com/2.42.0-999/linux-arm/Antigravity.tar.gz">Linux ARM</a>
          <a href="https://example.com/2.42.0-999/linux-x64/Antigravity.tar.gz">Linux x64</a>
        </body></html>
        """
        links = extract_download_links_from_html(sample_html, "https://example.com/download")
        self.assertEqual(len(links), 2)

        with patch("platform.machine", return_value="x86_64"):
            self.assertEqual(
                select_download_link(links),
                "https://example.com/2.42.0-999/linux-x64/Antigravity.tar.gz",
            )
        with patch("platform.machine", return_value="aarch64"):
            self.assertEqual(
                select_download_link(links),
                "https://example.com/2.42.0-999/linux-arm/Antigravity.tar.gz",
            )

    def test_direct_url_provider_resolves_html_download_page(self) -> None:
        payload = b"fake-tar-gz-bytes"

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:  # noqa: N802
                if self.path == "/download":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-tar")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("ETag", '"abc123"')
                    self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/download":
                    body = (
                        f'<a href="/releases/2.42.0-123/linux-x64/Antigravity.tar.gz">Download</a>'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-tar")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch("platform.machine", return_value="x86_64"):
                rel = DirectUrlProvider().resolve_latest(f"http://127.0.0.1:{port}/download")
            self.assertEqual(rel.version, "2.42.0")
            self.assertEqual(rel.filename, "Antigravity.tar.gz")
            self.assertEqual(
                rel.download_url,
                f"http://127.0.0.1:{port}/releases/2.42.0-123/linux-x64/Antigravity.tar.gz",
            )
            self.assertEqual(rel.size_bytes, len(payload))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
