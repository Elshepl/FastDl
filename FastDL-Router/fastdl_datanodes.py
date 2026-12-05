"""Browser-assisted queue, FitGirl mirror scanner, and HTTP fallback for datanodes.to."""

import gzip
import http.client
import json
import os
import re
import ssl
import time
import urllib.parse
import uuid
from html.parser import HTMLParser


CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
RESERVED_PATHS = {
    "download", "register", "login", "catalogue", "premium", "contact",
    "pages", "faq", "tos", "privacy", "about", "api", "static",
    "images", "js", "css", "theme_2023", "app", "d", "dnpix.gif", "billing",
}
FITGIRL_PAGE_RE = re.compile(
    r"^https?://(?:www\.)?fitgirl-repacks\.site/[A-Za-z0-9-]+/?(?:\?[^#]*)?(?:#.*)?$"
)
CODE_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
VALID_NAME_RE = re.compile(r"^[^/\\\x00-\x1f]{1,255}$")
MAX_FILES = 500


def make_ssl_context(ignore_ssl=False):
    if ignore_ssl:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if os.path.isfile(CA_BUNDLE):
        return ssl.create_default_context(cafile=CA_BUNDLE)
    return ssl.create_default_context()


def parse_datanodes_url(url):
    """Return (normalized_page_url, optional_filename) if url is a DataNodes file page, else (None, None)."""
    if not isinstance(url, str):
        return None, None
    raw = url.strip()
    if not raw:
        return None, None
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return None, None
    if parsed.scheme not in ("http", "https"):
        return None, None
    host = (parsed.hostname or "").lower()
    if host not in ("datanodes.to", "www.datanodes.to"):
        return None, None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts or len(parts) > 2:
        return None, None
    code = parts[0]
    if code.lower() in RESERVED_PATHS or not CODE_RE.fullmatch(code):
        return None, None
    filename = None
    if len(parts) == 2:
        cand = urllib.parse.unquote(parts[1]).strip()
        if VALID_NAME_RE.fullmatch(cand):
            filename = cand
    norm = f"https://datanodes.to/{code}" + (f"/{parts[1]}" if len(parts) == 2 else "")
    return norm, filename


def is_datanodes_url(url):
    return parse_datanodes_url(url)[0] is not None


def extract_code(url):
    norm, _ = parse_datanodes_url(url)
    if not norm:
        return None
    return urllib.parse.urlsplit(norm).path.strip("/").split("/", 1)[0]


def is_direct_url(url):
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw or len(raw) > 2048:
        return False
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("datanodes.to", "www.datanodes.to"):
        return parsed.path.startswith("/d/")
    if host.endswith(("cloudflare.com", "googletagmanager.com", "google-analytics.com", "cloudfront.net")):
        return False
    return bool(parsed.path and parsed.path != "/")


def is_fitgirl_url(url):
    return isinstance(url, str) and bool(FITGIRL_PAGE_RE.fullmatch(url.strip()))


def _decode_body(resp, raw):
    if (resp.getheader("Content-Encoding") or "").lower().strip() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", "replace")


def _extract_post_body(html):
    m_start = re.search(r'<div\b[^>]*class=["\'][^"\']*\bentry-content\b', html, re.IGNORECASE)
    chunk = html[m_start.start():] if m_start else html
    m_end = re.search(
        r'<(?:div|section)\b[^>]*id=["\']comments["\']|<footer\b|<aside\b|<div\b[^>]*id=["\']secondary["\']',
        chunk,
        re.IGNORECASE,
    )
    if m_end:
        chunk = chunk[:m_end.start()]
    return chunk


class _FitGirlDataNodesParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = {}
        self._seen_codes = set()
        self._cur_href = None
        self._cur_text = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            self._cur_href = dict(attrs).get("href")
            self._cur_text = []

    def handle_data(self, data):
        if self._cur_href is not None:
            self._cur_text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._cur_href is not None:
            href = self._cur_href.strip()
            text = "".join(self._cur_text).strip()
            self._cur_href = None
            self._cur_text = []
            self.add_link(href, text)

    def add_link(self, link, fallback_text=""):
        norm, fname = parse_datanodes_url(link)
        if not norm:
            return
        code = extract_code(norm)
        if code in self._seen_codes:
            return
        if not fname:
            cand = os.path.basename(fallback_text)
            fname = cand if VALID_NAME_RE.fullmatch(cand) else f"datanodes_{code}"
        self._seen_codes.add(code)
        self.parts[norm] = fname

    def results(self):
        if not self.parts:
            raise ValueError("No DataNodes links found on that FitGirl page.")
        if len(self.parts) > MAX_FILES:
            raise ValueError(f"Select up to {MAX_FILES} DataNodes files at a time.")
        return [{"page": page, "name": name} for page, name in self.parts.items()]


def fetch_fitgirl_html(url, user_agent=DEFAULT_UA, ignore_ssl=False):
    if not is_fitgirl_url(url):
        raise ValueError("Enter an HTTPS FitGirl game page.")
    cur_url = url.strip().split("#", 1)[0]
    if cur_url.startswith("http://"):
        cur_url = "https://" + cur_url[7:]
    ctx = make_ssl_context(ignore_ssl)
    for _ in range(5):
        parsed = urllib.parse.urlsplit(cur_url)
        host = (parsed.hostname or "").lower()
        if host not in ("fitgirl-repacks.site", "www.fitgirl-repacks.site"):
            raise ValueError("FitGirl redirect left fitgirl-repacks.site.")
        path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
        conn = http.client.HTTPSConnection(host, parsed.port or 443, timeout=12, context=ctx)
        try:
            conn.request("GET", path, headers={
                "User-Agent": user_agent or DEFAULT_UA,
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Encoding": "identity",
                "Connection": "close",
            })
            resp = conn.getresponse()
            loc = resp.getheader("Location")
            if resp.status in (301, 302, 303, 307, 308) and loc:
                cur_url = urllib.parse.urljoin(cur_url, loc.strip())
                continue
            if resp.status != 200:
                raise ValueError(f"FitGirl game page returned HTTP {resp.status}.")
            if "text/html" not in (resp.getheader("Content-Type") or "").lower():
                raise ValueError("FitGirl did not return an HTML game page.")
            limit = 4 * 1024 * 1024
            raw = resp.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("FitGirl game page is too large.")
            return _decode_body(resp, raw)
        finally:
            conn.close()
    raise ValueError("Too many redirects from FitGirl game page.")


def scan_game_page(url, user_agent=DEFAULT_UA, ignore_ssl=False):
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Enter a FitGirl game page or DataNodes links.")
    raw_text = url.strip()
    if not is_fitgirl_url(raw_text):
        parser = _FitGirlDataNodesParser()
        for line in raw_text.splitlines():
            parser.add_link(line.strip())
        if parser.parts:
            return parser.results()
        raise ValueError("Enter an HTTPS FitGirl game page or DataNodes links.")
    body_html = _extract_post_body(fetch_fitgirl_html(raw_text, user_agent=user_agent, ignore_ssl=ignore_ssl))
    parser = _FitGirlDataNodesParser()
    parser.feed(body_html)
    parser.close()
    return parser.results()


def inspect_game_page(url, user_agent=DEFAULT_UA, ignore_ssl=False):
    """Fetch a FitGirl page once and detect DataNodes, FileKeeper, and FuckingFast mirrors in post body."""
    html = _extract_post_body(fetch_fitgirl_html(url, user_agent=user_agent, ignore_ssl=ignore_ssl))

    dn_parser = _FitGirlDataNodesParser()
    dn_parser.feed(html)
    dn_parser.close()
    dn_files = [{"page": p, "name": n} for p, n in dn_parser.parts.items()]
    if len(dn_files) > MAX_FILES:
        raise ValueError(f"Select up to {MAX_FILES} DataNodes files at a time.")

    fk_files = []
    try:
        import fastdl_filekeeper as _fk
        fk_parser = _fk._FitGirlParser()
        fk_parser.feed(html)
        fk_parser.close()
        fk_files = [{"page": p, "name": n} for p, n in fk_parser.parts.items()][:MAX_FILES]
    except Exception:
        fk_files = []

    ff_count = 0
    try:
        import fastdl_fuckingfast as _ff
        ff_parser = _ff.FileLinks()
        ff_parser.feed(html)
        ff_parser.close()
        ff_count = len(ff_parser.parts)
    except Exception:
        ff_count = 0

    if not dn_files and not fk_files and not ff_count:
        raise ValueError("No DataNodes, FileKeeper, or FuckingFast links found on that FitGirl page.")
    return {
        "ok": True,
        "datanodes": dn_files,
        "filekeeper": fk_files,
        "fuckingfast_count": ff_count,
    }


class _DNPageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_dl_form = False
        self.form_action = ""
        self.inputs = {}
        self.dc = {}

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        d = dict(attrs)
        if t == "form" and (d.get("id") == "downloadForm" or (d.get("method") or "").lower() == "post"):
            if d.get("id") == "downloadForm" or not self.in_dl_form:
                self.in_dl_form = True
                self.form_action = d.get("action") or ""
        elif self.in_dl_form and t in ("input", "button") and d.get("name"):
            self.inputs[d["name"]] = d.get("value") or ""
        elif t == "download-countdown":
            self.dc = d

    def handle_endtag(self, tag):
        if tag.lower() == "form":
            self.in_dl_form = False


def _normalize_extracted_url(raw):
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    if not s.startswith(("http://", "https://")) and s.lower().startswith(("http%3a", "https%3a")):
        s = urllib.parse.unquote(s)
    return s


def _sleep_abortable(seconds, stop_ev=None):
    if seconds <= 0:
        return
    if stop_ev is not None:
        if stop_ev.wait(seconds):
            raise InterruptedError("Stopped")
    else:
        time.sleep(seconds)


def _dn_request(method, url, body=None, headers=None, ctx=None, timeout=15):
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "datanodes.to"
    port = parsed.port or 443
    req_path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    try:
        conn.request(method, req_path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024)
        hdrs = resp.getheaders()
        return resp.status, hdrs, _decode_body(resp, raw)
    finally:
        conn.close()


def _update_cookies(cookies, hdrs):
    for k, v in hdrs:
        if k.lower() == "set-cookie":
            pair = v.split(";", 1)[0].strip()
            if "=" in pair:
                ck_name, ck_val = pair.split("=", 1)
                cookies[ck_name.strip()] = ck_val.strip()


def resolve_direct_url(page_url, user_agent=DEFAULT_UA, ignore_ssl=False, stop_ev=None):
    """Attempt router-side resolution using DataNodes' DownloadCountdown protocol; fails cleanly if Turnstile is active."""
    norm, _ = parse_datanodes_url(page_url)
    if not norm:
        raise ValueError("Invalid DataNodes file URL.")
    code = extract_code(norm)
    ua = user_agent or DEFAULT_UA
    ctx = make_ssl_context(ignore_ssl)
    cookies = {"lang": "english"}

    def hdrs_with_cookies(extra=None):
        h = {
            "User-Agent": ua,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "close",
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        }
        if extra:
            h.update(extra)
        return h

    cur = norm
    h2 = ""
    for _ in range(5):
        st, hdrs, body = _dn_request("GET", cur, headers=hdrs_with_cookies({"Referer": f"https://datanodes.to/{code}"}), ctx=ctx)
        _update_cookies(cookies, hdrs)
        loc = next((v for k, v in hdrs if k.lower() == "location"), None)
        if st in (301, 302, 303, 307, 308) and loc:
            nxt = urllib.parse.urljoin(cur, loc.strip())
            if is_direct_url(nxt):
                return nxt
            if (urllib.parse.urlsplit(nxt).hostname or "").lower() not in ("datanodes.to", "www.datanodes.to"):
                raise ValueError("Unexpected redirect leaving DataNodes.")
            cur = nxt
            continue
        if st == 404:
            raise ValueError("DataNodes file not found (HTTP 404).")
        if st != 200:
            raise ValueError(f"DataNodes returned HTTP {st}.")
        h2 = body
        break

    if not h2:
        raise ValueError("Too many redirects from DataNodes.")
    low2 = h2.lower()
    if "file not found" in low2 or "no such file" in low2 or "has been removed" in low2:
        raise ValueError("DataNodes file was removed or not found.")

    p2 = _DNPageParser()
    p2.feed(h2)
    p2.close()
    if p2.inputs.get("op") == "download1" or "id" in p2.inputs:
        fields1 = dict(p2.inputs)
        fields1.setdefault("op", "download1")
        fields1.setdefault("id", code)
        fields1["method_free"] = fields1.get("method_free") or "Free Download >>"
        post1_url = urllib.parse.urljoin(cur, p2.form_action) if p2.form_action else cur
        st3, hdrs3, h3 = _dn_request(
            "POST",
            post1_url,
            body=urllib.parse.urlencode(fields1),
            headers=hdrs_with_cookies({
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://datanodes.to",
                "Referer": cur,
            }),
            ctx=ctx,
        )
        _update_cookies(cookies, hdrs3)
        loc3 = next((v for k, v in hdrs3 if k.lower() == "location"), None)
        if st3 in (301, 302, 303, 307, 308) and loc3:
            nxt3 = _normalize_extracted_url(urllib.parse.urljoin(post1_url, loc3.strip()))
            if is_direct_url(nxt3):
                return nxt3
        if st3 != 200:
            raise ValueError(f"DataNodes step 3 returned HTTP {st3}.")
    else:
        h3 = h2

    p3 = _DNPageParser()
    p3.feed(h3)
    p3.close()
    dc = p3.dc
    if not dc:
        raise ValueError("DataNodes download component not found on page.")
    if str(dc.get(":size-gated") or "").lower() == "true":
        raise ValueError("DataNodes marked this file as Premium-only (size-gated).")
    if str(dc.get(":has-captcha") or "").lower() == "true" or "cf-turnstile" in (dc.get("captcha-html") or "").lower():
        raise ValueError("DataNodes requires Cloudflare Turnstile in the browser (:has-captcha=true).")

    try:
        wait = max(0, min(60, int(dc.get(":countdown") or 5))) + 1
    except ValueError:
        wait = 6
    _sleep_abortable(wait, stop_ev=stop_ev)

    boundary = "----WebKitFormBoundary" + uuid.uuid4().hex[:16]
    form_fields = [
        ("op", "download2"),
        ("id", dc.get("code") or code),
        ("rand", dc.get("rand") or ""),
        ("referer", dc.get("referer") or norm),
        ("method_free", dc.get("free-method") or "Free Download >>"),
        ("method_premium", dc.get("premium-method") or ""),
        ("g_captch__a", "1"),
    ]
    if dc.get("dl-token"):
        form_fields.append(("dl_token", dc["dl-token"]))
    mp_body = (
        "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in form_fields)
        + f"--{boundary}--\r\n"
    ).encode("utf-8")

    st4, hdrs4, b4 = _dn_request(
        "POST",
        "https://datanodes.to/download",
        body=mp_body,
        headers=hdrs_with_cookies({
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Dn-Dl": "1",
            "Origin": "https://datanodes.to",
            "Referer": "https://datanodes.to/download",
        }),
        ctx=ctx,
    )
    loc4 = next((v for k, v in hdrs4 if k.lower() == "location"), None)
    if st4 in (301, 302, 303, 307, 308) and loc4:
        direct4 = _normalize_extracted_url(urllib.parse.urljoin("https://datanodes.to/download", loc4.strip()))
        if is_direct_url(direct4):
            return direct4
    if st4 == 200 and b4.lstrip().startswith("{"):
        data = json.loads(b4)
        cand = _normalize_extracted_url(data.get("url") or "")
        if is_direct_url(cand):
            return cand
        if data.get("error"):
            raise ValueError(data["error"])
        if data.get("reload"):
            raise ValueError("DataNodes rejected the robot check (Turnstile required in browser).")
    raise ValueError(f"Could not extract DataNodes direct link (HTTP {st4}).")


def has_expired_link(task):
    if task["status"] != "error" or not is_direct_url(task["url"]):
        return False
    return task.get("error", "").startswith((
        "Link expired", "URL returned a webpage", "Server returned HTTP 403",
        "Server returned HTTP 404", "Server returned HTTP 410"
    ))


def needs_first_link(task):
    return bool(task.get("dn_page")) and task["url"] == task["dn_page"] and task["status"] == "queued"


def needs_link(task):
    return needs_first_link(task) or (
        bool(task.get("dn_page")) and task.get("dn_retries", 0) < 1 and has_expired_link(task)
    )


def preparation_state(tasks):
    batches = {}
    pending = []
    current_name = ""
    for task in tasks:
        if not task.get("dn_page"):
            continue
        batch = task.get("dn_batch")
        batches.setdefault(batch, []).append(task)
        if needs_link(task):
            pending.append(batch)
            if not current_name:
                current_name = task.get("filename", "")
    if not batches:
        return None
    current = batches[pending[0] if pending else next(reversed(batches))]
    ready = sum(
        t["status"] == "completed" or (t["url"] != t["dn_page"] and not has_expired_link(t))
        for t in current
    )
    return {"ready": ready, "total": len(current), "pending": bool(pending), "current": current_name}


def add_from_urls(manager, urls, connections=None, start_now=True):
    """Expand DataNodes links from a supported page before adding tasks."""
    if not isinstance(urls, list):
        return []
    with manager.lock:
        ua = manager.settings.get("user_agent") or DEFAULT_UA
        ignore_ssl = bool(manager.settings.get("ignore_ssl", False))
    expanded = []
    dn_sources = {}
    game_pages = {}
    for raw in urls:
        if not isinstance(raw, str):
            continue
        u = raw.strip()
        if not u:
            continue
        if is_fitgirl_url(u):
            info = inspect_game_page(u, user_agent=ua, ignore_ssl=ignore_ssl)
            if info["datanodes"]:
                for item in info["datanodes"]:
                    page = item["page"]
                    if page not in dn_sources:
                        dn_sources[page] = item["name"]
                        game_pages[page] = u
                        expanded.append(page)
            else:
                raise ValueError("No DataNodes links found on that page.")
        else:
            dn_norm, dn_name = parse_datanodes_url(u)
            if dn_norm:
                if dn_norm not in dn_sources:
                    dn_sources[dn_norm] = dn_name or f"datanodes_{extract_code(dn_norm)}"
                    expanded.append(dn_norm)
            else:
                expanded.append(u)
    return manager.add_tasks(
        expanded, connections, start_now,
        dn_sources=dn_sources or None, game_pages=game_pages,
    )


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
                    self.lease = (tid, nonce, now + 120)
                    return {"id": tid, "lease": nonce, "page": task["dn_page"], "name": task["filename"]}
            return None

    def finish(self, body, apply):
        manager = self.manager
        with manager.lock:
            lease = self.lease
            if not lease or lease[0] != body.get("id") or lease[1] != body.get("lease") or lease[2] <= time.monotonic():
                return {"ok": False, "error": "DataNodes request expired. Retry preparation."}
            if not apply:
                self.lease = None
                return {"ok": True}
            direct = _normalize_extracted_url(body.get("direct") or "")
            if not is_direct_url(direct):
                raise ValueError("DataNodes did not return a valid direct download link.")
        try:
            ok, message, _ = manager.update_link(lease[0], direct, dn_refresh=True)
            return {"ok": ok, "error": "" if ok else message}
        finally:
            with manager.lock:
                if self.lease == lease:
                    self.lease = None

    def renew(self, body):
        with self.manager.lock:
            lease = self.lease
            now = time.monotonic()
            if not lease or lease[:2] != (body.get("id"), body.get("lease")) or lease[2] <= now:
                raise ValueError("DataNodes preparation expired. Retry preparation.")
            if not any(t["id"] == lease[0] and needs_link(t) for t in self.manager.tasks):
                raise ValueError("The DataNodes task is no longer waiting for preparation.")
            self.lease = (lease[0], lease[1], now + 120)
            return {"ok": True}

    def handle(self, endpoint, body):
        with self.manager.lock:
            ua = self.manager.settings.get("user_agent") or DEFAULT_UA
            ignore_ssl = bool(self.manager.settings.get("ignore_ssl", False))
        if endpoint == "inspect":
            return inspect_game_page(body.get("url"), user_agent=ua, ignore_ssl=ignore_ssl)
        if endpoint == "scan":
            return {"ok": True, "files": scan_game_page(body.get("url"), user_agent=ua, ignore_ssl=ignore_ssl)}
        if endpoint in ("queue", "queue_prepared"):
            entries = body.get("files")
            if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_FILES:
                raise ValueError(f"Select between 1 and {MAX_FILES} DataNodes files.")
            files = {}
            direct = {} if endpoint == "queue_prepared" else None
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("Invalid DataNodes file entry.")
                norm, parsed_name = parse_datanodes_url(entry.get("page"))
                name = entry.get("name") or parsed_name
                if not norm or not isinstance(name, str) or not VALID_NAME_RE.fullmatch(name.strip()):
                    raise ValueError("Invalid DataNodes file page or name.")
                if direct is not None:
                    d_url = _normalize_extracted_url(entry.get("direct") or "")
                    if norm in files or not is_direct_url(d_url):
                        raise ValueError("Every selected file must have one direct DataNodes link.")
                    direct[norm] = d_url
                files[norm] = name.strip()
            ids = self.manager.add_tasks(
                list(files),
                body.get("connections"),
                body.get("start_now", True),
                dn_sources=files,
                dn_direct=direct,
                game_page=body.get("game_page"),
                game_folder=body.get("game_folder"),
            )
            return {"ok": True, "added": len(ids)}
        if endpoint == "claim":
            if "lease" in body:
                return self.renew(body)
            return {"ok": True, "task": self.claim()}
        if endpoint in ("apply", "release"):
            return self.finish(body, endpoint == "apply")
        raise ValueError("Unknown DataNodes action.")


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python3 fastdl_datanodes.py <fitgirl_or_datanodes_url>")
        sys.exit(1)
    target = sys.argv[1].strip()
    if is_fitgirl_url(target):
        info = inspect_game_page(target)
        print(
            f"DataNodes: {len(info['datanodes'])} files | "
            f"FileKeeper: {len(info['filekeeper'])} files | "
            f"FuckingFast: {info['fuckingfast_count']} files"
        )
    else:
        print("Resolved:", resolve_direct_url(target))
