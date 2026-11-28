"""
Update Checker - Check GitHub releases and self-update
"""

import os
import sys
import json
import logging
import platform
import re
import subprocess
from typing import Optional, Callable, Dict
from packaging.version import Version, InvalidVersion

import requests

from ytdlp_gui import __version__

GITHUB_REPO = "vokrob/yt-dlp-gui"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_ATOM = f"https://github.com/{GITHUB_REPO}/releases.atom"
RELEASES_LATEST = f"https://github.com/{GITHUB_REPO}/releases/latest"


class UpdateChecker:
    """Check for updates and apply them"""

    def __init__(self, settings_manager=None):
        self.logger = logging.getLogger(__name__)
        self._current_version = self._parse_version(__version__)
        self._settings = settings_manager

    def _parse_version(self, version_str: str) -> Optional[Version]:
        try:
            return Version(version_str)
        except InvalidVersion:
            return None

    def is_frozen(self) -> bool:
        return getattr(sys, 'frozen', False)

    def _load_cache(self) -> Optional[Dict]:
        """Load cached update info from settings.

        The cache is used for conditional requests and as an offline fallback,
        so it is not gated by age. A cache produced by an older build must be
        discarded, otherwise the "Update" button keeps showing forever after
        a successful self-update.
        """
        if not self._settings:
            return None
        try:
            cached = self._settings.get('latest_update_info', '')
            if not cached:
                return None

            info = json.loads(cached)
            if info.get("current_version") != __version__:
                self.logger.info(
                    "Discarding update cache from a different version "
                    f"({info.get('current_version')} != {__version__})"
                )
                return None

            return info
        except Exception as e:
            self.logger.warning(f"Failed to load update cache: {e}")
        return None

    def _save_cache(self, info: dict):
        """Save update info to settings cache and persist it immediately."""
        if not self._settings:
            return
        try:
            self._settings.set('latest_update_info', json.dumps(info))
            self._settings.save_settings()
        except Exception as e:
            self.logger.warning(f"Failed to save update cache: {e}")

    def _latest_tag_from_atom(self) -> Optional[str]:
        resp = requests.get(RELEASES_ATOM, timeout=10)
        resp.raise_for_status()
        match = re.search(r"<entry>.*?<title>([^<]+)</title>", resp.text, re.S)
        return match.group(1).strip() if match else None

    def _latest_tag_from_redirect(self) -> Optional[str]:
        resp = requests.get(RELEASES_LATEST, timeout=10, allow_redirects=False)
        if resp.status_code not in (301, 302, 303, 307, 308):
            return None
        location = resp.headers.get("Location", "")
        match = re.search(r"/releases/tag/([^/?#]+)", location)
        return match.group(1) if match else None

    def _check_fallback(self) -> Optional[Dict]:
        """Read the latest release tag without the rate-limited GitHub API."""
        for source in (self._latest_tag_from_atom, self._latest_tag_from_redirect):
            try:
                tag = source()
                if not tag:
                    continue
                latest_version = self._parse_version(tag.lstrip("v"))
                if not latest_version:
                    continue
                result = {
                    "available": False,
                    "current_version": __version__,
                    "latest_version": tag.lstrip("v"),
                    "release_notes": "",
                    "release_url": f"https://github.com/{GITHUB_REPO}/releases/tag/{tag}",
                }
                if self._current_version and latest_version > self._current_version:
                    result["available"] = True
                    result["download_url"] = (
                        f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/yt-dlp-gui.exe"
                    )
                self.logger.info(f"Update check: fallback found {tag}")
                return result
            except Exception as e:
                self.logger.warning(f"Update fallback failed: {e}")
        return None

    def _failed_result(self, cached: Optional[Dict], reason) -> Dict:
        fallback = self._check_fallback()
        if fallback is not None:
            self._save_cache(fallback)
            return fallback

        if cached is not None:
            result = dict(cached)
            result["check_failed"] = True
            self.logger.warning(
                f"Update check failed, using cached result: {reason}"
            )
            return result

        self.logger.warning(f"Failed to check for updates: {reason}")
        return {
            "available": False,
            "current_version": __version__,
            "latest_version": __version__,
            "check_failed": True,
        }

    def check(self) -> Optional[Dict]:
        """Check GitHub for the latest release.

        The cached result is revalidated with ETag on every call, so a release
        published after the previous check is detected without waiting for a
        cache TTL. If the API is blocked by a rate limit or a network error,
        the releases feed is used as a fallback. If that fails too, the cached
        result is returned with check_failed set.
        """
        cached = self._load_cache()

        headers = {"Accept": "application/json"}
        if cached and cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]

        try:
            resp = requests.get(
                GITHUB_API,
                timeout=10,
                headers=headers
            )

            if resp.status_code == 304:
                if cached is not None:
                    self.logger.info("Update check: release unchanged (304)")
                    self._save_cache(cached)
                    return cached
                self.logger.warning("Update check returned 304 without cached data")
                return self._failed_result(None, "304 without cached data")

            resp.raise_for_status()
            data = resp.json()

            tag = data.get("tag_name", "")
            latest_version = self._parse_version(tag.lstrip("v"))

            if not latest_version:
                self.logger.warning(f"Could not parse latest version tag: {tag}")
                return self._failed_result(cached, f"invalid tag {tag}")

            result = {
                "available": False,
                "current_version": __version__,
                "latest_version": tag.lstrip("v"),
                "release_notes": data.get("body", ""),
                "release_url": data.get("html_url", ""),
            }

            etag = resp.headers.get("ETag")
            if etag:
                result["etag"] = etag

            if self._current_version and latest_version > self._current_version:
                asset_url = self._find_asset(data)
                if not asset_url:
                    self.logger.warning("No matching asset found for this platform")
                    self._save_cache(result)
                    return result

                result["available"] = True
                result["download_url"] = asset_url

            self._save_cache(result)
            return result

        except requests.RequestException as e:
            return self._failed_result(cached, e)
        except (KeyError, json.JSONDecodeError) as e:
            return self._failed_result(cached, e)

    def _find_asset(self, release_data: dict) -> Optional[str]:
        """Find the download URL for the current platform"""
        system = platform.system()

        if system == "Windows":
            suffix = ".exe"
        elif system == "Darwin":
            suffix = "macos-amd64"
        elif system == "Linux":
            suffix = "linux-amd64"
        else:
            return None

        for asset in release_data.get("assets", []):
            name = asset.get("name", "")
            if name.endswith(suffix):
                return asset.get("browser_download_url")

        return None

    def download_update(
        self, url: str, dest_dir: str,
        progress_callback: Optional[Callable] = None
    ) -> Optional[str]:
        """Download executable directly. Returns path to exe."""
        os.makedirs(dest_dir, exist_ok=True)

        system = platform.system()
        exe_name = "yt-dlp-gui.exe" if system == "Windows" else "yt-dlp-gui"
        exe_path = os.path.join(dest_dir, exe_name)

        try:
            resp = requests.get(url, stream=True, timeout=30)
            resp.raise_for_status()

            total_size = int(resp.headers.get("content-length", 0))
            downloaded = 0

            with open(exe_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback and total_size > 0:
                            progress_callback(downloaded / total_size)

            if system != "Windows":
                os.chmod(exe_path, 0o755)

            return exe_path

        except Exception as e:
            self.logger.error(f"Failed to download update: {e}")
            return None

    def apply_update(self, new_exe_path: str) -> None:
        """Replace old executable with new one and restart"""
        if not self.is_frozen():
            self.logger.warning("Not a frozen executable, cannot self-update")
            return

        old_exe = sys.executable
        parent_pid = os.getpid()
        update_dir = os.path.dirname(new_exe_path)

        system = platform.system()
        if system == "Windows":
            self._apply_windows(new_exe_path, old_exe, parent_pid, update_dir)
        else:
            self._apply_unix(new_exe_path, old_exe, parent_pid, update_dir)

    def _clean_env(self) -> dict:
        """Return environment without PyInstaller bootloader internals (_PYI_*).

        If these leak into the updater subprocesses, a freshly launched copy of
        this exe inherits them and PyInstaller 6.22.1+ treats it as a child of
        a onefile process, then fails parent-process validation with
        "Security validation failure: parent process has different executable!".
        """
        return {
            key: value
            for key, value in os.environ.items()
            if not key.startswith('_PYI_')
        }

    def _apply_windows(self, new_exe: str, old_exe: str, parent_pid: int, update_dir: str):
        ps_script = (
            f"$parent = {parent_pid}\n"
            f'$new = "{new_exe}"\n'
            f'$old = "{old_exe}"\n'
            f'$dir = "{update_dir}"\n'
            "while (Get-Process -Id $parent -ErrorAction SilentlyContinue) {\n"
            "    Start-Sleep -Milliseconds 500\n"
            "}\n"
            "Start-Sleep -Seconds 1\n"
            "try {\n"
            "    Copy-Item -Path $new -Destination $old -Force\n"
            "    Start-Process $old\n"
            "    Remove-Item -Path $dir -Recurse -Force -ErrorAction SilentlyContinue\n"
            "} catch {\n"
            "    Write-Error $_\n"
            "    Start-Sleep -Seconds 5\n"
            "}\n"
        )
        ps_file = os.path.join(update_dir, "updater.ps1")
        with open(ps_file, "w") as f:
            f.write(ps_script)

        subprocess.Popen([
            "powershell.exe",
            "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden",
            "-File", ps_file
        ], env=self._clean_env())

    def _apply_unix(self, new_exe: str, old_exe: str, parent_pid: int, update_dir: str):
        sh_script = (
            "#!/bin/bash\n"
            f"parent={parent_pid}\n"
            f'new="{new_exe}"\n'
            f'old="{old_exe}"\n'
            f'dir="{update_dir}"\n'
            "while kill -0 $parent 2>/dev/null; do sleep 1; done\n"
            "sleep 1\n"
            'cp "$new" "$old"\n'
            'chmod +x "$old"\n'
            '"$old" &\n'
            'rm -rf "$dir"\n'
        )
        sh_file = os.path.join(update_dir, "updater.sh")
        with open(sh_file, "w") as f:
            f.write(sh_script)
        os.chmod(sh_file, 0o755)
        subprocess.Popen(["bash", sh_file], start_new_session=True, env=self._clean_env())
