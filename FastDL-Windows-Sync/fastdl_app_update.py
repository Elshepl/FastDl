"""Safe self-update support for the FastDL Windows tray app."""
import hashlib
import http.client
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request


REPOSITORY = "Elshepl/FastDl"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
UPDATE_MANIFEST = "fastdl-windows-update.json"
USER_AGENT = "FastDL-Windows-Sync-Updater"
MAX_EXE_BYTES = 100 * 1024 * 1024
ASSET_PATTERN = re.compile(r"FastDL-Sync(?:-Setup)?-\d+\.\d+\.\d+\.exe")
SECURITY_WINERRORS = {225}


class UpdateError(OSError):
    """Sanitized update failure without local paths or secrets."""

    def __init__(self, stage, cause=None):
        code = getattr(cause, "winerror", None)
        if code in SECURITY_WINERRORS and stage in ("write package", "launch installer"):
            stage = "security block"
        self.stage = stage
        self.windows_code = code if type(code) is int else None
        detail = f" (WinError {self.windows_code})" if self.windows_code is not None else ""
        super().__init__(f"Update package / {stage}{detail}")


def _update_topic():
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    try:
        topic = json.loads((base / "fastdl-update-channel.json").read_text(encoding="utf-8"))["topic"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return topic if re.fullmatch(r"fastdl-update-[0-9a-f]{48}", str(topic)) else ""


def watch_release_events(stop_event, on_release):
    topic = _update_topic()
    if not topic:
        return
    url = f"https://ntfy.sh/{topic}/json"
    while not stop_event.is_set():
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=90) as response:
                # Check on reconnect too, in case a release was published offline.
                on_release()
                for line in response:
                    if stop_event.is_set():
                        return
                    if not line.strip():
                        continue
                    try:
                        if json.loads(line.decode("utf-8")).get("event") == "message":
                            on_release()
                    except (UnicodeDecodeError, ValueError):
                        continue
        except Exception:
            stop_event.wait(5)


def _read(url, limit, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("The update file exceeds the allowed size.")
    return data


def check_latest_release(current_version, timeout=30):
    data = json.loads(_read(
        f"{RELEASES_URL}/latest/download/{UPDATE_MANIFEST}", 4096, timeout
    ).decode("utf-8"))
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("The Windows update manifest has an invalid FastDL version.")
    if version == current_version:
        return None
    asset = data.get("asset")
    if asset is None:
        asset = f"FastDL-Sync-{version}.exe"
    elif not isinstance(asset, str) or not ASSET_PATTERN.fullmatch(asset):
        raise ValueError("The Windows update manifest has an invalid installer name.")
    mode = data.get("mode")
    if mode not in ("installer", "portable"):
        mode = "installer" if asset.startswith("FastDL-Sync-Setup-") else "portable"
    exe_url = f"{RELEASES_URL}/download/v{version}/{asset}"
    return {
        "version": version,
        "asset": asset,
        "mode": mode,
        "exe_url": exe_url,
        "checksum_url": exe_url + ".sha256",
    }


def download_update(release):
    try:
        data = _read(release["exe_url"], MAX_EXE_BYTES)
        checksum = _read(release["checksum_url"], 256).decode("ascii", "strict")
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise UpdateError("download package", error) from error
    match = re.match(r"([0-9a-fA-F]{64})\s+", checksum)
    if not match or hashlib.sha256(data).hexdigest().lower() != match.group(1).lower():
        raise UpdateError("verify checksum")
    filename = release.get("asset") or f"FastDL-Sync-Setup-{release['version']}.exe"
    if not ASSET_PATTERN.fullmatch(filename):
        raise UpdateError("verify checksum")
    path = Path(tempfile.gettempdir()) / filename
    try:
        path.write_bytes(data)
    except OSError as error:
        raise UpdateError("write package", error) from error
    return str(path)


def start_installer(downloaded_path):
    """Launch the verified Inno Setup installer silently without shell scripts."""
    path = Path(downloaded_path)
    try:
        if not path.is_file():
            raise FileNotFoundError("Installer file is missing.")
        subprocess.Popen(
            [str(path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            close_fds=True,
        )
    except OSError as error:
        raise UpdateError("launch installer", error) from error


def start_replacement(downloaded_path, target_path, parent_pid):
    """Start the downloaded update (silent installer for setup packages)."""
    start_installer(downloaded_path)
