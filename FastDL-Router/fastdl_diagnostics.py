"""Short-lived, in-memory reports for FastDL's three components."""

import os
import http.client
import re
import stat
import threading
import time
import urllib.error
import uuid

import fastdl_update
from fastdl_mounts import inspect_path, read_mounts
from fastdl_storage_diagnostics import inventory_lines, storage_inventory


WINDOWS_CHECKS = {
    "pairing": {"ok"},
    "smb": {"readable", "missing", "denied", "unreachable", "timeout"},
    "folder": {"writable", "missing", "denied", "unavailable"},
    "updates": {"ok", "unreachable", "limited"},
}
ARCHIVE_SMB_RESULTS = {"readable", "partial", "missing", "denied", "unreachable", "timeout",
                       "not_configured", "some_unchecked"}
EXTENSION_CHECKS = {"bridge": {"ok", "background_unavailable", "router_unreachable"}}
VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2,3}")


def _check_smb_permissions(path):
    if not path or not os.path.isdir(path):
        return "no_path"
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    try:
        root_info = os.stat(path)
    except OSError:
        return "unavailable"
    current = os.path.realpath(path)
    while True:
        try:
            info = os.stat(current)
        except OSError:
            break
        if info.st_dev != root_info.st_dev:
            break
        if (uid is None or info.st_uid == uid) and (stat.S_IMODE(info.st_mode) & 0o005) != 0o005:
            return "restricted"
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    budget = [100]

    def scan_dir(current, depth):
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if budget[0] <= 0:
                        return "ok"
                    if entry.name.startswith("."):
                        continue
                    budget[0] -= 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    mode = stat.S_IMODE(info.st_mode)
                    if stat.S_ISDIR(info.st_mode):
                        if (uid is None or info.st_uid == uid) and (mode & 0o005) != 0o005:
                            return "restricted"
                        if depth < 2 and scan_dir(entry.path, depth + 1) == "restricted":
                            return "restricted"
                    elif stat.S_ISREG(info.st_mode):
                        if (uid is None or info.st_uid == uid) and (mode & 0o004) == 0:
                            return "restricted"
        except OSError:
            return "unavailable"
        return "ok"

    return scan_dir(path, 0)


class Diagnostics:
    def __init__(self):
        self.lock = threading.Lock()
        self.expires = 0
        self.run = None
        self.storage_details = None
        self.probe_failure = None

    def record_probe_failure(self, operation, kind, host=""):
        op = str(operation or "probe")[:32]
        k = str(kind or "error")[:24]
        clean_host = re.sub(r"[^a-z0-9.-]", "", str(host or "").strip().lower())[:80]
        msg = f"{op} / {k}" + (f" ({clean_host})" if clean_host else "")
        with self.lock:
            self.probe_failure = (time.monotonic(), msg)

    def _recent_probe_failure(self):
        with self.lock:
            entry = self.probe_failure
        if not entry:
            return None
        age_sec = max(0, int(time.monotonic() - entry[0]))
        if age_sec > 86400:
            return None
        age_min = age_sec // 60
        return f"Last browser-probe issue ({age_min} min ago): {entry[1]}"

    def snapshot(self, include_local=False):
        with self.lock:
            if self.expires <= time.monotonic() or self.run is None:
                return None
            result = {**self.run, "components": dict(self.run["components"])}
            if include_local and self.storage_details:
                result["storage_details"] = dict(self.storage_details)
            return result

    def start(self, manager, directory, smb_paths):
        with self.lock:
            now = time.monotonic()
            if self.run is not None and self.expires - now > 10:
                return {**self.run, "components": dict(self.run["components"])}
            run_id = uuid.uuid4().hex
            self.expires = now + 35
            self.run = {"id": run_id, "components": {}}
            self.storage_details = None
        threading.Thread(
            target=self._check_router, args=(run_id, manager, directory, smb_paths), daemon=True,
        ).start()
        return {"id": run_id, "components": {}}

    def _record(self, run_id, component, version, checks, storage_lines=None, last_failure=None):
        with self.lock:
            if self.run is None or self.expires <= time.monotonic() or self.run["id"] != run_id:
                return False
            result = {"version": version, "checks": checks}
            if last_failure:
                result["last_failure"] = last_failure
            if storage_lines is not None:
                result["storage_lines"] = storage_lines
            self.run["components"][component] = result
            return True

    def submit(self, component, body):
        schema = WINDOWS_CHECKS if component == "windows" else EXTENSION_CHECKS
        version = body.get("version")
        checks = body.get("checks")
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise ValueError("Invalid diagnostics version.")
        if isinstance(checks, dict) and component == "windows" and "archive_smb" in checks:
            schema = {**schema, "archive_smb": ARCHIVE_SMB_RESULTS}
        if (not isinstance(checks, dict) or set(checks) != set(schema)
                or any(not isinstance(value, str) or value not in schema[key]
                       for key, value in checks.items())):
            raise ValueError("Invalid diagnostics results.")
        failure = body.get("smb_failure")
        age = body.get("age_minutes")
        failures = []
        if (component == "windows" and isinstance(failure, str) and type(age) is int and 0 <= age <= 10080
                and re.fullmatch(r"SMB source / (?:read metadata|not a regular file|size mismatch|timestamp mismatch|"
                                 r"no mapped share|open file|verify opened file|source changed before copy|seek to offset|"
                                 r"read contents|unexpected end of file|verify after copy|source changed during copy)"
                                 r"(?: \(WinError [0-9]{1,10}\))?", failure)):
            failures.append(f"Last actual sync failure ({age} min ago): {failure}")
        update_failure = body.get("update_failure")
        update_age = body.get("update_age_minutes")
        if (component == "windows" and isinstance(update_failure, str) and type(update_age) is int
                and 0 <= update_age <= 10080
                and re.fullmatch(
                    r"Update (?:package / (?:download package|verify checksum|write package|launch installer|security block)"
                    r"|check / (?:HTTP [0-9]{3}|unreachable or invalid manifest))(?: \(WinError [0-9]{1,10}\))?",
                    update_failure,
                )):
            failures.append(f"Last Windows update failure ({update_age} min ago): {update_failure}")
        last_failure = "\n  ".join(failures) if failures else None
        return self._record(body.get("id"), component, version, checks, last_failure=last_failure)

    def _check_router(self, run_id, manager, directory, smb_paths):
        version = fastdl_update.current_version(directory)
        with manager.lock:
            storage, path = manager.storage_ready, manager.settings.get("download_dir")
            primary = manager._active_mountpoint
            archive = dict(manager.archive_config)
            primary_free = manager._cached_disk.get("free")
        checks = {
            "service": "ok",
            "storage": "missing",
            "smb_mapping": "no_path",
            "smb_permissions": "no_path",
            "updates": "pending",
        }
        mounts = read_mounts()
        details = {}
        if path:
            mount_checks, details = inspect_path(path, mounts)
            checks.update(mount_checks)
            if os.path.isdir(path):
                checks["smb_mapping"] = "mapped" if smb_paths(path) else "not_exported"
                checks["smb_permissions"] = _check_smb_permissions(path)
        if storage and path:
            try:
                disk = os.statvfs(path)
                if disk.f_flag & getattr(os, "ST_RDONLY", 1) or not os.access(path, os.W_OK):
                    checks["storage"] = "denied"
                else:
                    checks["storage"] = "ready" if disk.f_bavail else "full"
            except OSError:
                checks["storage"] = "unavailable"
        self._record(run_id, "router", version, dict(checks), last_failure=self._recent_probe_failure())
        try:
            inventory, local = storage_inventory(mounts, primary, path, archive, storage, primary_free, smb_paths)
            storage_lines = inventory_lines(inventory)
            details.update(local)
        except (OSError, ValueError, RuntimeError):
            storage_lines = ["USB inventory could not be completed."]
        with self.lock:
            if self.run and self.run["id"] == run_id:
                self.storage_details = details
        self._record(run_id, "router", version, dict(checks), storage_lines, last_failure=self._recent_probe_failure())
        try:
            fastdl_update.check_latest(directory)
            checks["updates"] = "ok"
        except urllib.error.HTTPError as error:
            checks["updates"] = "limited" if error.code == 429 or (
                error.code == 403 and error.headers.get("X-RateLimit-Remaining") == "0"
            ) else "unreachable"
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            checks["updates"] = "unreachable"
        self._record(run_id, "router", version, checks, storage_lines, last_failure=self._recent_probe_failure())
