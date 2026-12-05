"""Dedicated resolver and FitGirl mirror scanner for filekeeper.net."""

import gzip
import http.client
import os
import re
import ssl
import time
import urllib.parse
from html.parser import HTMLParser


CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
RESERVED_PATHS = {
    "download", "register", "login", "catalogue", "premium", "contact",
    "pages", "faq", "tos", "privacy", "about", "api", "static", "images", "js", "css",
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


def parse_filekeeper_url(url):
    """Return (normalized_page_url, optional_filename) if url is a FileKeeper file page, else (None, None)."""
    if not isinstance(url, str):
        return None, None
    raw = url.strip()
    if not raw:
        return None, None
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        return None, None
    host = (parsed.hostname or "").lower()
    if host not in ("filekeeper.net", "www.filekeeper.net"):
        return None, None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts or len(parts) > 2:
        return None, None
    code = parts[0]
    if code.lower() in RESERVED_PATHS or not CODE_RE.fullmatch(code):
        return None, None
    if len(parts) == 1 and parsed.path.endswith("/"):
        return None, None
    filename = None
    if len(parts) == 2:
        cand = urllib.parse.unquote(parts[1]).strip()
        if VALID_NAME_RE.fullmatch(cand):
            filename = cand
    norm = f"https://filekeeper.net/{code}" + (f"/{parts[1]}" if len(parts) == 2 else "")
    return norm, filename


def is_filekeeper_url(url):
    return parse_filekeeper_url(url)[0] is not None


def extract_code(url):
    norm, _ = parse_filekeeper_url(url)
    if not norm:
        return None
    return urllib.parse.urlsplit(norm).path.strip("/").split("/", 1)[0]


def is_fitgirl_url(url):
    return isinstance(url, str) and bool(FITGIRL_PAGE_RE.fullmatch(url.strip()))


def _decode_body(resp, raw):
    if (resp.getheader("Content-Encoding") or "").lower().strip() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", "replace")


class _FitGirlParser(HTMLParser):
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
        norm, fname = parse_filekeeper_url(link)
        if not norm:
            return
        code = extract_code(norm)
        if code in self._seen_codes:
            return
        if not fname:
            cand = os.path.basename(fallback_text)
            if VALID_NAME_RE.fullmatch(cand):
                fname = cand
            else:
                fname = f"filekeeper_{code}"
        self._seen_codes.add(code)
        self.parts[norm] = fname

    def results(self):
        if not self.parts:
            raise ValueError("No FileKeeper links found on that FitGirl page.")
        if len(self.parts) > MAX_FILES:
            raise ValueError(f"Select up to {MAX_FILES} FileKeeper files at a time.")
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
        raise ValueError("Enter a FitGirl game page or FileKeeper links.")
    raw_text = url.strip()
    if not is_fitgirl_url(raw_text):
        parser = _FitGirlParser()
        for line in raw_text.splitlines():
            parser.add_link(line.strip())
        if parser.parts:
            return parser.results()
        raise ValueError("Enter an HTTPS FitGirl game page or FileKeeper links.")
    body_html = fetch_fitgirl_html(raw_text, user_agent=user_agent, ignore_ssl=ignore_ssl)
    parser = _FitGirlParser()
    parser.feed(body_html)
    parser.close()
    return parser.results()


def inspect_game_page(url, user_agent=DEFAULT_UA, ignore_ssl=False):
    """Fetch a FitGirl page once and detect both FileKeeper and FuckingFast mirrors."""
    html = fetch_fitgirl_html(url, user_agent=user_agent, ignore_ssl=ignore_ssl)
    fk_parser = _FitGirlParser()
    fk_parser.feed(html)
    fk_parser.close()
    fk_files = [{"page": p, "name": n} for p, n in fk_parser.parts.items()]
    if len(fk_files) > MAX_FILES:
        raise ValueError(f"Select up to {MAX_FILES} FileKeeper files at a time.")
    ff_count = 0
    try:
        import fastdl_fuckingfast as _ff
        ff_parser = _ff.FileLinks()
        ff_parser.feed(html)
        ff_parser.close()
        ff_count = len(ff_parser.parts)
    except Exception:
        ff_count = 0
    if not fk_files and not ff_count:
        raise ValueError("No FileKeeper or FuckingFast links found on that FitGirl page.")
    return {"ok": True, "filekeeper": fk_files, "fuckingfast_count": ff_count}


class _DownloadPageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.countdown_attrs = {}
        self.form_action = ""
        self.form_fields = {}
        self._in_form = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        ad = dict(attrs)
        if ad.get("id") == "download-countdown":
            self.countdown_attrs = ad
        if t == "form" and (ad.get("method") or "").lower() == "post":
            self._in_form = True
            self.form_action = ad.get("action") or ""
        elif t == "input" and self._in_form:
            name = ad.get("name")
            if name:
                self.form_fields[name] = ad.get("value") or ""

    def handle_endtag(self, tag):
        if tag.lower() == "form":
            self._in_form = False


def _is_direct_download_url(url):
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("filekeeper.net", "www.filekeeper.net"):
        return parsed.path.startswith("/d/")
    return True


def _sleep_abortable(seconds, stop_ev=None):
    if seconds <= 0:
        return
    if stop_ev is not None:
        if stop_ev.wait(seconds):
            raise InterruptedError("Stopped")
    else:
        time.sleep(seconds)


def _fk_request(method, path, body=None, headers=None, ctx=None, timeout=15):
    parsed = urllib.parse.urlsplit(path)
    host = parsed.hostname or "filekeeper.net"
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
    """Resolve a FileKeeper page URL to its direct download URL using fast-path POST then stateful fallback."""
    norm, _ = parse_filekeeper_url(page_url)
    if not norm:
        raise ValueError("Invalid FileKeeper file URL.")
    code = extract_code(norm)
    ua = user_agent or DEFAULT_UA
    ctx = make_ssl_context(ignore_ssl)

    for attempt in range(3):
        if stop_ev is not None and stop_ev.is_set():
            raise InterruptedError("Stopped")
        try:
            form_body = urllib.parse.urlencode({
                "op": "download2",
                "id": code,
                "rand": "",
                "referer": "",
                "method_free": "",
                "down_direct": "1",
            })
            st, hdrs, html = _fk_request(
                "POST",
                f"https://filekeeper.net/{code}",
                body=form_body,
                headers={
                    "User-Agent": ua,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Encoding": "identity",
                    "Origin": "https://filekeeper.net",
                    "Referer": norm,
                    "Connection": "close",
                },
                ctx=ctx,
            )
            loc = next((v for k, v in hdrs if k.lower() == "location"), None)
            if st in (301, 302, 303, 307, 308) and loc:
                direct = urllib.parse.urljoin("https://filekeeper.net/", loc.strip())
                if _is_direct_download_url(direct):
                    return direct
            if st == 404:
                raise ValueError("FileKeeper file was not found (HTTP 404).")
            if st in (429, 500, 502, 503, 504):
                raise RuntimeError(f"FileKeeper returned HTTP {st}")
            if st == 200:
                low = html.lower()
                if "file not found" in low or "no such file" in low or "has been removed" in low:
                    raise ValueError("FileKeeper file was removed or not found.")

            cookies = {}
            cur = norm
            page_html = ""
            for _ in range(5):
                req_hdrs = {
                    "User-Agent": ua,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                }
                if cookies:
                    req_hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
                st2, hdrs2, body2 = _fk_request("GET", cur, headers=req_hdrs, ctx=ctx)
                _update_cookies(cookies, hdrs2)
                loc2 = next((v for k, v in hdrs2 if k.lower() == "location"), None)
                if st2 in (301, 302, 303, 307, 308) and loc2:
                    nxt = urllib.parse.urljoin(cur, loc2.strip())
                    if _is_direct_download_url(nxt):
                        return nxt
                    if (urllib.parse.urlsplit(nxt).hostname or "").lower() not in ("filekeeper.net", "www.filekeeper.net"):
                        raise ValueError("Unexpected redirect leaving FileKeeper.")
                    cur = nxt
                    continue
                if st2 == 404:
                    raise ValueError("FileKeeper file was not found (HTTP 404).")
                if st2 in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"FileKeeper returned HTTP {st2}")
                if st2 != 200:
                    raise ValueError(f"FileKeeper returned HTTP {st2}")
                page_html = body2
                break

            low2 = page_html.lower()
            if "file not found" in low2 or "no such file" in low2 or "has been removed" in low2:
                raise ValueError("FileKeeper file was removed or not found.")
            if "just a moment..." in low2 or "cf-turnstile" in low2:
                raise ValueError("FileKeeper presented a Cloudflare/Turnstile challenge.")

            parser = _DownloadPageParser()
            parser.feed(page_html)
            parser.close()
            cd = parser.countdown_attrs
            if (cd.get("data-has-password") or "").lower() == "true":
                raise ValueError("FileKeeper file is password-protected.")
            if (cd.get("data-has-captcha") or "").lower() == "true":
                raise ValueError("FileKeeper requested a CAPTCHA for this file.")

            fields = dict(parser.form_fields)
            fields["op"] = fields.get("op") or "download2"
            fields["id"] = cd.get("data-code") or fields.get("id") or code
            fields["rand"] = cd.get("data-rand") if "data-rand" in cd else fields.get("rand", "")
            fields["referer"] = cd.get("data-referer") if "data-referer" in cd else fields.get("referer", "")
            fields["method_free"] = cd.get("data-method") if "data-method" in cd else fields.get("method_free", "")
            fields["down_direct"] = "1"

            try:
                wait_sec = max(0, min(60, int(cd.get("data-countdown") or 5))) + 1
            except ValueError:
                wait_sec = 6
            _sleep_abortable(wait_sec, stop_ev=stop_ev)

            post_target = urllib.parse.urljoin(cur, parser.form_action) if parser.form_action else "https://filekeeper.net/download"
            if (urllib.parse.urlsplit(post_target).hostname or "").lower() not in ("filekeeper.net", "www.filekeeper.net"):
                post_target = "https://filekeeper.net/download"
            post_hdrs = {
                "User-Agent": ua,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Encoding": "identity",
                "Origin": "https://filekeeper.net",
                "Referer": cur,
                "Connection": "close",
            }
            if cookies:
                post_hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            st3, hdrs3, _ = _fk_request(
                "POST", post_target, body=urllib.parse.urlencode(fields), headers=post_hdrs, ctx=ctx
            )
            loc3 = next((v for k, v in hdrs3 if k.lower() == "location"), None)
            if st3 in (301, 302, 303, 307, 308) and loc3:
                direct3 = urllib.parse.urljoin(post_target, loc3.strip())
                if _is_direct_download_url(direct3):
                    return direct3
            if st3 in (429, 500, 502, 503, 504):
                raise RuntimeError(f"FileKeeper returned HTTP {st3}")
            raise ValueError(f"Could not extract FileKeeper direct link (HTTP {st3}).")
        except (http.client.RemoteDisconnected, ConnectionResetError, RuntimeError) as err:
            if attempt >= 2:
                raise ValueError(f"FileKeeper resolution failed: {err}") from None
            _sleep_abortable(1.0 + attempt, stop_ev=stop_ev)


def is_expired_error(err):
    msg = str(err or "")
    return any(tok in msg for tok in (
        "Link expired",
        "URL returned a webpage",
        "Server returned HTTP 403",
        "Server returned HTTP 404",
        "Server returned HTTP 410",
        "HTTP 403",
        "HTTP 404",
        "HTTP 410",
        "received webpage",
    ))


def add_from_urls(manager, urls, connections=None, start_now=True):
    """Expand FitGirl game pages or direct FileKeeper links before adding tasks (runs outside manager.lock)."""
    if not isinstance(urls, list):
        return []
    with manager.lock:
        ua = manager.settings.get("user_agent") or DEFAULT_UA
        ignore_ssl = bool(manager.settings.get("ignore_ssl", False))
    expanded = []
    fk_sources = {}
    for raw in urls:
        if not isinstance(raw, str):
            continue
        u = raw.strip()
        if not u:
            continue
        if is_fitgirl_url(u):
            entries = scan_game_page(u, user_agent=ua, ignore_ssl=ignore_ssl)
            for item in entries:
                page = item["page"]
                if page not in fk_sources:
                    fk_sources[page] = item["name"]
                    expanded.append(page)
        else:
            norm, fname = parse_filekeeper_url(u)
            if norm:
                if norm not in fk_sources:
                    fk_sources[norm] = fname or f"filekeeper_{extract_code(norm)}"
                    expanded.append(norm)
            else:
                expanded.append(u)
    return manager.add_tasks(expanded, connections, start_now, fk_sources=fk_sources or None)


def handle_api(manager, endpoint, body):
    with manager.lock:
        ua = manager.settings.get("user_agent") or DEFAULT_UA
        ignore_ssl = bool(manager.settings.get("ignore_ssl", False))
    if endpoint == "inspect":
        return inspect_game_page(body.get("url"), user_agent=ua, ignore_ssl=ignore_ssl)
    if endpoint == "scan":
        files = scan_game_page(body.get("url"), user_agent=ua, ignore_ssl=ignore_ssl)
        return {"ok": True, "files": files}
    if endpoint == "queue":
        entries = body.get("files")
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_FILES:
            raise ValueError(f"Select between 1 and {MAX_FILES} FileKeeper files.")
        fk_sources = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("Invalid FileKeeper entry.")
            norm, parsed_name = parse_filekeeper_url(entry.get("page"))
            name = entry.get("name") or parsed_name
            if not norm or not isinstance(name, str) or not VALID_NAME_RE.fullmatch(name.strip()):
                raise ValueError("Invalid FileKeeper page or file name.")
            fk_sources[norm] = name.strip()
        ids = manager.add_tasks(
            list(fk_sources),
            body.get("connections"),
            body.get("start_now", True),
            fk_sources=fk_sources,
            game_page=body.get("game_page"),
            game_folder=body.get("game_folder"),
        )
        return {"ok": True, "added": len(ids)}
    raise ValueError("Unknown FileKeeper action.")


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python3 fastdl_filekeeper.py <fitgirl_or_filekeeper_url>")
        sys.exit(1)
    target = sys.argv[1].strip()
    if is_fitgirl_url(target):
        info = inspect_game_page(target)
        print(f"FileKeeper: {len(info['filekeeper'])} files | FuckingFast: {info['fuckingfast_count']} files")
        if info["filekeeper"]:
            print("Resolving first FileKeeper link:", resolve_direct_url(info["filekeeper"][0]["page"]))
    else:
        print("Resolved:", resolve_direct_url(target))
