"""File manager with mount-relative USB and router storage operations."""

import contextlib
import errno
import hashlib
import hmac
import itertools
import json
import os
import re
import stat
import threading
import time
import uuid


PAGE_SIZE = 100
SEARCH_PAGE_BUDGET = 4
SEARCH_TTL = 90
SEARCH_SESSIONS = 4
VIRTUAL_ROOTS = {"dev", "proc", "sys"}
MUTATIONS = ("mkdir", "rename", "delete", "cut", "copy", "upload-check")
TEMP_PREFIX = ".fastdl-file-manager-"
INTERNAL_PREFIXES = (TEMP_PREFIX, ".fastdl-archive-")
DIRECTORY_FLAGS = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | os.O_RDONLY
READ_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | os.O_RDONLY


class FileError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _name(value):
    if (not isinstance(value, str) or value in ("", ".", "..") or "/" in value
            or "\x00" in value or value.startswith(INTERNAL_PREFIXES) or len(os.fsencode(value)) > 255):
        raise FileError("Invalid file or folder name.")
    return value


def _path(value):
    if not isinstance(value, list) or len(value) > 64:
        raise FileError("Invalid folder path.")
    return tuple(_name(name) for name in value)


def _inside(path, parent):
    path, parent = (os.path.normpath(value).casefold() for value in (path, parent))
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return line.split()[1]
    raise FileError("Cannot verify the storage mount.", 503)


def _entry_id(info):
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"


def _upload_revision(info):
    return f"{_entry_id(info)}:{info.st_mtime_ns}:{info.st_size}"


def _chmod_usb(target, mode, *, dir_fd=None):
    """Ensure USB entries remain SMB-readable without failing on FAT/NTFS mounts."""
    with contextlib.suppress(OSError, NotImplementedError):
        if isinstance(target, int):
            os.fchmod(target, mode)
        else:
            os.chmod(target, mode, dir_fd=dir_fd)


def _heal_usb_smb_tree(usb, parts, file_name=None, file_info=None):
    """Repair 0o600/0o700 permissions left by older FastDL uploads or copies on USB."""
    if usb.root == "/":
        return
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    fd = os.dup(usb.fd)
    try:
        with contextlib.suppress(OSError):
            root_info = os.fstat(fd)
            root_mode = stat.S_IMODE(root_info.st_mode)
            if (uid is None or root_info.st_uid == uid) and (root_mode & 0o005) != 0o005:
                _chmod_usb(fd, root_mode | 0o555)
        for part in parts:
            try:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            except OSError:
                return
            os.close(fd)
            fd = child
            try:
                info = os.fstat(fd)
            except OSError:
                return
            mode = stat.S_IMODE(info.st_mode)
            if (uid is None or info.st_uid == uid) and (mode & 0o005) != 0o005:
                _chmod_usb(fd, mode | 0o555)
        if file_name is not None and file_info is not None:
            mode = stat.S_IMODE(file_info.st_mode)
            if (uid is None or file_info.st_uid == uid) and (mode & 0o004) == 0:
                _chmod_usb(file_name, mode | 0o444, dir_fd=fd)
    finally:
        os.close(fd)


def _heal_usb_walk(usb, start_parts, *, max_entries=5000):
    """Repair 0o600/0o700 modes under a USB folder without crossing mounts or symlinks."""
    if usb.root == "/":
        return
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    remaining = [max_entries]

    def walk(parts, depth):
        if depth > 64 or remaining[0] <= 0:
            return
        with usb.directory(parts) as fd:
            try:
                dir_info = os.fstat(fd)
            except OSError:
                return
            if dir_info.st_dev != usb.identity[1]:
                return
            dir_mode = stat.S_IMODE(dir_info.st_mode)
            if (uid is None or dir_info.st_uid == uid) and (dir_mode & 0o005) != 0o005:
                _chmod_usb(fd, dir_mode | 0o555)
            with os.scandir(fd) as scan:
                for entry in scan:
                    if remaining[0] <= 0:
                        return
                    if entry.name.startswith(INTERNAL_PREFIXES):
                        continue
                    remaining[0] -= 1
                    try:
                        child = (*parts, entry.name)
                        usb.check(child)
                        info = entry.stat(follow_symlinks=False)
                        if info.st_dev != usb.identity[1]:
                            continue
                        mode = stat.S_IMODE(info.st_mode)
                        if stat.S_ISDIR(info.st_mode):
                            if (uid is None or info.st_uid == uid) and (mode & 0o005) != 0o005:
                                _chmod_usb(entry.name, mode | 0o555, dir_fd=fd)
                            walk(child, depth + 1)
                        elif stat.S_ISREG(info.st_mode):
                            if (uid is None or info.st_uid == uid) and (mode & 0o004) == 0:
                                _chmod_usb(entry.name, mode | 0o444, dir_fd=fd)
                    except (FileError, OSError):
                        continue

    walk(start_parts, 0)


class USB:
    def __init__(self, root, fd, identity, protected):
        self.root = root
        self.fd = fd
        self.identity = identity
        self.protected = protected

    def entry_path(self, parts):
        return os.path.join(self.root, *parts)

    def check(self, parts, modifying=False):
        path = self.entry_path(parts)
        if any(_inside(path, item) or (modifying and _inside(item, path)) for item in self.protected):
            raise FileError("FastDL manages this file or folder.", 403)

    def check_fd(self, fd):
        if _mount_id(fd) != self.identity[0]:
            raise FileError("This entry belongs to a different mount.", 403)

    @contextlib.contextmanager
    def directory(self, parts, internal=False):
        if not internal:
            self.check(parts)
        fd = os.dup(self.fd)
        try:
            for name in parts:
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                self.check_fd(fd)
            yield fd
        finally:
            os.close(fd)


class FileManager:
    SESSION_COOKIE = "__Secure-fastdl-files"
    SESSION_MAX_AGE = 400 * 24 * 60 * 60

    def __init__(self, snapshot, mutation_guard, key_path, completed_downloads=None, protected_router_paths=None,
                 archived_downloads=None, archive_root=None, secondary_mounts=None):
        self.snapshot = snapshot
        self.mutation_guard = mutation_guard
        self.key_path = key_path
        self.completed_downloads = completed_downloads
        self.protected_router_paths = protected_router_paths
        self.archived_downloads = archived_downloads
        self.sync_excluded = lambda: set()
        self.archive_root = archive_root
        self.secondary_mounts = secondary_mounts or dict
        self.io_gate = threading.Lock()
        self.stream_gate = threading.Lock()
        self.stop_size = threading.Event()
        self.size_lock = threading.Lock()
        self.active_scan = None
        self.searches = {}
        self.download_tickets = {}
        self.download_lock = threading.Lock()
        self.upload_history_dir = os.path.join(os.path.dirname(key_path), TEMP_PREFIX + "uploads")
        self.upload_history_lock = threading.Lock()
        self.addons = {}

    def heal_usb_smb_permissions(self):
        """Ensure existing USB download/archive entries are readable by non-root SMB."""
        try:
            with self._volume() as (usb, download_dir, _):
                parts = self._download_parts(usb, download_dir)
                _heal_usb_smb_tree(usb, parts)
                _heal_usb_walk(usb, parts)
        except (FileError, OSError):
            pass
        mounts = self.secondary_mounts()
        for storage_id in mounts:
            try:
                with self._secondary_volume("secondary:" + storage_id, mounts) as (usb, _):
                    _heal_usb_smb_tree(usb, ("FastDL-Archive",))
                    _heal_usb_walk(usb, ("FastDL-Archive",))
            except (FileError, OSError):
                continue

    def _upload_history_file(self, storage_id, parts):
        identity = json.dumps((storage_id, parts), ensure_ascii=True).encode("ascii")
        return os.path.join(self.upload_history_dir, hashlib.sha256(identity).hexdigest() + ".json")

    @staticmethod
    def _read_upload_history(history_file):
        try:
            with open(history_file, encoding="utf-8") as file:
                history = json.load(file)
            return history if isinstance(history, dict) else {}
        except (OSError, ValueError):
            return {}

    def _record_upload(self, storage, parts, fd, name):
        history_file = self._upload_history_file(storage.identity[3], parts)
        temporary = history_file + ".tmp"
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            with self.upload_history_lock:
                history = self._read_upload_history(history_file)
                history[name] = [info.st_mtime_ns, info.st_size, time.time()]
                os.makedirs(self.upload_history_dir, mode=0o700, exist_ok=True)
                try:
                    with open(temporary, "w", encoding="utf-8") as file:
                        json.dump(history, file, separators=(",", ":"))
                    os.replace(temporary, history_file)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
        except OSError:
            pass  # The file is already committed. Unavailable history leaves its date unknown.

    @staticmethod
    def _entry_dates(item, info, history):
        item["modified"] = info.st_mtime
        uploaded = history.get(item["name"])
        if (stat.S_ISREG(info.st_mode) and isinstance(uploaded, list) and len(uploaded) == 3
                and uploaded[:2] == [info.st_mtime_ns, info.st_size]):
            item["uploaded"] = uploaded[2]
        return item

    @staticmethod
    def _session_signature(key, expires):
        message = b"FastDL HTTPS File Manager session v1:" + expires.encode("ascii")
        return hmac.new(key, message, "sha256").hexdigest()

    def _access_key(self):
        try:
            with open(self.key_path, "rb") as key_file:
                key = key_file.read(257).strip()
            if not 16 <= len(key) <= 256 or any(not 33 <= byte <= 126 for byte in key):
                raise OSError
        except OSError:
            raise FileError("Set up fastdl_files.key on the router to enable File Manager.", 503) from None
        return key

    def _authorize(self, provided, session=""):
        key = self._access_key()
        if provided and hmac.compare_digest(key, provided.encode("utf-8")):
            return key
        expires, _, signature = session.partition(".")
        if (len(expires) == 10 and expires.isascii() and expires.isdecimal()
                and int(expires) >= time.time() and len(signature) == 64 and signature.isascii()
                and hmac.compare_digest(self._session_signature(key, expires), signature)):
            return key
        raise FileError("Enter the File Manager access key.", 401)

    @contextlib.contextmanager
    def _volume(self):
        if not getattr(os, "O_NOFOLLOW", 0) or os.open not in os.supports_dir_fd:
            raise FileError("USB browsing requires the Linux router.", 503)
        root, download_dir, storage_id, protected, _ = self.snapshot()
        if not root or not storage_id or root == "/" or os.path.realpath(root) != root:
            raise FileError("The active USB drive is unavailable.", 503)
        with contextlib.ExitStack() as stack:
            fd = os.open(root, DIRECTORY_FLAGS)
            stack.callback(os.close, fd)
            parent = os.open(os.path.dirname(root), DIRECTORY_FLAGS)
            stack.callback(os.close, parent)
            root_stat = os.fstat(fd)
            mount = _mount_id(fd)
            if mount == _mount_id(parent):
                raise FileError("The active USB drive is unavailable.", 503)
            identity = (mount, root_stat.st_dev, root_stat.st_ino, storage_id)
            usb = USB(root, fd, identity, protected)
            state = os.path.relpath(protected[0], root)
            with usb.directory(_path(state.split(os.sep)), internal=True) as state_fd:
                with os.fdopen(os.open("storage.id", READ_FLAGS, dir_fd=state_fd), "rb") as marker:
                    usb.check_fd(marker.fileno())
                    actual_id = marker.read(257).strip()
            if actual_id != storage_id.encode("utf-8"):
                raise FileError("The active USB drive changed. Reopen File Manager.", 409)
            yield usb, download_dir, ":".join(map(str, identity))

    @contextlib.contextmanager
    def _archived_volume(self, archive_uuid):
        if not isinstance(archive_uuid, str) or not self.archive_root:
            raise FileError("The secondary USB drive is unavailable.", 409)
        root = self.archive_root(archive_uuid)
        if not root or os.path.realpath(root) != root:
            raise FileError("The secondary USB drive is unavailable.", 409)
        with contextlib.ExitStack() as stack:
            parent = os.open(os.path.dirname(root), DIRECTORY_FLAGS)
            stack.callback(os.close, parent)
            fd = os.open(os.path.basename(root), DIRECTORY_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            mount = _mount_id(fd)
            if mount != _mount_id(parent) or self.archive_root(archive_uuid) != root:
                raise FileError("The secondary USB drive changed.", 409)
            identity = (mount, info.st_dev, info.st_ino, archive_uuid)
            yield USB(root, fd, identity, ()), root, ":".join(map(str, identity))

    def handle(self, body, key, session="", remember=False, trusted_device=False, router_browse=False,
               auto_sync_enabled=True):
        authenticated_key = None if trusted_device else self._authorize(key, session)
        if not isinstance(body, dict):
            raise FileError("Invalid file manager request.")
        action = body.get("action")
        if action == "auto-sync-completed" and router_browse and not auto_sync_enabled:
            return {"ok": True, "entries": [], "paused": True}
        scan = body.get("scan")
        if action in ("size", "cancel-size") and (not isinstance(scan, str) or not 1 <= len(scan) <= 80):
            raise FileError("Invalid folder size request.")
        if action == "cancel-size":
            with self.size_lock:
                if self.active_scan == scan:
                    self.stop_size.set()
            return {"ok": True}
        if not self.io_gate.acquire(blocking=False):
            if action != "size":
                self.stop_size.set()
            raise FileError("USB file manager is busy. Try again shortly.", 429)
        try:
            if action == "size":
                with self.size_lock:
                    self.active_scan = scan
                    self.stop_size.clear()
            if action == "browse":
                if not router_browse:
                    raise FileError("Browsing the router requires HTTPS.", 403)
                result = self._browse(body.get("path"), body.get("offset", 0), body.get("show_managed") is True)
                result["addons"] = list(self.addons)
                if getattr(self.addons.get("player"), "images_enabled", False):
                    result["addons"].append("images")
            elif isinstance(action, str) and action.startswith("addon-"):
                name, _, operation = action[6:].partition(":")
                if not router_browse or name not in self.addons:
                    raise FileError("This File Manager feature is unavailable.", 404)
                result = self.addons[name].handle(self, operation, body)
            elif action == "auto-sync-completed":
                if not router_browse or self.completed_downloads is None:
                    raise FileError("Auto-sync requires HTTPS.", 403)
                result = self._completed_sync_files(body.get("include_archive") is True)
            elif action == "search":
                result = self._search(body, router_browse)
            elif action == "search-cancel":
                token = body.get("cursor")
                if isinstance(token, str):
                    self.searches.pop(token, None)
                result = {"ok": True}
            elif action == "download-ticket":
                if not router_browse:
                    raise FileError("Downloading files requires HTTPS.", 403)
                result = self._download_ticket(body)
            elif action in ("copy-across", "cut-across"):
                if not router_browse:
                    raise FileError("Transferring between storage locations requires HTTPS.", 403)
                result = dict(self._copy_across(body, move=action == "cut-across"), ok=True)
            elif body.get("scope", "usb") != "usb":
                if not router_browse:
                    raise FileError("Router storage operations require HTTPS.", 403)
                if action not in MUTATIONS:
                    raise FileError("Unknown router storage action.")
                with self._write_volume(body) as (storage, parts, fd):
                    result = dict(self._change(action, storage, parts, fd, body), ok=True)
            else:
                result = self._usb_action(action, body)
            if action in ("start", "browse") and remember and authenticated_key:
                expires = str(int(time.time()) + self.SESSION_MAX_AGE)
                result["_session"] = expires + "." + self._session_signature(authenticated_key, expires)
            return result
        except FileNotFoundError:
            raise FileError("That file or folder is no longer available.", 404) from None
        except (NotADirectoryError, PermissionError):
            raise FileError("Cannot access that file or folder.", 403) from None
        except OSError as error:
            raise FileError(error.strerror or "Storage operation failed.", 409) from None
        finally:
            if action == "size":
                with self.size_lock:
                    self.active_scan = None
            self.io_gate.release()

    @staticmethod
    def _download_parts(usb, download_dir):
        if not _inside(download_dir, usb.root):
            raise FileError("Downloads is outside the active USB drive.", 409)
        relative = os.path.relpath(download_dir, usb.root)
        return () if relative == "." else _path(relative.split(os.sep))

    def _usb_action(self, action, body):
        with self._volume() as (usb, download_dir, volume):
            if action != "start" and body.get("volume") != volume:
                raise FileError("The USB drive changed. Reopen File Manager.", 409)
            parts = self._download_parts(usb, download_dir) if action == "start" else _path(body.get("path"))
            with usb.directory(parts) as fd:
                if action in ("start", "list"):
                    result = self._list(usb, fd, parts, body.get("offset", 0), body.get("show_managed") is True)
                elif action == "size":
                    result = {"size": self._size(usb, fd, parts)}
                elif action in MUTATIONS:
                    result = self._change(action, usb, parts, fd, body)
                else:
                    raise FileError("Unknown file manager action.")
            return dict(result, ok=True, volume=volume, storage=usb.identity[3], root=usb.root, path=parts)

    def _completed_sync_files(self, include_archive=False, smb_paths=None):
        entries = []
        with self._volume() as (usb, download_dir, volume):
            storage_id = usb.identity[3]
            for path, size, completed_at, folder in self.completed_downloads(storage_id):
                try:
                    parts = _path(os.path.relpath(path, usb.root).split(os.sep))
                    usb.check(parts)
                    with usb.directory(parts[:-1]) as parent:
                        info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_dev != usb.identity[1] or info.st_size != size:
                        continue
                except (FileError, OSError):
                    continue
                entries.append({"name": parts[-1], "path": parts[:-1], "size": size,
                                "id": _entry_id(info), "volume": volume,
                                "version": f"{usb.identity[3]}:{info.st_ino}:{info.st_ctime_ns}:{size}",
                                "mtime_ns": str(info.st_mtime_ns),
                                "completed_at": completed_at or info.st_mtime,
                                "relative": [folder, parts[-1]] if folder else [parts[-1]]})
                if smb_paths is not None:
                    _heal_usb_smb_tree(usb, parts[:-1], parts[-1], info)
                    entries[-1]["smb_sources"] = smb_paths(os.path.join(usb.root, *parts[:-1]))
            known = {tuple(entry["path"]) + (entry["name"],) for entry in entries}
            entries.extend(self._disk_sync_entries(
                usb, volume, self._download_parts(usb, download_dir), (), smb_paths,
                known=known, older_than=time.time() - 30))
        if include_archive and self.archived_downloads:
            grouped = {}
            for archive_uuid, path, size, version, stamp, completed_at, folder in self.archived_downloads(storage_id):
                grouped.setdefault(archive_uuid, []).append((path, size, version, stamp, completed_at, folder))
            for archive_uuid in self.secondary_mounts():
                grouped.setdefault(archive_uuid, [])
            for archive_uuid, files in grouped.items():
                try:
                    with self._archived_volume(archive_uuid) as (usb, _, volume):
                        known = set()
                        for path, size, version, stamp, completed_at, folder in files:
                            try:
                                parts = _path(os.path.relpath(path, usb.root).split(os.sep))
                                name = parts[-1]
                                usb.check(parts)
                                with usb.directory(parts[:-1]) as parent:
                                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                            except (OSError, FileError):
                                continue
                            if stat.S_ISREG(info.st_mode) and info.st_dev == usb.identity[1] and info.st_size == size:
                                if stamp and stamp != [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]:
                                    continue
                                entries.append({"name": name, "path": parts[:-1], "size": size, "archive_uuid": archive_uuid,
                                                "id": _entry_id(info), "volume": volume,
                                                "relative": [folder, name] if folder else [name],
                                                "completed_at": completed_at or info.st_mtime,
                                                "mtime_ns": str(info.st_mtime_ns),
                                                "version": version or f"{archive_uuid}:{info.st_ino}:{info.st_ctime_ns}:{size}"})
                                if smb_paths is not None:
                                    _heal_usb_smb_tree(usb, parts[:-1], name, info)
                                    entries[-1]["smb_sources"] = smb_paths(os.path.join(usb.root, *parts[:-1]))
                                known.add(parts)
                        entries.extend(self._disk_sync_entries(usb, volume, (), (), smb_paths,
                            archive_uuid=archive_uuid, known=known, older_than=time.time() - 30))
                except (FileError, OSError):
                    continue
        entries = self._ordered_sync_entries(entries)
        return {"ok": True, "entries": entries}

    @staticmethod
    def _ordered_sync_entries(entries):
        batches = {}
        singles = []
        seen = set()
        for entry in sorted(entries, key=lambda item: item["completed_at"]):
            relative = tuple(part.casefold() for part in entry["relative"])
            if relative in seen:
                continue
            seen.add(relative)
            part = re.fullmatch(r"(.+)\.part([0-9]+)\.(rar|zip|7z)", relative[-1])
            if part:
                family = relative[:-1] + (part[1], part[3])
                batches.setdefault(family, {})[int(part[2])] = entry
            else:
                singles.append([entry])
        for parts in batches.values():
            prefix = []
            for expected, index in enumerate(sorted(parts), 1):
                if expected != index:
                    break
                prefix.append(parts[index])
            if prefix:
                singles.append(prefix)
        singles.sort(key=lambda group: (group[0]["completed_at"], tuple(group[0]["relative"])))
        return [entry for group in singles for entry in group]

    def _disk_sync_entries(self, usb, volume, parts, relative, smb_paths, *, archive_uuid=None,
                           known=(), older_than=None, selected=None):
        excluded = self.sync_excluded()
        entries = []
        uid = os.geteuid() if hasattr(os, "geteuid") else None

        def walk(path, destination, selection=None):
            if len(path) >= 64:
                return
            with usb.directory(path) as fd, os.scandir(fd) as children:
                if smb_paths is not None and usb.root != "/":
                    try:
                        dir_info = os.fstat(fd)
                    except OSError:
                        dir_info = None
                    if dir_info is not None:
                        dir_mode = stat.S_IMODE(dir_info.st_mode)
                        if (uid is None or dir_info.st_uid == uid) and (dir_mode & 0o005) != 0o005:
                            _chmod_usb(fd, dir_mode | 0o555)
                for child in children:
                    if selection is not None and child.name not in selection:
                        continue
                    if child.name.startswith(".") or child.name.endswith((".part", ".partial", ".tmp")) or ".moving_" in child.name:
                        continue
                    try:
                        source = (*path, _name(child.name))
                        usb.check(source)
                        full = usb.entry_path(source)
                        if full in excluded:
                            continue
                        info = child.stat(follow_symlinks=False)
                        if info.st_dev != usb.identity[1]:
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            walk(source, (*destination, child.name))
                        elif (stat.S_ISREG(info.st_mode) and source not in known
                              and (older_than is None or max(info.st_mtime, info.st_ctime) <= older_than)):
                            entry = {"name": child.name, "path": list(path), "relative": [*destination, child.name],
                                     "size": info.st_size, "id": _entry_id(info), "volume": volume,
                                     "version": f"{usb.identity[3]}:{info.st_ino}:{info.st_ctime_ns}:{info.st_size}",
                                     "mtime_ns": str(info.st_mtime_ns), "completed_at": info.st_mtime}
                            if smb_paths is not None:
                                if usb.root != "/":
                                    file_mode = stat.S_IMODE(info.st_mode)
                                    if (uid is None or info.st_uid == uid) and (file_mode & 0o004) == 0:
                                        _chmod_usb(child.name, file_mode | 0o444, dir_fd=fd)
                                entry["smb_sources"] = smb_paths(os.path.dirname(full))
                            if archive_uuid:
                                entry["archive_uuid"] = archive_uuid
                            entries.append(entry)
                    except (FileError, OSError):
                        continue
                    if len(entries) >= 20000:
                        raise FileError("The sync folder contains too many files.", 413)

        walk(parts, relative, selected)
        return entries

    def smb_manual_entries(self, body, smb_paths):
        parts = _path(body.get("path"))
        raw_names = body.get("names", [])
        if not isinstance(raw_names, list) or len(raw_names) > 2000:
            raise FileError("Invalid SMB file selection.")
        names = {_name(name) for name in raw_names}
        scope = body.get("scope", "usb")
        if scope != "usb" and not (isinstance(scope, str) and scope.startswith("secondary:")):
            raise FileError("Select a folder on a USB drive.", 403)
        with self._scoped_volume(scope) as (usb, volume):
            if body.get("volume") != volume:
                raise FileError("The USB drive changed. Reopen File Manager.", 409)
            _heal_usb_smb_tree(usb, parts)
            base = self._download_parts(usb, self.snapshot()[1]) if scope == "usb" else ("FastDL-Archive",)
            relative = parts[len(base):] if parts[:len(base)] == base else parts[-1:]
            entries = self._disk_sync_entries(usb, volume, parts, relative, smb_paths, selected=names or None)
            if scope != "usb":
                for entry in entries:
                    entry["legacy_source"] = False
        if not entries:
            raise FileError("There are no readable files to sync in this selection.", 404)
        entries.sort(key=lambda entry: tuple(tuple((0, int(token)) if token.isdecimal() else (1, token)
                     for token in re.split(r"(\d+)", piece.casefold())) for piece in entry["relative"]))
        return entries

    def _change(self, action, storage, parts, fd, body):
        if action == "mkdir":
            return self._create_folder(storage, fd, parts, _name(body.get("name")))
        if action == "upload-check":
            return self._upload_conflicts(storage, fd, parts, body.get("names"))
        return self._modify(storage, fd, parts, body, action)

    @contextlib.contextmanager
    def _router_volume(self):
        fd = os.open("/", DIRECTORY_FLAGS)
        try:
            info = os.fstat(fd)
            identity = (_mount_id(fd), info.st_dev, info.st_ino, "router")
            protected = tuple("/" + name for name in VIRTUAL_ROOTS)
            if self.protected_router_paths:
                protected += self.protected_router_paths()
            yield USB("/", fd, identity, protected), ":".join(map(str, identity))
        finally:
            os.close(fd)

    @staticmethod
    def _mount_writable(fd):
        return not (os.fstatvfs(fd).f_flag & os.ST_RDONLY)

    @contextlib.contextmanager
    def _secondary_volume(self, scope, mounts):
        storage_id = scope.removeprefix("secondary:")
        root = mounts.get(storage_id)
        if not root:
            raise FileError("The secondary USB is unavailable.", 409)
        fd = os.open(root, DIRECTORY_FLAGS)
        try:
            mount_id = _mount_id(fd)
            parent = os.open(os.path.dirname(root), DIRECTORY_FLAGS)
            try:
                if _mount_id(parent) == mount_id or self.secondary_mounts().get(storage_id) != root:
                    raise FileError("The secondary USB changed. Refresh the folder.", 409)
            finally:
                os.close(parent)
            info = os.fstat(fd)
            identity = (mount_id, info.st_dev, info.st_ino, storage_id)
            yield USB(root, fd, identity, ()), ":".join(map(str, identity))
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def _scoped_volume(self, scope):
        if scope == "router":
            with self._router_volume() as pair:
                yield pair
        elif scope == "usb":
            with self._volume() as (storage, _, volume):
                yield storage, volume
        elif isinstance(scope, str) and scope.startswith("secondary:"):
            with self._secondary_volume(scope, self.secondary_mounts()) as pair:
                yield pair
        else:
            raise FileError("Invalid storage scope.")

    @contextlib.contextmanager
    def _write_volume(self, body):
        with contextlib.ExitStack() as stack:
            storage, volume = stack.enter_context(self._scoped_volume(body.get("scope", "usb")))
            if body.get("volume") != volume:
                raise FileError("The storage location changed. Refresh the folder.", 409)
            parts = _path(body.get("path"))
            fd = stack.enter_context(storage.directory(parts))
            if not self._mount_writable(fd):
                raise FileError("This storage location is read-only.", 403)
            yield storage, parts, fd

    def _copy_across(self, body, move=False):
        if body.get("source_scope") == body.get("scope"):
            raise FileError("Select different storage locations for this transfer.")
        name = _name(body.get("name"))
        source_request = {"scope": body.get("source_scope"), "volume": body.get("source_volume"), "path": body.get("source")}
        with self._write_volume(source_request) as (source, source_dir, source_fd):
            with self._write_volume(body) as (target, target_dir, target_fd):
                origin = (*source_dir, name)
                destination = (*target_dir, name)
                source.check(origin, modifying=True)
                target.check(destination, modifying=True)
                if _inside(target.entry_path(target_dir), source.entry_path(origin)):
                    raise FileError("A folder cannot be pasted into itself or a subfolder.")
                info = self._entry_stat(source, source_fd, name)
                if body.get("id") != _entry_id(info):
                    raise FileError("The source changed. Refresh the folder and try again.", 409)
                result = self._copy(source, source_fd, origin, target, target_fd, destination, info, durable=move)
                if move:
                    try:
                        self._modify(source, source_fd, source_dir, body, "delete")
                    except (FileError, OSError) as error:
                        raise FileError(f"Copy saved at the destination. Source removal did not finish: {error}", 409) from None
                return result

    def _browse(self, target, offset, show_managed=False):
        if not getattr(os, "O_NOFOLLOW", 0) or os.open not in os.supports_dir_fd:
            raise FileError("Router browsing requires Linux.", 503)
        root, _, storage, _, _ = self.snapshot()
        mount = tuple(root.strip("/").split("/")) if root and root != "/" else ()
        path = _path(target) if target is not None else ()
        if target is None or (mount and path[:len(mount)] == mount):
            try:
                with self._volume() as (usb, download_dir, volume):
                    live_mount = tuple(usb.root.strip("/").split("/"))
                    if live_mount != mount:
                        raise FileError("The USB drive changed. Refresh the folder.", 409)
                    parts = self._download_parts(usb, download_dir) if target is None else path[len(mount):]
                    with usb.directory(parts) as fd:
                        result = self._list(usb, fd, parts, offset, show_managed)
                        writable = self._mount_writable(fd)
                    base = self._download_parts(usb, download_dir)
                    return dict(result, ok=True, root="/", path=mount + parts, mount=mount,
                                usb_path=parts, storage=usb.identity[3], volume=volume,
                                sync_relative=parts[len(base):] if parts[:len(base)] == base else parts[-1:],
                                read_source={"scope": "usb", "path": parts, "volume": volume},
                                write_scope="usb" if writable else None, write_path=parts if writable else None,
                                write_volume=volume if writable else None)
            except (FileError, OSError):
                if target is not None:
                    raise

        if path and path[0] == "USB-Drive":
            mounts = self.secondary_mounts()
            for storage_id, secondary in mounts.items():
                prefix = tuple(secondary.strip("/").split("/"))
                if path[:len(prefix)] != prefix:
                    continue
                scope = "secondary:" + storage_id
                parts = path[len(prefix):]
                with self._secondary_volume(scope, mounts) as (usb, volume):
                    with usb.directory(parts) as fd:
                        result = self._list(usb, fd, parts, offset, show_managed)
                        writable = self._mount_writable(fd)
                    relative = parts[1:] if parts[:1] == ("FastDL-Archive",) else parts[-1:]
                    return dict(result, ok=True, root="/", path=path, mount=mount, usb_path=None, sync_relative=relative,
                                storage=storage, read_source={"scope": scope, "path": parts, "volume": volume},
                                write_scope=scope if writable else None, write_path=parts if writable else None,
                                write_volume=volume if writable else None)

        if path and path[0] in VIRTUAL_ROOTS:
            raise FileError("This is a virtual system directory.", 403)
        off = self._list_offset(offset)
        with self._router_volume() as (router, volume):
            fd = os.dup(router.fd)
            try:
                # Other mounts can be listed, but writes must stay on the selected volume.
                same_mount = True
                for name in path:
                    child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
                    os.close(fd)
                    fd = child
                    same_mount = same_mount and _mount_id(fd) == router.identity[0]
                writable = same_mount and self._mount_writable(fd)
                result = self._list_router(fd, path, off)
            finally:
                os.close(fd)
            return dict(result, ok=True, root="/", path=path, mount=mount, usb_path=None,
                        read_source={"scope": "router", "path": path, "volume": volume} if same_mount else None,
                        storage=storage if mount else "", write_scope="router" if writable else None,
                        write_path=path if writable else None, write_volume=volume if writable else None)

    def _list_router(self, fd, path, offset):
        entries = []
        history = self._read_upload_history(self._upload_history_file("router", path))
        with os.scandir(fd) as scan:
            for index, entry in enumerate(itertools.islice(scan, offset, offset + PAGE_SIZE + 1), offset):
                if index == offset + PAGE_SIZE:
                    return {"entries": entries, "next": index}
                if entry.name.startswith(INTERNAL_PREFIXES):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except (OSError, ValueError):
                    continue
                folder = stat.S_ISDIR(info.st_mode)
                entries.append(self._entry_dates({
                    "name": entry.name, "folder": folder,
                    "browsable": folder and bool(path or entry.name not in VIRTUAL_ROOTS),
                    "link": stat.S_ISLNK(info.st_mode),
                    "size": info.st_size if stat.S_ISREG(info.st_mode) else None,
                    "id": _entry_id(info),
                }, info, history))
        return {"entries": entries, "next": None}

    def upload(self, body, length, read, key, session="", trusted_device=False):
        if not trusted_device:
            self._authorize(key, session)
        if not isinstance(body, dict) or type(length) is not int or not 0 <= length < 2**63:
            raise FileError("Invalid upload request.")
        if not self.stream_gate.acquire(blocking=False):
            raise FileError("Another file transfer is running. Try again shortly.", 429)
        try:
            with self._write_volume(body) as (storage, parts, fd):
                name = _name(body.get("name"))
                replace_id = body.get("replace_id")
                if replace_id is not None and (not isinstance(replace_id, str) or not 1 <= len(replace_id) <= 128):
                    raise FileError("Invalid replacement request.")
                storage.check((*parts, name), modifying=True)
                return self._write_upload(storage, fd, parts, name, length, read, replace_id)
        except OSError as error:
            raise FileError(error.strerror or "Upload failed.", 409) from None
        finally:
            self.stream_gate.release()

    def _upload_conflicts(self, storage, fd, parts, names):
        if not isinstance(names, list) or len(names) > 100:
            raise FileError("Invalid upload file list.")
        conflicts = []
        for name in names:
            name = _name(name)
            storage.check((*parts, name), modifying=True)
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            replace_id = None
            if stat.S_ISREG(info.st_mode):
                try:
                    replace_id = _upload_revision(self._entry_stat(storage, fd, name))
                except (FileError, FileNotFoundError):
                    pass
            conflicts.append({"name": name, "id": replace_id})
        return {"conflicts": conflicts}

    def _upload_target(self, usb, fd, name, replace_id):
        if replace_id is None:
            self._require_missing(fd, name)
            return None
        try:
            info = self._entry_stat(usb, fd, name)
        except FileNotFoundError:
            raise FileError("The file to replace is no longer available. Refresh and try again.", 409) from None
        if not stat.S_ISREG(info.st_mode) or _upload_revision(info) != replace_id:
            raise FileError("The file to replace changed. Refresh and try again.", 409)
        return info

    def _write_upload(self, usb, fd, parts, name, length, read, replace_id):
        target = usb.entry_path((*parts, name))
        temporary = TEMP_PREFIX + uuid.uuid4().hex
        usb_target = usb.root != "/"
        create_mode = 0o644 if usb_target else 0o600
        with self.mutation_guard(usb.root, usb.identity[3], (target,)):
            self._check_directory(usb, fd, parts)
            original = self._upload_target(usb, fd, name, replace_id)
            out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, create_mode, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as file:
                while length:
                    chunk = read(min(length, 65536))
                    if not chunk or len(chunk) > length:
                        raise FileError("Upload was interrupted.", 409)
                    file.write(chunk)
                    length -= len(chunk)
                file.flush()
                if original is not None:
                    staged = os.fstat(file.fileno())
                    if (staged.st_uid, staged.st_gid) != (original.st_uid, original.st_gid):
                        os.fchown(file.fileno(), original.st_uid, original.st_gid)
                    mode = stat.S_IMODE(original.st_mode) & 0o777
                    if usb_target:
                        mode |= 0o444
                    if stat.S_IMODE(staged.st_mode) != mode:
                        _chmod_usb(file.fileno(), mode) if usb_target else os.fchmod(file.fileno(), mode)
                elif usb_target:
                    _chmod_usb(file.fileno(), 0o644)
                os.fsync(file.fileno())
            with self.mutation_guard(usb.root, usb.identity[3], (target,)):
                self._check_directory(usb, fd, parts)
                self._upload_target(usb, fd, name, replace_id)
                if original is not None:
                    os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                    self._record_upload(usb, parts, fd, name)
                    return {"ok": True, "name": name, "replaced": True}
                try:
                    os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    raise FileError("An item with that name already exists.", 409) from None
                except OSError as error:
                    if error.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                        raise
                    os.rename(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                self._record_upload(usb, parts, fd, name)
            return {"ok": True, "name": name}
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except OSError:
                pass

    def _download_ticket(self, body):
        source = {field: body.get(field) for field in ("scope", "volume", "path", "name", "id")}
        with self._scoped_volume(source["scope"]) as (storage, volume):
            with self._open_regular(storage, volume, source):
                pass
        token = uuid.uuid4().hex
        with self.download_lock:
            now = time.monotonic()
            self.download_tickets = {key: value for key, value in self.download_tickets.items() if value[0] > now}
            if len(self.download_tickets) >= 32:
                self.download_tickets.pop(next(iter(self.download_tickets)))
            self.download_tickets[token] = (now + 60, source)
        return {"ok": True, "ticket": token}

    @contextlib.contextmanager
    def open_download(self, token):
        with self.download_lock:
            ticket = self.download_tickets.pop(token, None)
        if not ticket or ticket[0] <= time.monotonic():
            raise FileError("The download link expired. Choose Download again.", 404)
        source = ticket[1]
        with self.open_stream(source, "", trusted_device=True, download=True) as transfer:
            yield source["name"], *transfer

    @contextlib.contextmanager
    def _open_regular(self, storage, volume, body):
        if body.get("volume") != volume:
            raise FileError("The storage location changed. Reopen File Manager.", 409)
        parts = _path(body.get("path"))
        name = _name(body.get("name"))
        storage.check((*parts, name))
        with storage.directory(parts) as parent:
            fd = os.open(name, READ_FLAGS, dir_fd=parent)
            try:
                storage.check_fd(fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or _entry_id(info) != body.get("id"):
                    raise FileError("The file changed. Refresh and try again.", 409)
                yield fd, info
            finally:
                os.close(fd)

    @contextlib.contextmanager
    def open_stream(self, body, key, session="", trusted_device=False, download=False):
        """Pin the selected USB file and make it available for a single bounded stream."""
        if not trusted_device:
            self._authorize(key, session)
        if not isinstance(body, dict):
            raise FileError("Invalid sync request.")
        if not self.stream_gate.acquire(blocking=False):
            raise FileError("Another file is being synced. Try again shortly.", 429)
        try:
            with contextlib.ExitStack() as stack:
                archive_uuid = body.get("archive_uuid")
                if archive_uuid and body.get("automatic") is not True:
                    raise FileError("The requested archive source is unavailable.", 409)
                if download or (body.get("manual_sync") is True and isinstance(body.get("scope"), str) and
                                body["scope"].startswith("secondary:")):
                    storage, volume = stack.enter_context(self._scoped_volume(body["scope"]))
                else:
                    source = self._archived_volume(archive_uuid) if archive_uuid else self._volume()
                    storage, _, volume = stack.enter_context(source)
                fd, info = stack.enter_context(self._open_regular(storage, volume, body))
                offset = body.get("offset", 0)
                if type(offset) is not int or not 0 <= offset <= info.st_size:
                    raise FileError("Invalid sync offset.", 416)
                stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
                if offset:
                    stream.seek(offset)

                def validate():
                    return _entry_id(os.fstat(fd)) == _entry_id(info)

                yield stream, info.st_size - offset, validate
        except FileNotFoundError:
            raise FileError("The file is no longer available.", 404) from None
        except PermissionError:
            raise FileError("Cannot read that file.", 403) from None
        except OSError as error:
            raise FileError(error.strerror or "USB read failed.", 409) from None
        finally:
            self.stream_gate.release()

    @staticmethod
    def _list_offset(offset):
        if type(offset) is not int or not 0 <= offset <= 10_000_000:
            raise FileError("Invalid page offset.")
        return offset

    def _search(self, body, router_browse):
        if not getattr(os, "O_NOFOLLOW", 0) or os.open not in os.supports_dir_fd:
            raise FileError("File search requires Linux.", 503)
        query = body.get("query")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 255:
            raise FileError("Enter a filename or folder name to search.")
        query = query.strip().casefold()
        now = time.monotonic()
        self.searches = {token: scan for token, scan in self.searches.items() if scan["expires"] > now}
        token = body.get("cursor")
        if token is None:
            root, _, storage_id, _, _ = self.snapshot()
            pending = {"router": [((), 0)]} if router_browse else {}
            if root and storage_id:
                pending["usb"] = [((), 0)]
            if not pending:
                raise FileError("The active USB drive is unavailable.", 503)
            if len(self.searches) >= SEARCH_SESSIONS:
                raise FileError("Too many file searches are open. Close another search and try again.", 409)
            token = uuid.uuid4().hex
            scan = {"query": query, "router": router_browse, "root": root, "storage": storage_id,
                    "usb_volume": None if router_browse else body.get("volume"), "pending": pending,
                    "next_scope": "usb"}
            self.searches[token] = scan
        elif isinstance(token, str) and token in self.searches:
            scan = self.searches[token]
            if scan["query"] != query or scan["router"] != router_browse:
                raise FileError("Search changed. Start a new search.", 409)
        else:
            raise FileError("Search expired. Search again.", 409)
        scan["expires"] = now + SEARCH_TTL
        matches = []
        pending = scan["pending"]
        deadline = now + 0.09
        try:
            for _ in range(SEARCH_PAGE_BUDGET):
                scope = scan["next_scope"]
                if not pending.get(scope):
                    scope = "router" if scope == "usb" else "usb"
                stack = pending.get(scope)
                if not stack:
                    break
                scan["next_scope"] = "router" if scope == "usb" else "usb"
                parts, offset = stack.pop()
                try:
                    page, parent, root_label, target_volume = self._search_page(scan, scope, parts, offset)
                except FileError as error:
                    if error.status not in (403, 404, 503) or not parts and not router_browse:
                        raise
                    continue
                except (FileNotFoundError, NotADirectoryError, PermissionError):
                    continue
                if page["next"] is not None:
                    stack.append((parts, page["next"]))
                if len(parent) < 64:
                    stack.extend(((*parts, item["name"]), 0) for item in reversed(page["entries"])
                                 if item["folder"] and item.get("browsable") is not False)
                for item in page["entries"]:
                    if (query not in item["name"].casefold() or item.get("link")
                            or item.get("browsable") is False and item["folder"]
                            or not item["folder"] and item["size"] is None):
                        continue
                    source = {"path": parts, "scope": scope, "volume": target_volume} if target_volume else None
                    matches.append(dict(item, path=parent, root=root_label, source=source))
                if len(matches) >= 32 or time.monotonic() >= deadline:
                    break
        except Exception:
            self.searches.pop(token, None)
            raise
        if not any(pending.values()):
            self.searches.pop(token, None)
        return {"ok": True, "matches": matches, "cursor": token if token in self.searches else None}

    def _search_page(self, scan, scope, parts, offset):
        if scope == "router":
            with self._router_volume() as (router, volume):
                with router.directory(parts) as fd:
                    writable = self._mount_writable(fd)
                    return self._list_router(fd, parts, offset), parts, "/", volume if writable else None
        with self._volume() as (usb, _, volume):
            if (usb.root != scan["root"] or usb.identity[3] != scan["storage"]
                    or (scan["usb_volume"] and volume != scan["usb_volume"])):
                raise FileError("The USB drive changed. Search again.", 409)
            scan["usb_volume"] = volume
            mount = tuple(usb.root.strip("/").split("/"))
            with usb.directory(parts) as fd:
                writable = self._mount_writable(fd)
                parent = mount + parts if scan["router"] else parts
                return self._list(usb, fd, parts, offset), parent, "/" if scan["router"] else usb.root, volume if writable else None

    def _list(self, usb, fd, parts, offset, show_managed=False):
        offset = self._list_offset(offset)
        entries = []
        managed_paths = {os.path.normpath(path).casefold() for path in usb.protected} if show_managed else set()
        history = self._read_upload_history(self._upload_history_file(usb.identity[3], parts))
        uid = os.geteuid() if hasattr(os, "geteuid") else None
        if usb.root != "/":
            with contextlib.suppress(OSError):
                dir_info = os.fstat(fd)
                dir_mode = stat.S_IMODE(dir_info.st_mode)
                if (uid is None or dir_info.st_uid == uid) and (dir_mode & 0o005) != 0o005:
                    _chmod_usb(fd, dir_mode | 0o555)
        with os.scandir(fd) as scan:
            for index, entry in enumerate(itertools.islice(scan, offset, offset + PAGE_SIZE + 1), offset):
                if index == offset + PAGE_SIZE:
                    return {"entries": entries, "next": index}
                if entry.name.startswith(INTERNAL_PREFIXES):
                    continue
                try:
                    child = (*parts, entry.name)
                    if managed_paths and os.path.normpath(usb.entry_path(child)).casefold() in managed_paths:
                        info = entry.stat(follow_symlinks=False)
                        if info.st_dev == usb.identity[1] and stat.S_ISDIR(info.st_mode):
                            entries.append({"name": entry.name, "folder": True, "size": None,
                                            "browsable": False, "managed": True})
                        continue
                    usb.check(child)
                    info = entry.stat(follow_symlinks=False)
                    folder = stat.S_ISDIR(info.st_mode)
                    if info.st_dev == usb.identity[1] and (folder or stat.S_ISREG(info.st_mode)):
                        if usb.root != "/" and (uid is None or info.st_uid == uid):
                            mode = stat.S_IMODE(info.st_mode)
                            if folder and (mode & 0o005) != 0o005:
                                _chmod_usb(entry.name, mode | 0o555, dir_fd=fd)
                            elif not folder and (mode & 0o004) == 0:
                                _chmod_usb(entry.name, mode | 0o444, dir_fd=fd)
                        item = {"name": entry.name, "folder": folder, "size": None if folder else info.st_size,
                                "id": _entry_id(info)}
                        if not folder:
                            item["version"] = f"{usb.identity[3]}:{info.st_ino}:{info.st_ctime_ns}:{info.st_size}"
                        entries.append(self._entry_dates(item, info, history))
                except (FileError, FileNotFoundError):
                    continue
        return {"entries": entries, "next": None}

    def _size(self, usb, fd, parts):
        return sum(self._walk_sizes(usb, fd, parts, [0]))

    def _walk_sizes(self, usb, fd, parts, count):
        if len(parts) > 64:
            raise FileError("Folder nesting exceeds the file manager limit.")
        with os.scandir(fd) as scan:
            for entry in scan:
                if self.stop_size.is_set():
                    raise FileError("Folder size calculation was interrupted.", 409)
                count[0] += 1
                if count[0] % 64 == 0:
                    time.sleep(0.06 if self.snapshot()[-1] else 0.02)
                child = (*parts, entry.name)
                if entry.name.startswith(INTERNAL_PREFIXES):
                    continue
                try:
                    usb.check(child)
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_dev == usb.identity[1]:
                        yield info.st_size
                    elif stat.S_ISDIR(info.st_mode):
                        sub = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=fd)
                        try:
                            usb.check_fd(sub)
                            yield from self._walk_sizes(usb, sub, child, count)
                        finally:
                            os.close(sub)
                except (FileNotFoundError, PermissionError):
                    raise FileError("Folder contents changed or could not be read.", 409) from None
                except FileError as error:
                    if error.status != 403:
                        raise

    def _create_folder(self, usb, fd, parts, name):
        target = (*parts, name)
        usb.check(target, modifying=True)
        with self.mutation_guard(usb.root, usb.identity[3], (usb.entry_path(target),)):
            self._check_directory(usb, fd, parts)
            try:
                os.mkdir(name, dir_fd=fd)
            except FileExistsError:
                raise FileError("An item with that name already exists.", 409) from None
            if usb.root != "/":
                _chmod_usb(name, 0o755, dir_fd=fd)
        return {"name": name}

    def _modify(self, usb, dest_fd, parts, body, action):
        name = _name(body.get("name"))
        source = _path(body.get("source")) if action in ("copy", "cut") else parts
        source_parts = (*source, name)
        target_name = _name(body.get("newName")) if action == "rename" else name
        target_parts = (*parts, target_name)
        src_path = usb.entry_path(source_parts)
        dst_path = usb.entry_path(target_parts)
        usb.check(source_parts, modifying=True)
        usb.check(target_parts, modifying=True)
        if action in ("copy", "cut") and _inside(usb.entry_path(parts), src_path):
            raise FileError("A folder cannot be pasted into itself or a subfolder.")
        with usb.directory(source) as source_fd:
            source_info = self._entry_stat(usb, source_fd, name)
            if body.get("id") != _entry_id(source_info):
                raise FileError("The source changed. Refresh the folder and try again.", 409)
            if action == "rename" and name == target_name:
                return {"name": name}
            if action == "copy":
                return self._copy(usb, source_fd, source_parts, usb, dest_fd, target_parts, source_info)
            if action == "cut" and source == parts:
                raise FileError("This item is already in this folder.")
            if action == "delete" and stat.S_ISREG(source_info.st_mode):
                with self.mutation_guard(usb.root, usb.identity[3], (src_path,)):
                    self._recheck(usb, source_fd, source_parts, source_info)
                    os.unlink(name, dir_fd=source_fd)
                return {"name": name}
            temporary = TEMP_PREFIX + uuid.uuid4().hex if action == "delete" else target_name
            with self.mutation_guard(usb.root, usb.identity[3], (src_path, dst_path)):
                self._recheck(usb, source_fd, source_parts, source_info)
                self._check_directory(usb, dest_fd, parts)
                self._require_missing(dest_fd, temporary)
                os.rename(name, temporary, src_dir_fd=source_fd, dst_dir_fd=dest_fd)
            if action == "delete":
                try:
                    self._remove(usb, dest_fd, temporary)
                except (OSError, FileError) as error:
                    raise FileError(f"Deletion was interrupted. Remaining data is in {temporary} ({error}).", 409) from None
            return {"name": target_name}

    @staticmethod
    def _require_missing(fd, name):
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise FileError("An item with that name already exists.", 409)

    @staticmethod
    def _entry_stat(usb, fd, name):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise FileError("Only regular files and folders can be changed.", 403)
        # OpenWrt's overlay can report a different st_dev for a regular file on the root mount.
        path_only = getattr(os, "O_PATH", 0)
        if usb.root == "/" and path_only:
            probe = os.open(name, path_only | os.O_NOFOLLOW, dir_fd=fd)
            try:
                usb.check_fd(probe)
                if _entry_id(os.fstat(probe)) != _entry_id(info):
                    raise FileError("The file changed. Refresh the folder and try again.", 409)
            finally:
                os.close(probe)
        elif info.st_dev != usb.identity[1]:
            raise FileError("This file or folder is on a different mount.", 403)
        return info

    @staticmethod
    def _check_directory(usb, fd, parts):
        root = os.open(usb.root, DIRECTORY_FLAGS)
        try:
            usb.check_fd(root)
            if not os.path.samestat(os.fstat(root), os.fstat(usb.fd)):
                raise FileError("The USB folder changed. Reopen File Manager.", 409)
        finally:
            os.close(root)
        live = os.stat(usb.entry_path(parts), follow_symlinks=False)
        opened = os.fstat(fd)
        if not os.path.samestat(live, opened):
            raise FileError("The USB folder changed. Reopen File Manager.", 409)
        with usb.directory(parts) as live_fd:
            if not os.path.samestat(os.fstat(live_fd), opened):
                raise FileError("The USB folder changed. Reopen File Manager.", 409)

    def _recheck(self, usb, fd, parts, expected):
        self._check_directory(usb, fd, parts[:-1])
        if _entry_id(self._entry_stat(usb, fd, parts[-1])) != _entry_id(expected):
            raise FileError("The source changed. Reopen File Manager.", 409)

    def _copy(self, origin, source_fd, source, destination, dest_fd, target, expected, durable=False):
        name = source[-1]
        target_name = target[-1]
        src_path, dst_path = origin.entry_path(source), destination.entry_path(target)
        guard_storage = destination if destination.root != "/" else origin
        same_folder = origin is destination and source[:-1] == target[:-1]
        temporary = TEMP_PREFIX + uuid.uuid4().hex
        with self.mutation_guard(guard_storage.root, guard_storage.identity[3], (src_path, dst_path)):
            self._recheck(origin, source_fd, source, expected)
            self._check_directory(destination, dest_fd, target[:-1])
            if not same_folder:
                self._require_missing(dest_fd, target_name)
        try:
            self._copy_entry(
                origin, source_fd, name, dest_fd, temporary, [0], 0,
                durable=durable, dest_is_usb=(destination.root != "/"),
            )
            with self.mutation_guard(guard_storage.root, guard_storage.identity[3], (src_path, dst_path)) as check_target:
                self._recheck(origin, source_fd, source, expected)
                self._check_directory(destination, dest_fd, target[:-1])
                if same_folder:
                    base, ext = (name, "") if stat.S_ISDIR(expected.st_mode) else os.path.splitext(name)
                    for index in itertools.count(1):
                        suffix = " (copy)" if index == 1 else f" (copy {index})"
                        target_name = _name(base + suffix + ext)
                        try:
                            self._require_missing(dest_fd, target_name)
                        except FileError:
                            continue
                        check_target(destination.entry_path((*target[:-1], target_name)))
                        break
                self._require_missing(dest_fd, target_name)
                os.rename(temporary, target_name, src_dir_fd=dest_fd, dst_dir_fd=dest_fd)
        except BaseException:
            try:
                self._remove(destination, dest_fd, temporary)
            except OSError:
                pass
            raise
        if durable:
            os.fsync(dest_fd)
        return {"name": target_name}

    def _copy_entry(self, usb, src, name, dst, target, count, depth, durable=False, dest_is_usb=False):
        if depth > 64 or name.startswith(INTERNAL_PREFIXES):
            raise FileError("Folder contains an unsupported entry or exceeds the nesting limit.")
        count[0] += 1
        if count[0] % 64 == 0:
            time.sleep(0.02)
        info = self._entry_stat(usb, src, name)
        if stat.S_ISDIR(info.st_mode):
            with contextlib.ExitStack() as stack:
                source = os.open(name, DIRECTORY_FLAGS, dir_fd=src)
                stack.callback(os.close, source)
                usb.check_fd(source)
                os.mkdir(target, mode=0o755 if dest_is_usb else 0o700, dir_fd=dst)
                destination = os.open(target, DIRECTORY_FLAGS, dir_fd=dst)
                stack.callback(os.close, destination)
                if dest_is_usb:
                    _chmod_usb(destination, 0o755)
                with os.scandir(source) as scan:
                    for child in scan:
                        self._copy_entry(
                            usb, source, child.name, destination, child.name, count, depth + 1,
                            durable=durable, dest_is_usb=dest_is_usb,
                        )
                if durable:
                    os.fsync(destination)
        else:
            with os.fdopen(os.open(name, READ_FLAGS, dir_fd=src), "rb") as source:
                usb.check_fd(source.fileno())
                actual = os.fstat(source.fileno())
                if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(actual, info):
                    raise FileError("The file changed while it was being copied.", 409)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                file_mode = 0o644 if dest_is_usb else 0o600
                with os.fdopen(os.open(target, flags, file_mode, dir_fd=dst), "wb") as destination:
                    if dest_is_usb:
                        _chmod_usb(destination.fileno(), 0o644)
                    delay = 0.008
                    for index, chunk in enumerate(iter(lambda: source.read(64 * 1024), b"")):
                        if index % 16 == 0:
                            delay = 0.04 if self.snapshot()[-1] else 0.008
                        destination.write(chunk)
                        time.sleep(delay)
                    if durable:
                        destination.flush()
                        os.fsync(destination.fileno())
                updated = os.fstat(source.fileno())
                if (updated.st_size, updated.st_mtime_ns) != (actual.st_size, actual.st_mtime_ns):
                    raise FileError("The file changed while it was being copied.", 409)

    def _remove(self, usb, parent, name, count=None, depth=0):
        if depth > 64:
            raise FileError("Deletion hit the folder nesting limit.", 409)
        if count is None:
            count = [0]
        count[0] += 1
        if count[0] % 64 == 0:
            time.sleep(0.02)
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=parent)
            return
        fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
        try:
            usb.check_fd(fd)
            with os.scandir(fd) as scan:
                for child in scan:
                    self._remove(usb, fd, child.name, count, depth + 1)
        finally:
            os.close(fd)
        os.rmdir(name, dir_fd=parent)
