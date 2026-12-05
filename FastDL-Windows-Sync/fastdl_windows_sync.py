import argparse
import base64
import contextlib
import ctypes
import getpass
import hashlib
import http.client
import ipaddress
import json
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
import ssl
import stat
import sys
import threading
import time
import uuid


CHUNK = 1024 * 1024
CHECKPOINT = 64 * CHUNK
RATES = {"low": 1_000_000, "medium": 2_000_000, "high": 0}
WINDOWS_DEVICE_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])")
HOME = Path(os.environ["LOCALAPPDATA"]) / "FastDL-Windows-Sync"
FOLDER_CONFIG = HOME / "destination.txt"
KEY_FILE = HOME / "file-key.dpapi"


class SyncStopped(Exception):
    pass


class DataBlob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def protect(data, decrypt=False):
    source = ctypes.create_string_buffer(data)
    original = DataBlob(len(data), ctypes.addressof(source))
    result = DataBlob()
    crypt = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not crypt(ctypes.byref(original), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


class RouterRequestError(OSError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class RouterTransportError(OSError):
    def __init__(self, action, phase, cause):
        self.action = action
        self.phase = phase
        self.windows_code = getattr(cause, "winerror", None)
        if isinstance(cause, ConnectionRefusedError) or self.windows_code == 10061:
            self.condition = "Connection refused"
        elif isinstance(cause, TimeoutError) or self.windows_code == 10060:
            self.condition = "Connection timed out"
        else:
            self.condition = "Connection failed"
        super().__init__(f"FastDL router API ({action}, {phase}): {self.condition}.")


class SMBSourceError(OSError):
    def __init__(self, stage, cause=None):
        code = getattr(cause, "winerror", None)
        self.missing = isinstance(cause, FileNotFoundError)
        detail = f" (WinError {code})" if type(code) is int else ""
        super().__init__(f"SMB source / {stage}{detail}")


@contextlib.contextmanager
def source_operation(stage):
    try:
        yield
    except SMBSourceError:
        raise
    except OSError as error:
        raise SMBSourceError(stage, error) from error


class Router:
    def __init__(self, config, key=""):
        self.host = config["host"]
        self.port = config["port"]
        self.fingerprint = config["certificate_sha256"]
        self.key = key
        self.client = config.get("client") or uuid.uuid4().hex
        self.credential = config.get("credential", "")
        self.device = os.environ.get("COMPUTERNAME", "Windows")[:64]

    def request(self, action, progress=None, **fields):
        body = {"action": action, "client": self.client, "device": self.device, "manual_smb": True, **fields}
        if action == "catalog":
            body["relative_paths"] = True
        if progress is not None:
            body["progress"] = progress
        return self._post(body)

    def _post(self, body):
        headers = {"Content-Type": "application/json", "X-FastDL-UI": "1"}
        if self.credential:
            headers["X-FastDL-Sync-Token"] = self.credential
        elif self.key:
            headers["X-FastDL-File-Key"] = self.key
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(self.host, self.port, context=context, timeout=5)
        try:
            for attempt in range(3):
                try:
                    conn.connect()
                    break
                except OSError as error:
                    failure = RouterTransportError(body["action"], "connect", error)
                    if attempt == 2 or failure.condition != "Connection refused":
                        raise failure from error
                    # The request has not been sent, so a reconnect cannot duplicate an action.
                    conn.close()
                    time.sleep(0.35 * (attempt + 1))
            peer = conn.sock.getpeercert(binary_form=True)
            if hashlib.sha256(peer).hexdigest() != self.fingerprint:
                raise OSError("FastDL router certificate changed.")
            try:
                conn.request("POST", "/api/auto-sync/client", json.dumps(body), headers)
                response = conn.getresponse()
                raw = response.read()
            except (OSError, http.client.HTTPException) as error:
                raise RouterTransportError(body["action"], "request or response", error) from error
            try:
                result = json.loads(raw)
            except ValueError:
                raise OSError("FastDL returned an invalid response.") from None
            if response.status != 200:
                message = result.get("error", f"FastDL returned HTTP {response.status}.")
                if response.status == 404:
                    message = "Update FastDL on this router to a version with Windows sync pairing."
                raise RouterRequestError(response.status, message)
            return result
        finally:
            conn.close()


def pair_windows(code):
    code = code.strip()
    if not re.fullmatch(r"FDL1-[A-Za-z0-9_-]{80,1024}", code):
        raise ValueError("Paste the pairing code from FastDL Settings.")
    encoded = code[5:]
    try:
        endpoint = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        address = ipaddress.IPv4Address(endpoint["host"])
        port = endpoint["port"]
        fingerprint = endpoint["certificate_sha256"]
        ticket = endpoint["ticket"]
        if (not address.is_private or address.is_loopback or address.is_link_local
                or not 1 <= port <= 65535 or not re.fullmatch(r"[a-f0-9]{64}", fingerprint)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32}", ticket)):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError("Invalid pairing code. Copy a new one in FastDL Settings.") from None
    config = {"host": str(address), "port": port, "certificate_sha256": fingerprint}
    router = Router(config)
    reply = router._post({"action": "pair", "client": router.client, "ticket": ticket})
    credential = reply.get("credential", "")
    if not re.fullmatch(r"[a-f0-9]{64}", credential):
        raise OSError("FastDL did not accept the pairing code.")
    config.update(client=router.client, credential=credential, primary_share=reply.get("primary_share", ""),
                  primary_path_prefix=reply.get("primary_path_prefix", []), archive_shares=reply.get("archive_shares", {}))
    return config


def name_part(name):
    if (not isinstance(name, str) or not name or name.endswith((".", " "))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or WINDOWS_DEVICE_NAME.fullmatch(name.partition(".")[0].rstrip(" ").upper())):
        raise ValueError(f"Filename cannot be used on Windows: {name!r}")
    return name


def stamp(info):
    return f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_ino}"


def same_open_file(actual, expected):
    # Windows can report creation time differently for paths and opened handles.
    return (actual.st_size, actual.st_mtime_ns, actual.st_ino) == (
        expected.st_size, expected.st_mtime_ns, expected.st_ino)


def file_stat(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"Expected a regular file: {path.name}")
    return info


def checked_source(path, entry):
    with source_operation("read metadata"):
        info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise SMBSourceError("not a regular file")
    if info.st_size != entry["size"]:
        raise SMBSourceError("size mismatch")
    if abs(info.st_mtime_ns - int(entry["mtime_ns"])) >= 1_000:
        raise SMBSourceError("timestamp mismatch")
    return info


class Sync:
    def __init__(self, router, config, folder, db, cancelled=None, on_progress=None, on_wait=None):
        self.router = router
        self.folder = folder
        self.update_sources(config)
        self.cancelled = cancelled
        self.on_progress = on_progress
        self.on_wait = on_wait
        self.progress_lock = threading.Lock()
        self.db = db
        self.rate = 0
        self.last_poll = 0
        self.progress = None
        self.manual_job = None
        self.db.execute("CREATE TABLE IF NOT EXISTS completed (target TEXT PRIMARY KEY, version TEXT, stamp TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS conflicts (target TEXT PRIMARY KEY, version TEXT, stamp TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS partial (target TEXT, version TEXT, part TEXT, stamp TEXT, offset INTEGER,"
                        " PRIMARY KEY(target, version))")
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            with self.db:
                # Retry older conflicts that may have come from inconsistent Windows file timestamps.
                self.db.execute("DELETE FROM conflicts")
                self.db.execute("PRAGMA user_version = 1")

    def update_sources(self, config):
        primary = config.get("primary_share")
        self.primary = Path(primary) if primary else None
        self.primary_override = bool(config.get("primary_override"))
        self.primary_prefix = config.get("primary_path_prefix", [])
        self.archives = {key: Path(path) for key, path in config.get("archive_shares", {}).items() if path}

    def source(self, entry):
        archive = entry.get("archive_uuid")
        root = self.archives.get(archive) if archive else self.primary
        parts = entry["path"]
        if not archive:
            if parts[:len(self.primary_prefix)] != self.primary_prefix:
                raise OSError("This file is outside the configured SMB share.")
            parts = parts[len(self.primary_prefix):]
        if root is None:
            raise OSError("The SMB share for this USB drive is unavailable.")
        return root.joinpath(*(name_part(part) for part in [*parts, entry["name"]]))

    def source_candidates(self, entry):
        legacy_allowed = entry.get("legacy_source") is not False
        manual = legacy_allowed and self.primary_override and not entry.get("archive_uuid")
        try:
            legacy = self.source(entry) if legacy_allowed else None
        except OSError:
            legacy = None
        if manual and legacy is not None:
            yield legacy
        name = name_part(entry["name"])
        router_prefix = "\\\\" + str(getattr(self.router, "host", "")) + "\\"
        for folder in entry.get("smb_sources", ()):
            if not isinstance(folder, str) or not folder.casefold().startswith(router_prefix.casefold()):
                continue
            yield Path(folder).joinpath(name)
        if not manual and legacy is not None:
            yield legacy
        if manual and self.primary is not None and entry["path"]:
            # A user-supplied share may start at the download folder rather than the drive root.
            yield self.primary.joinpath(*(name_part(part) for part in entry.get("relative", [name])))

    def probe_source(self, entry):
        error = None
        for source in dict.fromkeys(self.source_candidates(entry)):
            timer = threading.Timer(4, self.on_wait, args=(entry["name"],)) if self.on_wait else None
            if timer:
                timer.start()
            try:
                return source, checked_source(source, entry)
            except SMBSourceError as failure:
                if error is None or error.missing:
                    error = failure
            finally:
                if timer:
                    timer.cancel()
                    timer.join()
        if error is not None:
            raise error
        raise SMBSourceError("no mapped share")

    @contextlib.contextmanager
    def open_smb_source(self, source):
        with source_operation("open file"):
            reader = source.open("rb")
        with reader:
            yield reader

    def report(self, force=False, allow_pending=False):
        if self.cancelled and self.cancelled():
            raise SyncStopped()
        now = time.monotonic()
        if force or now - self.last_poll >= 2:
            with self.progress_lock:
                progress = dict(self.progress) if self.progress else None
                if progress and now - self.sample_activity >= 5:
                    progress.update(stage="waiting", speed=0)
            reply = self.router.request("claim", progress, **({"job": self.manual_job} if self.manual_job else {}))
            self.last_poll = time.monotonic()
            self.rate = RATES[reply["priority"]]
            if not reply["ready"]:
                if allow_pending and reply.get("available"):
                    return False
                raise SyncStopped()
            if self.on_progress and progress:
                self.on_progress(progress)
        return True

    @contextlib.contextmanager
    def keep_lease(self):
        stop = threading.Event()
        errors = []

        def renew():
            while not stop.wait(2):
                try:
                    self.report(force=True)
                except (SyncStopped, OSError, http.client.HTTPException, ValueError) as error:
                    errors.append(error)
                    return

        def check():
            if errors:
                raise errors[0]
            if self.cancelled and self.cancelled():
                raise SyncStopped()

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield check
        finally:
            stop.set()
            thread.join()

    def release(self):
        self.progress = None
        with contextlib.suppress(OSError, http.client.HTTPException, ValueError):
            self.router.request("release")

    def remember(self, target, entry, info):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO completed VALUES (?, ?, ?)",
                            (str(target), entry["version"], stamp(info)))
            self.db.execute("DELETE FROM conflicts WHERE target=?", (str(target),))

    def start_progress(self, entry, offset=0):
        self.progress = {"name": entry["name"], "total": entry["size"], "bytes": offset, "speed": 0,
                         "archived": bool(entry.get("archive_uuid")), "stage": "copying"}
        self.sample_at = time.monotonic()
        self.sample_activity = self.sample_at
        self.sample_bytes = offset
        while not self.report(force=True, allow_pending=True):
            time.sleep(1)

    def advance_progress(self, count):
        with self.progress_lock:
            self.progress["bytes"] += count
            now = self.sample_activity = time.monotonic()
            elapsed = now - self.sample_at
            if elapsed >= 0.9:
                current = self.progress["bytes"]
                self.progress["speed"] = round((current - self.sample_bytes) / elapsed)
                self.sample_at, self.sample_bytes = now, current

    def checkpoint(self, writer, target, version, part, identity):
        writer.flush()
        os.fsync(writer.fileno())
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO partial VALUES (?, ?, ?, ?, ?)",
                            (str(target), version, part.name, identity, writer.tell()))

    def copy(self, source, target, entry, previous, baseline=None):
        version = entry["version"]
        record = self.db.execute("SELECT part, stamp, offset FROM partial WHERE target=? AND version=?",
                                 (str(target), version)).fetchone()
        part = self.folder / (record[0] if record else ".fastdl-smb-" + uuid.uuid4().hex + ".partial")
        identity = stamp(previous)
        partial = file_stat(part) if record else None
        offset = record[2] if record and record[1] == identity and partial and record[2] <= partial.st_size else 0
        self.start_progress(entry, offset)
        checkpoint_at = offset
        with self.keep_lease() as check, self.open_smb_source(source) as reader, part.open("r+b" if partial else "xb") as writer:
            with source_operation("verify opened file"):
                if not same_open_file(os.fstat(reader.fileno()), previous):
                    raise SMBSourceError("source changed before copy")
            writer.truncate(offset)
            writer.seek(offset)
            with source_operation("seek to offset"):
                reader.seek(offset)
            if not partial:
                self.checkpoint(writer, target, version, part, identity)
            try:
                while offset < entry["size"]:
                    check()
                    started = time.monotonic()
                    with source_operation("read contents"):
                        chunk = reader.read(min(CHUNK, entry["size"] - offset))
                    if not chunk:
                        raise SMBSourceError("unexpected end of file")
                    check()
                    writer.write(chunk)
                    offset += len(chunk)
                    if self.rate:
                        time.sleep(max(0, len(chunk) / self.rate - (time.monotonic() - started)))
                    self.advance_progress(len(chunk))
                    if offset - checkpoint_at >= CHECKPOINT:
                        self.checkpoint(writer, target, version, part, identity)
                        checkpoint_at = offset
            except (SyncStopped, OSError, http.client.HTTPException, ValueError):
                with contextlib.suppress(OSError, sqlite3.Error):
                    self.checkpoint(writer, target, version, part, identity)
                raise
            with source_operation("verify after copy"):
                if not same_open_file(os.fstat(reader.fileno()), previous) or stamp(source.stat()) != identity:
                    raise SMBSourceError("source changed during copy")
            self.checkpoint(writer, target, version, part, identity)
            check()
        self.report(force=True)
        self.check_target_directory(target.parent)
        if baseline is None:
            # Windows rename fails if the destination now exists.
            part.rename(target)
        else:
            current = file_stat(target)
            if not current or stamp(current) != baseline or current.st_size == entry["size"]:
                raise OSError("The destination changed during SMB sync. Existing file was kept.")
            part.replace(target)
        self.remember(target, entry, file_stat(target))
        with self.db:
            self.db.execute("DELETE FROM partial WHERE target=? AND version=?", (str(target), version))

    def run_once(self):
        self.progress = None
        catalog = self.router.request("catalog")
        if catalog.get("manual_job"):
            return self.run_manual(catalog)
        if not catalog["available"]:
            if catalog.get("manual_pending"):
                return "Waiting for the manual SMB sync slot."
            if catalog.get("enabled") is False:
                return "Paused in FastDL."
            if catalog.get("transport") == "https":
                return "FastDL is using HTTPS."
            return "Waiting for the FastDL sync slot."
        seen = set()
        conflicts = False
        candidates = []
        for entry in catalog["entries"]:
            try:
                target = self.target(entry)
                local = file_stat(target)
            except (OSError, ValueError):
                conflicts = True
                continue
            folded = str(target.relative_to(self.folder)).casefold()
            if folded in seen:
                continue
            seen.add(folded)
            if local and local.st_size == entry["size"]:
                continue
            candidates.append((entry, target, stamp(local) if local else None))
        blocked = []
        blocked_families = set()
        for entry, target, baseline in candidates:
            part = re.fullmatch(r"(.+)\.part[0-9]+\.(rar|zip|7z)", target.name, re.I)
            family = (target.parent, part[1].casefold(), part[2].casefold()) if part else None
            if family in blocked_families:
                continue
            try:
                source, previous = self.probe_source(entry)
                self.check_target_directory(target.parent, create=True)
            except OSError as error:
                blocked.append(error)
                if family:
                    blocked_families.add(family)
                continue
            self.copy(source, target, entry, previous, baseline)
            return f"Synced {entry['name']}"
        if blocked:
            if isinstance(blocked[0], SMBSourceError):
                raise blocked[0]
            raise OSError(f"{len(blocked)} file(s) waiting for SMB. {blocked[0]}") from blocked[0]
        if not self.primary and not self.archives and not any(entry.get("smb_sources") for entry in catalog["entries"]):
            raise OSError("No SMB share found on the router. Check SMB paths in FastDL Sync.")
        self.report(force=True)
        return "Waiting for files. Existing name conflicts were kept." if conflicts else "Waiting for completed downloads."

    def target(self, entry):
        parts = entry.get("relative", [entry["name"]])
        if not isinstance(parts, list) or not parts or parts[-1] != entry["name"]:
            raise ValueError("Invalid local sync path.")
        target = self.folder.joinpath(*(name_part(part) for part in parts))
        self.check_target_directory(target.parent)
        return target

    def run_manual(self, catalog):
        entry = catalog["entries"][0]
        self.manual_job = catalog["manual_job"]
        details = {"job": self.manual_job, "index": catalog["index"]}
        try:
            target = self.target(entry)
            local = file_stat(target)
            if local and local.st_size == entry["size"]:
                self.router.request("manual_step", **details, outcome="skipped")
                return "Synced (already present) " + entry["name"]
            self.start_progress(entry)
            with self.keep_lease() as check:
                source, previous = self.probe_source(entry)
                self.check_target_directory(target.parent, create=True)
                check()
            self.copy(source, target, entry, previous, stamp(local) if local else None)
            self.router.request("manual_step", **details, outcome="copied")
            return "Synced " + entry["name"]
        except (OSError, ValueError, http.client.HTTPException, sqlite3.Error) as error:
            with contextlib.suppress(OSError, http.client.HTTPException):
                self.router.request("manual_step", **details, outcome="error", error=str(error)[:500])
            raise
        finally:
            self.manual_job = None
            self.release()

    def check_target_directory(self, directory, create=False):
        current = self.folder
        for part in directory.relative_to(self.folder).parts:
            current = current / part
            if create:
                current.mkdir(exist_ok=True)
            try:
                info = current.lstat()
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError(f"Cannot use local sync folder: {current}")


def select_folder():
    from tkinter import Tk, filedialog

    window = Tk()
    window.withdraw()
    try:
        path = filedialog.askdirectory(title="Choose the FastDL sync folder", mustexist=True)
    finally:
        window.destroy()
    if not path:
        raise SystemExit("No destination selected.")
    folder = Path(path).resolve(strict=True)
    if str(folder).startswith("\\\\"):
        raise SystemExit("Choose a local Windows drive for the destination.")
    FOLDER_CONFIG.write_text(str(folder), encoding="utf-8")
    return folder


def run():
    parser = argparse.ArgumentParser(description="FastDL Windows SMB sync")
    parser.add_argument("--choose-folder", action="store_true", help="Pick a destination before starting")
    parser.add_argument("--import-key", action="store_true", help="Save a File Manager key supplied on standard input")
    args = parser.parse_args()
    HOME.mkdir(exist_ok=True)
    config = json.loads(Path(__file__).with_name("router.json").read_text(encoding="utf-8-sig"))
    if args.import_key or not KEY_FILE.is_file():
        key = sys.stdin.readline().strip() if args.import_key else getpass.getpass("FastDL File Manager key: ").strip()
        if not 16 <= len(key) <= 256 or any(not 33 <= ord(char) <= 126 for char in key):
            raise SystemExit("Invalid File Manager key.")
        Router(config, key).request("catalog")
        KEY_FILE.write_bytes(protect(key.encode("ascii")))
        if args.import_key:
            return
    key = protect(KEY_FILE.read_bytes(), decrypt=True).decode("ascii")
    with (HOME / "client.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise SystemExit("FastDL SMB Sync is already running. Close it before changing the folder.") from None
        folder = select_folder() if args.choose_folder or not FOLDER_CONFIG.is_file() else Path(FOLDER_CONFIG.read_text(encoding="utf-8"))
        with contextlib.closing(sqlite3.connect(HOME / "sync.sqlite3")) as db:
            sync = Sync(Router(config, key), config, folder, db)
            print(f"FastDL SMB Sync → {folder}", flush=True)
            previous = None
            try:
                while True:
                    retry_after = 4
                    try:
                        message = sync.run_once()
                    except SyncStopped:
                        time.sleep(2)
                        continue
                    except (OSError, ValueError, http.client.HTTPException) as error:
                        sync.release()
                        message = str(error)
                        retry_after = 20
                    if message != previous:
                        print(message, flush=True)
                        previous = message
                    if not message.startswith("Synced "):
                        time.sleep(retry_after)
            except KeyboardInterrupt:
                pass
            finally:
                sync.release()


if __name__ == "__main__":
    run()
