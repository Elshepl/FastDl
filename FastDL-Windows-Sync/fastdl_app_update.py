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
BETA_FEED = f"https://raw.githubusercontent.com/{REPOSITORY}/beta-feed/update.json"
CHANNELS = ("stable", "beta")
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


def watch_release_events(stop_event, on_release, channel='stable'):
    topic = _update_topic()
    if not topic:
        return
    if channel == "beta":
        topic = "fastdl-beta-" + topic.removeprefix("fastdl-update-")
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


def update_preference(directory, channel=None):
    path = Path(directory) / "update-channel.txt"
    if channel is not None:
        if channel not in CHANNELS:
            raise ValueError("Invalid update channel.")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(channel, encoding="ascii")
        temporary.replace(path)
        return channel
    try:
        stored = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "stable"
    return stored if stored in CHANNELS else "stable"


def check_latest_release(current_version, timeout=30, channel="stable", installed_channel="stable"):
    if channel not in CHANNELS:
        raise ValueError("Invalid update channel.")
    url = BETA_FEED if channel == "beta" else f"{RELEASES_URL}/latest/download/{UPDATE_MANIFEST}"
    data = json.loads(_read(url, 4096, timeout))
    version = data.get("version") if isinstance(data, dict) else None
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", version)
            or data.get("channel", "stable") != channel):
        raise ValueError("The Windows update manifest has an invalid FastDL version or channel.")
    target = tuple(map(int, version.split(".")))
    current = tuple(map(int, current_version.split(".")))
    rollback = channel == "stable" and installed_channel == "beta" and target < current
    if rollback and target < (1, 8, 1):
        raise ValueError("This stable release predates update channels.")
    if not rollback and target <= current:
        return None
    asset = f"FastDL-Sync-Setup-{version}.exe"
    if data.get("asset") != asset or data.get("mode") != "installer":
        raise ValueError("The Windows update manifest has an invalid installer.")
    tag = f"beta-v{version}" if channel == "beta" else f"v{version}"
    exe_url = f"{RELEASES_URL}/download/{tag}/{asset}"
    return {
        "version": version, "channel": channel, "rollback": rollback,
        "asset": asset, "mode": "installer",
        "exe_url": exe_url, "checksum_url": exe_url + ".sha256",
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
