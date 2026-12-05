"""Short-lived, in-memory reports for FastDL's three components."""

import os
import http.client
import re
import threading
import time
import urllib.error
import uuid

import fastdl_update
from fastdl_mounts import inspect_path, read_mounts


WINDOWS_CHECKS = {
    "pairing": {"ok"},
    "smb": {"readable", "missing", "denied", "unreachable", "timeout"},
    "folder": {"writable", "missing", "denied", "unavailable"},
    "updates": {"ok", "unreachable", "limited"},
}
EXTENSION_CHECKS = {"bridge": {"ok", "background_unavailable", "router_unreachable"}}
VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2,3}")


class Diagnostics:
    def __init__(self):
        self.lock = threading.Lock()
        self.expires = 0
        self.run = None
        self.storage_details = None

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

    def _record(self, run_id, component, version, checks):
        with self.lock:
            if self.run is None or self.expires <= time.monotonic() or self.run["id"] != run_id:
                return False
            self.run["components"][component] = {"version": version, "checks": checks}
            return True

    def submit(self, component, body):
        schema = WINDOWS_CHECKS if component == "windows" else EXTENSION_CHECKS
        version = body.get("version")
        checks = body.get("checks")
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise ValueError("Invalid diagnostics version.")
        if (not isinstance(checks, dict) or set(checks) != set(schema)
                or any(not isinstance(value, str) or value not in schema[key]
                       for key, value in checks.items())):
            raise ValueError("Invalid diagnostics results.")
        return self._record(body.get("id"), component, version, checks)

    def _check_router(self, run_id, manager, directory, smb_paths):
        version = fastdl_update.current_version(directory)
        with manager.lock:
            storage, path = manager.storage_ready, manager.settings.get("download_dir")
        checks = {"service": "ok", "storage": "missing", "smb_mapping": "no_path", "updates": "pending"}
        if path:
            mount_checks, details = inspect_path(path, read_mounts())
            checks.update(mount_checks)
            if os.path.isdir(path):
                checks["smb_mapping"] = "mapped" if smb_paths(path) else "not_exported"
            with self.lock:
                if self.run and self.run["id"] == run_id:
                    self.storage_details = details
        if storage and path:
            try:
                disk = os.statvfs(path)
                if disk.f_flag & getattr(os, "ST_RDONLY", 1) or not os.access(path, os.W_OK):
                    checks["storage"] = "denied"
                else:
                    checks["storage"] = "ready" if disk.f_bavail else "full"
            except OSError:
                checks["storage"] = "unavailable"
        self._record(run_id, "router", version, dict(checks))
        try:
            fastdl_update.check_latest(directory)
            checks["updates"] = "ok"
        except urllib.error.HTTPError as error:
            checks["updates"] = "limited" if error.code == 429 or (
                error.code == 403 and error.headers.get("X-RateLimit-Remaining") == "0"
            ) else "unreachable"
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            checks["updates"] = "unreachable"
        self._record(run_id, "router", version, checks)
