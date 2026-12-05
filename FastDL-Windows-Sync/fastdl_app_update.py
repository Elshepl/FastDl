"""Safe self-update support for the FastDL Windows tray app."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request


REPOSITORY = "Elshepl/FastDl"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
UPDATE_MANIFEST = "fastdl-windows-update.json"
USER_AGENT = "FastDL-Windows-Sync-Updater"
MAX_EXE_BYTES = 100 * 1024 * 1024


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
    exe_url = f"{RELEASES_URL}/download/v{version}/FastDL-Sync-{version}.exe"
    return {"version": version, "exe_url": exe_url, "checksum_url": exe_url + ".sha256"}


def download_update(release):
    data = _read(release["exe_url"], MAX_EXE_BYTES)
    checksum = _read(release["checksum_url"], 256).decode("ascii", "strict")
    match = re.match(r"([0-9a-fA-F]{64})\s+", checksum)
    if not match or hashlib.sha256(data).hexdigest().lower() != match.group(1).lower():
        raise ValueError("The update checksum is invalid. The current app was not changed.")
    path = Path(tempfile.gettempdir()) / f"FastDL-Sync-{release['version']}.download.exe"
    path.write_bytes(data)
    return str(path)


def start_replacement(downloaded_path, target_path, parent_pid):
    script = r'''param([string]$Source,[string]$Target,[int]$ParentPid)
$ErrorActionPreference = 'Stop'
while (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) { Start-Sleep -Milliseconds 400 }
# The old one-file process deletes its temporary runtime as it exits.
# A replacement or rollback must start with a fresh runtime.
$env:PYINSTALLER_RESET_ENVIRONMENT = '1'
$Backup = "$Target.fastdl-backup"
try {
    if (Test-Path -LiteralPath $Target) { Move-Item -LiteralPath $Target -Destination $Backup -Force }
    Move-Item -LiteralPath $Source -Destination $Target -Force
    Start-Process -FilePath $Target -ArgumentList '--startup'
    Remove-Item -LiteralPath $Backup -Force -ErrorAction SilentlyContinue
} catch {
    if (Test-Path -LiteralPath $Backup) {
        Remove-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue
        Move-Item -LiteralPath $Backup -Destination $Target -Force
    }
    if (Test-Path -LiteralPath $Target) { Start-Process -FilePath $Target -ArgumentList '--startup' }
    throw
} finally {
    Remove-Item -LiteralPath $Source -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
}'''
    script_path = Path(tempfile.gettempdir()) / f"fastdl-update-{parent_pid}.ps1"
    script_path.write_text(script, encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                      "-File", str(script_path), str(downloaded_path), str(target_path),
                      str(parent_pid)], close_fds=True, creationflags=flags)
