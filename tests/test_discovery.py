"""Unit tests for on-demand AI-assisted discovery, Arch lookup, and terminal launchers."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from appima.core import discovery
from appima.core.models import ReleaseInfo


def _make_fake_arch_db(path: Path, packages: list[dict[str, str]]) -> None:
    """Create a realistic Arch pacman sync .db tar.gz archive."""
    with tarfile.open(path, "w:gz") as tf:
        for pkg in packages:
            name = pkg["NAME"]
            ver = pkg["VERSION"]
            lines = []
            for key, val in pkg.items():
                lines.append(f"%{key}%\n{val}\n")
            data = "\n".join(lines).encode("utf-8")
            info = tarfile.TarInfo(name=f"{name}-{ver}/desc")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        discovery._ARCH_DB_CACHE = None

    def tearDown(self) -> None:
        discovery._ARCH_DB_CACHE = None

    def test_sanitize_arch_package_name(self) -> None:
        self.assertEqual(discovery.sanitize_arch_package_name("gimp"), "gimp")
        self.assertEqual(
            discovery.sanitize_arch_package_name("  LibreOffice-Fresh  "),
            "libreoffice-fresh",
        )
        self.assertEqual(discovery.sanitize_arch_package_name("g++"), "g++")
        self.assertEqual(discovery.sanitize_arch_package_name("-rf"), "")
        self.assertEqual(discovery.sanitize_arch_package_name("foo; rm -rf /"), "")
        self.assertEqual(discovery.sanitize_arch_package_name("foo bar"), "")

    def test_parse_arch_db_and_strict_ranking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "extra.db"
            _make_fake_arch_db(
                db_path,
                [
                    {
                        "NAME": "gimp",
                        "VERSION": "3.0.2-1",
                        "DESC": "GNU Image Manipulation Program",
                        "URL": "https://www.gimp.org/",
                    },
                    {
                        "NAME": "gimp-docs",
                        "VERSION": "3.0.2-1",
                        "DESC": "Docs for GIMP",
                        "URL": "https://www.gimp.org/",
                    },
                    {
                        "NAME": "python-gimp-helper",
                        "VERSION": "1.0-1",
                        "DESC": "Python helper for GIMP",
                        "URL": "https://example.org/",
                    },
                ],
            )
            entries = discovery._parse_arch_db_tar(db_path, "extra")
            self.assertEqual(len(entries), 3)

            discovery._ARCH_DB_CACHE = entries
            cands = discovery.search_arch_official("gimp")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0].source, "gimp")
            self.assertEqual(cands[0].source_kind, "arch")
            self.assertEqual(cands[0].version, "3.0.2-1")
            self.assertTrue(cands[0].is_arch)

    def test_check_agy_status_connected_and_disconnected(self) -> None:
        fake_bin = Path("/usr/local/bin/agy")
        with mock.patch("subprocess.run") as m_run:
            m_run.return_value = subprocess.CompletedProcess(
                args=[str(fake_bin), "login", "--status"],
                returncode=0,
                stdout="Signed in as user@example.com\n",
                stderr="",
            )
            st = discovery.check_agy_status(fake_bin)
            self.assertTrue(st.installed)
            self.assertTrue(st.authenticated)
            self.assertIn("Signed in", st.message)

            m_run.return_value = subprocess.CompletedProcess(
                args=[str(fake_bin), "login", "--status"],
                returncode=1,
                stdout="",
                stderr="Error: not signed in; run 'agy login'\n",
            )
            st2 = discovery.check_agy_status(fake_bin)
            self.assertTrue(st2.installed)
            self.assertFalse(st2.authenticated)

    def test_build_terminal_command_variants(self) -> None:
        cmd_k = discovery.build_terminal_command(
            "konsole", Path("/usr/bin/konsole"), "echo hi", title="Test"
        )
        self.assertEqual(cmd_k[:3], ["/usr/bin/konsole", "-e", "bash"])

        cmd_g = discovery.build_terminal_command(
            "gnome-terminal", Path("/usr/bin/gnome-terminal"), "echo hi", title="Test"
        )
        self.assertIn("--", cmd_g)
        self.assertIn("bash", cmd_g)

    def test_launch_pacman_install_rejects_invalid_and_missing_pacman(self) -> None:
        ok, msg = discovery.launch_pacman_install_in_terminal("bad;pkg")
        self.assertFalse(ok)
        self.assertIn("Invalid", msg)

        with mock.patch("shutil.which", return_value=None):
            ok2, msg2 = discovery.launch_pacman_install_in_terminal("gimp")
            self.assertFalse(ok2)
            self.assertIn("sudo pacman -S gimp", msg2)

    def test_launch_pacman_install_spawns_terminal_when_available(self) -> None:
        with (
            mock.patch(
                "shutil.which",
                side_effect=lambda name, path=None: (
                    "/usr/bin/pacman"
                    if name == "pacman"
                    else ("/usr/bin/konsole" if name == "konsole" else None)
                ),
            ),
            mock.patch("subprocess.Popen") as m_popen,
        ):
            ok, msg = discovery.launch_pacman_install_in_terminal("gimp")
            self.assertTrue(ok)
            self.assertIn("sudo pacman -S gimp", msg)
            m_popen.assert_called_once()
            argv = m_popen.call_args[0][0]
            self.assertEqual(argv[0], "/usr/bin/konsole")
            self.assertIn("sudo pacman -S -- gimp", argv[-1])

    def test_launch_agy_login_in_terminal(self) -> None:
        with (
            mock.patch(
                "appima.core.discovery.find_terminal_emulator",
                return_value=("konsole", Path("/usr/bin/konsole")),
            ),
            mock.patch("subprocess.Popen") as m_popen,
        ):
            ok, msg = discovery.launch_agy_login_in_terminal(Path("/usr/local/bin/agy"))
            self.assertTrue(ok)
            self.assertIn("agy login", msg)
            m_popen.assert_called_once()
            argv = m_popen.call_args[0][0]
            self.assertIn("/usr/local/bin/agy login", argv[-1])

    def test_parse_agy_json_output_nested_and_direct(self) -> None:
        payload = {
            "result": json.dumps(
                {
                    "candidates": [
                        {
                            "source_kind": "direct",
                            "name": "Antigravity",
                            "url": "https://antigravity.google/download",
                            "reason": "Official download page",
                        }
                    ]
                }
            )
        }
        parsed = discovery._parse_agy_json_output(json.dumps(payload))
        assert parsed is not None
        self.assertEqual(len(parsed["candidates"]), 1)
        self.assertEqual(parsed["candidates"][0]["name"], "Antigravity")

    def test_verify_direct_url_source_rejects_forbidden_and_accepts_valid(self) -> None:
        self.assertIsNone(
            discovery.verify_direct_url_source(
                "https://flathub.org/apps/org.gimp.GIMP", app_name="GIMP"
            )
        )
        self.assertIsNone(
            discovery.verify_direct_url_source(
                "https://example.org/app.deb", app_name="Bad"
            )
        )

        fake_release = ReleaseInfo(
            provider="direct_url",
            version="1.23.2",
            download_url="https://cdn.example.org/Antigravity-1.23.2.AppImage",
            filename="Antigravity-1.23.2.AppImage",
            size_bytes=120 * 1024 * 1024,
        )
        with mock.patch.object(
            discovery.DirectUrlProvider, "resolve_latest", return_value=fake_release
        ):
            cand = discovery.verify_direct_url_source(
                "https://antigravity.google/download",
                app_name="Antigravity",
                source_kind="direct",
                reason="Official developer download",
                via_agy=True,
            )
            assert cand is not None
            self.assertEqual(cand.source_kind, "direct")
            self.assertEqual(cand.priority, 1)
            self.assertEqual(cand.version, "1.23.2")
            self.assertEqual(cand.source, "https://antigravity.google/download")
            self.assertTrue(cand.verified)
            self.assertTrue(cand.via_agy)

    def test_discover_app_sources_strict_priority_order(self) -> None:
        direct_c = discovery.AppCandidate(
            source_kind="direct",
            title="Foo (Developer Direct Download)",
            app_name="Foo",
            source="https://foo.example.org/download",
            version="2.0.0",
            verified=True,
            via_agy=True,
            exact_match=True,
        )
        portable_c = discovery.AppCandidate(
            source_kind="portable",
            title="Foo (AppImage · GitHub)",
            app_name="Foo",
            source="https://github.com/foo/foo",
            asset_pattern="*x86_64*.AppImage",
            version="2.0.0",
            verified=True,
            via_agy=True,
            exact_match=True,
        )
        arch_c = discovery.AppCandidate(
            source_kind="arch",
            title="foo (Arch extra)",
            app_name="foo",
            source="foo",
            version="2.0.0-1",
            verified=True,
            exact_match=True,
        )

        with (
            mock.patch(
                "appima.core.discovery.search_via_agy",
                return_value=([portable_c, direct_c], "", False),
            ),
            mock.patch(
                "appima.core.discovery.search_arch_official",
                return_value=[arch_c],
            ),
        ):
            res = discovery.discover_app_sources("foo", use_agy=True)
            self.assertEqual(
                [c.source_kind for c in res.candidates],
                ["direct", "arch", "portable"],
            )
            self.assertTrue(res.used_agy)
            self.assertFalse(res.agy_auth_required)

    def test_discover_flags_agy_auth_required(self) -> None:
        with (
            mock.patch(
                "appima.core.discovery.search_via_agy",
                return_value=([], "agy CLI is not connected to your account yet.", True),
            ),
            mock.patch("appima.core.discovery.search_arch_official", return_value=[]),
            mock.patch(
                "appima.core.discovery.search_github_releases", return_value=([], "")
            ),
        ):
            res = discovery.discover_app_sources("obsidian", use_agy=True)
            self.assertTrue(res.agy_auth_required)
            self.assertFalse(res.used_agy)


if __name__ == "__main__":
    unittest.main()
