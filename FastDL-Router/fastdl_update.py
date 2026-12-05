#!/usr/bin/env python3
"""Check and safely apply FastDL router releases from GitHub."""
import hashlib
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
import urllib.request
import zipfile


REPOSITORY = "Elshepl/FastDl"
RELEASE_PREFIX = "v"
ARCHIVE_NAME = "fastdl-router-update.zip"
CHECKSUM_NAME = ARCHIVE_NAME + ".sha256"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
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


def check_latest(directory=None):
    current = current_version(directory)
    url = "https://api.github.com/repos/{}/releases/latest".format(REPOSITORY)
    release = json.loads(_request(url, 512 * 1024, "application/vnd.github+json").decode("utf-8"))
    tag = release.get("tag_name", "")
    if not tag.startswith(RELEASE_PREFIX):
        raise ValueError("The latest GitHub release is not a FastDL release.")
    version = tag[len(RELEASE_PREFIX):]
    # GitHub's latest release is authoritative. Comparing for inequality also
    # supports the one-time version reset from the 1.7.x line to 1.0.1.
    update_available = version != current
    assets = {item.get("name"): item for item in release.get("assets", [])}
    archive = assets.get(ARCHIVE_NAME)
    checksum = assets.get(CHECKSUM_NAME)
    if update_available and (not archive or not checksum):
        raise ValueError("This release is missing the router update package or checksum.")
    return {
        "ok": True,
        "current_version": current,
        "latest_version": version,
        "update_available": update_available,
        "release_url": release.get("html_url", ""),
        "archive_url": archive.get("browser_download_url", "") if archive else "",
        "checksum_url": checksum.get("browser_download_url", "") if checksum else "",
        "release_notes": (release.get("body") or "")[:4000],
    }


def start_apply(directory, script_path):
    state = check_latest(directory)
    if not state["update_available"]:
        return {"ok": True, "message": "FastDL is already up to date.", **state}
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "--apply",
               str(Path(directory).resolve()), str(Path(script_path).resolve())]
    log_path = "/tmp/fastdl-update.log"
    with open(log_path, "ab") as log:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         close_fds=True, start_new_session=True)
    return {"ok": True, "message": "Update downloaded. FastDL will restart shortly.",
            "version": state["latest_version"]}


def _download_release(directory):
    state = check_latest(directory)
    if not state["update_available"]:
        raise ValueError("FastDL is already up to date.")
    archive = _request(state["archive_url"], MAX_ARCHIVE_BYTES)
    checksum_text = _request(state["checksum_url"], 256).decode("ascii", "strict")
    match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?fastdl-router-update\.zip\s*", checksum_text)
    if not match or hashlib.sha256(archive).hexdigest().lower() != match.group(1).lower():
        raise ValueError("The update checksum is invalid. No files were changed.")
    return state, archive


def _safe_members(zf):
    result = []
    total = 0
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        parts = name.split("/")
        if (not name or name.startswith("/") or any(part in ("", ".", "..") for part in parts)
                or ":" in parts[0]):
            raise ValueError("The update archive contains an unsafe path.")
        if name.endswith("/"):
            continue
        if name in ("fastdl_files.key", "fastdl_isp.key") or name.startswith("fastdl-tls/"):
            raise ValueError("The update archive contains a protected router secret.")
        mode = (info.external_attr >> 16) & 0xFFFF
        if mode and (mode & 0o170000) == 0o120000:
            raise ValueError("The update archive contains a symbolic link.")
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


def _install(directory, script_path, archive, version):
    root = Path(directory).resolve()
    stage = Path(tempfile.mkdtemp(prefix=".fastdl-update-", dir=str(root)))
    backup = stage / "backup"
    extracted = stage / "new"
    backup.mkdir()
    extracted.mkdir()
    replacements = []
    created = []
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
        if not version_file.is_file():
            version_file.write_text(json.dumps({"version": version}) + "\n", encoding="utf-8")
            replacements.append((version_file, root / "fastdl_version.json"))

        _stop_service()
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
        time.sleep(3)
        if subprocess.call(["/etc/init.d/fastdl", "running"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL):
            raise RuntimeError("FastDL did not start after the update.")
    except Exception:
        for target, saved in reversed(created):
            try:
                if saved is None:
                    target.unlink()
                else:
                    os.replace(str(saved), str(target))
            except OSError:
                pass
        try:
            subprocess.call(["/etc/init.d/fastdl", "start"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(str(stage), ignore_errors=True)


def apply(directory, script_path):
    time.sleep(2)
    state, archive = _download_release(directory)
    _install(directory, script_path, archive, state["latest_version"])


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--apply":
    try:
        apply(sys.argv[2], sys.argv[3])
    except Exception as error:
        with open("/tmp/fastdl-update.log", "a") as log:
            log.write("FastDL update failed: {}\n".format(error))
        raise
