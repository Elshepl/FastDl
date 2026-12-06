"""Collect safe local results and join diagnostics requested by a FastDL router."""

import http.client
import os
from pathlib import Path
import queue
import tempfile
import threading
import time
import urllib.error

from fastdl_app_update import check_latest_release, update_preference
from fastdl_version import APP_CHANNEL
from fastdl_windows_sync import HOME, Router, RouterRequestError, RouterTransportError, SMBSourceError


_smb_slot = threading.BoundedSemaphore(1)
_labels = {
    "service": "FastDL service", "storage": "Download storage", "updates": "Update check",
    "bridge": "Extension connection", "pairing": "Router pairing",
    "smb": "SMB download folder", "folder": "Sync folder", "mount": "Active mount",
    "filesystem": "Filesystem", "mount_setup": "Mount configuration",
    "smb_mapping": "Download folder covered by SMB", "smb_permissions": "SMB file permissions",
    "archive_smb": "Windows access to secondary archives",
}
_descriptions = {
    "ok": "OK", "pending": "No result yet", "ready": "Available and writable",
    "readable": "Readable", "writable": "Writable", "missing": "Missing or not configured",
    "denied": "Permission denied or read-only", "full": "No free space", "unavailable": "Unavailable",
    "restricted": "Some router files or folders block non-root SMB access",
    "unreachable": "Could not connect or received an invalid response", "timeout": "Did not respond in time",
    "limited": "GitHub temporarily limited requests", "unpaired": "Windows Sync is not paired",
    "certificate": "Router certificate changed; verify the router and pair again",
    "rejected": "Router refused the pairing credentials; pair again",
    "unsupported": "The router does not support this diagnostics request",
    "background_unavailable": "The extension background process did not respond",
    "router_unreachable": "The extension could not reach the FastDL diagnostics endpoint",
    "mounted": "Mounted", "internal": "Resolves to internal or virtual router storage",
    "read_only": "Mounted read-only", "fstab_configured": "Mount point listed in OpenWrt fstab",
    "not_in_fstab": "Mounted; not listed in OpenWrt fstab",
    "subtree": "Mounted filesystem subtree (for example a bind mount or subvolume)",
    "mapped": "A configured SMB share covers this folder",
    "not_exported": "No configured SMB share covers this folder",
    "no_path": "Download folder is missing", "unknown": "Could not determine",
    "not_configured": "No secondary archive shares found", "partial": "Only some checked archive shares were readable",
    "some_unchecked": "The checked archives were readable; some are outside this run's probe limit",
}
_network_errors = (OSError, ValueError, http.client.HTTPException)


def _check_folder(path):
    if not path:
        return "missing"
    try:
        folder = Path(path)
        if not folder.is_absolute() or str(folder).startswith("\\\\") or not folder.is_dir():
            return "missing"
        with tempfile.TemporaryFile(prefix="fastdl-diagnostics-", dir=folder):
            pass
        return "writable"
    except PermissionError:
        return "denied"
    except OSError:
        return "unavailable"


def _check_smb(path, timeout=5):
    if not path:
        return "missing"
    if not _smb_slot.acquire(blocking=False):
        return "timeout"
    result = queue.Queue(maxsize=1)

    def probe():
        try:
            with os.scandir(path):
                result.put("readable")
        except PermissionError:
            result.put("denied")
        except FileNotFoundError:
            result.put("missing")
        except (OSError, ValueError):
            result.put("unreachable")
        finally:
            _smb_slot.release()

    threading.Thread(target=probe, daemon=True).start()
    try:
        return result.get(timeout=timeout)
    except queue.Empty:
        return "timeout"


def _check_archive_shares(shares):
    if not shares:
        return "not_configured"
    paths = list(dict.fromkeys(shares.values()))
    results = [_check_smb(path, timeout=1.5) for path in paths[:3]]
    if all(result == "readable" for result in results):
        return "readable" if len(paths) <= 3 else "some_unchecked"
    if "readable" in results:
        return "partial"
    return results[0] if all(result == results[0] for result in results) else "unreachable"


def _check_updates(version):
    try:
        check_latest_release(version, timeout=5, channel=update_preference(HOME), installed_channel=APP_CHANNEL)
        return "ok"
    except urllib.error.HTTPError as error:
        return "limited" if error.code == 429 or (
            error.code == 403 and error.headers.get("X-RateLimit-Remaining") == "0"
        ) else "unreachable"
    except _network_errors:
        return "unreachable"


def _pairing_error(error):
    if isinstance(error, RouterRequestError):
        if error.status in (401, 403):
            return "rejected"
        if error.status in (400, 404):
            return "unsupported"
    if str(error) == "FastDL router certificate changed.":
        return "certificate"
    return "unreachable"


def describe_sync_failure(error):
    if isinstance(error, RouterTransportError):
        code = f" (WinError {error.windows_code})" if type(error.windows_code) is int else ""
        return f"Router API / {error.action} / {error.phase}: {error.condition}{code}"
    if isinstance(error, RouterRequestError):
        return f"Router API returned HTTP {error.status}"
    if isinstance(error, SMBSourceError):
        return str(error)
    if str(error) == "FastDL router certificate changed.":
        return "Router certificate changed"
    if isinstance(error, PermissionError):
        return "Permission denied during sync"
    return "Sync failed after discovery; consult the local sync status for details"


def _report(run, version, checks, last_failure=None, last_update_failure=None):
    results = (run or {}).get("components", {})
    lines = ["FastDL diagnostics"]
    for name, component in (
        ("Router", results.get("router")),
        ("Browser extension", results.get("extension")),
        ("Windows Sync", {"version": version, "checks": checks}),
    ):
        if not component:
            lines.append(f"{name}: No response during this check")
            continue
        lines.append(f"{name} v{component['version']}")
        for check, value in component["checks"].items():
            description = _descriptions.get(value, value if check == "filesystem" else "Unknown")
            lines.append(f"  {_labels.get(check, check)}: {description}")
        lines.extend(component.get("storage_lines", []))
    if last_failure:
        recorded_at, description = last_failure
        minutes = max(0, int((time.monotonic() - recorded_at) // 60))
        lines.append(f"  Last actual sync failure ({minutes} min ago): {description}")
    if last_update_failure:
        recorded_at, description = last_update_failure
        minutes = max(0, int((time.monotonic() - recorded_at) // 60))
        lines.append(f"  Last Windows update failure ({minutes} min ago): {description}")
    return "\n".join(lines)


def watch_diagnostics(stop, requests, events, get_profile, version, get_last_failure, get_last_update_failure=None):
    last_run_id = None
    interval = 5
    while not stop.is_set():
        try:
            folder = requests.get(timeout=interval)
            manual = True
        except queue.Empty:
            folder = None
            manual = False
        if stop.is_set():
            return
        profile = get_profile()
        if not profile and not manual:
            continue
        router = Router(profile) if profile else None
        response = {}
        pairing = "unpaired"
        if router:
            try:
                response = router.request("diagnostics-start" if manual else "diagnostics")
                pairing = "ok" if response.get("ok") else "unsupported"
            except _network_errors as error:
                pairing = _pairing_error(error)
        interval = 5 if pairing == "ok" else 20
        run = response.get("run")
        if not manual and (not run or last_run_id == run["id"] or "windows" in run["components"]):
            continue
        share = (profile or {}).get("primary_override") or response.get("downloads_share") or response.get("primary_share")
        if not share and pairing != "ok":
            share = (profile or {}).get("primary_share")
        checks = {
            "pairing": pairing,
            "folder": _check_folder(folder if manual else profile.get("folder")),
            "smb": _check_smb(share),
            "updates": _check_updates(version),
        }
        if response.get("archive_diagnostics"):
            archive_shares = {**response.get("archive_shares", {}), **(profile or {}).get("archive_overrides", {})}
            checks["archive_smb"] = _check_archive_shares(archive_shares)
        if router and run and pairing == "ok":
            try:
                fields = {}
                failure = get_last_failure()
                if failure and failure[1].startswith("SMB source / "):
                    fields["smb_failure"] = failure[1]
                    fields["age_minutes"] = max(0, int((time.monotonic() - failure[0]) // 60))
                update_failure = get_last_update_failure() if get_last_update_failure else None
                if update_failure:
                    fields["update_failure"] = update_failure[1]
                    fields["update_age_minutes"] = max(0, int((time.monotonic() - update_failure[0]) // 60))
                submitted = router.request("diagnostics-report", id=run["id"], version=version, checks=checks, **fields)
                if submitted.get("ok"):
                    last_run_id = run["id"]
            except _network_errors:
                pass
        if manual and router and run:
            deadline = time.monotonic() + 14
            while time.monotonic() < deadline and not stop.is_set():
                try:
                    updated = router.request("diagnostics").get("run")
                    if updated and updated["id"] == run["id"]:
                        run = updated
                        components = run["components"]
                        if components.get("extension") and components.get("router", {}).get("checks", {}).get("updates") not in (None, "pending"):
                            break
                except _network_errors:
                    break
                stop.wait(2)
        if manual and not stop.is_set():
            events.put((
                "diagnostics_ready",
                _report(
                    run,
                    version,
                    checks,
                    get_last_failure(),
                    get_last_update_failure() if get_last_update_failure else None,
                ),
            ))
