"""On-demand AI-assisted app source discovery and live verification for appima.

No static app catalog. Discovers and live-verifies Linux install sources on
demand in strict priority order:
  1. Developer Direct — official download from the developer's site or release
  2. Official Arch Repo — Core / Extra packages only (installed via pacman)
  3. AppImage / Archive — portable .AppImage or Linux compressed archives

Strictly excludes Snap, Flatpak, AUR, .deb, and .rpm sources.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from appima.core.downloader import USER_AGENT, fetch_json, get_ssl_context
from appima.core.models import ProviderError
from appima.core.runtime import clean_subprocess_env
from appima.providers.base import normalize_version
from appima.providers.direct_url import DirectUrlProvider
from appima.providers.github import _host_arch_aliases, parse_github_repo

ARCH_MIRROR_BASE = "https://geo.mirror.pkgbuild.com"
ARCH_SEARCH_API = "https://archlinux.org/packages/search/json/"
GITHUB_API = "https://api.github.com"

SOURCE_PRIORITY = {
    "direct": 1,
    "arch": 2,
    "portable": 3,
}

SOURCE_LABELS = {
    "direct": "1. Developer Direct",
    "arch": "2. Official Arch Repo",
    "portable": "3. AppImage / Archive",
}

_ARCHIVE_EXTS = (
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".txz",
    ".tar.bz2",
    ".tbz2",
    ".zip",
)

_IGNORED_ASSET_EXTS = (
    ".sha256",
    ".sha256sum",
    ".sha512",
    ".md5",
    ".sig",
    ".asc",
    ".zsync",
    ".blockmap",
    ".txt",
    ".json",
)

_NON_LINUX_TOKENS = (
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
    ".snap",
    ".flatpak",
    "source",
)

_FORBIDDEN_HOST_TOKENS = (
    "aur.archlinux.org",
    "snapcraft.io",
    "flathub.org",
    ".snap",
    ".flatpak",
    ".deb",
    ".rpm",
)

_ARCH_PKG_RE = re.compile(r"^[a-z0-9@._+-]+$")
_ARCH_LANG_PACK_RE = re.compile(
    r"-(?:help|lang|i18n|l10n|fresh|still)-[a-z]{2,3}(?:-[a-z]{2,4})?$"
)

_TERMINAL_CANDIDATES = (
    "konsole",
    "alacritty",
    "kitty",
    "ghostty",
    "wezterm",
    "gnome-terminal",
    "xfce4-terminal",
    "mate-terminal",
    "tilix",
    "foot",
    "xterm",
)

_AGY_JSON_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "source_kind": {
                            "type": "string",
                            "enum": ["direct", "arch", "portable"],
                        },
                        "name": {"type": "string"},
                        "arch_package": {"type": "string"},
                        "url": {"type": "string"},
                        "asset_pattern": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["source_kind", "name", "reason"],
                },
            }
        },
        "required": ["candidates"],
    },
    separators=(",", ":"),
)


@dataclass(frozen=True)
class AppCandidate:
    """A single live-verified installation source candidate."""

    source_kind: str  # "direct" | "arch" | "portable"
    title: str
    app_name: str
    source: str  # URL / GitHub repo URL (for appima) or package name (for arch)
    asset_pattern: str = ""
    version: str = ""
    description: str = ""
    url: str = ""
    verified: bool = False
    via_agy: bool = False
    exact_match: bool = False

    @property
    def is_arch(self) -> bool:
        return self.source_kind == "arch"

    @property
    def priority(self) -> int:
        return SOURCE_PRIORITY.get(self.source_kind, 99)

    @property
    def badge(self) -> str:
        return SOURCE_LABELS.get(self.source_kind, self.source_kind)


@dataclass(frozen=True)
class AgyStatus:
    """Installation and authentication state of the local `agy` CLI."""

    installed: bool
    binary: Path | None
    authenticated: bool
    message: str = ""


@dataclass
class DiscoveryResult:
    """Outcome of a discovery query."""

    query: str
    candidates: list[AppCandidate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    used_agy: bool = False
    agy_auth_required: bool = False


# ==============================================================================
# Sanitization & agy CLI Detection / Auth Status
# ==============================================================================
def sanitize_arch_package_name(raw: str) -> str:
    """Return a strictly validated Arch package name, or empty string if invalid."""
    clean = raw.strip().lower()
    if not clean or clean.startswith("-") or len(clean) > 128:
        return ""
    if not _ARCH_PKG_RE.match(clean):
        return ""
    return clean


def find_agy_cli(extra_search_dirs: list[Path] | None = None) -> Path | None:
    """Locate the Antigravity CLI (`agy`) on the host system."""
    env = clean_subprocess_env()
    found = shutil.which("agy", path=env.get("PATH"))
    if found:
        return Path(found)

    candidates = [
        Path.home() / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/usr/bin/agy"),
    ]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path

    # Shallow check inside managed apps directories (e.g. ~/Apps/antigravity/...)
    for base in extra_search_dirs or []:
        if not base.is_dir():
            continue
        try:
            for child in base.iterdir():
                if not child.is_dir():
                    continue
                for rel in ("agy", "bin/agy"):
                    cand = child / rel
                    if cand.is_file() and os.access(cand, os.X_OK):
                        return cand
        except OSError:
            continue
    return None


def check_agy_status(
    agy_bin: Path | None = None,
    *,
    extra_search_dirs: list[Path] | None = None,
    timeout: int = 8,
) -> AgyStatus:
    """Check whether `agy` CLI is installed and currently signed in."""
    binary = agy_bin or find_agy_cli(extra_search_dirs=extra_search_dirs)
    if not binary:
        return AgyStatus(
            installed=False,
            binary=None,
            authenticated=False,
            message="Antigravity CLI (agy) is not installed.",
        )

    try:
        proc = subprocess.run(
            [str(binary), "login", "--status"],
            env=clean_subprocess_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return AgyStatus(
            installed=True,
            binary=binary,
            authenticated=False,
            message="Timed out checking agy account status.",
        )
    except OSError as exc:
        return AgyStatus(
            installed=True,
            binary=binary,
            authenticated=False,
            message=f"Could not run agy CLI ({exc}).",
        )

    combined = "\n".join(
        part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip()
    )
    if proc.returncode == 0:
        return AgyStatus(
            installed=True,
            binary=binary,
            authenticated=True,
            message=combined or "Connected to your Antigravity account.",
        )
    return AgyStatus(
        installed=True,
        binary=binary,
        authenticated=False,
        message=combined or "agy is not connected to your account yet.",
    )


# ==============================================================================
# Terminal Emulator Launchers (agy login & sudo pacman -S)
# ==============================================================================
def find_terminal_emulator() -> tuple[str, Path] | None:
    """Locate an available desktop terminal emulator (preferring KDE Konsole)."""
    env = clean_subprocess_env()
    search_path = env.get("PATH")

    env_term = env.get("TERMINAL", "").strip()
    if env_term:
        term_bin = shutil.which(env_term, path=search_path)
        if term_bin:
            p = Path(term_bin)
            return p.name, p

    for name in _TERMINAL_CANDIDATES:
        found = shutil.which(name, path=search_path)
        if found:
            return name, Path(found)
    return None


def build_terminal_command(
    term_name: str,
    term_path: Path,
    shell_script: str,
    *,
    title: str = "",
) -> list[str]:
    """Build argv to run a bash script inside the given terminal emulator."""
    low = term_name.lower()
    bash_argv = ["bash", "-c", shell_script]
    exe = str(term_path)

    if low == "konsole":
        # Konsole runs the command after -e; keep prompt inside script for clean exit
        return [exe, "-e", *bash_argv]
    if low == "gnome-terminal":
        cmd = [exe]
        if title:
            cmd.extend(["--title", title])
        cmd.extend(["--", *bash_argv])
        return cmd
    if low == "xfce4-terminal":
        cmd = [exe]
        if title:
            cmd.extend(["--title", title])
        cmd.extend(["-x", *bash_argv])
        return cmd
    if low == "kitty":
        cmd = [exe]
        if title:
            cmd.extend(["--title", title])
        cmd.extend(bash_argv)
        return cmd
    if low == "wezterm":
        return [exe, "start", "--", *bash_argv]
    if low in ("alacritty", "ghostty"):
        cmd = [exe]
        if title:
            cmd.extend(["--title", title])
        cmd.extend(["-e", *bash_argv])
        return cmd
    if low == "xterm":
        cmd = [exe]
        if title:
            cmd.extend(["-T", title])
        cmd.extend(["-e", *bash_argv])
        return cmd
    return [exe, "-e", *bash_argv]


def _spawn_in_terminal(shell_script: str, *, title: str) -> tuple[bool, str]:
    term = find_terminal_emulator()
    if not term:
        return (
            False,
            "No supported terminal emulator found (tried konsole, alacritty, kitty, gnome-terminal, xterm).",
        )
    term_name, term_path = term
    cmd = build_terminal_command(term_name, term_path, shell_script, title=title)
    try:
        subprocess.Popen(
            cmd,
            env=clean_subprocess_env(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        return False, f"Failed to launch {term_name}: {exc}"
    return True, term_name


def launch_agy_login_in_terminal(
    agy_bin: Path | None = None,
    *,
    extra_search_dirs: list[Path] | None = None,
) -> tuple[bool, str]:
    """Open `agy login` in a desktop terminal so the user can connect their account."""
    binary = agy_bin or find_agy_cli(extra_search_dirs=extra_search_dirs)
    if not binary:
        return False, "Antigravity CLI (agy) was not found on this machine."

    quoted_bin = shlex.quote(str(binary))
    script = (
        f"echo 'Connecting Antigravity CLI (agy) to your account...'; echo; "
        f"{quoted_bin} login; rc=$?; echo; "
        f"if [ $rc -eq 0 ]; then "
        f"echo 'Account connected. You can close this window and retry in appima.'; "
        f"else echo \"agy login exited with status $rc.\"; fi; "
        f"read -r -p 'Press Enter to close...' _"
    )
    ok, info = _spawn_in_terminal(script, title="Sign in to Antigravity (agy)")
    if not ok:
        return False, info
    return True, f"Opened {info} to run 'agy login'. Complete sign-in there, then search again."


def launch_pacman_install_in_terminal(package_name: str) -> tuple[bool, str]:
    """Open a terminal running `sudo pacman -S <package>` for an Official Arch package."""
    clean_pkg = sanitize_arch_package_name(package_name)
    if not clean_pkg:
        return False, f"Invalid Arch package name: {package_name!r}"

    env = clean_subprocess_env()
    if not shutil.which("pacman", path=env.get("PATH")):
        return (
            False,
            f"'pacman' is not installed on this system.\n\n"
            f"On Arch / KDE Linux, install this package with:\n"
            f"sudo pacman -S {clean_pkg}",
        )

    quoted_pkg = shlex.quote(clean_pkg)
    script = (
        f"echo 'Installing Official Arch package: {clean_pkg}'; echo; "
        f"sudo pacman -S -- {quoted_pkg}; rc=$?; echo; "
        f"if [ $rc -eq 0 ]; then "
        f"echo 'Installation complete.'; "
        f"else echo \"pacman exited with status $rc.\"; fi; "
        f"read -r -p 'Press Enter to close...' _"
    )
    ok, info = _spawn_in_terminal(script, title=f"Install {clean_pkg} (pacman)")
    if not ok:
        return False, info
    return True, f"Opened {info} to run: sudo pacman -S {clean_pkg}"


# ==============================================================================
# Authoritative Official Arch Linux (Core / Extra ONLY — Zero AUR)
# ==============================================================================
_ARCH_DB_CACHE: list[tuple[str, str, str, str, str]] | None = None
_ARCH_DB_LOCK = threading.Lock()


def _parse_arch_db_tar(
    db_path: Path, repo_name: str
) -> list[tuple[str, str, str, str, str]]:
    """Parse an official Arch pacman sync .db archive into (repo, name, ver, desc, url)."""
    entries: list[tuple[str, str, str, str, str]] = []
    try:
        with tarfile.open(db_path, "r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile() or not member.name.endswith("/desc"):
                    continue
                fh = tf.extractfile(member)
                if fh is None:
                    continue
                raw = fh.read().decode("utf-8", errors="replace")
                section = ""
                fields: dict[str, list[str]] = {}
                for line in raw.splitlines():
                    line = line.strip()
                    if line.startswith("%") and line.endswith("%"):
                        section = line[1:-1]
                    elif section and line:
                        fields.setdefault(section, []).append(line)
                name = (fields.get("NAME") or [""])[0]
                ver = (fields.get("VERSION") or [""])[0]
                desc = (fields.get("DESC") or [""])[0]
                url = (fields.get("URL") or [""])[0]
                if name:
                    entries.append((repo_name, name, ver, desc, url))
    except Exception:
        return []
    return entries


def _ensure_arch_db_index(
    cache_dir: Path | None = None,
) -> list[tuple[str, str, str, str, str]]:
    """Load official Arch core + extra package index (local pacman DB or cached mirror)."""
    global _ARCH_DB_CACHE
    with _ARCH_DB_LOCK:
        if _ARCH_DB_CACHE is not None:
            return _ARCH_DB_CACHE

        entries: list[tuple[str, str, str, str, str]] = []
        local_sync = Path("/var/lib/pacman/sync")
        if (local_sync / "core.db").is_file() and (local_sync / "extra.db").is_file():
            entries.extend(_parse_arch_db_tar(local_sync / "core.db", "core"))
            entries.extend(_parse_arch_db_tar(local_sync / "extra.db", "extra"))
        else:
            db_cache_dir = (
                (cache_dir / "arch-db")
                if cache_dir is not None
                else (Path.home() / ".cache" / "appima" / "arch-db")
            )
            db_cache_dir.mkdir(parents=True, exist_ok=True)
            now = time.time()
            ctx = get_ssl_context()
            for repo in ("core", "extra"):
                db_file = db_cache_dir / f"{repo}.db"
                stale = (not db_file.is_file()) or (
                    (now - db_file.stat().st_mtime) > 86400
                )
                if stale:
                    url = f"{ARCH_MIRROR_BASE}/{repo}/os/x86_64/{repo}.db"
                    tmp = db_file.with_suffix(".db.tmp")
                    try:
                        req = urllib.request.Request(
                            url, headers={"User-Agent": USER_AGENT}
                        )
                        with (
                            urllib.request.urlopen(req, timeout=20, context=ctx) as resp,
                            tmp.open("wb") as out,
                        ):
                            shutil.copyfileobj(resp, out)
                        tmp.replace(db_file)
                    except Exception:
                        tmp.unlink(missing_ok=True)
                if db_file.is_file():
                    entries.extend(_parse_arch_db_tar(db_file, repo))

        if entries:
            _ARCH_DB_CACHE = entries
        return entries


def _make_arch_candidate(
    repo: str,
    pkgname: str,
    ver: str,
    desc: str,
    url: str,
    query_slug: str,
    *,
    via_agy: bool = False,
) -> AppCandidate:
    exact = pkgname == query_slug or pkgname in (
        f"{query_slug}-fresh",
        f"{query_slug}-desktop",
        f"{query_slug}-client",
    )
    return AppCandidate(
        source_kind="arch",
        title=f"{pkgname} (Arch {repo})",
        app_name=pkgname,
        source=pkgname,
        version=ver,
        description=desc
        or f"Official Arch Linux {repo} repository package (installed via pacman).",
        url=url or f"https://archlinux.org/packages/{repo}/x86_64/{pkgname}/",
        verified=True,
        via_agy=via_agy,
        exact_match=exact,
    )


def lookup_arch_package_exact(
    pkgname: str, *, cache_dir: Path | None = None
) -> AppCandidate | None:
    """Verify whether a package name exists in official Arch Core or Extra repos."""
    clean = sanitize_arch_package_name(pkgname)
    if not clean:
        return None

    index = _ensure_arch_db_index(cache_dir=cache_dir)
    for repo, name, ver, desc, url in index:
        if name == clean:
            return _make_arch_candidate(repo, name, ver, desc, url, clean)

    if not index:
        params = urllib.parse.urlencode(
            [("name", clean), ("repo", "Core"), ("repo", "Extra")]
        )
        try:
            data = fetch_json(f"{ARCH_SEARCH_API}?{params}", timeout=10)
            for pkg in (data.get("results") if isinstance(data, dict) else []) or []:
                repo = str(pkg.get("repo") or "").lower()
                if (
                    repo in ("core", "extra")
                    and str(pkg.get("pkgname") or "").lower() == clean
                ):
                    ver = f"{pkg.get('pkgver', '')}-{pkg.get('pkgrel', '')}".strip("-")
                    return _make_arch_candidate(
                        repo,
                        clean,
                        ver,
                        str(pkg.get("pkgdesc") or ""),
                        str(pkg.get("url") or ""),
                        clean,
                    )
        except Exception:
            pass
    return None


def search_arch_official(
    query: str,
    *,
    max_results: int = 6,
    cache_dir: Path | None = None,
) -> list[AppCandidate]:
    """Search official Arch Linux Core & Extra repositories (strictly zero AUR)."""
    q = query.strip()
    if not q:
        return []
    slug = re.sub(r"[^a-z0-9._+-]+", "-", q.lower()).strip("-")
    q_lower = q.lower()
    found: dict[str, AppCandidate] = {}

    if slug:
        exact = lookup_arch_package_exact(slug, cache_dir=cache_dir)
        if exact:
            found[exact.source] = exact

    index = _ensure_arch_db_index(cache_dir=cache_dir)
    scored: list[tuple[int, AppCandidate]] = []
    if index:
        tokens = [t for t in re.split(r"[\s_-]+", q_lower) if t]
        wants_python = "python" in q_lower
        for repo, name, ver, desc, url in index:
            if name in found:
                continue
            if any(
                name.endswith(sfx)
                for sfx in (
                    "-docs",
                    "-doc",
                    "-headers",
                    "-devel",
                    "-i18n",
                    "-l10n",
                    "-icon-theme",
                )
            ):
                continue
            if (
                "-i18n-" in name
                or "-l10n-" in name
                or "-help-" in name
                or _ARCH_LANG_PACK_RE.search(name)
            ):
                continue
            if not wants_python and name.startswith("python-"):
                continue

            desc_l = desc.lower()
            if name == slug:
                score = 0
            elif slug and (name.startswith(slug + "-") or name == slug.replace("-", "")):
                score = 1
            elif slug and slug in name:
                score = 2
            elif tokens and all(tok in name for tok in tokens):
                score = 2
            elif q_lower in desc_l:
                score = 3
            else:
                continue
            cand = _make_arch_candidate(repo, name, ver, desc, url, slug)
            scored.append((score, cand))

    scored.sort(key=lambda pair: (pair[0], len(pair[1].source), pair[1].source))
    out = list(found.values())
    limit = min(max_results, len(out) + 3) if out else max_results
    for _score, cand in scored:
        if len(out) >= limit:
            break
        out.append(cand)
    return out


# ==============================================================================
# Live GitHub Releases & Direct URL Verification
# ==============================================================================
def _github_headers(token: str = "") -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json"}
    tok = token.strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return headers


def _pick_release_assets(
    assets: list[dict],
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    """Return ((archive_name, glob), (appimage_name, glob)) for current Linux arch."""
    preferred_arch, excluded_arch = _host_arch_aliases()
    archive_pick: tuple[str, str] | None = None
    appimage_pick: tuple[str, str] | None = None

    for asset in assets:
        name = str(asset.get("name") or "")
        low = name.lower()
        if not name or low.endswith(_IGNORED_ASSET_EXTS):
            continue
        if any(tok in low for tok in _NON_LINUX_TOKENS):
            continue
        if any(tok in low for tok in excluded_arch):
            continue

        matches_arch = any(tok in low for tok in preferred_arch)
        is_linux = "linux" in low or matches_arch

        if low.endswith(".appimage"):
            if appimage_pick is None or matches_arch:
                arch_tok = next((t for t in preferred_arch if t in low), "")
                pattern = f"*{arch_tok}*.AppImage" if arch_tok else "*.AppImage"
                appimage_pick = (name, pattern)
        elif any(low.endswith(ext) for ext in _ARCHIVE_EXTS) and is_linux:
            if archive_pick is None or (matches_arch and "linux" in low):
                ext = next(e for e in _ARCHIVE_EXTS if low.endswith(e))
                arch_tok = next((t for t in preferred_arch if t in low), "")
                if arch_tok:
                    pattern = (
                        f"*linux*{arch_tok}*{ext}"
                        if "linux" in low
                        else f"*{arch_tok}*{ext}"
                    )
                else:
                    pattern = f"*linux*{ext}"
                archive_pick = (name, pattern)

    return archive_pick, appimage_pick


def inspect_github_repo_release(
    repo_url: str,
    *,
    display_name: str = "",
    github_token: str = "",
    via_agy: bool = False,
    archive_kind: str = "portable",
    appimage_kind: str = "portable",
    reason: str = "",
) -> list[AppCandidate]:
    """Inspect a GitHub repository's latest release for Linux AppImages / archives."""
    parsed = parse_github_repo(repo_url)
    if not parsed:
        return []
    owner, repo = parsed
    canonical_repo = f"https://github.com/{owner}/{repo}"
    headers = _github_headers(github_token)

    try:
        rel = fetch_json(
            f"{GITHUB_API}/repos/{owner}/{repo}/releases/latest",
            headers=headers,
            timeout=10,
        )
    except ProviderError:
        return []

    if not isinstance(rel, dict):
        return []
    tag = normalize_version(str(rel.get("tag_name") or "").strip())
    assets = rel.get("assets") or []
    if not isinstance(assets, list):
        return []

    archive_pick, appimage_pick = _pick_release_assets(assets)
    pretty_name = (
        display_name.strip() or repo.replace("-", " ").replace("_", " ").title()
    )
    out: list[AppCandidate] = []

    if appimage_pick:
        asset_name, pattern = appimage_pick
        desc = f"GitHub release AppImage `{asset_name}`."
        if reason:
            desc = f"{reason} ({desc})"
        out.append(
            AppCandidate(
                source_kind=appimage_kind,
                title=f"{pretty_name} (AppImage · GitHub)",
                app_name=pretty_name,
                source=canonical_repo,
                asset_pattern=pattern,
                version=tag,
                description=desc,
                url=canonical_repo,
                verified=True,
                via_agy=via_agy,
            )
        )

    if archive_pick:
        asset_name, pattern = archive_pick
        desc = f"GitHub release archive `{asset_name}`."
        if reason:
            desc = f"{reason} ({desc})"
        out.append(
            AppCandidate(
                source_kind=archive_kind,
                title=f"{pretty_name} (Portable Archive · GitHub)",
                app_name=pretty_name,
                source=canonical_repo,
                asset_pattern=pattern,
                version=tag,
                description=desc,
                url=canonical_repo,
                verified=True,
                via_agy=via_agy,
            )
        )
    return out


def verify_direct_url_source(
    url: str,
    *,
    app_name: str,
    source_kind: str = "direct",
    asset_pattern: str = "",
    reason: str = "",
    via_agy: bool = False,
) -> AppCandidate | None:
    """Live-verify a direct HTTPS download URL or HTML download page via DirectUrlProvider."""
    clean_url = url.strip()
    low = clean_url.lower()
    if not low.startswith("https://"):
        return None
    if any(bad in low for bad in _FORBIDDEN_HOST_TOKENS):
        return None

    provider = DirectUrlProvider()
    try:
        release = provider.resolve_latest(clean_url, asset_pattern=asset_pattern)
    except ProviderError:
        return None

    fname_low = release.filename.lower()
    dl_low = release.download_url.lower()
    if any(bad in fname_low or bad in dl_low for bad in _FORBIDDEN_HOST_TOKENS):
        return None
    is_appimage = fname_low.endswith(".appimage")
    is_archive = any(fname_low.endswith(ext) for ext in _ARCHIVE_EXTS)
    if not (is_appimage or is_archive):
        return None

    kind = source_kind if source_kind in ("direct", "portable") else "direct"
    label = (
        "Developer Direct Download"
        if kind == "direct"
        else ("AppImage" if is_appimage else "Portable Archive")
    )
    size_part = (
        f" ({release.size_bytes / (1024 * 1024):.1f} MiB)"
        if release.size_bytes
        else ""
    )
    detail = f"Verified `{release.filename}`{size_part}."
    desc = f"{reason} — {detail}" if reason else detail

    return AppCandidate(
        source_kind=kind,
        title=f"{app_name} ({label})",
        app_name=app_name,
        source=clean_url,
        asset_pattern=asset_pattern,
        version=release.version if release.version != "unknown" else "",
        description=desc,
        url=clean_url,
        verified=True,
        via_agy=via_agy,
        exact_match=True,
    )


def search_github_releases(
    query: str,
    *,
    max_repos: int = 4,
    github_token: str = "",
) -> tuple[list[AppCandidate], str]:
    """Live-search GitHub for popular matching repos shipping Linux AppImages or archives."""
    q = query.strip()
    if not q:
        return [], ""
    params = urllib.parse.urlencode(
        {"q": q, "sort": "stars", "order": "desc", "per_page": str(max_repos)}
    )
    try:
        data = fetch_json(
            f"{GITHUB_API}/search/repositories?{params}",
            headers=_github_headers(github_token),
            timeout=12,
        )
    except ProviderError as exc:
        if "HTTP 403" in str(exc):
            return [], "GitHub search API rate-limited."
        return [], f"GitHub search unavailable ({exc})."

    items = data.get("items") if isinstance(data, dict) else []
    q_slug = re.sub(r"[^a-z0-9]+", "", q.lower())
    candidates: list[AppCandidate] = []
    for item in items or []:
        html_url = str(item.get("html_url") or "")
        repo_name = str(item.get("name") or "")
        full_name = str(item.get("full_name") or "")
        repo_slug = re.sub(r"[^a-z0-9]+", "", repo_name.lower())
        if (
            q_slug
            and q_slug not in repo_slug
            and repo_slug not in q_slug
            and q_slug not in full_name.lower().replace("-", "")
        ):
            continue
        disp = (
            repo_name.replace("-releases", "")
            .replace("-desktop", "")
            .replace("-", " ")
            .strip()
            .title()
        )
        found = inspect_github_repo_release(
            html_url,
            display_name=disp,
            github_token=github_token,
            archive_kind="portable",
            appimage_kind="portable",
        )
        for cand in found:
            candidates.append(
                AppCandidate(
                    source_kind=cand.source_kind,
                    title=cand.title,
                    app_name=cand.app_name,
                    source=cand.source,
                    asset_pattern=cand.asset_pattern,
                    version=cand.version,
                    description=cand.description,
                    url=cand.url,
                    verified=cand.verified,
                    via_agy=cand.via_agy,
                    exact_match=(
                        repo_slug == q_slug or repo_slug == f"{q_slug}releases"
                    ),
                )
            )
    return candidates, ""


# ==============================================================================
# Antigravity CLI (`agy`) AI Research + Guardrail Verification
# ==============================================================================
def _parse_agy_json_output(raw_stdout: str) -> dict | None:
    """Extract the structured JSON object from `agy --output-format json` stdout."""
    text = raw_stdout.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}\s*$", text, re.DOTALL)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None

    if isinstance(obj, dict):
        if "candidates" in obj and isinstance(obj["candidates"], list):
            return obj
        for key in ("structured_output", "result", "response", "text", "output"):
            val = obj.get(key)
            if isinstance(val, dict) and "candidates" in val:
                return val
            if isinstance(val, str):
                inner = _parse_agy_json_output(val)
                if inner:
                    return inner
    return None


def search_via_agy(
    query: str,
    *,
    github_token: str = "",
    cache_dir: Path | None = None,
    extra_search_dirs: list[Path] | None = None,
    cancel_event: threading.Event | None = None,
    timeout_seconds: int = 45,
) -> tuple[list[AppCandidate], str, bool]:
    """Ask `agy` AI for install sources and live-verify every candidate.

    Returns (verified_candidates, note, auth_required).
    """
    status = check_agy_status(extra_search_dirs=extra_search_dirs)
    if not status.installed or not status.binary:
        return [], "agy CLI not installed (optional).", False
    if not status.authenticated:
        return [], "agy CLI is not connected to your account yet.", True

    arch = platform.machine() or "x86_64"
    prompt = (
        f"Find the best Linux ({arch}) installation sources for the application '{query.strip()}'. "
        "Follow this strict preference order:\n"
        "1) 'direct': closest to the app developer — official download page or direct Linux "
        ".tar.gz/.tar.xz/.zip/.AppImage URL straight from the developer's website or official "
        "developer GitHub repo (https://github.com/owner/repo). NEVER .deb or .rpm.\n"
        "2) 'arch': official Arch Linux 'core' or 'extra' repository package name ONLY "
        "(STRICTLY NO AUR packages).\n"
        "3) 'portable': official or upstream Linux AppImage or portable .tar.gz/.tar.xz/.zip "
        "(prefer GitHub repo URL https://github.com/owner/repo).\n"
        "NEVER include Snap, Flatpak, AUR, .deb, or .rpm. "
        "Return up to 4 best candidates as JSON matching the schema."
    )

    cmd = [
        str(status.binary),
        "--output-format",
        "json",
        "--disable-slash-commands",
        "--effort",
        "low",
        "--print-timeout",
        f"{timeout_seconds}s",
        "--json-schema",
        _AGY_JSON_SCHEMA,
        f"-p={prompt}",
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            env=clean_subprocess_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except OSError as exc:
        return [], f"Could not launch agy CLI ({exc}).", False

    lines: list[str] = []
    auth_needed = False
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                return [], "Cancelled.", False
            lines.append(line)
            low_line = line.lower()
            if (
                "authentication required" in low_line
                or "not signed in" in low_line
                or "accounts.google.com/o/oauth2" in low_line
            ):
                auth_needed = True
                proc.terminate()
                break
    finally:
        proc.stdout.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    if auth_needed:
        return [], "agy CLI is not connected to your account yet.", True

    parsed = _parse_agy_json_output("".join(lines))
    if not parsed:
        return [], "agy AI returned no structured candidates.", False

    verified_candidates: list[AppCandidate] = []
    for item in parsed.get("candidates") or []:
        if cancel_event and cancel_event.is_set():
            break
        if not isinstance(item, dict):
            continue
        kind = str(item.get("source_kind") or "").strip().lower()
        name = str(item.get("name") or query.strip()).strip()
        reason = str(item.get("reason") or "").strip()
        url = str(item.get("url") or "").strip()
        arch_pkg = sanitize_arch_package_name(str(item.get("arch_package") or ""))
        pattern = str(item.get("asset_pattern") or "").strip()

        combined_low = f"{kind} {url} {reason}".lower()
        if any(
            bad in combined_low
            for bad in ("aur.archlinux.org", "snapcraft", "flathub", ".snap", ".flatpak")
        ):
            continue

        if kind == "arch" and arch_pkg:
            exact = lookup_arch_package_exact(arch_pkg, cache_dir=cache_dir)
            if exact:
                verified_candidates.append(
                    AppCandidate(
                        source_kind="arch",
                        title=exact.title,
                        app_name=exact.app_name,
                        source=exact.source,
                        version=exact.version,
                        description=(
                            f"{reason} — {exact.description}"
                            if reason
                            else exact.description
                        ),
                        url=exact.url,
                        verified=True,
                        via_agy=True,
                        exact_match=True,
                    )
                )
        elif kind in ("direct", "portable") and url:
            if parse_github_repo(url):
                gh_cands = inspect_github_repo_release(
                    url,
                    display_name=name,
                    github_token=github_token,
                    via_agy=True,
                    archive_kind=kind,
                    appimage_kind=kind,
                    reason=reason,
                )
                for gc in gh_cands:
                    verified_candidates.append(
                        AppCandidate(
                            source_kind=gc.source_kind,
                            title=gc.title,
                            app_name=gc.app_name,
                            source=gc.source,
                            asset_pattern=pattern or gc.asset_pattern,
                            version=gc.version,
                            description=gc.description,
                            url=gc.url,
                            verified=True,
                            via_agy=True,
                            exact_match=True,
                        )
                    )
            else:
                direct_cand = verify_direct_url_source(
                    url,
                    app_name=name,
                    source_kind=kind,
                    asset_pattern=pattern,
                    reason=reason,
                    via_agy=True,
                )
                if direct_cand:
                    verified_candidates.append(direct_cand)

    return verified_candidates, "", False


# ==============================================================================
# Top-level Orchestrator
# ==============================================================================
def discover_app_sources(
    query: str,
    *,
    use_agy: bool = True,
    github_token: str = "",
    cache_dir: Path | None = None,
    apps_dir: Path | None = None,
    status_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> DiscoveryResult:
    """On-demand discovery ranked: Developer Direct -> Official Arch -> AppImage/Archive."""
    clean_q = query.strip()
    result = DiscoveryResult(query=clean_q)
    if not clean_q:
        return result

    extra_dirs = [apps_dir] if apps_dir is not None else None
    all_cands: list[AppCandidate] = []

    if use_agy:
        if status_cb:
            status_cb(f"Asking agy AI for install sources of '{clean_q}'…")
        agy_cands, agy_note, auth_req = search_via_agy(
            clean_q,
            github_token=github_token,
            cache_dir=cache_dir,
            extra_search_dirs=extra_dirs,
            cancel_event=cancel_event,
        )
        result.agy_auth_required = auth_req
        if not auth_req and agy_note != "agy CLI not installed (optional).":
            result.used_agy = True
        all_cands.extend(agy_cands)
        if agy_note:
            result.notes.append(agy_note)

    if cancel_event and cancel_event.is_set():
        return result

    if status_cb:
        status_cb(f"Checking Official Arch repos (core/extra) for '{clean_q}'…")
    all_cands.extend(search_arch_official(clean_q, cache_dir=cache_dir))

    if cancel_event and cancel_event.is_set():
        return result

    has_portable_or_direct = any(
        c.source_kind in ("direct", "portable") for c in all_cands
    )
    if not has_portable_or_direct:
        if status_cb:
            status_cb(f"Searching GitHub Releases for '{clean_q}'…")
        gh_cands, gh_note = search_github_releases(
            clean_q, github_token=github_token
        )
        all_cands.extend(gh_cands)
        if gh_note:
            result.notes.append(gh_note)

    # Deduplicate by (is_arch, normalized source, asset_pattern), preferring higher priority
    deduped: dict[tuple[bool, str, str], AppCandidate] = {}
    for cand in all_cands:
        key = (
            cand.is_arch,
            cand.source.strip().lower().rstrip("/"),
            cand.asset_pattern.strip().lower(),
        )
        prev = deduped.get(key)
        if (
            prev is None
            or cand.priority < prev.priority
            or (cand.priority == prev.priority and cand.via_agy and not prev.via_agy)
            or (
                cand.priority == prev.priority
                and cand.exact_match
                and not prev.exact_match
            )
        ):
            deduped[key] = cand

    result.candidates = sorted(
        deduped.values(),
        key=lambda c: (
            c.priority,
            not c.exact_match,
            not c.via_agy,
            not c.verified,
            c.title.lower(),
        ),
    )
    return result
