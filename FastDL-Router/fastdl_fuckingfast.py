"""Optional browser-assisted queue for FuckingFast file pages."""

import http.client
import re
import ssl
import time
import uuid
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit


def is_direct_url(url):
    return bool(isinstance(url, str) and re.fullmatch(
        r"https://dl\.fuckingfast\.co/dl/[A-Za-z0-9_-]{16,512}", url
    ))


def source_url(url):
    return bool(isinstance(url, str) and re.fullmatch(
        r"https://fuckingfast\.co/[a-zA-Z0-9]{8,32}", url
    ))


def valid_filename(name):
    return isinstance(name, str) and bool(re.fullmatch(r"[^/\\\x00-\x1f]{1,255}", name))


class FileLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = {}

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        link = dict(attrs).get("href") or ""
        self.add_link(link)

    def add_link(self, link):
        page, _, fragment = link.partition("#")
        name = unquote(fragment)
        if source_url(page) and valid_filename(name):
            self.parts.setdefault(page, name)

    def results(self):
        if not self.parts:
            raise ValueError("No named FuckingFast file pages found. If FitGirl opens a paste page, copy its file-page links here.")
        if len(self.parts) > 250:
            raise ValueError("Select up to 250 FuckingFast files at a time.")
        return [{"page": page, "name": name} for page, name in self.parts.items()]


def scan_game_page(url):
    if isinstance(url, str) and url.startswith("https://fuckingfast.co/"):
        links = FileLinks()
        for link in url.splitlines():
            links.add_link(link.strip())
        return links.results()
    if not isinstance(url, str) or not re.fullmatch(
            r"https://fitgirl-repacks\.site/[a-zA-Z0-9-]{1,200}/?", url):
        raise ValueError("Enter an HTTPS FitGirl game page.")
    path = urlsplit(url).path.rstrip("/") + "/"
    conn = http.client.HTTPSConnection("fitgirl-repacks.site", timeout=8, context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"FitGirl game page returned HTTP {response.status}.")
            if "text/html" not in response.getheader("Content-Type", "").lower():
                raise ValueError("FitGirl did not return a game page.")
            limit = 2 * 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError("FitGirl game page is too large.")
    finally:
        conn.close()
    links = FileLinks()
    links.feed(body.decode("utf-8", "replace"))
    links.close()
    return links.results()


def has_expired_link(task):
    if task["status"] != "error" or not is_direct_url(task["url"]):
        return False
    return task.get("error", "").startswith((
        "Link expired", "URL returned a webpage", "Server returned HTTP 403",
        "Server returned HTTP 404", "Server returned HTTP 410"
    ))


def needs_first_link(task):
    return bool(task.get("ff_page")) and task["url"] == task["ff_page"] and task["status"] == "queued"


def needs_link(task):
    return needs_first_link(task) or (
        bool(task.get("ff_page")) and task.get("ff_retries", 0) < 1 and has_expired_link(task)
    )


def preparation_state(tasks):
    batches = {}
    pending = []
    for task in tasks:
        if not task.get("ff_page"):
            continue
        batch = task.get("ff_batch")
        batches.setdefault(batch, []).append(task)
        if needs_link(task):
            pending.append(batch)
    if not batches:
        return None
    current = batches[pending[0] if pending else next(reversed(batches))]
    ready = sum(t["status"] == "completed" or
                (t["url"] != t["ff_page"] and not has_expired_link(t)) for t in current)
    return {"ready": ready, "total": len(current), "pending": bool(pending)}


class BrowserQueue:
    def __init__(self, manager):
        self.manager = manager
        self.lease = None

    def claim(self):
        manager = self.manager
        with manager.lock:
            now = time.monotonic()
            if self.lease and self.lease[2] > now:
                return None
            self.lease = None
            if not manager.storage_ready or manager.storage_error or manager.shutting_down:
                return None
            for task in manager.tasks:
                tid = task["id"]
                if needs_link(task) and tid not in manager.active_runs and tid not in manager._updating_links:
                    nonce = uuid.uuid4().hex
                    self.lease = (tid, nonce, now + 90)
                    return {"id": tid, "lease": nonce, "page": task["ff_page"], "name": task["filename"]}
            return None

    def finish(self, body, apply):
        manager = self.manager
        with manager.lock:
            lease = self.lease
            if not lease or lease[0] != body.get("id") or lease[1] != body.get("lease") or lease[2] <= time.monotonic():
                return {"ok": False, "error": "FuckingFast request expired. Retry preparation."}
            if not apply:
                self.lease = None
                return {"ok": True}
            if not is_direct_url(body.get("direct")):
                raise ValueError("FuckingFast did not return an HTTPS download link.")
        try:
            ok, message, _ = manager.update_link(lease[0], body["direct"], ff_refresh=True)
            return {"ok": ok, "error": "" if ok else message}
        finally:
            with manager.lock:
                if self.lease == lease:
                    self.lease = None

    def handle(self, endpoint, body):
        if endpoint == "scan":
            return {"ok": True, "files": scan_game_page(body.get("url"))}
        if endpoint in ("queue", "queue_prepared"):
            entries = body.get("files")
            if not isinstance(entries, list) or not 1 <= len(entries) <= 250:
                raise ValueError("Select between 1 and 250 file pages.")
            files = {}
            direct = {} if endpoint == "queue_prepared" else None
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("Invalid FuckingFast file entry.")
                page, name = entry.get("page"), entry.get("name")
                if not source_url(page) or not valid_filename(name):
                    raise ValueError("Invalid FuckingFast file page or name.")
                if direct is not None:
                    if page in files or not is_direct_url(entry.get("direct")):
                        raise ValueError("Every selected file must have one direct FuckingFast link.")
                    direct[page] = entry["direct"]
                files[page] = name
            ids = self.manager.add_tasks(list(files), body.get("connections"), body.get("start_now", True),
                                         ff_sources=files, ff_direct=direct, game_page=body.get("game_page"),
                                         game_folder=body.get("game_folder"))
            return {"ok": True, "added": len(ids)}
        if endpoint == "claim":
            return {"ok": True, "task": self.claim()}
        if endpoint in ("apply", "release"):
            return self.finish(body, endpoint == "apply")
        raise ValueError("Unknown FuckingFast action.")
