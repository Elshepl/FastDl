"""Standalone ISP quota cache & API module for FastDL."""

import hmac
import json
import os
import re
import secrets
import threading
import time


MAX_PROVIDERS = 16
PROVIDER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


class ISPError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _clean_text(value, limit=120):
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return cleaned[:limit]


def _clean_float(value, default=None, digits=3):
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")) or num < 0:
        return default
    return round(num, digits)


def _clean_int(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return num if num >= 0 else default


class ISPQuotaManager:
    KEY_FILE = "fastdl_isp.key"
    STATE_FILE = "isp_quota.json"

    def __init__(self, script_dir, state_dir_fn, storage_ready_fn):
        self.script_dir = script_dir
        self.key_path = os.path.join(script_dir, self.KEY_FILE)
        self.state_dir_fn = state_dir_fn
        self.storage_ready_fn = storage_ready_fn
        self.lock = threading.Lock()
        self.providers = {}
        self.loaded_path = None
        self._ensure_key()
        self._try_load()

    def _ensure_key(self):
        if os.path.isfile(self.key_path):
            return
        token = secrets.token_hex(24)
        tmp = self.key_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(token + "\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, self.key_path)
            os.chmod(self.key_path, 0o600)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def authorize_token(self, provided):
        if not isinstance(provided, str):
            return False
        token = provided.strip()
        if not 16 <= len(token) <= 256:
            return False
        try:
            with open(self.key_path, "rb") as file:
                expected = file.read(257).strip()
        except OSError:
            return False
        return bool(expected) and hmac.compare_digest(expected, token.encode("utf-8"))

    def _state_file_path(self):
        if not self.storage_ready_fn():
            return None
        state_dir = self.state_dir_fn()
        if not state_dir or not os.path.isdir(state_dir):
            return None
        return os.path.join(state_dir, self.STATE_FILE)

    def _try_load(self):
        path = self._state_file_path()
        if not path or path == self.loaded_path:
            return
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as file:
                    data = json.load(file)
                raw = data.get("providers") if isinstance(data, dict) else None
                if isinstance(raw, dict):
                    loaded = {}
                    for pid, item in raw.items():
                        if PROVIDER_RE.fullmatch(str(pid)) and isinstance(item, dict):
                            loaded[pid] = item
                    if not self.providers:
                        self.providers = loaded
            self.loaded_path = path
        except (OSError, ValueError):
            pass

    def _save_locked(self):
        path = self._state_file_path()
        if not path:
            return
        tmp = path + ".tmp"
        payload = {"providers": self.providers}
        try:
            with open(tmp, "w", encoding="utf-8") as file:
                json.dump(payload, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)
            self.loaded_path = path
        except OSError:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def get_snapshot(self):
        with self.lock:
            self._try_load()
            return {"ok": True, "providers": {k: dict(v) for k, v in self.providers.items()}}

    def update_provider(self, payload):
        if not isinstance(payload, dict):
            raise ISPError("Invalid ISP payload.")
        pid = str(payload.get("provider") or "").strip().lower()
        if not PROVIDER_RE.fullmatch(pid):
            raise ISPError("Invalid ISP provider id.")
        status = _clean_text(payload.get("status") or "ok", 24).lower()
        if status not in ("ok", "error", "needs_auth", "syncing"):
            status = "ok"
        now = time.time()
        with self.lock:
            self._try_load()
            if pid not in self.providers and len(self.providers) >= MAX_PROVIDERS:
                raise ISPError("Provider limit reached.", 409)
            prev = {} if payload.get("reset_quota") is True else dict(self.providers.get(pid) or {})
            entry = {
                "provider": pid,
                "label": _clean_text(payload.get("label") or prev.get("label") or pid.upper(), 40),
                "line": _clean_text(payload.get("line") if payload.get("line") is not None else prev.get("line", ""), 40),
                "bundle": _clean_text(payload.get("bundle") if payload.get("bundle") is not None else prev.get("bundle", ""), 80),
                "renewal_date": _clean_text(payload.get("renewal_date") if payload.get("renewal_date") is not None else prev.get("renewal_date", ""), 32),
                "expiry_date": _clean_text(payload.get("expiry_date") if payload.get("expiry_date") is not None else prev.get("expiry_date", ""), 32),
                "status": status,
                "error": _clean_text(payload.get("error") or "", 180) if status != "ok" else "",
                "source": _clean_text(payload.get("source") or "extension", 32),
                "updated_at": now,
            }
            rem = _clean_float(payload.get("remaining_gb"))
            tot = _clean_float(payload.get("total_gb"))
            con = _clean_float(payload.get("consumed_gb"))
            pct = _clean_float(payload.get("consumed_pct"))
            days = _clean_int(payload.get("remaining_days"))
            if pid == "we":
                balance = payload.get("balance_egp", prev.get("balance_egp") if status != "ok" else None)
                entry["balance_egp"] = _clean_float(balance, digits=4)

            if status != "ok" and (rem is None or tot is None) and prev.get("total_gb"):
                entry["remaining_gb"] = prev.get("remaining_gb")
                entry["total_gb"] = prev.get("total_gb")
                entry["consumed_gb"] = prev.get("consumed_gb")
                entry["consumed_pct"] = prev.get("consumed_pct")
                entry["remaining_days"] = prev.get("remaining_days")
                entry["addons"] = prev.get("addons", [])
                entry["last_good_at"] = prev.get("last_good_at", prev.get("updated_at"))
            else:
                if rem is None or tot is None or tot <= 0:
                    if status == "ok":
                        raise ISPError("Quota numbers are missing.")
                else:
                    if con is None:
                        con = round(max(0.0, tot - rem), 3)
                    if pct is None and tot > 0:
                        pct = round(min(100.0, max(0.0, (con / tot) * 100.0)), 2)
                entry["remaining_gb"] = rem
                entry["total_gb"] = tot
                entry["consumed_gb"] = con
                entry["consumed_pct"] = pct
                entry["remaining_days"] = days
                raw_addons = payload.get("addons")
                addons = []
                if isinstance(raw_addons, list):
                    for item in raw_addons[:10]:
                        if not isinstance(item, dict):
                            continue
                        a_rem = _clean_float(item.get("remaining_gb"))
                        a_tot = _clean_float(item.get("total_gb"))
                        if a_rem is not None:
                            addons.append({
                                "name": _clean_text(item.get("name"), 60),
                                "remaining_gb": a_rem,
                                "total_gb": a_tot if a_tot and a_tot > 0 else None,
                            })
                            if item.get("expiry_date"):
                                addons[-1]["expiry_date"] = _clean_text(item["expiry_date"], 32)
                entry["addons"] = addons
                entry["last_good_at"] = now if status == "ok" else prev.get("last_good_at")

            self.providers[pid] = entry
            self._save_locked()
            return {"ok": True, "provider": entry, "providers": {k: dict(v) for k, v in self.providers.items()}}

    def clear_provider(self, provider_id):
        pid = str(provider_id or "").strip().lower()
        if not PROVIDER_RE.fullmatch(pid):
            raise ISPError("Invalid ISP provider id.")
        with self.lock:
            self._try_load()
            self.providers.pop(pid, None)
            self._save_locked()
            return {"ok": True, "providers": {k: dict(v) for k, v in self.providers.items()}}

    def handle(self, body):
        if not isinstance(body, dict):
            raise ISPError("Invalid ISP request.")
        action = body.get("action")
        if action == "get":
            return self.get_snapshot()
        if action == "update":
            return self.update_provider(body.get("data"))
        if action == "clear":
            return self.clear_provider(body.get("provider"))
        raise ISPError("Unknown ISP action.")
