"""OpenWrt HomeProxy service and subscription quota for FastDL."""

import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import ssl
import subprocess
import threading
import time
from urllib.parse import urldefrag, urljoin, urlsplit


class HomeProxyError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class HomeProxy:
    INIT = "/etc/init.d/homeproxy"
    UBUS = "/bin/ubus"
    UCI = "/sbin/uci"
    QUOTA_INTERVAL = 60
    QUOTA_RETRY_INTERVAL = 15
    QUOTA_MAX_RETRY_INTERVAL = 300
    QUOTA_MANUAL_INTERVAL = 10
    IP_INTERVAL = 60
    IP_RETRY_INTERVAL = 2
    IP_ERROR_INTERVAL = 5

    def __init__(self):
        self.service_lock = threading.Lock()
        self.quota_lock = threading.Lock()
        self.quota_snapshot = {"quota": None, "quota_error": None, "quota_updated_at": None}
        self.quota_due = 0
        self.quota_checked_at = None
        self.quota_retry_interval = self.QUOTA_RETRY_INTERVAL
        self.ip_lock = threading.Lock()
        self.ip_sample = None
        self.ip_checked_at = None
        self.ip_stale = False

    def available(self):
        return os.path.isfile(self.INIT) and os.access(self.INIT, os.X_OK)

    @staticmethod
    def _run(args, timeout=4):
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, timeout=timeout, check=False)

    def _service_state(self):
        result = self._run([self.UBUS, "call", "service", "list", '{"name":"homeproxy"}'])
        if result.returncode:
            raise HomeProxyError("Could not read HomeProxy status.")
        services = json.loads(result.stdout)
        instances = services.get("homeproxy", {}).get("instances", {})
        active = [[name, instance.get("pid")] for name, instance in sorted(instances.items())
                  if instance.get("running") is True]
        return {"running": bool(active), "instances": active}

    def status(self):
        if not self.service_lock.acquire(blocking=False):
            return {"running": None, "changing": True}
        try:
            return self._service_state()
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise HomeProxyError("Could not read HomeProxy status.") from error
        finally:
            self.service_lock.release()

    def set_running(self, enabled):
        if not self.service_lock.acquire(blocking=False):
            raise HomeProxyError("HomeProxy is already changing state.", 409)
        try:
            state = self._service_state()
            if state["running"] is enabled:
                return state
            verb = "start" if enabled else "stop"
            result = self._run([self.INIT, verb], timeout=20)
            if result.returncode:
                raise HomeProxyError(f"HomeProxy could not {verb}. Check its service log.")
            deadline = time.monotonic() + 5
            state = self._service_state()
            while state["running"] is not enabled:
                if time.monotonic() >= deadline:
                    raise HomeProxyError(f"HomeProxy did not confirm {verb}. Check its service log.")
                time.sleep(0.3)
                state = self._service_state()
            return state
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise HomeProxyError("Could not confirm the requested HomeProxy state.") from error
        finally:
            self.service_lock.release()

    def _uci_get(self, key):
        result = self._run([self.UCI, "-q", "-d", "\n", "get", "homeproxy." + key])
        return result.stdout.strip() if result.returncode == 0 else ""

    def _subscription(self):
        values = self._uci_get("subscription.subscription_url").splitlines()
        urls = list(dict.fromkeys(urldefrag(value.strip()).url for value in values if value.strip()))
        if not urls:
            raise HomeProxyError("No subscription URL configured in HomeProxy.")
        if len(urls) == 1:
            return urls[0]
        custom = self._uci_get("config.routing_mode") == "custom"
        node = self._uci_get("routing.default_outbound" if custom else "config.main_node")
        if re.fullmatch(r"[a-zA-Z0-9_]+", node):
            group = self._uci_get(node + ".grouphash")
            for url in urls:
                if hashlib.md5(url.encode("utf-8"), usedforsecurity=False).hexdigest() == group:
                    return url
        raise HomeProxyError("Could not identify the active subscription among multiple sources.")

    @staticmethod
    def _parse_quota(header):
        if not header:
            raise HomeProxyError("The subscription response has no Subscription-Userinfo header.")
        values = {}
        for field in (header or "").split(";"):
            key, _, value = field.partition("=")
            key, value = key.strip().lower(), value.strip()
            if key in ("upload", "download", "total") and re.fullmatch(r"[0-9]{1,18}", value):
                values[key] = int(value)
        if not values.get("total") or "upload" not in values or "download" not in values:
            raise HomeProxyError("Subscription-Userinfo is missing a valid upload, download, or total value.")
        used = values["upload"] + values["download"]
        return {"total": values["total"], "remaining": max(0, values["total"] - used)}

    def _fetch_quota(self):
        url = self._subscription()
        origin = urlsplit(url)
        if origin.scheme != "https" or not origin.hostname or origin.username is not None:
            raise HomeProxyError("Quota lookup requires an HTTPS subscription URL.")
        user_agent = self._uci_get("subscription.user_agent") or "HomeProxy"
        context = ssl.create_default_context()
        for _ in range(3):
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname != origin.hostname
                    or (parsed.port or 443) != (origin.port or 443) or parsed.username is not None):
                raise HomeProxyError("The subscription provider redirected quota lookup to another origin.")
            path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
            connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=6, context=context)
            try:
                connection.request("GET", path, headers={"User-Agent": user_agent, "Connection": "close"})
                with connection.getresponse() as response:
                    location = response.getheader("Location")
                    if response.status in (301, 302, 303, 307, 308) and location:
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        raise HomeProxyError(f"Quota lookup returned HTTP {response.status}.")
                    return self._parse_quota(response.getheader("Subscription-Userinfo"))
            finally:
                connection.close()
        raise HomeProxyError("Too many redirects during quota lookup.")

    def subscription_quota(self, refresh=False):
        if not self.quota_lock.acquire(blocking=False):
            return dict(self.quota_snapshot, quota_pending=True, quota_retry_in=3)
        try:
            now = time.monotonic()
            can_refresh = refresh and (self.quota_checked_at is None
                                       or now - self.quota_checked_at >= self.QUOTA_MANUAL_INTERVAL)
            if can_refresh or now >= self.quota_due:
                error = None
                try:
                    quota = self._fetch_quota()
                except HomeProxyError as exc:
                    error = str(exc)
                except (OSError, ValueError, http.client.HTTPException, subprocess.TimeoutExpired):
                    error = "Could not read the subscription quota."
                self.quota_checked_at = time.monotonic()
                if error is None:
                    self.quota_snapshot = {"quota": quota, "quota_error": None, "quota_updated_at": time.time()}
                    self.quota_retry_interval = self.QUOTA_RETRY_INTERVAL
                    self.quota_due = self.quota_checked_at + self.QUOTA_INTERVAL
                else:
                    self.quota_snapshot = dict(self.quota_snapshot, quota_error=error)
                    self.quota_due = self.quota_checked_at + self.quota_retry_interval
                    self.quota_retry_interval = min(self.quota_retry_interval * 2, self.QUOTA_MAX_RETRY_INTERVAL)
            return dict(self.quota_snapshot, quota_pending=False,
                        quota_retry_in=max(1, math.ceil(self.quota_due - time.monotonic())))
        finally:
            self.quota_lock.release()

    @staticmethod
    def _fetch_public_ip():
        connection = http.client.HTTPSConnection("ipinfo.io", timeout=5)
        try:
            connection.request("GET", "/json", headers={"Accept": "application/json", "Connection": "close"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise HomeProxyError("Router IP lookup is unavailable.")
                raw = response.read(16385)
                if len(raw) > 16384:
                    raise HomeProxyError("Router IP lookup returned an invalid response.")
                payload = json.loads(raw)
            if (not isinstance(payload, dict) or not isinstance(payload.get("ip"), str)
                    or not re.fullmatch(r"[A-Z]{2}", payload.get("country") or "")):
                raise HomeProxyError("Router IP lookup returned no country.")
            return {"ip": str(ipaddress.ip_address(payload["ip"])), "country": payload["country"]}
        finally:
            connection.close()

    def public_ip(self, refresh=False):
        if not self.ip_lock.acquire(blocking=False):
            return {"public_ip": self.ip_sample, "ip_pending": True, "ip_retry_in": self.IP_RETRY_INTERVAL}
        try:
            interval = self.IP_RETRY_INTERVAL if refresh else self.IP_ERROR_INTERVAL if self.ip_stale else self.IP_INTERVAL
            if self.ip_checked_at is None or time.monotonic() - self.ip_checked_at >= interval:
                try:
                    self.ip_sample = self._fetch_public_ip()
                except (HomeProxyError, OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
                    self.ip_stale = True
                else:
                    self.ip_stale = False
                finally:
                    self.ip_checked_at = time.monotonic()
            retry_interval = self.IP_ERROR_INTERVAL if self.ip_stale else self.IP_INTERVAL
            return {
                "public_ip": self.ip_sample,
                "ip_stale": self.ip_stale,
                "ip_retry_in": max(1, math.ceil(retry_interval - (time.monotonic() - self.ip_checked_at))),
            }
        finally:
            self.ip_lock.release()
