#!/usr/bin/env python3
"""Check and safely apply FastDL router releases from GitHub."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile


REPOSITORY = "Elshepl/FastDl"
RELEASE_PREFIX = "v"
ARCHIVE_NAME = "fastdl-router-update.zip"
CHECKSUM_NAME = ARCHIVE_NAME + ".sha256"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
BETA_FEED = f"https://raw.githubusercontent.com/{REPOSITORY}/beta-feed/update.json"
CHANNELS = ("stable", "beta")
USER_AGENT = "FastDL-Router-Updater"


def update_topic(directory=None):
    path = Path(directory or Path(__file__).resolve().parent) / "fastdl-update-channel.json"
    try:
        topic = json.loads(path.read_text(encoding="utf-8"))["topic"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return topic if re.fullmatch(r"fastdl-update-[0-9a-f]{48}", str(topic)) else ""


def _request(url, limit, accept=None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=15, context=ssl.create_default_context()) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("GitHub response exceeds the allowed size.")
    return data


def _version_tuple(value):
    match = re.fullmatch(r"(?:router-v|v)?(\d+)\.(\d+)\.(\d+)", str(value).strip())
    if not match:
        raise ValueError("The release version is not in X.Y.Z format.")
    return tuple(int(part) for part in match.groups())


def current_version(directory=None):
    path = Path(directory or Path(__file__).resolve().parent) / "fastdl_version.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["version"]
        _version_tuple(value)
        return value
    except (OSError, ValueError, KeyError, TypeError):
        return "0.0.0"


def update_preference(directory, channel=None):
    path = Path(directory) / "fastdl-update-preference"
    if channel is not None:
        if channel not in CHANNELS:
            raise ValueError("Invalid update channel.")
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            output.write(channel)
        try:
            os.replace(output.name, path)
        finally:
            Path(output.name).unlink(missing_ok=True)
        return channel
    try:
        stored = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "stable"
    return stored if stored in CHANNELS else "stable"


def installed_channel(directory):
    try:
        channel = json.loads((Path(directory) / "fastdl_version.json").read_text())["channel"]
    except (OSError, ValueError, KeyError, TypeError):
        return "stable"
    return channel if channel in CHANNELS else "stable"


def local_status(directory):
    return {"version": current_version(directory), "channel": update_preference(directory),
            "installed_channel": installed_channel(directory)}


def check_latest(directory=None):
    directory = Path(directory or Path(__file__).resolve().parent)
    current = current_version(directory)
    channel = update_preference(directory)
    installed = installed_channel(directory)
    url = BETA_FEED if channel == "beta" else f"{RELEASES_URL}/latest/download/fastdl-windows-update.json"
    manifest = json.loads(_request(url, 4096))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid update manifest.")
    version = manifest.get("version")
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", version)
            or manifest.get("channel", "stable") != channel):
        raise ValueError("Invalid update manifest.")
    rollback = channel == "stable" and installed == "beta" and _version_tuple(version) < _version_tuple(current)
    if rollback and _version_tuple(version) < (1, 8, 1):
        raise ValueError("This stable release predates update channels.")
    tag = f"beta-v{version}" if channel == "beta" else f"v{version}"
    base = f"{RELEASES_URL}/download/{tag}"
    return {
        "ok": True, "channel": channel, "installed_channel": installed, "rollback": rollback,
        "current_version": current, "latest_version": version,
        "update_available": rollback or _version_tuple(version) > _version_tuple(current),
        "release_url": f"{RELEASES_URL}/tag/{tag}",
        "archive_url": f"{base}/{ARCHIVE_NAME}", "checksum_url": f"{base}/{CHECKSUM_NAME}",
    }


def start_apply(directory, script_path, expected_version, expected_channel):
    state = check_latest(directory)
    if (not state["update_available"] or expected_version != state["latest_version"]
            or expected_channel != state["channel"]):
        raise ValueError("The update target changed. Check for updates again.")
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "--apply",
               str(Path(directory).resolve()), str(Path(script_path).resolve()), json.dumps(state)]
    with open("/tmp/fastdl-update.log", "a") as log:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         close_fds=True, start_new_session=True)
    return {"ok": True, "message": "FastDL update started.", "version": state["latest_version"]}


def _download_release(state):
    archive = _request(state["archive_url"], MAX_ARCHIVE_BYTES)
    checksum_text = _request(state["checksum_url"], 256).decode("ascii", "strict")
    match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?fastdl-router-update\.zip\s*", checksum_text)
    if not match or hashlib.sha256(archive).hexdigest().lower() != match.group(1).lower():
        raise ValueError("The update checksum is invalid. No files were changed.")
    return archive


def _safe_members(zf):
    result = []
    total = 0
    seen = set()
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        parts = name.rstrip("/").split("/")
        if (not name or name.startswith("/") or any(part in ("", ".", "..") for part in parts)
                or ":" in parts[0]):
            raise ValueError("The update archive contains an unsafe path.")
        if name.endswith("/"):
            continue
        if (name in ("fastdl_files.key", "fastdl_isp.key", "fastdl-update-preference", ".fastdl-update.lock")
                or name.startswith(("fastdl-tls/", ".fastdl-update-"))):
            raise ValueError("The update archive contains a protected router secret.")
        mode = (info.external_attr >> 16) & 0xFFFF
        if mode and (mode & 0o170000) == 0o120000:
            raise ValueError("The update archive contains a symbolic link.")
        if name in seen:
            raise ValueError("Duplicate file in update archive.")
        seen.add(name)
        total += info.file_size
        if total > MAX_UNPACKED_BYTES:
            raise ValueError("The unpacked update is larger than the allowed limit.")
        result.append((info, name))
    if not result or "fastdl.py" not in [name for _, name in result]:
        raise ValueError("The update package does not contain fastdl.py.")
    return result


def _stop_service():
    subprocess.check_call(["/etc/init.d/fastdl", "stop"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL)
    for _ in range(30):
        result = subprocess.call(["/etc/init.d/fastdl", "running"], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        if result:
            return
        time.sleep(1)
    raise RuntimeError("FastDL did not stop in time; update cancelled.")


def _read_service_status(protocol, expected_certificate):
    if protocol == "HTTPS":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection("127.0.0.1", 6880, timeout=1, context=context)
    else:
        connection = http.client.HTTPConnection("127.0.0.1", 6880, timeout=1)
    try:
        connection.connect()
        if expected_certificate is not None and connection.sock.getpeercert(binary_form=True) != expected_certificate:
            raise OSError("FastDL local TLS certificate did not match the configured certificate.")
        connection.request("GET", "/api/update/version")
        response = connection.getresponse()
        if response.status != 200:
            raise OSError("FastDL local health endpoint did not return HTTP 200.")
        return json.loads(response.read(4096))
    finally:
        connection.close()


def _wait_for_service(directory, version, channel):
    tls = Path(directory) / "fastdl-tls"
    protocol = "HTTPS" if tls.is_dir() else "HTTP"
    expected_certificate = None
    if protocol == "HTTPS":
        certificate = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                                (tls / "server.pem").read_text(encoding="ascii"), re.DOTALL)
        if not certificate:
            raise RuntimeError("Update startup check / HTTPS certificate is missing.")
        expected_certificate = ssl.PEM_cert_to_DER_cert(certificate.group())
    for _ in range(25):
        try:
            state = _read_service_status(protocol, expected_certificate)
            if isinstance(state, dict) and state.get("version") == version and state.get("installed_channel") == channel:
                return
        except (OSError, ValueError, http.client.HTTPException):
            pass
        time.sleep(1)
    raise RuntimeError(f"Update startup check / {protocol} / installed version and channel were not confirmed.")


def _install(directory, script_path, archive, version, channel='stable'):
    root = Path(directory).resolve()
    stage = Path(tempfile.mkdtemp(prefix=".fastdl-update-", dir=str(root)))
    backup = stage / "backup"
    extracted = stage / "new"
    backup.mkdir()
    extracted.mkdir()
    replacements = []
    created = []
    service_stopped = False
    try:
        from io import BytesIO
        with zipfile.ZipFile(BytesIO(archive)) as zf:
            members = _safe_members(zf)
            for info, name in members:
                target_name = Path(script_path).name if name == "fastdl.py" else name
                target = root.joinpath(*target_name.split("/"))
                if not str(target.resolve()).startswith(str(root) + os.sep):
                    raise ValueError("The update archive contains a path outside FastDL.")
                staged = extracted.joinpath(*target_name.split("/"))
                staged.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as source, open(staged, "wb") as output:
                    shutil.copyfileobj(source, output)
                if target_name.endswith(".py"):
                    compile(staged.read_bytes(), target_name, "exec")
                replacements.append((staged, target))

        version_file = extracted / "fastdl_version.json"
        metadata = json.loads(version_file.read_text(encoding="utf-8"))
        if metadata["version"] != version or metadata.get("channel", "stable") != channel:
            raise ValueError("The package version or channel does not match the confirmed update.")

        _stop_service()
        service_stopped = True
        for staged, target in replacements:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                saved = backup / str(len(created))
                shutil.copy2(str(target), str(saved))
                created.append((target, saved))
            else:
                created.append((target, None))
            os.replace(str(staged), str(target))
        subprocess.check_call(["/etc/init.d/fastdl", "start"])
        _wait_for_service(root, version, channel)
    except Exception:
        if service_stopped and created:
            subprocess.call(["/etc/init.d/fastdl", "stop"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        for target, saved in reversed(created):
            try:
                if saved is None:
                    target.unlink()
                else:
                    os.replace(str(saved), str(target))
            except OSError:
                pass
        if service_stopped:
            subprocess.call(["/etc/init.d/fastdl", "start"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        raise
    finally:
        shutil.rmtree(str(stage), ignore_errors=True)


def apply(directory, script_path, state):
    import fcntl

    with open(Path(directory) / ".fastdl-update.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (current_version(directory) != state["current_version"]
                or update_preference(directory) != state["channel"]):
            raise ValueError("The installed version or selected channel changed.")
        archive = _download_release(state)
        _install(directory, script_path, archive, state["latest_version"], state["channel"])


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--apply":
    try:
        apply(sys.argv[2], sys.argv[3], json.loads(sys.argv[4]))
    except Exception as error:
        with open("/tmp/fastdl-update.log", "a") as log:
            log.write("FastDL update failed: {}\n".format(error))
        raise
