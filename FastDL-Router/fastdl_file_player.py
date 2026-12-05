"""Optional authenticated byte-range streaming for the browser player."""

import mimetypes
import os
import re
import stat
import threading
import time
import uuid

from fastdl_files import FileError, _entry_id, _path


VIDEO_TYPES = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4",
               ".webm": "video/webm", ".mov": "video/quicktime"}
SUBTITLE_TYPES = {".srt", ".ass", ".ssa", ".vtt"}
IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jpe": "image/jpeg", ".jfif": "image/jpeg",
    ".png": "image/png", ".apng": "image/apng", ".gif": "image/gif", ".webp": "image/webp",
    ".avif": "image/avif", ".bmp": "image/bmp", ".ico": "image/x-icon", ".cur": "image/x-icon",
    ".svg": "image/svg+xml", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".heic": "image/heic", ".heif": "image/heif", ".jxl": "image/jxl", ".jp2": "image/jp2",
}
CHUNK_SIZE = 64 * 1024


def byte_range(header, size):
    if not header:
        return 0, size, False
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header)
    if not match or size == 0:
        raise FileError("The requested range is unavailable.", 416)
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(size, int(last) + 1) if last else size
    else:
        start = max(0, size - int(last or 0))
        end = size
    if start >= end:
        raise FileError("The requested range is unavailable.", 416)
    return start, end, True


class Addon:
    images_enabled = False
    assets = {"fastdl_file_player.css": "text/css", "fastdl_player_codecs.js": "text/javascript",
              "fastdl_player_ass.js": "text/javascript", "fastdl_player_ass_worker.js": "text/javascript",
              "fastdl_player_ass_wasm.js": "text/javascript", "fastdl_player_ass_wasm_modern.js": "text/javascript",
              "fastdl_player_ass.wasm": "application/wasm", "fastdl_player_ass_modern.wasm": "application/wasm",
              "fastdl_player_ass.woff2": "font/woff2",
              "fastdl_subtitle_arabic.ttf": "font/ttf",
              "fastdl_file_images.js": "text/javascript", "fastdl_file_images.css": "text/css",
              "fastdl_image_tiff.js": "text/javascript", "fastdl_image_heic.js": "text/javascript",
              "fastdl_image_jxl.js": "text/javascript", "fastdl_image_jxl.wasm": "application/wasm",
              "fastdl_player_hevc.js": "text/javascript", "fastdl_hevc_worker.js": "text/javascript",
              "fastdl_hevc_decode.js": "text/javascript", "fastdl_hevc_decode.wasm": "application/wasm",
              "fastdl_player_aac.js": "text/javascript", "fastdl_player_aac_worker.js": "text/javascript"}

    def __init__(self):
        self.lock = threading.Lock()
        self.tickets = {}
        self.streams = threading.BoundedSemaphore(4)

    def handle(self, files, operation, body):
        if operation in ("image", "images") and not self.images_enabled:
            raise FileError("The image viewer is unavailable.", 404)
        if operation == "images":
            with files._scoped_volume(body.get("scope")) as (storage, volume):
                if body.get("volume") != volume:
                    raise FileError("The storage location changed. Reopen File Manager.", 409)
                parts = _path(body.get("path"))
                with storage.directory(parts) as directory:
                    result = files._list(storage, directory, parts, body.get("offset", 0))
            return {"ok": True, "next": result["next"], "images": [
                {"name": item["name"], "id": item["id"]} for item in result["entries"]
                if not item["folder"] and os.path.splitext(item["name"])[1].lower() in IMAGE_TYPES
            ]}
        if operation not in ("open", "image"):
            raise FileError("Unknown player action.", 404)
        source = {field: body.get(field) for field in ("scope", "volume", "path", "name", "id")}
        with files._scoped_volume(source["scope"]) as (storage, volume):
            with files._open_regular(storage, volume, source):
                name = source["name"]
                modes = IMAGE_TYPES if operation == "image" else VIDEO_TYPES
                if os.path.splitext(name)[1].lower() not in modes:
                    raise FileError("Unsupported media file extension.", 415)
            subtitles = self._find_subtitles(storage, source) if operation == "open" else []
        with self.lock:
            now = time.monotonic()
            self.tickets = {token: item for token, item in self.tickets.items() if item[0] > now}
            urls = [self._ticket(item, now) for item in (source, *subtitles)]
        return {"ok": True, "url": urls[0], "subtitles": [
            {"url": url, "name": item["name"]} for item, url in zip(subtitles, urls[1:])
        ]}

    @staticmethod
    def _find_subtitles(storage, video):
        prefix = os.path.splitext(video["name"])[0].casefold()
        subtitles = []
        with storage.directory(video["path"]) as directory:
            with os.scandir(directory) as entries:
                for entry in entries:
                    stem, ext = os.path.splitext(entry.name.casefold())
                    if ext not in SUBTITLE_TYPES or not (stem == prefix or stem.startswith(prefix + ".")):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_size <= 2 * 1024 * 1024:
                        subtitles.append({**video, "name": entry.name, "id": _entry_id(info)})
                    if len(subtitles) >= 16:
                        break
        return sorted(subtitles, key=lambda source: source["name"].casefold())

    def _ticket(self, source, now):
        if len(self.tickets) >= 96:
            self.tickets.pop(next(iter(self.tickets)))
        token = uuid.uuid4().hex
        self.tickets[token] = (now + 4 * 3600, source)
        return "/api/files/play/" + token

    def serve(self, handler, token):
        files = handler.file_manager
        started = False
        size = None
        try:
            key, session, trusted = handler._file_access_credentials(True)
            if not trusted:
                files._authorize(key, session)
            with self.lock:
                ticket = self.tickets.get(token)
            if not ticket or ticket[0] <= time.monotonic():
                raise FileError("Open the video again to renew playback.", 404)
            source = ticket[1]
            if not self.streams.acquire(blocking=False):
                raise FileError("Too many playback requests.", 429)
            try:
                with files._scoped_volume(source["scope"]) as (storage, volume):
                    with files._open_regular(storage, volume, source) as (fd, info):
                        size = info.st_size
                        start, end, partial = byte_range(handler.headers.get("Range"), size)
                        ext = os.path.splitext(source["name"])[1].lower()
                        content_type = (VIDEO_TYPES.get(ext) or IMAGE_TYPES.get(ext)
                                        or mimetypes.guess_type(source["name"])[0] or "application/octet-stream")
                        handler.send_response(206 if partial else 200)
                        handler.send_header("Content-Type", content_type)
                        handler.send_header("Content-Length", str(end - start))
                        handler.send_header("Accept-Ranges", "bytes")
                        if partial:
                            handler.send_header("Content-Range", f"bytes {start}-{end - 1}/{size}")
                        handler.send_header("Cache-Control", "private, no-store, no-transform")
                        handler._send_security_headers()
                        if ext == ".svg":
                            handler.send_header("Content-Security-Policy", "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:")
                        started = True
                        handler.end_headers()
                        if handler.command == "HEAD":
                            return
                        os.lseek(fd, start, os.SEEK_SET)
                        remaining = end - start
                        while remaining:
                            chunk = os.read(fd, min(CHUNK_SIZE, remaining))
                            if not chunk:
                                handler.close_connection = True
                                break
                            handler.wfile.write(chunk)
                            remaining -= len(chunk)
            finally:
                self.streams.release()
        except (FileError, OSError) as error:
            if started:
                handler.close_connection = True
                return
            code = error.status if isinstance(error, FileError) else 404
            handler.send_response(code)
            if code == 416 and size is not None:
                handler.send_header("Content-Range", f"bytes */{size}")
            handler.send_header("Content-Length", "0")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
