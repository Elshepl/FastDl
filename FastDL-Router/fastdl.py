#!/usr/bin/env python3
import collections
import contextlib
from functools import lru_cache
import http.client
import http.server
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import stat
import sys
import threading
import time
import urllib.parse
import base64
import errno
import hashlib
import hmac
import struct
import subprocess
import uuid
import zlib
import unicodedata
try:
    import zipfile
except ImportError:
    zipfile = None
try:
    import fastdl_fuckingfast as fuckingfast
except ImportError:
    fuckingfast = None

try:
    import fastdl_filekeeper as filekeeper
except ImportError:
    filekeeper = None

try:
    import fastdl_datanodes as datanodes
except ImportError:
    datanodes = None
try:
    import fastdl_update
except ImportError:
    fastdl_update = None
try:
    from fastdl_diagnostics import Diagnostics
except ImportError:
    Diagnostics = None
try:
    import fastdl_mounts
except ImportError:
    fastdl_mounts = None

APP_PORT = 6880
SERVICE_INSTANCE_ID = uuid.uuid4().hex
DEFAULT_BASE_DIR = "/USB-Drive/FastDL"
DEFAULT_DL_DIR = "/USB-Drive/FastDL/Downloads"
SECONDARY_USB_MOUNT = "/USB-Drive/data2"
ARCHIVE_THRESHOLD_GIB = 8
ARCHIVE_ACTIVE_RATES = {"low": 2 * 1024**2, "medium": 8 * 1024**2, "high": 0}
DEFAULT_ROUTER_SCRIPT = "/root/fastdl/FastDL.py"
BASE_DIR = DEFAULT_BASE_DIR
INCOMPLETE_DIR = os.path.join(BASE_DIR, "incomplete")
STATE_DIR = os.path.join(BASE_DIR, "state")
STATE_FILE = os.path.join(STATE_DIR, "tasks.json")
STATE_BACKUP = STATE_FILE + ".bak"
STORAGE_ID_FILE = os.path.join(STATE_DIR, "storage.id")
PROC_MOUNTS_PATH = "/proc/mounts"
SYS_BLOCK_DIR = "/sys/class/block"
DISK_BY_UUID_DIR = "/dev/disk/by-uuid"
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
CHUNK_READ_SIZE = 65536
BUFFERED_WRITE_CHUNK = CHUNK_READ_SIZE * 2
BUFFERED_WRITE_BYTES = 12 * 1024 * 1024
MIN_SPLIT_SIZE = 2 * 1024 * 1024
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
SCRIPT_PATH = os.path.abspath(__file__)
RESTART_LOCK = threading.Lock()
RESTART_REQUESTED = [False]
RESTART_TARGET = [SCRIPT_PATH if os.path.isfile(SCRIPT_PATH) else DEFAULT_ROUTER_SCRIPT]
DISK_SAFETY_MARGIN = 50 * 1024 * 1024
VERIFY_LOCK = threading.Lock()
DEST_LOCK = threading.Lock()
RESERVED_DESTS = set()
_SSL_CTX_LOCK = threading.Lock()
_SSL_CTX_CACHE = {}


INTERNAL_FS_TYPES = {
    "", "tmpfs", "ramfs", "devtmpfs", "overlay", "overlayfs",
    "squashfs", "jffs2", "ubifs", "proc", "sysfs", "autofs", "cgroup", "cgroup2",
    "debugfs", "tracefs", "securityfs", "pstore", "configfs", "fusectl", "bpf",
    "devpts", "mqueue", "hugetlbfs", "efivarfs", "rpc_pipefs", "nfsd", "binfmt_misc",
    "selinuxfs",
}
SYSTEM_MOUNTPOINTS = {
    "/", "/rom", "/overlay", "/tmp", "/var", "/dev", "/proc", "/sys",
    "/boot", "/run", "/etc", "/usr", "/root", "/bin", "/sbin", "/lib", "/lib64",
}
CASE_INSENSITIVE_FS = {"vfat", "msdos", "fat", "exfat", "ntfs", "ntfs3", "fuseblk", "cifs", "smbfs"}


def _set_storage_paths(base_dir):
    global BASE_DIR, INCOMPLETE_DIR, STATE_DIR, STATE_FILE, STATE_BACKUP, STORAGE_ID_FILE
    BASE_DIR = os.path.normpath(base_dir)
    INCOMPLETE_DIR = os.path.join(BASE_DIR, "incomplete")
    STATE_DIR = os.path.join(BASE_DIR, "state")
    STATE_FILE = os.path.join(STATE_DIR, "tasks.json")
    STATE_BACKUP = STATE_FILE + ".bak"
    STORAGE_ID_FILE = os.path.join(STATE_DIR, "storage.id")


def fsync_dir(dir_path):
    if not dir_path:
        return
    ign_open = tuple(getattr(errno, n) for n in ("EINVAL", "ENOTDIR", "EACCES", "EPERM", "ENOENT", "EISDIR") if hasattr(errno, n))
    ign_sync = tuple(getattr(errno, n) for n in ("EINVAL", "EBADF", "EROFS", "EOPNOTSUPP", "ENOTSUP") if hasattr(errno, n))
    try:
        dfd = os.open(dir_path, os.O_RDONLY)
    except OSError as e:
        if e.errno in ign_open:
            return
        raise
    try:
        os.fsync(dfd)
    except OSError as e:
        if e.errno not in ign_sync:
            raise
    finally:
        try:
            os.close(dfd)
        except Exception:
            pass


def _existing_dir(path):
    p = os.path.abspath(path or BASE_DIR)
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p or "/"


def _read_proc_mounts():
    entries = []
    try:
        with open(PROC_MOUNTS_PATH, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4:
                    dev = parts[0]
                    mp = parts[1].replace("\\040", " ").replace("\\011", "\t")
                    fs = parts[2].lower()
                    opts = parts[3]
                    entries.append({"device": dev, "mountpoint": mp, "fstype": fs, "opts": opts})
    except Exception:
        pass
    return entries


def get_mount_info(path):
    try:
        ap = os.path.abspath(path or BASE_DIR)
        cur = ap
        tail = []
        while cur and not os.path.exists(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            tail.append(os.path.basename(cur))
            cur = parent
        real_cur = os.path.realpath(cur) if cur else "/"
        for part in reversed(tail):
            real_cur = os.path.join(real_cur, part)

        best_mp = ""
        best_fs = ""
        best_dev = ""
        best_opts = ""
        real_cmp = os.path.normcase(os.path.normpath(real_cur))
        for e in _read_proc_mounts():
            mp = e["mountpoint"]
            mp_norm = "/" if mp == "/" else os.path.normpath(mp).rstrip("/\\")
            mp_cmp = "/" if mp_norm == "/" else os.path.normcase(mp_norm)
            if real_cmp == mp_cmp or real_cmp.startswith(("/" if mp_cmp == "/" else mp_cmp + os.sep)) or real_cmp.startswith(("/" if mp_cmp == "/" else mp_cmp + "/")):
                if len(mp_norm) > len(best_mp):
                    best_mp = mp_norm
                    best_fs = e["fstype"]
                    best_dev = e["device"]
                    best_opts = e["opts"]
        return {"mountpoint": best_mp, "fstype": best_fs, "device": best_dev, "opts": best_opts}
    except Exception:
        return {"mountpoint": "", "fstype": "", "device": "", "opts": ""}


def _is_system_mountpoint(mp):
    if not mp:
        return True
    mp_norm = "/" if mp == "/" else mp.rstrip("/")
    if mp_norm in SYSTEM_MOUNTPOINTS:
        return True
    return mp_norm.startswith(("/proc/", "/sys/", "/dev/"))


def _is_internal_device(dev):
    if not dev:
        return True
    dl = dev.lower()
    if dl in ("none", "rootfs", "overlay", "overlayfs", "tmpfs", "ramfs", "devtmpfs", "proc", "sysfs"):
        return True
    base = os.path.basename(dl)
    if base.startswith(("mtd", "ubi", "zram", "loop")):
        return True
    return False


def check_storage_mounted(path):
    info = get_mount_info(path)
    mp = info["mountpoint"]
    fs = info["fstype"]
    dev = info["device"]
    opts = info["opts"].split(",") if info["opts"] else []
    if _is_system_mountpoint(mp):
        return False, f"USB storage is not mounted ({path})"
    if fs in INTERNAL_FS_TYPES:
        return False, f"Target path is on internal/virtual filesystem ({fs}), not USB"
    if _is_internal_device(dev):
        return False, f"Target path is on internal/virtual device ({dev}), not USB"
    if "ro" in opts:
        return False, f"USB storage is mounted read-only ({mp})"
    return True, ""


def _is_usb_block_device(dev):
    if not dev or not dev.startswith("/dev/"):
        return False
    bname = os.path.basename(dev)
    candidates = [bname, re.sub(r"p?\d+$", "", bname)]
    for cand in candidates:
        if not cand:
            continue
        sys_p = os.path.join(SYS_BLOCK_DIR, cand)
        try:
            real_sys = os.path.realpath(sys_p)
            if "/usb" in real_sys.lower():
                return True
            rem_file = os.path.join(real_sys, "removable")
            if os.path.exists(rem_file):
                with open(rem_file, "r", encoding="utf-8", errors="replace") as f:
                    if f.read().strip() == "1":
                        return True
        except Exception:
            pass
    return bname.startswith("sd")


def _get_fs_uuid_for_device(dev):
    if not dev:
        return ""
    try:
        real_dev = os.path.realpath(dev)
        for name in os.listdir(DISK_BY_UUID_DIR):
            link = os.path.join(DISK_BY_UUID_DIR, name)
            try:
                if os.path.realpath(link) == real_dev:
                    return name
            except Exception:
                pass
    except Exception:
        pass
    if dev.startswith("/dev/sd") and shutil.which("block"):
        try:
            result = subprocess.run(["block", "info", dev], capture_output=True, text=True, timeout=3)
            match = re.search(r'\bUUID="([^"]+)"', result.stdout)
            if match:
                return match[1]
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def _read_base_redirect(mp):
    redirect_file = os.path.join(mp, "FastDL", "state", ".base_redirect")
    try:
        if os.path.isfile(redirect_file):
            with open(redirect_file, "r", encoding="utf-8", errors="replace") as f:
                rel = f.read().strip().strip("/\\")
            if rel and ".." not in rel.split("/") and ".." not in rel.split("\\"):
                cand = os.path.normpath(os.path.join(mp, rel))
                return cand
    except Exception:
        pass
    return ""


def _write_base_redirect(mp, target_base):
    if not mp:
        return
    default_base = os.path.normpath(os.path.join(mp, "FastDL"))
    target_norm = os.path.normpath(target_base)
    redir_dir = os.path.join(default_base, "state")
    redir_file = os.path.join(redir_dir, ".base_redirect")
    if os.path.normcase(target_norm) == os.path.normcase(default_base):
        if os.path.exists(redir_file):
            try:
                os.remove(redir_file)
                fsync_dir(redir_dir)
            except Exception:
                pass
        return
    mp_norm = os.path.normpath(mp).rstrip("/\\")
    if os.path.normcase(target_norm).startswith(os.path.normcase(mp_norm) + os.sep):
        rel = target_norm[len(mp_norm):].lstrip("/\\").replace("\\", "/")
    else:
        return
    os.makedirs(redir_dir, exist_ok=True)
    tmp = redir_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(rel + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, redir_file)
    fsync_dir(redir_dir)


def _has_fastdl_data_dir(base_dir):
    st_dir = os.path.join(base_dir, "state")
    if (
        os.path.exists(os.path.join(st_dir, "tasks.json"))
        or os.path.exists(os.path.join(st_dir, "tasks.json.bak"))
        or os.path.exists(os.path.join(st_dir, "storage.id"))
    ):
        return True
    inc_dir = os.path.join(base_dir, "incomplete")
    try:
        if os.path.isdir(inc_dir) and any(os.scandir(inc_dir)):
            return True
    except Exception:
        pass
    return False


def _find_fastdl_base_on_mount(mp):
    redir = _read_base_redirect(mp)
    if redir and os.path.isdir(redir):
        return redir
    mp_norm = os.path.normpath(mp)
    mp_is_data = (os.path.basename(mp_norm).lower() == "data")
    data_root = mp_norm if mp_is_data else os.path.join(mp_norm, "data")
    c_main = os.path.join(mp_norm, "FastDL")
    c_legacy_lower = os.path.join(data_root, "fastdl")
    c_legacy_camel = os.path.join(data_root, "FastDL")
    if mp_is_data:
        candidates = (c_legacy_lower, c_main)
        legacy = (c_legacy_lower,)
    else:
        candidates = (c_main, c_legacy_lower, c_legacy_camel)
        legacy = (c_legacy_lower, c_legacy_camel)
    for base in candidates:
        if _has_fastdl_data_dir(base):
            return base
    for base in legacy:
        if any(os.path.isdir(os.path.join(base, name)) for name in ("state", "incomplete")):
            return base
    return c_main


def _find_dl_dir_for_base(mp, base_dir):
    # Standard FastDL layout: <base_dir>/Downloads
    std_dl = os.path.join(base_dir, "Downloads")
    mp_norm = os.path.normpath(mp)
    mp_is_data = (os.path.basename(mp_norm).lower() == "data")
    data_root = mp_norm if mp_is_data else os.path.join(mp_norm, "data")
    parent, name = os.path.split(os.path.normpath(base_dir))
    if name.lower() == "fastdl" and os.path.normcase(parent) == os.path.normcase(data_root):
        for root in dict.fromkeys((data_root, mp_norm)):
            aria_dl = os.path.join(root, "aria2", "Downloads")
            if os.path.isdir(aria_dl):
                return aria_dl
    return std_dl


def _resolve_custom_usb_path(raw_path):
    """Resolve user-supplied USB path into (base_dir, dl_dir) keeping Downloads/incomplete/state separated."""
    p = os.path.normpath((raw_path or "").strip())
    if not p or p == ".":
        return "", ""
    info = get_mount_info(p)
    mp = info.get("mountpoint") or ""
    mp_norm = os.path.normpath(mp) if mp else ""
    if mp_norm and os.path.normcase(p) == os.path.normcase(mp_norm):
        base_dir = _find_fastdl_base_on_mount(mp_norm)
        return base_dir, _find_dl_dir_for_base(mp_norm, base_dir)
    if os.path.basename(p).lower() == "downloads":
        base_dir = os.path.dirname(p) or p
        return base_dir, p
    return p, os.path.join(p, "Downloads")


def safe_move_file(src, dst):
    """Move a file cleanly, using atomic os.replace on same filesystem or write+fsync+replace across filesystems."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        if os.stat(os.path.dirname(src)).st_dev == os.stat(os.path.dirname(dst)).st_dev:
            os.replace(src, dst)
            fsync_dir(os.path.dirname(dst))
            fsync_dir(os.path.dirname(src))
            return
    except OSError:
        pass
    tmp = dst + ".mvtmp"
    with open(src, "rb") as sf, open(tmp, "wb") as df:
        shutil.copyfileobj(sf, df, 262144)
        df.flush()
        os.fsync(df.fileno())
    os.replace(tmp, dst)
    fsync_dir(os.path.dirname(dst))
    try:
        os.remove(src)
        fsync_dir(os.path.dirname(src))
    except Exception:
        pass


def read_storage_id_from_base(base_dir):
    st_dir = os.path.join(base_dir, "state")
    id_file = os.path.join(st_dir, "storage.id")
    try:
        if os.path.exists(id_file):
            with open(id_file, "r", encoding="utf-8", errors="replace") as f:
                val = f.read().strip()
            if val:
                return val
    except Exception:
        pass
    for fname in ("tasks.json", "tasks.json.bak"):
        p = os.path.join(st_dir, fname)
        try:
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    d = json.load(f)
                if isinstance(d, dict) and isinstance(d.get("storage_id"), str) and d["storage_id"].strip():
                    return d["storage_id"].strip()
        except Exception:
            pass
    return ""


def write_storage_id(state_dir, storage_id):
    if not state_dir or not storage_id:
        return
    tmp = os.path.join(state_dir, "storage.id.tmp")
    target = os.path.join(state_dir, "storage.id")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(storage_id + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    fsync_dir(state_dir)


def _mount_free_bytes(mp):
    try:
        if hasattr(os, "statvfs"):
            st = os.statvfs(mp)
            avail = int(st.f_bavail)
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                avail = max(avail, int(st.f_bfree))
            return int(st.f_frsize) * avail
        return int(shutil.disk_usage(mp).free)
    except Exception:
        return 0


def discover_usb_candidates(custom_base_dir=""):
    cands = []
    seen_mps = set()
    custom_norm = os.path.normpath(custom_base_dir.strip()) if custom_base_dir and custom_base_dir.strip() else ""
    for e in _read_proc_mounts():
        mp = e["mountpoint"]
        mp_norm = "/" if mp == "/" else os.path.normpath(mp).rstrip("/\\")
        if mp_norm in seen_mps:
            continue
        if _is_system_mountpoint(mp_norm):
            continue
        if e["fstype"] in INTERNAL_FS_TYPES:
            continue
        if _is_internal_device(e["device"]):
            continue
        opts = e["opts"].split(",") if e["opts"] else []
        if "ro" in opts:
            continue
        if not os.path.isdir(mp_norm):
            continue
        seen_mps.add(mp_norm)
        if custom_norm and (
            os.path.normcase(custom_norm) == os.path.normcase(mp_norm)
            or os.path.normcase(custom_norm).startswith(os.path.normcase(mp_norm) + os.sep)
        ):
            base_dir, dl_dir = _resolve_custom_usb_path(custom_norm)
        else:
            base_dir = _find_fastdl_base_on_mount(mp_norm)
            dl_dir = _find_dl_dir_for_base(mp_norm, base_dir)
        st_dir = os.path.join(base_dir, "state")
        has_state = (
            os.path.exists(os.path.join(st_dir, "tasks.json"))
            or os.path.exists(os.path.join(st_dir, "tasks.json.bak"))
            or os.path.exists(os.path.join(st_dir, "storage.id"))
        )
        sid = read_storage_id_from_base(base_dir)
        fs_uuid = _get_fs_uuid_for_device(e["device"])
        is_usb = _is_usb_block_device(e["device"])
        is_std_mp = (mp_norm == "/USB-Drive" or mp_norm.startswith(("/mnt/", "/media/")))
        cands.append({
            "mountpoint": mp_norm,
            "device": e["device"],
            "fstype": e["fstype"],
            "base_dir": base_dir,
            "dl_dir": dl_dir,
            "storage_id": sid,
            "fs_uuid": fs_uuid,
            "has_state": has_state,
            "is_usb": is_usb,
            "is_std_mp": is_std_mp,
            "free": _mount_free_bytes(mp_norm),
        })
    return cands


def resolve_usb_paths(preferred_storage_id=None, preferred_fs_uuid=None, allow_new_drive=False, custom_base_dir="",
                      required_mountpoint="", required_fs_uuid=""):
    cands = discover_usb_candidates(custom_base_dir=custom_base_dir)
    if required_mountpoint:
        cands = [candidate for candidate in cands if candidate["mountpoint"] == required_mountpoint]
    if required_fs_uuid:
        cands = [candidate for candidate in cands if candidate["fs_uuid"] == required_fs_uuid]
    if not cands:
        return False, f"USB storage is not mounted ({BASE_DIR})", None

    chosen = None
    if preferred_storage_id:
        for c in cands:
            if c["storage_id"] == preferred_storage_id:
                chosen = c
                break
        if chosen is None and preferred_fs_uuid:
            for c in cands:
                if c["fs_uuid"] == preferred_fs_uuid and not c["storage_id"]:
                    chosen = c
                    break
        if chosen is None and not allow_new_drive:
            other = cands[0]
            return (
                False,
                f"Wrong USB drive connected at {other['mountpoint']} (expected storage ID {preferred_storage_id[:8]}...). Reconnect original USB drive.",
                other,
            )

    if chosen is None:
        cands.sort(
            key=lambda c: (
                1 if c["has_state"] else 0,
                1 if c["mountpoint"] == "/USB-Drive" else 0,
                1 if c["is_usb"] else 0,
                1 if c["is_std_mp"] else 0,
                c["free"],
            ),
            reverse=True,
        )
        chosen = cands[0]

    _set_storage_paths(chosen["base_dir"])
    return True, "", chosen


def get_disk_info(path):
    mounted, _ = check_storage_mounted(path)
    if not mounted:
        return {"total": 0, "free": 0, "used": 0, "mounted": False}
    try:
        target = _existing_dir(path)
        if hasattr(os, "statvfs"):
            st = os.statvfs(target)
            total = int(st.f_frsize) * int(st.f_blocks)
            avail_blocks = int(st.f_bavail)
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                avail_blocks = max(avail_blocks, int(st.f_bfree))
            free = int(st.f_frsize) * avail_blocks
            return {"total": total, "free": free, "used": max(0, total - free), "mounted": True}
        du = shutil.disk_usage(target)
        return {"total": int(du.total), "free": int(du.free), "used": int(du.used), "mounted": True}
    except Exception:
        return {"total": 0, "free": 0, "used": 0, "mounted": False}


def get_secondary_disk_info(primary_dir, path=SECONDARY_USB_MOUNT):
    if not os.path.isdir(path):
        return None
    if not os.path.ismount(path):
        return {"total": 0, "free": 0, "used": 0, "mounted": False}
    if get_mount_info(primary_dir)["mountpoint"] == path:
        return None
    return get_disk_info(path)


def check_disk_space(total_size, part_path, dl_dir):
    inc_ok, inc_err = check_storage_mounted(INCOMPLETE_DIR)
    if not inc_ok:
        return False, inc_err
    dst_ok, dst_err = check_storage_mounted(dl_dir)
    if not dst_ok:
        return False, dst_err

    inc_dir = _existing_dir(INCOMPLETE_DIR)
    dst_dir = _existing_dir(dl_dir)
    inc_info = get_disk_info(inc_dir)
    if inc_info["total"] <= 0:
        return True, ""

    if total_size <= 0:
        if inc_info["free"] < DISK_SAFETY_MARGIN:
            return False, "Insufficient USB space (less than 50 MB free)"
        return True, ""

    allocated = 0
    if part_path and os.path.exists(part_path):
        try:
            pst = os.stat(part_path)
            if hasattr(pst, "st_blocks") and pst.st_blocks > 0:
                allocated = int(pst.st_blocks) * 512
        except Exception:
            allocated = 0

    needed_inc = max(0, total_size - allocated)
    if inc_info["free"] < needed_inc + DISK_SAFETY_MARGIN:
        need_mb = round((needed_inc + DISK_SAFETY_MARGIN) / (1024 * 1024), 1)
        free_mb = round(inc_info["free"] / (1024 * 1024), 1)
        return False, f"Insufficient USB space! Need {need_mb} MB more, only {free_mb} MB free."

    try:
        if os.stat(inc_dir).st_dev != os.stat(dst_dir).st_dev:
            dst_info = get_disk_info(dst_dir)
            if dst_info["total"] > 0 and dst_info["free"] < total_size + DISK_SAFETY_MARGIN:
                return False, "Insufficient free space in destination folder."
    except Exception:
        pass
    return True, ""


def is_space_error(message):
    text = str(message).lower()
    return ("insufficient" in text and "space" in text) or "no space left on device" in text


def file_identity(info):
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def unlink_at(fd, name):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=fd)


def probe_size_hint(url, agent, ignore_ssl):
    # A size hint never downloads a body or replaces the actual download probe.
    for _ in range(5):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return None
        conn = open_http_conn(parsed, 6, ignore_ssl)
        try:
            conn.request("HEAD", build_req_path(parsed), headers={
                "User-Agent": agent, "Accept-Encoding": "identity", "Connection": "close",
            })
            response = conn.getresponse()
            redirect = response.getheader("Location")
            if response.status in (301, 302, 303, 307, 308) and redirect:
                url = urllib.parse.urljoin(url, redirect)
                continue
            length = response.getheader("Content-Length", "")
            if (response.status == 200 and length.isascii() and length.isdecimal() and len(length) <= 19
                    and "text/html" not in response.getheader("Content-Type", "").lower()):
                return int(length)
            return None
        finally:
            conn.close()
    return None


def parse_etag_info(etag):
    raw = (etag or "").strip()
    is_weak = raw.startswith(("W/", "w/"))
    if is_weak:
        raw = raw[2:].strip()
    return raw.strip('"').strip(), is_weak


def norm_etag(etag):
    val, _ = parse_etag_info(etag)
    return val


def _decode_digest_val(val):
    v = (val or "").strip().strip('"').strip(":")
    if not v:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{32}", v) or re.fullmatch(r"[0-9a-fA-F]{64}", v):
        return v.lower()
    try:
        raw = base64.b64decode(v, validate=True)
        if len(raw) in (16, 32):
            return raw.hex()
    except Exception:
        pass
    return None


def extract_server_hash(resp):
    is_partial = (getattr(resp, "status", 200) == 206)
    hdr_names = ("Repr-Digest",) if is_partial else ("Repr-Digest", "Content-Digest", "Digest")
    md5 = None
    for hname in hdr_names:
        hdr = resp.getheader(hname)
        if hdr:
            for item in hdr.split(","):
                if "=" not in item:
                    continue
                k, v = item.split("=", 1)
                algo = k.strip().lower()
                if algo in ("sha-256", "sha256"):
                    hx = _decode_digest_val(v)
                    if hx and len(hx) == 64:
                        return {"algo": "sha256", "value": hx}
                elif algo == "md5":
                    hx = _decode_digest_val(v)
                    if hx and len(hx) == 32 and not md5:
                        md5 = {"algo": "md5", "value": hx}
    if md5:
        return md5
    if not is_partial:
        cmd5 = resp.getheader("Content-MD5")
        if cmd5:
            hx = _decode_digest_val(cmd5)
            if hx and len(hx) == 32:
                return {"algo": "md5", "value": hx}
    xgh = resp.getheader("x-goog-hash")
    if xgh:
        for item in xgh.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                if k.strip().lower() == "md5":
                    hx = _decode_digest_val(v)
                    if hx and len(hx) == 32:
                        return {"algo": "md5", "value": hx}
    return None


def is_ext4_path(path):
    return get_mount_info(path)["fstype"] == "ext4"


def _get_available_ram_mb():
    """Return available RAM in MB on Linux (/proc/meminfo), or None if unavailable."""
    try:
        if not os.path.exists("/proc/meminfo"):
            return None
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    vals = parts[1].strip().split()
                    if vals and vals[0].isdigit():
                        info[parts[0].strip()] = int(vals[0])  # kB
        if "MemAvailable" in info:
            return info["MemAvailable"] / 1024.0
        free_kb = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
        return (free_kb / 1024.0) if free_kb > 0 else None
    except Exception:
        return None


def _calc_verify_timeout(filepath, extra_bytes=0, bytes_per_sec=256 * 1024):
    """Include all volumes and allow for slow decompression and idle-priority I/O."""
    return 300 + (os.path.getsize(filepath) + extra_bytes) // bytes_per_sec


def _verify_worker(mode, memory_mb, args):
    if os.name == "posix":
        os.setpriority(os.PRIO_PROCESS, 0, 19)
        ionice = shutil.which("ionice")
        if ionice:
            try:
                subprocess.run([ionice, "-c", "3", "-p", str(os.getpid())],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if memory_mb:
            import resource
            limit = memory_mb * 1024 * 1024
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            limit = min(n for n in (limit, soft, hard) if n != resource.RLIM_INFINITY)
            resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    if mode == "exec":
        os.execv(args[0], args)
    elif mode == "hash":
        algo, filepath = args
        h = hashlib.new(algo)
        with open(filepath, "rb") as f:
            for buf in iter(lambda: f.read(131072), b""):
                h.update(buf)
        print(h.hexdigest())
    elif mode == "zip":
        print(json.dumps(_verify_zip_full(args[0])))


def _acquire_verify_lock(stop_ev=None, abort_check=None):
    def _aborted():
        return bool((stop_ev is not None and stop_ev.is_set()) or (abort_check is not None and abort_check()))
    while True:
        if _aborted():
            raise InterruptedError("Verification cancelled")
        if VERIFY_LOCK.acquire(timeout=0.25):
            return True


def _run_low_prio_cmd(cmd, stop_ev=None, abort_check=None, *, timeout, mode="exec", memory_mb=0):
    def _aborted():
        return bool((stop_ev is not None and stop_ev.is_set()) or (abort_check is not None and abort_check()))

    full_cmd = list(cmd)
    if mode != "exec" or os.name == "posix":
        full_cmd = [sys.executable, SCRIPT_PATH, "--verify-worker", mode, str(memory_mb), *cmd]
    proc = None
    buf_chunks = collections.deque()
    first_chunk = []
    buf_bytes = [0]
    buf_lock = threading.Lock()

    def _drain(pipe):
        try:
            while True:
                data = pipe.read(4096)
                if not data:
                    break
                with buf_lock:
                    if not first_chunk:
                        first_chunk.append(data)
                    buf_chunks.append(data)
                    buf_bytes[0] += len(data)
                    while buf_bytes[0] > 32768 and len(buf_chunks) > 1:
                        removed = buf_chunks.popleft()
                        buf_bytes[0] -= len(removed)
        except Exception:
            pass

    try:
        popen_kw = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if _aborted():
            raise InterruptedError("Verification cancelled")
        if os.name == "nt":
            popen_kw["creationflags"] = subprocess.BELOW_NORMAL_PRIORITY_CLASS
        proc = subprocess.Popen(full_cmd, **popen_kw)
        drainer = threading.Thread(target=_drain, args=(proc.stdout,), daemon=True)
        drainer.start()
        deadline = time.monotonic() + timeout
        while True:
            if _aborted():
                raise InterruptedError("Verification cancelled")
            rc = proc.poll()
            if rc is not None:
                drainer.join(timeout=2.0)
                with buf_lock:
                    prefix = first_chunk if first_chunk and buf_chunks and first_chunk[0] is not buf_chunks[0] else []
                    out = (b"".join(prefix) + b"".join(buf_chunks)).decode("utf-8", errors="replace")
                return rc, out
            if time.monotonic() > deadline:
                return -1, "Verification timed out"
            if stop_ev is not None:
                stop_ev.wait(0.2)
            else:
                time.sleep(0.2)
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()


def compute_file_hash(filepath, algo, stop_ev=None, abort_check=None):
    tool = shutil.which("sha256sum" if algo == "sha256" else "md5sum")
    tmo = _calc_verify_timeout(filepath, bytes_per_sec=512 * 1024)
    _acquire_verify_lock(stop_ev=stop_ev, abort_check=abort_check)
    try:
        cmd = [tool, os.path.abspath(filepath)] if tool else [algo, filepath]
        rc, out = _run_low_prio_cmd(cmd, stop_ev=stop_ev, abort_check=abort_check, timeout=tmo,
                                    mode="exec" if tool else "hash")
        length = 64 if algo == "sha256" else 32
        match = re.match(rf"^\\?([0-9a-fA-F]{{{length}}})(?:\s|$)", out)
        if rc == 0 and match:
            return match[1].lower()
        raise OSError("Verification timed out" if rc == -1 and out == "Verification timed out"
                      else "Digest process could not complete")
    finally:
        VERIFY_LOCK.release()


def parse_multipart_name(filename):
    """Return multipart metadata dict if filename matches a known split/volume naming pattern, else None."""
    name = os.path.basename((filename or "").strip())
    if not name:
        return None
    low = name.lower()

    m = re.match(r"^(.+?)\.part(\d+)\.rar$", low)
    if m:
        num = int(m.group(2))
        return {"family": ("rar_part", m.group(1)), "part_num": num, "is_first": (num == 1), "is_slice": (num != 1), "kind": "rar"}

    m = re.match(r"^(.+?)\.(7z|zip|rar)\.(\d{3,})$", low)
    if m:
        num = int(m.group(3))
        ext = m.group(2)
        return {"family": ("split_ext", m.group(1), ext), "part_num": num, "is_first": (num == 1), "is_slice": (num != 1), "kind": ext}

    m = re.match(r"^(.+?)\.(\d{3,})$", low)
    if m:
        num = int(m.group(2))
        return {"family": ("split_raw", m.group(1)), "part_num": num, "is_first": (num == 1), "is_slice": (num != 1), "kind": "split"}

    m = re.match(r"^(.+?)\.z(\d{2,})$", low)
    if m:
        num = int(m.group(2))
        return {"family": ("zip_split", m.group(1)), "part_num": num, "is_first": False, "is_slice": True, "kind": "zip"}

    m = re.match(r"^(.+?)\.r(\d{2,})$", low)
    if m:
        num = int(m.group(2))
        return {"family": ("rar_old", m.group(1)), "part_num": num + 1, "is_first": False, "is_slice": True, "kind": "rar"}

    return None


def _multipart_member(filename, family):
    part = parse_multipart_name(filename)
    if part and part["family"] == family:
        return part
    kind = {"zip_split": "zip", "rar_old": "rar"}.get(family[0])
    if kind and filename.lower() == f"{family[1]}.{kind}":
        return {"family": family, "part_num": 0, "is_first": True, "is_slice": False, "kind": kind}
    return None


def _valid_server_hash(digest):
    return isinstance(digest, dict) and digest.get("algo") in ("md5", "sha256") and bool(digest.get("value"))


def _server_hash_signature(path, digest):
    if not _valid_server_hash(digest):
        return ""
    st = os.stat(path)
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{digest['algo']}:{digest['value']}"


def find_archive_tool(kind):
    if kind == "rar":
        candidates = ["unrar", "7z", "7zz"]
        win_extra = [r"C:\Program Files\WinRAR\unrar.exe", r"C:\Program Files\WinRAR\UnRAR.exe", r"C:\Program Files\7-Zip\7z.exe"]
    else:
        candidates = ["7z", "7zz", "7za"]
        win_extra = [r"C:\Program Files\7-Zip\7z.exe"]
    for name in candidates:
        p = shutil.which(name)
        if p:
            return p, ("unrar" if name == "unrar" else "7z")
        for std_dir in ("/usr/bin", "/usr/local/bin", "/bin"):
            sp = os.path.join(std_dir, name)
            if os.path.exists(sp):
                return sp, ("unrar" if name == "unrar" else "7z")
    if os.name == "nt":
        for wp in win_extra:
            if os.path.exists(wp):
                return wp, ("unrar" if "unrar" in wp.lower() else "7z")
    return None, None


def _classify_tool_archive_output(tool_kind, rc, output):
    txt = (output or "").lower()
    if rc == 0:
        return "ok", "Full Content OK"
    if (
        rc < 0 or rc in (137, 255)
        or (tool_kind == "7z" and rc in (7, 8, 127))
        or (tool_kind == "unrar" and rc in (5, 6, 7, 8, 9, 10, 12, 255))
        or any(s in txt for s in (
            "out of memory", "cannot allocate", "can not allocate", "not enough memory",
            "insufficient memory", "timed out", "permission denied",
            "input/output error", "read error", "no space left", "resource temporarily unavailable",
        ))
    ):
        return "unverified", (output.strip().splitlines()[-1] if output and output.strip()
                              else "Verification stopped or lacked system resources")
    if (
        "wrong password" in txt
        or "incorrect password" in txt
        or "password" in txt and ("required" in txt or "encrypted" in txt or "missing" in txt or "enter" in txt)
        or "can not open encrypted archive" in txt
        or "cannot open encrypted archive" in txt
        or "data error in encrypted file" in txt
        or (tool_kind == "unrar" and rc == 11)
    ):
        return "encrypted", "Password-protected archive (encrypted)"
    if (
        "missing volume" in txt
        or "cannot find volume" in txt
        or "can not find volume" in txt
        or "next volume" in txt
    ):
        return "unverified", "Missing multi-part archive volume"
    if (
        "unsupported method" in txt
        or "unsupported compression" in txt
        or "unknown method" in txt
        or "can not open the file as [" in txt
        or "is not supported archive" in txt
    ):
        return "unverified", "Unsupported archive format/compression method"
    if (
        "crc failed" in txt
        or "crc error" in txt
        or "checksum error" in txt
        or "data error" in txt
        or "headers error" in txt
        or "unexpected end of" in txt
        or "archive is corrupt" in txt
        or "corrupt archive" in txt
        or "file is corrupt" in txt
        or "bad archive" in txt
        or "is not archive" in txt
    ):
        return "corrupt", "Archive content verification failed (corrupt)"
    return "unverified", f"Archive verifier stopped (exit code {rc}); no definite integrity result"


def _archive_memory_budget():
    available = _get_available_ram_mb()
    # Keep 48 MiB available for the router, even when the decoder wants a large dictionary.
    return 96 if available is None else max(0, min(96, int(available - 48)))


def _run_archive_tool_test(tool, tool_kind, filepath, stop_ev=None, abort_check=None,
                           extra_bytes=0, split_kind=None):
    """Run external archive verification single-threaded with memory guard, adaptive timeout, and low priority."""
    budget = _archive_memory_budget()
    if budget < 24:
        return "unverified", "Archive content test deferred to preserve router RAM"
    filepath = os.path.abspath(filepath)
    if tool_kind == "unrar":
        cmd = [tool, "t", "-p-", "-y", "-mt1", filepath]
    else:
        cmd = [tool, "t", "-p-", "-y", "-bd", "-mmt=1", filepath]
    try:
        rc, out = _run_low_prio_cmd(
            cmd, stop_ev=stop_ev, abort_check=abort_check,
            timeout=_calc_verify_timeout(filepath, extra_bytes), memory_mb=budget,
        )
        if rc == 0 and split_kind and not re.search(
            rf"^Type\s*=\s*{split_kind}(?:5)?\s*$", out, re.IGNORECASE | re.MULTILINE,
        ):
            return "unverified", "Verifier did not confirm the archive inside the numeric split"
        return _classify_tool_archive_output(tool_kind, rc, out)
    except InterruptedError:
        raise
    except (OSError, MemoryError) as e:
        return "unverified", f"Archive verification skipped due to system resource error: {e}"


def _verify_7z_structural(filepath, head, actual_size):
    if len(head) < 32 or not head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "corrupt", "Invalid 7z file signature (corrupt header)"
    expected_crc = struct.unpack("<I", head[8:12])[0]
    actual_crc = zlib.crc32(head[12:32]) & 0xFFFFFFFF
    if expected_crc != actual_crc:
        return "corrupt", "Invalid 7z start header CRC (corrupt header)"
    next_offset = struct.unpack("<Q", head[12:20])[0]
    next_size = struct.unpack("<Q", head[20:28])[0]
    next_crc = struct.unpack("<I", head[28:32])[0]
    if 32 + next_offset + next_size != actual_size:
        return "corrupt", "7z archive size/footer mismatch (truncated or corrupt)"
    if next_size > 256 * 1024:
        return "ok", "7z start header CRC & archive size OK (large next header deferred)"
    if next_size > 0:
        with open(filepath, "rb") as f:
            f.seek(32 + next_offset)
            data = f.read(next_size)
        if len(data) != next_size:
            return "corrupt", "7z NextHeader truncated"
        if (zlib.crc32(data) & 0xFFFFFFFF) != next_crc:
            return "corrupt", "7z NextHeader CRC mismatch (corrupt archive)"
    return "ok", "7z Header & Footer CRC OK"


def _read_vint(buf, pos):
    val = 0
    shift = 0
    while pos < len(buf) and shift < 64:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    return None, pos


def _verify_rar_structural(filepath, head, actual_size):
    if head.startswith(b"Rar!\x1a\x07\x00"):
        if actual_size < 20 or len(head) < 14 or head[9] != 0x73:
            return "corrupt", "Invalid RAR4 archive header"
        hdr_crc = struct.unpack("<H", head[7:9])[0]
        hdr_size = struct.unpack("<H", head[12:14])[0]
        if hdr_size < 7 or 7 + hdr_size > actual_size:
            return "corrupt", "Invalid RAR4 main header size"
        with open(filepath, "rb") as f:
            f.seek(9)
            mhdr = f.read(hdr_size - 2)
        if len(mhdr) != hdr_size - 2 or (zlib.crc32(mhdr) & 0xFFFF) != hdr_crc:
            return "corrupt", "RAR4 main header CRC mismatch"
        flags = struct.unpack("<H", head[10:12])[0]
        if flags & 0x0080:
            return "encrypted", "RAR4 headers are password-protected"
        return "ok", "RAR4 Header OK"
    if head.startswith(b"Rar!\x1a\x07\x01\x00"):
        if actual_size < 16 or len(head) < 16:
            return "corrupt", "Invalid RAR5 archive (too small)"
        hdr_crc = struct.unpack("<I", head[8:12])[0]
        hdr_size, p = _read_vint(head, 12)
        if hdr_size is None or hdr_size < 2 or hdr_size > 2 * 1024 * 1024 or p + hdr_size > actual_size:
            return "corrupt", "Invalid RAR5 header size"
        read_size = (p - 12) + hdr_size
        with open(filepath, "rb") as f:
            f.seek(12)
            raw = f.read(read_size)
        if len(raw) != read_size or (zlib.crc32(raw) & 0xFFFFFFFF) != hdr_crc:
            return "corrupt", "RAR5 main header CRC mismatch"
        htype, _ = _read_vint(raw, p - 12)
        if htype == 4:
            return "encrypted", "RAR5 archive is password-protected"
        return "ok", "RAR5 Header OK"
    return "corrupt", "Invalid RAR file signature (corrupt header)"


def _verify_zip_full(filepath):
    if zipfile is None:
        return "unverified", "ZIP module unavailable"
    has_encrypted = False
    try:
        with zipfile.ZipFile(filepath, "r") as zf:
            for info in zf.infolist():
                if info.flag_bits & 0x1:
                    has_encrypted = True
                    continue
                if info.is_dir():
                    continue
                try:
                    with zf.open(info, "r") as mf:
                        while mf.read(131072):
                            pass
                except NotImplementedError:
                    return "unsupported", f"ZIP uses unsupported compression for '{info.filename}'"
                except RuntimeError as re_err:
                    msg = str(re_err).lower()
                    if "encrypted" in msg or "password" in msg:
                        has_encrypted = True
                    else:
                        return "unverified", f"ZIP entry '{info.filename}' could not be tested: {re_err}"
                except (zipfile.BadZipFile, zlib.error, EOFError, struct.error) as ze:
                    return "corrupt", f"ZIP entry '{info.filename}' corrupt: {ze}"
    except (OSError, MemoryError) as ze:
        return "unverified", f"ZIP verification resource error: {ze}"
    except (zipfile.BadZipFile, zlib.error, EOFError, struct.error) as ze:
        return "corrupt", f"ZIP archive corrupt: {ze}"
    if has_encrypted:
        return "encrypted", "ZIP archive is password-protected (container intact)"
    return "ok", "ZIP Full Content OK"


def _verify_zip_structural(filepath, actual_size, multipart):
    # Read the bounded EOCD search window, without loading the entire central directory.
    with open(filepath, "rb") as f:
        tail_offset = max(0, actual_size - 65557)
        f.seek(tail_offset)
        tail = f.read(actual_size - tail_offset)
        eocd = tail.rfind(b"PK\x05\x06", 0, max(0, len(tail) - 18))
        while eocd != -1:
            _, disk, cd_disk, _, entries, cd_size, cd_offset, comment_size = struct.unpack_from(
                "<4s4H2IH", tail, eocd,
            )
            if eocd + 22 + comment_size <= len(tail):
                break
            eocd = tail.rfind(b"PK\x05\x06", 0, eocd)
        if eocd == -1:
            return "corrupt", "ZIP End-of-Central-Directory missing (truncated file)"
        if multipart:
            return "ok", "Multi-part ZIP end record OK"
        if disk or cd_disk:
            return "unverified", "ZIP declares multiple volumes; waiting for the archive set"
        if eocd >= 20 and tail[eocd - 20:eocd - 16] == b"PK\x06\x07":
            locator_pos = tail_offset + eocd - 20
            record_offset = struct.unpack_from("<Q", tail, eocd - 12)[0]
            for pos in (record_offset, locator_pos - 56):
                if 0 <= pos <= locator_pos - 56:
                    f.seek(pos)
                    if f.read(4) == b"PK\x06\x06":
                        return "ok", "ZIP64 end records found"
            return "corrupt", "ZIP64 end record missing"
        cd_start = tail_offset + eocd - cd_size
        archive_start = cd_start - cd_offset
        if archive_start < 0:
            return "corrupt", "ZIP central directory points outside the file"
        if entries:
            f.seek(cd_start)
            header = f.read(46)
            if len(header) < 46 or not header.startswith(b"PK\x01\x02"):
                return "corrupt", "Invalid ZIP central directory signature"
            local_offset = struct.unpack_from("<I", header, 42)[0]
            if local_offset != 0xFFFFFFFF:
                if local_offset >= cd_offset:
                    return "corrupt", "ZIP local header points outside the file data"
                f.seek(archive_start + local_offset)
                if f.read(4) != b"PK\x03\x04":
                    return "corrupt", "Invalid ZIP local file header"
        return "ok", "ZIP end record and central directory bounds OK"


def verify_archive_file(filepath, filename, full_content=False, mp_info=None,
                        stop_ev=None, abort_check=None, extra_bytes=None):
    """Verify archive structure and optionally full contents under VERIFY_LOCK.
    Returns (status, note) where status is one of: 'ok', 'corrupt', 'encrypted', 'unverified'.
    Read failures during the lightweight check propagate to the caller.
    """
    mp_info = mp_info or parse_multipart_name(filename)
    ext = os.path.splitext(filename or "")[1].lower()
    family = mp_info["family"][0] if mp_info else None
    numeric_split = family in ("split_ext", "split_raw")

    kind = None
    if mp_info and mp_info["kind"] in ("zip", "rar", "7z"):
        kind = mp_info["kind"]
    elif ext in (".zip", ".rar", ".7z"):
        kind = ext[1:]
    if not kind and not mp_info:
        return "ok", ""

    actual_size = os.path.getsize(filepath)
    if actual_size <= 0:
        return "corrupt", "Empty archive/part (0 bytes)"
    with open(filepath, "rb") as f:
        head = f.read(64)

    head_txt = head.lstrip()[:16].lower()
    if head_txt.startswith((b"<!doctype", b"<html", b"<head", b"<?xml")):
        return "corrupt", "File header is HTML/XML webpage instead of archive data"

    if numeric_split and mp_info["is_slice"]:
        return "unverified", "Numeric continuation has no independent archive header"
    if family == "zip_split" and mp_info["is_slice"]:
        if mp_info["part_num"] == 1 and not head.startswith((b"PK\x07\x08", b"PK\x03\x04")):
            return "corrupt", "Invalid first multi-part ZIP volume signature"
        return "unverified", "ZIP volume awaiting archive set verification"

    if family == "split_raw":
        if head.startswith(b"7z\xbc\xaf\x27\x1c"):
            kind = "7z"
        elif head.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
            kind = "rar"
        elif head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            kind = "zip"
        else:
            return "unverified", "Numeric split without a recognized archive signature"

    if kind == "zip":
        if numeric_split:
            if not head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
                return "corrupt", "Invalid multi-part ZIP signature"
            hdr_st, hdr_msg = "ok", "Multi-part ZIP header OK"
        else:
            hdr_st, hdr_msg = _verify_zip_structural(filepath, actual_size, family == "zip_split")
    elif kind == "7z" and numeric_split:
        if len(head) < 32 or not head.startswith(b"7z\xbc\xaf\x27\x1c"):
            return "corrupt", "Invalid 7z file signature (corrupt header)"
        expected_crc = struct.unpack("<I", head[8:12])[0]
        actual_crc = zlib.crc32(head[12:32]) & 0xFFFFFFFF
        if expected_crc != actual_crc:
            return "corrupt", "Invalid 7z start header CRC (corrupt header)"
        next_offset = struct.unpack("<Q", head[12:20])[0]
        next_size = struct.unpack("<Q", head[20:28])[0]
        if extra_bytes is not None and 32 + next_offset + next_size != actual_size + extra_bytes:
            return "unverified", "7z split size differs from its header; volumes may be missing"
        hdr_st, hdr_msg = "ok", "7z split start header CRC OK"
    elif kind == "7z":
        hdr_st, hdr_msg = _verify_7z_structural(filepath, head, actual_size)
    else:
        hdr_st, hdr_msg = _verify_rar_structural(filepath, head, actual_size)

    if hdr_st != "ok":
        return hdr_st, hdr_msg
    if not full_content or (mp_info and extra_bytes is None):
        status = "unverified" if mp_info else "ok"
        return status, f"{hdr_msg} | Archive contents not tested"

    _acquire_verify_lock(stop_ev=stop_ev, abort_check=abort_check)
    try:
        if kind == "zip" and not mp_info and zipfile is not None:
            budget = _archive_memory_budget()
            if budget < 24:
                return "unverified", "ZIP content test deferred to preserve router RAM"
            rc, out = _run_low_prio_cmd(
                [filepath], stop_ev=stop_ev, abort_check=abort_check,
                timeout=_calc_verify_timeout(filepath), mode="zip", memory_mb=budget,
            )
            if rc:
                return _classify_tool_archive_output("zip", rc, out)
            st, msg = json.loads(out)
            if st != "unsupported":
                return st, msg
        tool, tkind = find_archive_tool("rar" if kind == "rar" and not numeric_split else "7z")
        if not tool:
            return "unverified", f"{hdr_msg} | Archive verification tool unavailable"
        st, msg = _run_archive_tool_test(
            tool, tkind, filepath, stop_ev=stop_ev, abort_check=abort_check,
            extra_bytes=extra_bytes or 0, split_kind=kind if numeric_split else None,
        )
        return st, f"{kind.upper()} {msg}"
    except InterruptedError:
        raise
    except (OSError, MemoryError, ValueError) as e:
        return "unverified", f"Archive verification could not finish: {e}"
    finally:
        VERIFY_LOCK.release()


def lightweight_verify_file(
    part_path, filename, total_size, segments, server_hash,
    skip_hash=False, size_known=None, stop_ev=None, abort_check=None,
    full_archive_verify=False, mp_info=None, identity_unverified=False,
    verify_segments=True, force_archive_check=False,
):
    notes = []
    if size_known is None:
        size_known = (total_size > 0)
    try:
        st = os.stat(part_path)
    except FileNotFoundError:
        return False, "fail", "Incomplete file missing on disk"
    except (OSError, MemoryError) as e:
        return False, "unverified", f"Could not read file size: {e}"
    actual_size = st.st_size
    if (total_size > 0 or size_known) and actual_size != total_size:
        return False, "fail", f"Size verification failed ({actual_size} != {total_size})"

    ext = os.path.splitext(filename or "")[1].lower()
    mp_info = mp_info or parse_multipart_name(filename)
    is_arch_or_part = bool(mp_info or ext in (".zip", ".rar", ".7z"))
    if actual_size <= 0 and is_arch_or_part:
        return False, "corrupt", "Empty archive/part file (0 bytes)"

    if verify_segments and total_size > 0:
        if not segments:
            return False, "fail", "Missing segment map for verification"
        ordered = sorted(segments, key=lambda s: s["start"])
        pos = 0
        for s in ordered:
            if s["start"] != pos or s["end"] < pos:
                return False, "fail", f"Segment gap/overlap detected at byte {pos}"
            if s["cur"] != s["end"] + 1:
                return False, "fail", f"Incomplete segment ({s['cur']} != {s['end'] + 1})"
            pos = s["end"] + 1
        if pos != total_size:
            return False, "fail", f"Total segment coverage mismatch ({pos} != {total_size})"

    blocks_checked = actual_size > 4096 and hasattr(st, "st_blocks")
    if blocks_checked:
        allocated = st.st_blocks * 512
        if allocated == 0 or (allocated < actual_size and is_ext4_path(part_path)):
            return False, "fail", f"Incomplete disk allocation detected ({allocated} < {actual_size})"

    text_exts = {".txt", ".html", ".htm", ".xml", ".svg", ".json", ".csv", ".md", ".log"}
    if is_arch_or_part:
        try:
            arch_status, arch_note = verify_archive_file(part_path, filename, mp_info=mp_info)
        except (OSError, MemoryError) as e:
            return False, "unverified", f"Could not read archive header: {e}"
        if arch_status == "corrupt":
            return False, "corrupt", arch_note
    else:
        arch_status, arch_note = "ok", ""
    if not is_arch_or_part and ext not in text_exts and actual_size > 0:
        try:
            with open(part_path, "rb") as f:
                head = f.read(64)
        except (OSError, MemoryError) as e:
            return False, "unverified", f"Read verification failed: {e}"
        head_txt = head.lstrip()[:16].lower()
        if head_txt.startswith((b"<!doctype", b"<html", b"<head", b"<?xml")):
            return False, "fail", "File header is HTML/XML webpage instead of binary data"

    hash_verified = False
    if _valid_server_hash(server_hash):
        algo = server_hash["algo"]
        if not skip_hash:
            expected = server_hash["value"].lower()
            try:
                got = compute_file_hash(part_path, algo, stop_ev=stop_ev, abort_check=abort_check)
            except InterruptedError:
                raise
            except (OSError, MemoryError) as e:
                return False, "unverified", f"Server {algo.upper()} digest check could not finish: {e}"
            if got != expected:
                return False, "corrupt", f"Server {algo.upper()} mismatch! Expected {expected[:12]}..., got {got[:12]}..."
        hash_verified = True
        notes.append(f"Server {algo.upper()} digest matched")

    ran_full = is_arch_or_part and not mp_info and full_archive_verify and (force_archive_check or not hash_verified)
    if ran_full and arch_status == "ok":
        try:
            arch_status, arch_note = verify_archive_file(
                part_path, filename, full_content=True, stop_ev=stop_ev, abort_check=abort_check,
            )
        except InterruptedError:
            raise
        except (OSError, MemoryError) as e:
            return False, "unverified", f"Could not re-read archive header: {e}"
    if arch_note:
        notes.append(arch_note)
    if arch_status == "corrupt":
        return False, "corrupt", " | ".join(notes)
    if total_size > 0 or size_known:
        notes.insert(0, "Size OK (0 B)" if actual_size == 0 else "Size & Blocks OK")
    if arch_status == "encrypted":
        return True, "encrypted", " | ".join(notes)
    if identity_unverified and not hash_verified:
        notes.append("Resumed without strong server validator")
    if not (total_size > 0 or size_known or hash_verified):
        notes.insert(0, "Unverified size (server did not report Content-Length)")
    if blocks_checked and not (total_size > 0 or size_known):
        notes.insert(1, "Blocks OK")
    unverified = (
        arch_status == "unverified"
        or (identity_unverified and not hash_verified and not ran_full)
        or not (total_size > 0 or size_known or hash_verified)
    )
    return True, "unverified" if unverified else "ok", " | ".join(notes)


def clamp_int(val, lo, hi, default):
    try:
        n = int(val)
        return max(lo, min(hi, n))
    except Exception:
        return default


def safe_filename(name):
    name = os.path.basename((name or "").strip())
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name)
    name = name.strip(". ")
    return name or ("download_" + uuid.uuid4().hex[:8])


def datanodes_filename_key(name):
    # FitGirl links and DataNodes can spell these two tag separators differently.
    return re.sub(r"_(?:\u2013|--)_fitgirl-repacks\.site_(?:\u2013|--)_",
                  "_--_fitgirl-repacks.site_--_", name.casefold())


def game_slug(url):
    if not isinstance(url, str):
        return ""
    try:
        page = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return ""
    if page.scheme not in ("http", "https") or page.netloc.lower() not in ("fitgirl-repacks.site", "www.fitgirl-repacks.site"):
        return ""
    slug = urllib.parse.unquote(page.path.strip("/"))
    return slug.casefold() if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,239}", slug) else ""


def game_folder_name(value):
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFC", value)
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", value)
    value = " ".join(value.split())[:100].encode("utf-8", "ignore")[:180].decode("utf-8", "ignore").strip(" .")
    if re.match(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\s*\.|$)", value, re.I):
        value = "_" + value
    return value


def child_download_folder(root, folder):
    if not folder or game_folder_name(folder) != folder:
        raise ValueError("Invalid game folder name.")
    path = os.path.join(root, folder)
    os.makedirs(path, exist_ok=True)
    if (not stat.S_ISDIR(os.lstat(path).st_mode) or os.path.realpath(path) != os.path.join(os.path.realpath(root), folder)
            or get_mount_info(root)["mountpoint"] != get_mount_info(path)["mountpoint"]):
        raise OSError("The game folder must be a directory on the download drive.")
    return path


def _norm_dest_key(path):
    parent = os.path.realpath(os.path.dirname(path))
    joined = os.path.normpath(os.path.join(parent, os.path.basename(path)))
    if os.name == "nt" or get_mount_info(parent)["fstype"] in CASE_INSENSITIVE_FS:
        return joined.lower()
    return joined


def unique_dest_path(folder, filename):
    os.makedirs(folder, exist_ok=True)
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(folder, filename)
    idx = 1
    while os.path.lexists(candidate):
        candidate = os.path.join(folder, f"{base} ({idx}){ext}")
        idx += 1
    return candidate


def reserve_unique_dest_path(folder, filename):
    with DEST_LOCK:
        os.makedirs(folder, exist_ok=True)
        base, ext = os.path.splitext(filename)
        idx = 0
        while True:
            name = filename if idx == 0 else f"{base} ({idx}){ext}"
            candidate = os.path.join(folder, name)
            key = _norm_dest_key(candidate)
            if key not in RESERVED_DESTS and not os.path.lexists(candidate):
                RESERVED_DESTS.add(key)
                return candidate, key
            idx += 1


def release_dest_path(key):
    if not key:
        return
    with DEST_LOCK:
        RESERVED_DESTS.discard(key)


def _same_origin_url(url_hdr, host_hdr):
    if not url_hdr or url_hdr.strip().lower() == "null" or not host_hdr:
        return False
    try:
        u = urllib.parse.urlsplit(url_hdr.strip())
        scheme = u.scheme.lower()
        if scheme not in ("http", "https") or not u.hostname:
            return False
        u_port = u.port or (443 if scheme == "https" else 80)
        h = urllib.parse.urlsplit(f"{scheme}://{host_hdr.strip()}")
        if h.username or h.password or not h.hostname:
            return False
        h_port = h.port or (443 if scheme == "https" else 80)
        return u.hostname.lower() == h.hostname.lower() and u_port == h_port
    except Exception:
        return False


def parse_content_disposition(cd):
    if not cd:
        return None
    m = re.search(r"filename\*\s*=\s*[^']*'[a-zA-Z0-9-]*'([^;\r\n]+)", cd, re.IGNORECASE)
    if m:
        return safe_filename(urllib.parse.unquote(m.group(1)))
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd, re.IGNORECASE)
    if m:
        return safe_filename(m.group(1))
    m = re.search(r"filename\s*=\s*([^;\r\n]+)", cd, re.IGNORECASE)
    if m:
        return safe_filename(m.group(1).strip().strip("'\""))
    return None


def make_ssl_context(ignore_ssl):
    ignore = bool(ignore_ssl)
    ca_mtime = None
    if not ignore and os.path.exists(CA_BUNDLE):
        try:
            ca_mtime = os.stat(CA_BUNDLE).st_mtime
        except Exception:
            ca_mtime = None
    cache_key = (ignore, ca_mtime)
    with _SSL_CTX_LOCK:
        ctx = _SSL_CTX_CACHE.get(cache_key)
        if ctx is not None:
            return ctx
        if ignore:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        elif ca_mtime is not None:
            ctx = ssl.create_default_context(cafile=CA_BUNDLE)
        else:
            ctx = ssl.create_default_context()
        if len(_SSL_CTX_CACHE) > 8:
            _SSL_CTX_CACHE.clear()
        _SSL_CTX_CACHE[cache_key] = ctx
        return ctx


def open_http_conn(parsed, timeout, ignore_ssl):
    host = parsed.hostname
    if not host:
        raise ValueError("Invalid URL host")
    if parsed.scheme == "https":
        port = parsed.port or 443
        ctx = make_ssl_context(ignore_ssl)
        return http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ctx)
    if parsed.scheme == "http":
        port = parsed.port or 80
        return http.client.HTTPConnection(host, port=port, timeout=timeout)
    raise ValueError("Unsupported protocol: " + parsed.scheme)


def build_req_path(parsed):
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return path


def _abort_conn_sock(conn):
    if conn is None:
        return
    try:
        s = getattr(conn, "sock", None)
        if s is not None:
            socket.socket.shutdown(s, socket.SHUT_RDWR)
    except Exception:
        pass


def _register_conn(run_info, conn):
    if not run_info or conn is None:
        return
    with run_info["conn_lock"]:
        run_info["conns"].add(conn)
    if run_info["stop"].is_set():
        _abort_conn_sock(conn)


def _unregister_conn(run_info, conn):
    if not run_info or conn is None:
        return
    with run_info["conn_lock"]:
        run_info["conns"].discard(conn)


GOFILE_SESSION_ERROR = "Gofile browser session is unavailable or expired. Use Update Link to refresh it."


def gofile_session(url, token):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443) or not (parsed.hostname or "").endswith(".gofile.io")
            or not parsed.path.startswith("/download/web/")):
        raise ValueError("Browser session requires a Gofile HTTPS file link.")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+\-=]{1,2048}", token):
        raise ValueError("Invalid Gofile browser session.")
    return parsed.hostname, token


def add_gofile_cookie(headers, parsed, session):
    if (session and parsed.scheme == "https" and parsed.hostname == session[0]
            and parsed.port in (None, 443) and parsed.username is None and parsed.password is None):
        headers["Cookie"] = "accountToken=" + session[1]


def probe_url(url, user_agent, ignore_ssl, timeout=15, run_info=None, session=None, referer=None, extra_headers=None):
    for delay in (1, 2, None):
        try:
            return _probe_url_once(url, user_agent, ignore_ssl, timeout, run_info, session, referer, extra_headers)
        except ssl.SSLError as error:
            unexpected_eof = (isinstance(error, ssl.SSLEOFError)
                              or getattr(error, "reason", None) == "UNEXPECTED_EOF_WHILE_READING")
            if delay is None or not unexpected_eof:
                raise
        if run_info:
            if run_info["stop"].wait(delay):
                raise InterruptedError("Stopped")
        else:
            time.sleep(delay)


def _probe_url_once(url, user_agent, ignore_ssl, timeout, run_info, session, referer=None, extra_headers=None):
    cur_url = url.strip()
    use_range = True
    for _ in range(12):
        if run_info and run_info["stop"].is_set():
            raise InterruptedError("Stopped")
        parsed = urllib.parse.urlsplit(cur_url)
        conn = open_http_conn(parsed, timeout, ignore_ssl and not session)
        _register_conn(run_info, conn)
        resp = None
        try:
            if run_info and run_info["stop"].is_set():
                raise InterruptedError("Stopped")
            headers = {
                "User-Agent": user_agent,
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            if use_range:
                headers["Range"] = "bytes=0-0"
            if extra_headers:
                for hk, hv in extra_headers.items():
                    if hk in ("User-Agent", "Accept-Language", "Referer") and isinstance(hv, str) and hv:
                        headers[hk] = hv
            if referer:
                headers["Referer"] = referer
            add_gofile_cookie(headers, parsed, session)
            conn.request("GET", build_req_path(parsed), headers=headers)
            resp = conn.getresponse()
            status = resp.status
            loc = resp.getheader("Location")
            if status in (301, 302, 303, 307, 308) and loc:
                cur_url = urllib.parse.urljoin(cur_url, loc.strip())
                continue
            if status == 416 and use_range:
                use_range = False
                continue
            if status not in (200, 206):
                if session and status in (401, 403):
                    raise RuntimeError(GOFILE_SESSION_ERROR)
                raise RuntimeError(f"Server returned HTTP {status}")
            ctype = (resp.getheader("Content-Type") or "").lower()
            if "text/html" in ctype:
                if session:
                    raise RuntimeError(GOFILE_SESSION_ERROR)
                raise RuntimeError("URL returned a webpage instead of a file (link may be expired)")
            cr = (resp.getheader("Content-Range") or "").strip()
            total_size = 0
            supports_range = False
            size_known = False
            if status == 206:
                m_cr = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr, re.IGNORECASE)
                if m_cr and int(m_cr.group(1)) == 0:
                    supports_range = True
                    if m_cr.group(3) != "*":
                        total_size = int(m_cr.group(3))
                        size_known = True
            if not size_known and status == 200:
                cl = resp.getheader("Content-Length")
                if cl and cl.strip().isdigit():
                    total_size = int(cl.strip())
                    size_known = True
            cd = resp.getheader("Content-Disposition")
            fname = parse_content_disposition(cd)
            if not fname:
                fname = safe_filename(urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]))
            etag_val, etag_weak = parse_etag_info(resp.getheader("ETag"))
            return {
                "final_url": cur_url,
                "total_size": total_size,
                "size_known": size_known,
                "supports_range": supports_range and total_size > 0,
                "filename": fname,
                "etag": etag_val,
                "etag_weak": etag_weak,
                "last_modified": (resp.getheader("Last-Modified") or "").strip(),
                "server_hash": extract_server_hash(resp),
            }
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            _unregister_conn(run_info, conn)
            try:
                conn.close()
            except Exception:
                pass
    raise RuntimeError("Too many redirects")


class SpeedLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._limit = 0
        self._next_time = 0.0

    def set_limit(self, bps):
        with self._lock:
            self._limit = max(0, int(bps))
            self._next_time = time.monotonic()

    def get_limit(self):
        with self._lock:
            return self._limit

    def consume(self, nbytes, stop_event):
        while not stop_event.is_set():
            with self._lock:
                lim = self._limit
                if lim <= 0:
                    return
                now = time.monotonic()
                if self._next_time < now - 0.5:
                    self._next_time = now - 0.5
                delay = self._next_time - now
                if delay <= 0:
                    self._next_time = max(now, self._next_time) + (nbytes / float(lim))
                    return
                wait = min(delay, 0.25)
            stop_event.wait(wait)


class _ReceiveRate:
    WINDOW = 3.0

    def __init__(self):
        self.samples = collections.deque()
        self.byte_count = 0

    def measure(self, now, count=0):
        if count:
            self.samples.append((now, count))
            self.byte_count += count
        cutoff = now - self.WINDOW
        while self.samples and self.samples[0][0] <= cutoff:
            _, expired = self.samples.popleft()
            self.byte_count -= expired
        return int(self.byte_count / self.WINDOW)


class _WriteBudget:
    def __init__(self, limit):
        self.limit = self.available = limit
        self.ready = threading.Condition()

    def reserve(self, size, stop):
        with self.ready:
            while size > self.available:
                if stop.is_set():
                    return False
                self.ready.wait(0.1)
            if stop.is_set():
                return False
            self.available -= size
            return True

    def release(self, size):
        with self.ready:
            self.available += size
            self.ready.notify_all()


class _SegmentWriteBuffer:
    __slots__ = ("data", "used", "segment", "offset", "deadline", "inflight")

    def __init__(self, target):
        self.data = bytearray(target)
        self.used = 0
        self.segment = None
        self.offset = 0
        self.deadline = 0.0
        self.inflight = False


class _BufferedDiskWriter:
    def __init__(self, write, stop):
        self.write = write
        self.stop = stop
        self.ready = threading.Condition()
        self.buffers = set()
        self.closed = False
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def room(self, buffer):
        with self.ready:
            while True:
                if self.error is not None:
                    raise ValueError(self.error)
                if self.stop.is_set() or self.closed:
                    return 0
                if not buffer.inflight and buffer.used < len(buffer.data):
                    return len(buffer.data) - buffer.used
                self.ready.wait(0.1)

    def append(self, buffer, pos, seg, data):
        with self.ready:
            # The deadline may have fired while the worker was reading into its scratch buffer.
            while buffer.inflight and not self.stop.is_set() and self.error is None and not self.closed:
                self.ready.wait(0.1)
            if self.error is not None:
                raise ValueError(self.error)
            if self.stop.is_set() or self.closed:
                return False
            empty = not buffer.used
            if empty:
                buffer.offset = pos
                buffer.segment = seg
                buffer.deadline = time.monotonic() + 5.0
                self.buffers.add(buffer)
            if pos != buffer.offset + buffer.used or buffer.segment is not seg:
                raise ValueError("Noncontiguous buffered disk write")
            end = buffer.used + len(data)
            if end > len(buffer.data):
                raise ValueError("Buffered disk write exceeds reserved capacity")
            buffer.data[buffer.used:end] = data
            buffer.used = end
            if empty or end == len(buffer.data):
                self.ready.notify_all()
            return True

    def drain(self, buffer):
        # Once a write starts, keep the buffer and fd alive until the kernel returns.
        with self.ready:
            buffer.deadline = 0.0
            self.ready.notify_all()
            while buffer.inflight or (buffer.used and self.error is None and not self.closed):
                self.ready.wait(0.1)
            if self.error is not None:
                raise ValueError(self.error)

    def close(self):
        with self.ready:
            self.closed = True
            self.ready.notify_all()
        self.thread.join()

    def _run(self):
        while True:
            with self.ready:
                while True:
                    if self.error is not None or (self.closed and not self.buffers):
                        return
                    now = time.monotonic()
                    batch = [b for b in self.buffers if self.closed or b.deadline <= now or b.used == len(b.data)]
                    if batch:
                        for b in batch:
                            b.inflight = True
                        break
                    deadline = min((b.deadline for b in self.buffers), default=None)
                    self.ready.wait(None if deadline is None else max(0, deadline - now))
            for b in sorted(batch, key=lambda b: b.offset):
                error = None
                try:
                    if self.error is None:
                        with memoryview(b.data)[:b.used] as data:
                            self.write(b.offset, b.segment, data)
                except Exception as exc:
                    error = f"Disk write failed: {exc}"
                finally:
                    with self.ready:
                        if error is not None:
                            self.error = error
                        self.buffers.remove(b)
                        b.used = 0
                        b.segment = None
                        b.inflight = False
                        self.ready.notify_all()
            with self.ready:
                if self.error is not None:
                    for b in self.buffers:
                        b.used = 0
                        b.segment = None
                    self.buffers.clear()
                    self.ready.notify_all()
                    return


class DownloadManager:
    def __init__(self, usb_hold=""):
        self.lock = threading.Lock()
        self._save_io_lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._part_lock = threading.Lock()
        self._write_budget = _WriteBudget(BUFFERED_WRITE_BYTES)
        self.limiter = SpeedLimiter()
        self.settings = {
            "usb_path": "",
            "download_dir": "",
            "max_concurrent": 1,
            "default_connections": 12,
            "speed_limit": 0,
            "user_agent": DEFAULT_UA,
            "ignore_ssl": False,
            "full_archive_verify": False,
            "script_path": "",
            "archive_uuid": "",
            "archive_threshold_gib": ARCHIVE_THRESHOLD_GIB,
        }
        self.tasks = []
        self.active_runs = {}
        self.shutting_down = False
        self.usb_hold = usb_hold
        self.archive_status = ""
        self.archive_error = ""
        self.archive_progress = None
        self.archive_task = None
        self.archive_for_space = False
        self.archive_move_requested = False
        self.archive_wake = threading.Condition(self.lock)
        self.archive_check_at = 0.0
        self.archive_skipped = {}
        self.archive_config_path = os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl-archive.json")
        try:
            with open(self.archive_config_path, encoding="utf-8") as file:
                self.archive_config = json.load(file)
        except (OSError, ValueError):
            self.archive_config = {}
        self.settings["archive_uuid"] = self.archive_config.get("secondary_uuid", "")
        self.settings["archive_threshold_gib"] = self.archive_config.get("threshold_gib", ARCHIVE_THRESHOLD_GIB)
        self.size_probe_active = False
        self.size_probe_at = 0.0
        self.size_probe_checked = set()
        self._dirty = False
        self._state_seq = 0
        self._mutation_seq = 0
        self._written_seq = 0
        self._durable_state_file = None
        self._updating_links = set()
        self._deleted_part_ids = set()
        self._cached_disk = {"total": 0, "free": 0, "used": 0, "mounted": False}
        self._cached_secondary_disk = None
        self._last_disk_check = 0.0
        self.storage_ready = False
        self.storage_error = ""
        self.storage_mismatch = False
        self.state_warning = ""
        self._state_loaded = False
        self._loaded_state_file = None
        self._active_storage_id = ""
        self._active_fs_uuid = ""
        self._active_mountpoint = ""
        self._saved_mountpoint = ""
        self._script_exists = os.path.isfile(RESTART_TARGET[0])
        self._probe_and_init_storage()
        self._refresh_disk_cache()
        self._bg_thread = threading.Thread(target=self._coordinator_loop, daemon=True)
        self._bg_thread.start()

    def _mark_dirty_locked(self):
        self._mutation_seq += 1
        self._dirty = True

    def _abort_run(self, run):
        if not run:
            return
        run["stop"].set()
        with run["conn_lock"]:
            conns = list(run["conns"])
        for c in conns:
            _abort_conn_sock(c)

    def hold_usb(self, target, tasks):
        with self._probe_lock, self.lock:
            if self.usb_hold:
                raise ValueError("A FastDL USB drive is already unmounted.")
            if self.archive_task:
                raise ValueError("Wait for the current archive move to finish.")
            if self._updating_links or any(task["status"] == "verifying" for task in self.tasks):
                raise ValueError("Wait for FastDL to finish verifying or updating links.")
            self.usb_hold = target
            tasks.extend(task["id"] for task in self.tasks if task["status"] in ("queued", "downloading"))
        self.pause_tasks(tasks)
        with self.lock:
            if any(run["thread"].is_alive() for run in self.active_runs.values()):
                raise ValueError("FastDL is still finishing a write. Try again shortly.")
            snapshot = self._prepare_state_save_locked()
        self._flush_state_snapshot(snapshot)

    def finish_usb_hold(self):
        with self.lock:
            self.storage_ready = False
            self.storage_error = "The FastDL USB drive was safely unmounted."
            self._last_disk_check = 0.0
        self._refresh_disk_cache()

    def release_usb(self, target, tasks):
        with self.lock:
            held = self.usb_hold
            ready = self.storage_ready
        if held != target:
            return
        if not ready:
            ready, error = self._probe_and_init_storage(resuming_usb=True)
            if not ready:
                raise ValueError(error)
        self.start_tasks(tasks)
        with self.lock:
            self.usb_hold = ""

    def _refresh_disk_cache(self):
        with self.lock:
            dl_dir = self.settings.get("download_dir") or DEFAULT_DL_DIR
            storage_ready = self.storage_ready
            secondary_mount = self.archive_config.get("secondary_mount") or SECONDARY_USB_MOUNT
        if not storage_ready:
            disk = {"total": 0, "free": 0, "used": 0, "mounted": False}
            dl_ok, dl_err = False, ""
        else:
            dl_ok, dl_err = check_storage_mounted(dl_dir)
            disk = get_disk_info(dl_dir) if dl_ok else {"total": 0, "free": 0, "used": 0, "mounted": False}
        secondary_disk = get_secondary_disk_info(dl_dir, secondary_mount)
        with self.lock:
            self._cached_disk = disk
            self._cached_secondary_disk = secondary_disk
            self._last_disk_check = time.monotonic()
            if self.storage_ready:
                self.storage_error = "" if dl_ok else dl_err

    def _reconcile_interrupted_moves(self, dl_dir):
        """Reconcile tasks whose power was lost mid-move so completed files are never lost or re-downloaded."""
        with self.lock:
            candidates = [
                (
                    t["id"],
                    t.get("part_path", ""),
                    t.get("pending_dest_path", ""),
                    t.get("total_size", 0),
                    t.get("status", ""),
                )
                for t in self.tasks
                if t.get("status") != "completed" and t.get("pending_dest_path")
            ]
            active_ids = set(self.active_runs.keys())

        if dl_dir and os.path.isdir(dl_dir):
            try:
                for entry in os.listdir(dl_dir):
                    if ".moving_" in entry:
                        tid_part = entry.rsplit(".moving_", 1)[-1]
                        if tid_part not in active_ids:
                            try:
                                os.remove(os.path.join(dl_dir, entry))
                            except Exception:
                                pass
            except Exception:
                pass

        changed = False
        for tid, part_path, pending_dest, total_size, _ in candidates:
            if tid in active_ids:
                continue
            if os.path.realpath(os.path.dirname(pending_dest)) == os.path.dirname(pending_dest):
                with contextlib.suppress(OSError):
                    os.unlink(pending_dest + ".moving_" + tid)
            part_exists = bool(part_path and os.path.exists(part_path))
            dest_exists = bool(pending_dest and os.path.exists(pending_dest))
            if not part_exists and dest_exists:
                try:
                    dsize = os.path.getsize(pending_dest)
                except Exception:
                    continue
                if total_size <= 0 or dsize == total_size:
                    with self.lock:
                        _, t = self._find_task_locked(tid)
                        if t and t.get("status") != "completed":
                            t["status"] = "completed"
                            t["dest_path"] = pending_dest
                            t["pending_dest_path"] = ""
                            t["moved_to_dest"] = False
                            t["move_failed"] = False
                            t["downloaded"] = dsize
                            t["total_size"] = dsize
                            t["error"] = ""
                            if not t.get("verify_status"):
                                t["verify_status"] = "unverified"
                                t["verify_note"] = "Recovered completed move after restart"
                            self._mark_dirty_locked()
                            changed = True
            elif part_exists and dest_exists:
                try:
                    psize = os.path.getsize(part_path)
                    dsize = os.path.getsize(pending_dest)
                except Exception:
                    continue
                if dsize == psize and (total_size <= 0 or dsize == total_size):
                    try:
                        os.remove(part_path)
                        fsync_dir(os.path.dirname(part_path))
                    except Exception:
                        pass
                    with self.lock:
                        _, t = self._find_task_locked(tid)
                        if t and t.get("status") != "completed":
                            t["status"] = "completed"
                            t["dest_path"] = pending_dest
                            t["pending_dest_path"] = ""
                            t["moved_to_dest"] = False
                            t["move_failed"] = False
                            t["downloaded"] = dsize
                            t["total_size"] = dsize
                            t["error"] = ""
                            self._mark_dirty_locked()
                            changed = True
                else:
                    try:
                        os.remove(pending_dest)
                    except Exception:
                        pass
                    with self.lock:
                        _, t = self._find_task_locked(tid)
                        if t:
                            t["pending_dest_path"] = ""
                            t["moved_to_dest"] = False
                            self._mark_dirty_locked()
                            changed = True
            elif part_exists and not dest_exists:
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if t and t.get("pending_dest_path"):
                        t["pending_dest_path"] = ""
                        t["moved_to_dest"] = False
                        self._mark_dirty_locked()
                        changed = True
        if changed:
            try:
                self.save_state()
            except Exception:
                pass

    def _remap_path_for_mount(self, old_path, old_mp, new_mp):
        if not old_path or not new_mp:
            return old_path
        old_n = os.path.normpath(old_path)
        omp_n = os.path.normpath(old_mp) if old_mp else ""
        if omp_n and (
            os.path.normcase(old_n) == os.path.normcase(omp_n)
            or os.path.normcase(old_n).startswith(os.path.normcase(omp_n).rstrip("/\\") + os.sep)
        ):
            rel = old_n[len(omp_n.rstrip("/\\")):].lstrip("/\\")
            if not rel:
                return new_mp
            parts = rel.split(os.sep)
            old_is_data = os.path.basename(omp_n).lower() == "data"
            new_is_data = os.path.basename(os.path.normpath(new_mp)).lower() == "data"
            legacy_dirs = ("fastdl", "aria2")
            if new_is_data and not old_is_data and len(parts) > 1:
                if parts[0].lower() == "data" and parts[1].lower() in legacy_dirs:
                    parts = parts[1:]
            elif old_is_data and not new_is_data and parts[0].lower() in legacy_dirs:
                data_dir = os.path.join(new_mp, "data")
                if os.path.normcase(os.path.dirname(BASE_DIR)) == os.path.normcase(data_dir):
                    parts.insert(0, "data")
            return os.path.join(new_mp, *parts)
        return old_path

    def _probe_and_init_storage(self, allow_new_drive=False, resuming_usb=False):
        with self._probe_lock:
            with self.lock:
                if self.usb_hold and not resuming_usb:
                    return False, "Mount the FastDL USB drive in Settings to resume."
                has_runs = bool(self.active_runs)
                cur_base = BASE_DIR
                active_sid = self._active_storage_id
                active_fsuuid = self._active_fs_uuid
                old_mp = self._active_mountpoint
                has_tasks = bool(self.tasks)
                state_loaded = self._state_loaded
                loaded_sf = self._loaded_state_file
                cur_usb_pref = (self.settings.get("usb_path") or "").strip() if state_loaded else ""

            if has_runs:
                return check_storage_mounted(cur_base)

            ok, err, chosen = resolve_usb_paths(
                preferred_storage_id=active_sid if state_loaded else None,
                preferred_fs_uuid=active_fsuuid if state_loaded else None,
                allow_new_drive=(allow_new_drive or not has_tasks),
                custom_base_dir=cur_usb_pref,
                required_mountpoint=self.usb_hold if resuming_usb else self.archive_config.get("primary_mount", ""),
                required_fs_uuid=self.archive_config.get("primary_uuid", ""),
            )
            if not ok:
                is_mismatch = bool(chosen is not None and active_sid and has_tasks and not allow_new_drive)
                with self.lock:
                    self.storage_ready = False
                    self.storage_error = err
                    self.storage_mismatch = is_mismatch
                return False, err

            try:
                os.makedirs(INCOMPLETE_DIR, exist_ok=True)
                os.makedirs(STATE_DIR, exist_ok=True)

                need_load = (not state_loaded) or (allow_new_drive) or (
                    loaded_sf and loaded_sf != STATE_FILE and not has_tasks
                ) or (
                    active_sid and chosen.get("storage_id") and chosen["storage_id"] != active_sid and not has_tasks
                )

                loaded_payload = None
                loaded_warn = ""
                if need_load:
                    loaded_payload, loaded_warn = self._read_state_from_disk()

                with self.lock:
                    if self.active_runs:
                        return self.storage_ready, self.storage_error
                    if need_load:
                        self.tasks = []
                        self.settings.pop("game_folders", None)
                        self.state_warning = loaded_warn
                        self._saved_mountpoint = ""
                        if loaded_payload is not None:
                            self._apply_state_data(loaded_payload)
                        self._state_loaded = True
                        self._loaded_state_file = STATE_FILE
                        self.limiter.set_limit(self.settings["speed_limit"])
                        sid = ""
                        if isinstance(loaded_payload, dict):
                            sid = (loaded_payload.get("storage_id") or "").strip()
                        if not sid:
                            sid = chosen.get("storage_id") or uuid.uuid4().hex
                            self._mark_dirty_locked()
                        self._active_storage_id = sid
                        if not old_mp and self._saved_mountpoint:
                            old_mp = self._saved_mountpoint
                        if not old_mp:
                            rel_b = os.path.relpath(BASE_DIR, chosen["mountpoint"]).strip(".\\/").replace("\\", "/")
                            marker_inc = f"/{rel_b}/incomplete/" if rel_b else "/incomplete/"
                            for t in self.tasks:
                                pp_raw = (t.get("part_path") or "").replace("\\", "/")
                                idx_m = pp_raw.lower().find(marker_inc.lower())
                                if idx_m > 0:
                                    old_mp = pp_raw[:idx_m]
                                    break
                            if not old_mp:
                                saved_dl_raw = (self.settings.get("download_dir") or "").replace("\\", "/").rstrip("/")
                                rel_dl = os.path.relpath(chosen["dl_dir"], chosen["mountpoint"]).strip(".\\/").replace("\\", "/")
                                suf = f"/{rel_dl}" if rel_dl else ""
                                if suf and saved_dl_raw.lower().endswith(suf.lower()) and len(saved_dl_raw) > len(suf):
                                    old_mp = saved_dl_raw[: -len(suf)]
                    else:
                        sid = self._active_storage_id or chosen.get("storage_id") or uuid.uuid4().hex
                        self._active_storage_id = sid

                    self._active_fs_uuid = chosen.get("fs_uuid") or ""
                    new_mp = chosen["mountpoint"]
                    self._active_mountpoint = new_mp
                    self._saved_mountpoint = new_mp

                    mp_changed = bool(old_mp and new_mp and os.path.normcase(old_mp) != os.path.normcase(new_mp))
                    for t in self.tasks:
                        pp = t.get("part_path", "")
                        if t.get("status") != "completed" and pp:
                            cand_pp = os.path.join(INCOMPLETE_DIR, os.path.basename(pp))
                            if pp != cand_pp:
                                t["part_path"] = cand_pp
                                self._mark_dirty_locked()
                        if mp_changed:
                            if t.get("pending_dest_path"):
                                remapped_pd = self._remap_path_for_mount(t["pending_dest_path"], old_mp, new_mp)
                                if remapped_pd != t["pending_dest_path"]:
                                    t["pending_dest_path"] = remapped_pd
                                    self._mark_dirty_locked()
                            if t.get("dest_path"):
                                remapped_dst = self._remap_path_for_mount(t["dest_path"], old_mp, new_mp)
                                if remapped_dst != t["dest_path"]:
                                    t["dest_path"] = remapped_dst
                                    self._mark_dirty_locked()
                        t["storage_id"] = sid

                    has_saved_dl = bool(
                        isinstance(loaded_payload, dict)
                        and isinstance(loaded_payload.get("settings"), dict)
                        and (loaded_payload["settings"].get("download_dir") or "").strip()
                    )
                    if need_load and not has_saved_dl:
                        dl_dir = chosen["dl_dir"]
                        self.settings["download_dir"] = dl_dir
                    else:
                        dl_dir = self.settings.get("download_dir") or chosen["dl_dir"]
                    if mp_changed:
                        if self.settings.get("usb_path"):
                            remapped_usb = self._remap_path_for_mount(self.settings["usb_path"], old_mp, new_mp)
                            if remapped_usb != self.settings["usb_path"]:
                                self.settings["usb_path"] = remapped_usb
                                self._mark_dirty_locked()
                        remapped_dl = self._remap_path_for_mount(dl_dir, old_mp, new_mp)
                        if remapped_dl != dl_dir:
                            dl_dir = remapped_dl
                            self.settings["download_dir"] = dl_dir
                            self._mark_dirty_locked()
                    if not self.settings.get("download_dir"):
                        self.settings["download_dir"] = dl_dir

                # Verify storage.id marker on disk outside self.lock
                disk_sid = read_storage_id_from_base(BASE_DIR)
                if not disk_sid or disk_sid != sid:
                    try:
                        write_storage_id(STATE_DIR, sid)
                    except Exception:
                        pass

                dl_ok, dl_err = check_storage_mounted(dl_dir)
                if not dl_ok:
                    cand_dl = chosen["dl_dir"]
                    cand_ok, cand_err = check_storage_mounted(cand_dl)
                    if cand_ok:
                        dl_dir = cand_dl
                        dl_ok, dl_err = cand_ok, cand_err
                        with self.lock:
                            self.settings["download_dir"] = cand_dl
                            self._mark_dirty_locked()
                if dl_ok:
                    os.makedirs(dl_dir, exist_ok=True)

                with self.lock:
                    self.storage_ready = True
                    self.storage_mismatch = False
                    self.storage_error = "" if dl_ok else dl_err

                self._reconcile_interrupted_moves(dl_dir if dl_ok else "")
                return True, ""
            except Exception as e:
                with self.lock:
                    self.storage_ready = False
                    self.storage_mismatch = False
                    self.storage_error = f"USB storage init error: {e}"
                return False, self.storage_error

    def switch_to_connected_storage(self):
        ok, err = self._probe_and_init_storage(allow_new_drive=True)
        self._refresh_disk_cache()
        return ok, err

    def _parse_state_file(self, path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("State JSON root is not an object")
        tasks = data.get("tasks", [])
        if not isinstance(tasks, list):
            raise ValueError("State JSON tasks is not a list")
        if "settings" in data and not isinstance(data["settings"], dict):
            raise ValueError("State JSON settings is not an object")
        return data

    def _apply_state_data(self, data):
        self._saved_mountpoint = (data.get("mountpoint") or "").strip()
        if isinstance(data.get("settings"), dict):
            s = data["settings"]
            self.settings["usb_path"] = (s.get("usb_path") or "").strip()
            self.settings["download_dir"] = s.get("download_dir") or DEFAULT_DL_DIR
            folders = s.get("game_folders", {})
            self.settings["game_folders"] = {
                name: slug for name, slug in folders.items()
                if name and game_folder_name(name) == name and isinstance(slug, str)
            } if isinstance(folders, dict) else {}
            self.settings["max_concurrent"] = clamp_int(s.get("max_concurrent", 1), 1, 16, 1)
            self.settings["default_connections"] = clamp_int(s.get("default_connections", 12), 1, 16, 12)
            self.settings["speed_limit"] = max(0, int(s.get("speed_limit", 0)))
            self.settings["user_agent"] = s.get("user_agent") or DEFAULT_UA
            self.settings["ignore_ssl"] = bool(s.get("ignore_ssl", False))
            self.settings["full_archive_verify"] = bool(s.get("full_archive_verify", False))
            sp = (s.get("script_path") or "").strip()
            self.settings["script_path"] = sp
            if sp:
                RESTART_TARGET[0] = sp
            else:
                RESTART_TARGET[0] = SCRIPT_PATH if os.path.isfile(SCRIPT_PATH) else DEFAULT_ROUTER_SCRIPT
            self._script_exists = os.path.isfile(RESTART_TARGET[0])
        tasks = data.get("tasks", [])
        for t in tasks:
            if not isinstance(t, dict) or not t.get("id") or not t.get("url"):
                continue
            t.pop("_gofile_session", None)
            if t.get("status") in ("downloading", "verifying"):
                t["status"] = "queued"
            if datanodes and not t.get("dn_page"):
                page, _ = datanodes.parse_datanodes_url(t["url"])
                if page:
                    t["dn_page"] = t["url"] = page
            t["speed"] = 0
            t["active_conns"] = 0
            t.setdefault("etag", "")
            t.setdefault("etag_weak", False)
            t.setdefault("last_modified", "")
            t.setdefault("server_hash", None)
            t.setdefault("verify_status", "")
            t.setdefault("verify_note", "")
            t.setdefault("custom_conns", False)
            t.setdefault("move_failed", False)
            t.setdefault("hash_verified", False)
            t.setdefault("identity_unverified", False)
            t.setdefault("pending_dest_path", "")
            t["game_folder"] = game_folder_name(t.get("game_folder"))
            t.setdefault("moved_to_dest", False)
            t.setdefault("verify_sig", "")
            t.setdefault("storage_id", data.get("storage_id", ""))
            t.setdefault("size_known", bool(t.get("total_size", 0) > 0))
            if t.get("etag"):
                norm_etag, norm_weak = parse_etag_info(t["etag"])
                t["etag"] = norm_etag
                if norm_weak:
                    t["etag_weak"] = True
            if t.get("status") in ("queued", "paused", "error") and not t.get("custom_conns"):
                t["connections"] = self.settings["default_connections"]
            for seg in t.get("segments", []):
                seg["flushed"] = seg.get("cur", seg.get("start", 0))
            self.tasks.append(t)

    def _write_raw_state_file(self, data):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_FILE)
        fsync_dir(STATE_DIR)

    def _read_state_from_disk(self):
        warn = ""
        if os.path.exists(STATE_FILE):
            try:
                data = self._parse_state_file(STATE_FILE)
                return data, ""
            except Exception:
                ts = time.strftime("%Y%m%d_%H%M%S")
                corrupt_path = f"{STATE_FILE}.corrupt.{ts}"
                if os.path.exists(corrupt_path):
                    corrupt_path += "." + uuid.uuid4().hex[:4]
                corrupt_name = os.path.basename(corrupt_path)
                try:
                    os.replace(STATE_FILE, corrupt_path)
                    fsync_dir(STATE_DIR)
                except Exception:
                    try:
                        shutil.copy2(STATE_FILE, corrupt_path)
                    except Exception:
                        pass
                if os.path.exists(STATE_BACKUP):
                    try:
                        bak_data = self._parse_state_file(STATE_BACKUP)
                        try:
                            self._write_raw_state_file(bak_data)
                        except Exception:
                            pass
                        warn = (
                            f"tasks.json was corrupted (saved as {corrupt_name}) "
                            "and was automatically restored from tasks.json.bak."
                        )
                        return bak_data, warn
                    except Exception:
                        warn = (
                            f"tasks.json was corrupted (saved as {corrupt_name}) "
                            "and tasks.json.bak could not be restored."
                        )
                        return None, warn
                warn = (
                    f"tasks.json was corrupted (saved as {corrupt_name}) "
                    "and no tasks.json.bak backup was found."
                )
                return None, warn
        if os.path.exists(STATE_BACKUP):
            try:
                bak_data = self._parse_state_file(STATE_BACKUP)
                try:
                    self._write_raw_state_file(bak_data)
                except Exception:
                    pass
                warn = "tasks.json was missing and was automatically restored from tasks.json.bak."
                return bak_data, warn
            except Exception:
                warn = "tasks.json was missing and tasks.json.bak could not be read."
                return None, warn
        return None, ""

    def load_state(self):
        self.tasks = []
        self.state_warning = ""
        data, warn = self._read_state_from_disk()
        self.state_warning = warn
        if data is not None:
            self._apply_state_data(data)

    def _prepare_state_save_locked(self):
        self._state_seq += 1
        seq = self._state_seq
        mseq = self._mutation_seq
        is_shutting = self.shutting_down

        def _ser_segs(t):
            if t.get("status") == "completed":
                return [
                    {"start": s["start"], "end": s["end"], "cur": s["cur"]}
                    for s in t["segments"]
                ]
            return [
                {"start": s["start"], "end": s["end"], "cur": s.get("flushed", s["start"])}
                for s in t["segments"]
            ]

        def _ser_dl(t):
            if t.get("status") == "completed":
                return t["downloaded"]
            segs = t.get("segments", [])
            if not segs:
                return 0
            return sum(max(0, s.get("flushed", s["start"]) - s["start"]) for s in segs)

        def _ser_status(t):
            if t["status"] == "verifying" and t.get("_verify_prev_status") == "completed":
                return "completed"
            return "queued" if is_shutting and t["status"] in ("downloading", "verifying") else t["status"]

        payload = {
            "storage_id": self._active_storage_id,
            "mountpoint": self._active_mountpoint,
            "settings": dict(self.settings),
            "tasks": [
                {
                    "id": t["id"],
                    "url": t["url"],
                    **({"gofile_browser": True} if t.get("gofile_browser") else {}),
                    **({"req_headers": t["req_headers"]} if t.get("req_headers") else {}),
                    **({"source_page": t["source_page"]} if t.get("source_page") else {}),
                    **({"ff_page": t["ff_page"], "ff_retries": t.get("ff_retries", 0)} if t.get("ff_page") else {}),
                    **({"ff_batch": t["ff_batch"]} if t.get("ff_batch") else {}),
                    **({"ff_staged": True} if t.get("ff_staged") else {}),
                    **({"fk_page": t["fk_page"], "fk_retries": t.get("fk_retries", 0)} if t.get("fk_page") else {}),
                    **({"dn_page": t["dn_page"], "dn_retries": t.get("dn_retries", 0)} if t.get("dn_page") else {}),
                    **({"dn_batch": t["dn_batch"]} if t.get("dn_batch") else {}),
                    **({"dn_staged": True} if t.get("dn_staged") else {}),
                    "filename": t["filename"],
                    **({"game_folder": t["game_folder"]} if t.get("game_folder") else {}),
                    "total_size": t["total_size"],
                    "size_known": bool(t.get("size_known", t.get("total_size", 0) > 0)),
                    **({"size_hint": t["size_hint"]} if t.get("size_hint") else {}),
                    **({"waiting_space": True} if t.get("waiting_space") else {}),
                    **({"archive_uuid": t["archive_uuid"]} if t.get("archive_uuid") else {}),
                    **({"archive_sync_version": t["archive_sync_version"]} if t.get("archive_sync_version") else {}),
                    **({"archive_file_stamp": t["archive_file_stamp"]} if t.get("archive_file_stamp") else {}),
                    **({"archive_source": t["archive_source"]} if t.get("archive_source") else {}),
                    **({"hidden_completed": True} if t.get("hidden_completed") else {}),
                    **({"completed_at": t["completed_at"]} if t.get("completed_at") else {}),
                    "downloaded": _ser_dl(t),
                    "supports_range": t["supports_range"],
                    "connections": t["connections"],
                    "status": _ser_status(t),
                    "error": t["error"],
                    "part_path": t["part_path"],
                    "dest_path": t.get("dest_path", ""),
                    "pending_dest_path": t.get("pending_dest_path", ""),
                    "moved_to_dest": bool(t.get("moved_to_dest", False)),
                    "etag": t.get("etag", ""),
                    "etag_weak": bool(t.get("etag_weak", False)),
                    "last_modified": t.get("last_modified", ""),
                    "server_hash": t.get("server_hash"),
                    "verify_status": t.get("verify_status", ""),
                    "verify_note": t.get("verify_note", ""),
                    "verify_sig": t.get("verify_sig", ""),
                    "hash_verified": bool(t.get("hash_verified", False)),
                    "identity_unverified": bool(t.get("identity_unverified", False)),
                    "move_failed": bool(t.get("move_failed", False)),
                    "custom_conns": bool(t.get("custom_conns", False)),
                    "storage_id": t.get("storage_id") or self._active_storage_id,
                    "segments": _ser_segs(t),
                    "created_at": t["created_at"],
                }
                for t in self.tasks
            ],
        }
        return (seq, mseq, payload, STATE_DIR, STATE_FILE, STATE_BACKUP, self._active_storage_id)

    def _flush_state_snapshot(self, snap):
        if not snap:
            return
        seq, mseq, payload, state_dir, state_file, state_backup, expected_sid = snap
        raw = json.dumps(payload, indent=2).encode("utf-8")
        with self._save_io_lock:
            if seq <= self._written_seq:
                return
            ok_st, err_st = check_storage_mounted(state_dir)
            if not ok_st:
                with self.lock:
                    self.storage_ready = False
                    self.storage_error = err_st
                raise OSError(err_st)
            if expected_sid:
                disk_sid = read_storage_id_from_base(os.path.dirname(state_dir))
                if disk_sid and disk_sid != expected_sid:
                    msg = "Storage identity mismatch; refusing to overwrite state on different USB drive"
                    with self.lock:
                        self.storage_ready = False
                        self.storage_mismatch = True
                        self.storage_error = msg
                    raise OSError(msg)
            tmp = state_file + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
                written = os.fstat(f.fileno())
            linked_backup = None
            if os.path.exists(state_file):
                try:
                    current = os.stat(state_file)
                    if current.st_size > 2:
                        # Only rotate current state_file into backup if it parses cleanly
                        _ = self._parse_state_file(state_file)
                        bak_tmp = state_backup + ".tmp"
                        try:
                            os.unlink(bak_tmp)
                        except FileNotFoundError:
                            pass
                        identity = (state_file, current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size)
                        if self._durable_state_file == identity:
                            try:
                                # The old inode was already synced. Keep it as the previous snapshot.
                                os.link(state_file, bak_tmp)
                                linked_backup = bak_tmp
                            except (AttributeError, OSError):
                                pass
                        if linked_backup is None:
                            with open(state_file, "rb") as sf, open(bak_tmp, "wb") as bf:
                                shutil.copyfileobj(sf, bf, 65536)
                                bf.flush()
                                os.fsync(bf.fileno())
                            os.replace(bak_tmp, state_backup)
                            fsync_dir(state_dir)
                except Exception:
                    pass
            os.replace(tmp, state_file)
            if linked_backup is not None:
                try:
                    # Keep the existing backup until the primary has been replaced.
                    os.replace(linked_backup, state_backup)
                except OSError:
                    pass
            fsync_dir(state_dir)
            self._durable_state_file = (state_file, written.st_dev, written.st_ino, written.st_mtime_ns, written.st_size)
            self._written_seq = seq
            with self.lock:
                if self._mutation_seq == mseq:
                    self._dirty = False

    def save_state(self):
        with self.lock:
            snap = self._prepare_state_save_locked()
        self._flush_state_snapshot(snap)

    def _find_task_locked(self, tid):
        for i, t in enumerate(self.tasks):
            if t["id"] == tid:
                return i, t
        return -1, None

    def _join_runs_with_budget(self, runs, total_timeout=2.5):
        deadline = time.monotonic() + total_timeout
        for run in runs:
            th = run.get("thread")
            if th and th.is_alive():
                rem = max(0.05, deadline - time.monotonic())
                th.join(timeout=rem)

    def _game_destination_locked(self, page, requested=None, reserved=None):
        slug = game_slug(page)
        if not slug or requested == "":
            return ""
        if requested is not None and not game_folder_name(requested):
            raise ValueError("Enter a valid game folder name.")
        folders = self.settings.get("game_folders", {}) if reserved is None else reserved
        previous = next((name for name, owner in reversed(list(folders.items())) if owner == slug), "")
        suggested = game_folder_name(re.sub(r"[-_]+", " ", slug).title())
        name = game_folder_name(requested) if requested is not None else previous or suggested
        if not name:
            return ""
        owned = {folder.casefold(): (folder, owner) for folder, owner in folders.items()}
        root = self.settings.get("download_dir") or DEFAULT_DL_DIR
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    owned.setdefault(entry.name.casefold(), (entry.name, None))
        except FileNotFoundError:
            pass
        index = 2
        candidate = name
        while candidate.casefold() in owned:
            actual, owner = owned[candidate.casefold()]
            if owner == slug:
                return actual
            candidate = f"{name[:90].rstrip(' .')} ({index})"
            index += 1
        return candidate

    def game_destination(self, page, requested=None):
        with self.lock:
            return self._game_destination_locked(page, requested)

    def add_tasks(self, urls, connections=None, start_now=True, gofile_token=None, ff_sources=None,
                  ff_direct=None, dn_sources=None, dn_direct=None, fk_sources=None, game_page=None,
                  game_folder=None, game_pages=None, req_headers=None, source_page=None):
        if game_page is not None and not isinstance(game_page, str):
            raise ValueError("Invalid FitGirl page.")
        added = []
        session = None
        if gofile_token is not None:
            if not isinstance(urls, list) or len(urls) != 1 or not isinstance(urls[0], str):
                raise ValueError("Add one Gofile link when using the browser session.")
            session = gofile_session(urls[0].strip(), gofile_token)
        if not isinstance(urls, list):
            return added
        with self.lock:
            ready = self.storage_ready
        if not ready:
            self._probe_and_init_storage()
        ok_st, err_st = check_storage_mounted(BASE_DIR)
        snap = None
        with self.lock:
            if not ok_st or not self.storage_ready:
                raise RuntimeError(err_st or self.storage_error or "USB storage is not mounted")
            def_conns = self.settings["default_connections"]
            conns = clamp_int(connections if connections is not None else def_conns, 1, 16, 12)
            is_custom = (connections is not None and conns != def_conns)
            pages = dict.fromkeys((game_page, *(game_pages or {}).values()))
            destinations = {}
            reserved = dict(self.settings.get("game_folders", {}))
            for page in pages:
                folder = self._game_destination_locked(page, game_folder, reserved)
                if folder:
                    child_download_folder(self.settings["download_dir"] or DEFAULT_DL_DIR, folder)
                    reserved[folder] = game_slug(page)
                destinations[page] = folder
            known_pages = {(t["ff_page"], t.get("game_folder", "")): t for t in self.tasks
                           if t.get("ff_page") and not t.get("hidden_completed")} if ff_sources else {}
            ff_batch = uuid.uuid4().hex if ff_sources else None
            known_dn_pages = {(t["dn_page"], t.get("game_folder", "")): t for t in self.tasks if t.get("dn_page")} if dn_sources else {}
            dn_batch = uuid.uuid4().hex if dn_sources else None
            for raw in urls:
                if not isinstance(raw, str):
                    continue
                u = raw.strip()
                if not u or not u.lower().startswith(("http://", "https://")):
                    continue
                page = (game_pages or {}).get(u, game_page)
                folder = destinations[page]
                key = (u, folder)
                if ff_sources and key in known_pages:
                    existing = known_pages[key]
                    if (ff_direct and existing["url"] == u and existing["status"] in ("queued", "paused")
                            and existing["id"] not in self.active_runs and existing["id"] not in self._updating_links):
                        existing["url"] = ff_direct[u]
                        existing["filename"] = safe_filename(ff_sources[u])
                        existing["ff_batch"] = ff_batch
                        existing["ff_staged"] = True
                        existing["status"] = "queued"
                        existing["error"] = ""
                        added.append(existing["id"])
                    continue
                if dn_sources and key in known_dn_pages:
                    existing = known_dn_pages[key]
                    if (dn_direct and u in dn_direct and existing["url"] == u and existing["status"] in ("queued", "paused")
                            and existing["id"] not in self.active_runs and existing["id"] not in self._updating_links):
                        existing["url"] = dn_direct[u]
                        existing["filename"] = safe_filename(dn_sources[u])
                        existing["dn_batch"] = dn_batch
                        existing["dn_staged"] = True
                        existing["status"] = "queued"
                        existing["error"] = ""
                        added.append(existing["id"])
                    continue
                tid = uuid.uuid4().hex[:10]
                t = {
                    "id": tid,
                    "url": u,
                    "filename": safe_filename(urllib.parse.unquote(urllib.parse.urlsplit(u).path.rsplit("/", 1)[-1])) or f"file_{tid}",
                    "total_size": 0,
                    "size_known": False,
                    "downloaded": 0,
                    "supports_range": False,
                    "connections": conns,
                    "custom_conns": is_custom,
                    "status": "queued" if start_now else "paused",
                    "error": "",
                    "part_path": os.path.join(INCOMPLETE_DIR, f"{tid}.part"),
                    "dest_path": "",
                    "game_folder": folder,
                    "pending_dest_path": "",
                    "moved_to_dest": False,
                    "etag": "",
                    "etag_weak": False,
                    "last_modified": "",
                    "server_hash": None,
                    "verify_status": "",
                    "verify_note": "",
                    "verify_sig": "",
                    "hash_verified": False,
                    "identity_unverified": False,
                    "move_failed": False,
                    "storage_id": self._active_storage_id,
                    "segments": [],
                    "speed": 0,
                    "active_conns": 0,
                    "created_at": time.time(),
                }
                if session:
                    t["gofile_browser"] = True
                    t["_gofile_session"] = session
                if req_headers:
                    t["req_headers"] = dict(req_headers)
                if source_page:
                    t["source_page"] = source_page
                if ff_sources:
                    t["ff_page"] = u
                    t["ff_batch"] = ff_batch
                    t["filename"] = safe_filename(ff_sources[u])
                    if ff_direct:
                        t["url"] = ff_direct[u]
                        t["ff_staged"] = True
                elif fk_sources and u in fk_sources:
                    t["fk_page"] = u
                    t["fk_retries"] = 0
                    t["filename"] = safe_filename(fk_sources[u])
                elif filekeeper and filekeeper.is_filekeeper_url(u):
                    fk_norm, fk_name = filekeeper.parse_filekeeper_url(u)
                    if fk_norm:
                        t["url"] = fk_norm
                        t["fk_page"] = fk_norm
                        t["fk_retries"] = 0
                        if fk_name:
                            t["filename"] = safe_filename(fk_name)
                elif dn_sources and u in dn_sources:
                    t["dn_page"] = u
                    t["dn_batch"] = dn_batch
                    t["dn_retries"] = 0
                    t["filename"] = safe_filename(dn_sources[u])
                    if dn_direct:
                        t["url"] = dn_direct[u]
                        t["dn_staged"] = True
                elif datanodes and datanodes.is_datanodes_url(u):
                    dn_norm, dn_name = datanodes.parse_datanodes_url(u)
                    if dn_norm:
                        t["url"] = dn_norm
                        t["dn_page"] = dn_norm
                        t["dn_batch"] = dn_batch or uuid.uuid4().hex
                        t["dn_retries"] = 0
                        t["filename"] = safe_filename(dn_name or f"datanodes_{datanodes.extract_code(dn_norm)}")
                self.tasks.append(t)
                added.append(t["id"])
            if added:
                if reserved:
                    self.settings["game_folders"] = reserved
                snap = self._prepare_state_save_locked()
        if snap:
            self._flush_state_snapshot(snap)
        return added

    def pause_tasks(self, tids):
        if not isinstance(tids, list):
            return 0
        id_set = set(tids)
        if not id_set:
            return 0
        runs = []
        count = 0
        snap = None
        with self.lock:
            for t in self.tasks:
                if t["id"] in id_set and t.pop("waiting_space", False):
                    t["error"] = ""
                    count += 1
                if t["id"] in id_set and t["status"] in ("downloading", "queued", "verifying"):
                    prev_v = t.get("_verify_prev_status")
                    t["status"] = prev_v if (t["status"] == "verifying" and prev_v == "completed") else "paused"
                    t["speed"] = 0
                    t["active_conns"] = 0
                    count += 1
                    run = self.active_runs.get(t["id"])
                    if run:
                        runs.append(run)
            if count:
                snap = self._prepare_state_save_locked()
        for run in runs:
            self._abort_run(run)
        try:
            if snap:
                self._flush_state_snapshot(snap)
        finally:
            self._join_runs_with_budget(runs, 2.5)
        return count

    def pause_task(self, tid):
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t:
                return False
        self.pause_tasks([tid])
        return True

    def start_tasks(self, tids):
        if not isinstance(tids, list):
            return 0
        id_set = set(tids)
        if not id_set:
            return 0
        count = 0
        snap = None
        with self.lock:
            for t in self.tasks:
                if t["id"] in id_set and t["status"] in ("paused", "error") and t["id"] not in self._updating_links:
                    t.pop("waiting_space", None)
                    t["status"] = "queued"
                    t["error"] = ""
                    count += 1
            if count:
                snap = self._prepare_state_save_locked()
        if snap:
            self._flush_state_snapshot(snap)
        return count

    def start_task(self, tid):
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t:
                return False
        self.start_tasks([tid])
        return True

    def remove_tasks(self, tids, delete_files=False):
        if not isinstance(tids, list):
            return 0
        id_set = set(tids)
        if not id_set:
            return 0
        runs = []
        to_delete_parts = []
        remaining = []
        removed = 0
        snap = None
        with self.lock:
            if any(t["id"] in id_set and (t["id"] == self.archive_task or t.get("archive_source"))
                   for t in self.tasks):
                raise ValueError("Wait for the archive move to finish before removing this download.")
            for t in self.tasks:
                if t["id"] in id_set:
                    removed += 1
                    run = self.active_runs.get(t["id"])
                    if run:
                        runs.append(run)
                        if delete_files:
                            self._deleted_part_ids.add(t["id"])
                    if delete_files and t.get("status") != "completed" and t.get("part_path"):
                        to_delete_parts.append(t["part_path"])
                else:
                    remaining.append(t)
            if removed:
                self.tasks = remaining
                snap = self._prepare_state_save_locked()
        for run in runs:
            self._abort_run(run)
        try:
            if snap:
                self._flush_state_snapshot(snap)
        finally:
            self._join_runs_with_budget(runs, 3.0)
            if to_delete_parts:
                with self._part_lock:
                    for part_path in to_delete_parts:
                        if os.path.exists(part_path):
                            try:
                                os.remove(part_path)
                            except Exception:
                                pass
                with self.lock:
                    self._last_disk_check = 0.0
        return removed

    def remove_task(self, tid, delete_files=False):
        return self.remove_tasks([tid], delete_files=delete_files) > 0

    def clear_completed(self):
        snap = None
        with self.lock:
            visible = [t for t in self.tasks if not t.get("hidden_completed")
                       and t.get("_verify_prev_status", t["status"]) == "completed"]
            for task in visible:
                task["hidden_completed"] = True
            if visible:
                snap = self._prepare_state_save_locked()
        if snap:
            self._flush_state_snapshot(snap)

    def pause_all(self):
        runs = []
        count = 0
        snap = None
        with self.lock:
            for t in self.tasks:
                if t.pop("waiting_space", False):
                    count += 1
                    t["error"] = ""
                if t["status"] in ("downloading", "queued", "verifying"):
                    prev_v = t.get("_verify_prev_status")
                    t["status"] = prev_v if (t["status"] == "verifying" and prev_v == "completed") else "paused"
                    t["speed"] = 0
                    t["active_conns"] = 0
                    count += 1
                    run = self.active_runs.get(t["id"])
                    if run:
                        runs.append(run)
            if count:
                snap = self._prepare_state_save_locked()
        for run in runs:
            self._abort_run(run)
        try:
            if snap:
                self._flush_state_snapshot(snap)
        finally:
            self._join_runs_with_budget(runs, 2.5)
        return count

    def start_all(self):
        count = 0
        snap = None
        with self.lock:
            for t in self.tasks:
                if t["status"] in ("paused", "error") and t["id"] not in self._updating_links:
                    t["status"] = "queued"
                    t["error"] = ""
                    count += 1
            if count:
                snap = self._prepare_state_save_locked()
        if snap:
            self._flush_state_snapshot(snap)
        return count

    def move_task(self, tid, direction):
        snap = None
        with self.lock:
            idx, _ = self._find_task_locked(tid)
            if idx < 0:
                return False
            new_idx = idx - 1 if direction == "up" else idx + 1
            if 0 <= new_idx < len(self.tasks):
                self.tasks[idx], self.tasks[new_idx] = self.tasks[new_idx], self.tasks[idx]
                snap = self._prepare_state_save_locked()
        if snap:
            self._flush_state_snapshot(snap)
        return True

    def set_task_connections(self, tid, conns):
        conns = clamp_int(conns, 1, 16, 12)
        snap = None
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t:
                return False
            t["connections"] = conns
            t["custom_conns"] = (conns != self.settings["default_connections"])
            if t["segments"] and t["supports_range"] and t["status"] in ("paused", "error", "queued"):
                self._rebalance_segments_locked(t)
            snap = self._prepare_state_save_locked()
        if snap:
            self._flush_state_snapshot(snap)
        return True

    def _rebalance_segments_locked(self, t):
        segs = t["segments"]
        for s in segs:
            s["flushed"] = min(s.get("flushed", s["cur"]), s["cur"])
        unfinished = [s for s in segs if s["cur"] <= s["end"]]
        target = t["connections"]
        while len(unfinished) < target:
            unfinished.sort(key=lambda s: s["end"] - s["cur"], reverse=True)
            if not unfinished:
                break
            biggest = unfinished[0]
            rem = biggest["end"] - biggest["cur"] + 1
            if rem < MIN_SPLIT_SIZE:
                break
            mid = biggest["cur"] + (rem // 2) - 1
            new_seg = {"start": mid + 1, "end": biggest["end"], "cur": mid + 1, "flushed": mid + 1}
            biggest["end"] = mid
            segs.append(new_seg)
            unfinished.append(new_seg)
        segs.sort(key=lambda s: s["start"])

    def update_link(self, tid, new_url, auto_resume=True, force=False, gofile_token=None, ff_refresh=False, dn_refresh=False, req_headers=None, source_page=None):
        new_url = (new_url or "").strip()
        if not new_url.lower().startswith(("http://", "https://")):
            return False, "Invalid URL. Must start with http:// or https://", False
        session = gofile_session(new_url, gofile_token) if gofile_token is not None else None

        was_active = False
        run = None
        snap_pause = None
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t:
                return False, "Task not found", False
            if t["status"] == "completed":
                return False, "Task is already completed", False
            if ff_refresh and (not fuckingfast or not fuckingfast.needs_link(t) or tid in self.active_runs):
                return False, "The task is no longer waiting for a new link.", False
            if dn_refresh and (not datanodes or not datanodes.needs_link(t) or tid in self.active_runs):
                return False, "The task is no longer waiting for a new link.", False
            if tid in self._updating_links:
                return False, "Link update already in progress for this task", False
            self._updating_links.add(tid)
            if not (ff_refresh or dn_refresh) and t["status"] in ("downloading", "queued", "verifying"):
                was_active = True
                t["status"] = "paused"
                t["speed"] = 0
                t["active_conns"] = 0
                run = self.active_runs.get(tid)
                snap_pause = self._prepare_state_save_locked()
            ua = self.settings["user_agent"]
            ignore_ssl = self.settings["ignore_ssl"]
            dn_referer = "https://datanodes.to/" if dn_refresh or t.get("dn_page") else None
            eff_headers = req_headers if req_headers is not None else t.get("req_headers")
            old_total = t["total_size"]
            old_downloaded = t["downloaded"]
            old_filename = t.get("filename", "")
            old_etag, parsed_old_weak = parse_etag_info(t.get("etag", ""))
            old_etag_weak = bool(t.get("etag_weak", False)) or parsed_old_weak
            old_lm = t.get("last_modified", "")
            old_hash = dict(t["server_hash"]) if isinstance(t.get("server_hash"), dict) else None
            part_path = t["part_path"]

        try:
            if run:
                self._abort_run(run)
            if snap_pause:
                try:
                    self._flush_state_snapshot(snap_pause)
                except Exception:
                    pass
            if run and run["thread"] and run["thread"].is_alive():
                run["thread"].join(timeout=4.0)
                if run["thread"].is_alive():
                    return False, "Task is still stopping connections; please retry in a few seconds.", False

            has_part = os.path.exists(part_path)
            try:
                info = probe_url(new_url, ua, ignore_ssl, session=session, referer=dn_referer, extra_headers=eff_headers)
            except Exception as e:
                return False, f"Could not check new link: {e}", False

            remove_stale_part = False
            snap_done = None
            ret_msg = "Link updated and verified cleanly."
            with self.lock:
                _, t = self._find_task_locked(tid)
                if not t:
                    return False, "Task was removed", False
                if t["status"] in ("downloading", "verifying", "completed"):
                    return False, f"Cannot update link while task is {t['status']}", False
                if dn_refresh:
                    same_filename = datanodes_filename_key(info["filename"]) == datanodes_filename_key(old_filename)
                else:
                    same_filename = info["filename"].lower() == old_filename.lower()
                if ff_refresh:
                    if not fuckingfast.needs_link(t):
                        return False, "The task is no longer waiting for a new link.", False
                    if info["filename"].casefold() != old_filename.casefold():
                        return False, "FuckingFast returned a different file name.", False
                elif dn_refresh:
                    if not datanodes.needs_link(t):
                        return False, "The task is no longer waiting for a new link.", False
                    dn_placeholder = f"datanodes_{datanodes.extract_code(t['dn_page'])}"
                    if old_filename != dn_placeholder and not same_filename:
                        return False, "DataNodes returned a different file name.", False
                if old_total > 0 and old_downloaded > 0 and has_part:
                    if info["total_size"] != old_total:
                        return False, (
                            f"File size mismatch! Existing: {old_total} bytes, New link: {info['total_size']} bytes. "
                            "Update blocked to protect file integrity."
                        ), False
                    if not info["supports_range"]:
                        return False, "New link does not support resume (HTTP Range). Update blocked.", False
                    if old_filename and info["filename"] and not same_filename:
                        return False, (
                            f"Filename mismatch! Existing: '{old_filename}', New link: '{info['filename']}'. "
                            "Update blocked to prevent corrupting multi-part archives."
                        ), False

                    new_hash = info.get("server_hash")
                    if old_hash and new_hash and old_hash.get("algo") == new_hash.get("algo"):
                        if (old_hash.get("value") or "").lower() != (new_hash.get("value") or "").lower():
                            return False, (
                                f"Server {old_hash['algo'].upper()} digest mismatch! "
                                "The new link points to a different file. Update blocked."
                            ), False

                    diffs = []
                    if old_etag and info["etag"] and info["etag"] != old_etag:
                        diffs.append(f"ETag ({old_etag} != {info['etag']})")
                    if old_lm and info["last_modified"] and info["last_modified"] != old_lm:
                        diffs.append(f"Last-Modified ({old_lm} != {info['last_modified']})")
                    if diffs and not force:
                        return False, (
                            "Server " + " and ".join(diffs) + " changed. "
                            "The file on the server may be different."
                        ), True

                    # Check whether a strong content validator confirmed identity across the link change
                    hash_matched = bool(
                        old_hash and new_hash
                        and old_hash.get("algo") == new_hash.get("algo")
                        and (old_hash.get("value") or "").lower() == (new_hash.get("value") or "").lower()
                    )
                    strong_etag_matched = bool(
                        old_etag and info["etag"] and old_etag == info["etag"]
                        and not old_etag_weak and not info.get("etag_weak", False)
                    )
                    lm_matched = bool(old_lm and info["last_modified"] and old_lm == info["last_modified"])
                    if (ff_refresh or dn_refresh) and not (hash_matched or strong_etag_matched or lm_matched):
                        provider = "DataNodes" if dn_refresh else "FuckingFast"
                        return False, f"Could not verify the refreshed {provider} file. Partial download preserved.", False
                    if diffs or not (hash_matched or strong_etag_matched or lm_matched):
                        t["identity_unverified"] = True
                        ret_msg = "Link updated (size matches, but server gave no reliable ETag/hash/Last-Modified to confirm identical content)."
                    else:
                        t["identity_unverified"] = False

                    if info["etag"] and (not old_etag or force):
                        t["etag"] = info["etag"]
                        t["etag_weak"] = bool(info.get("etag_weak", False))
                    if info["last_modified"] and (not old_lm or force):
                        t["last_modified"] = info["last_modified"]
                    if info["server_hash"] and (not t.get("server_hash") or (force and info["server_hash"] != t.get("server_hash"))):
                        t["server_hash"] = info["server_hash"]
                        t["hash_verified"] = False
                else:
                    t["filename"] = info["filename"]
                    t["total_size"] = info["total_size"]
                    t["size_known"] = bool(info.get("size_known", info["total_size"] > 0))
                    t["supports_range"] = info["supports_range"]
                    t["etag"] = info["etag"]
                    t["etag_weak"] = bool(info.get("etag_weak", False))
                    t["last_modified"] = info["last_modified"]
                    t["server_hash"] = info["server_hash"]
                    t["verify_status"] = ""
                    t["verify_note"] = ""
                    t["verify_sig"] = ""
                    t["hash_verified"] = False
                    t["identity_unverified"] = False
                    t["move_failed"] = False
                    t["pending_dest_path"] = ""
                    t["moved_to_dest"] = False
                    t["segments"] = []
                    t["downloaded"] = 0
                    if has_part:
                        remove_stale_part = True

                if ff_refresh and t["url"] != t["ff_page"]:
                    t["ff_retries"] = t.get("ff_retries", 0) + 1
                if dn_refresh and t["url"] != t["dn_page"]:
                    t["dn_retries"] = t.get("dn_retries", 0) + 1
                t["url"] = new_url
                t.pop("size_hint", None)
                t.pop("waiting_space", None)
                if session:
                    t["gofile_browser"] = True
                    t["_gofile_session"] = session
                else:
                    t.pop("gofile_browser", None)
                    t.pop("_gofile_session", None)
                if req_headers:
                    t["req_headers"] = dict(req_headers)
                if source_page:
                    t["source_page"] = source_page
                t["error"] = ""
                if auto_resume or was_active:
                    t["status"] = "queued"
                snap_done = self._prepare_state_save_locked()
            if snap_done:
                self._flush_state_snapshot(snap_done)

            if remove_stale_part:
                with self._part_lock:
                    if os.path.exists(part_path):
                        try:
                            os.remove(part_path)
                        except Exception:
                            pass
            return True, ret_msg, False
        finally:
            with self.lock:
                self._updating_links.discard(tid)

    def get_script_path(self):
        with self.lock:
            return (self.settings.get("script_path") or "").strip()

    def set_script_path_if_ready(self, script_path):
        sp = (script_path or "").strip()
        if not sp:
            return
        snap = None
        with self.lock:
            self.settings["script_path"] = sp
            RESTART_TARGET[0] = sp
            self._script_exists = os.path.isfile(sp)
            if self.storage_ready:
                self._mark_dirty_locked()
                snap = self._prepare_state_save_locked()
        if snap:
            try:
                self._flush_state_snapshot(snap)
            except Exception:
                pass

    def update_settings(self, patch):
        with self.lock:
            ready = self.storage_ready
        if not ready:
            self._probe_and_init_storage()
        ok_st, err_st = check_storage_mounted(BASE_DIR)
        if not ok_st:
            raise RuntimeError(err_st or "USB storage is not mounted")

        has_usb_patch = "usb_path" in patch and isinstance(patch["usb_path"], str)
        has_dl_patch = "download_dir" in patch and isinstance(patch["download_dir"], str) and bool(patch["download_dir"].strip())

        def _apply_non_path_settings_locked():
            if "max_concurrent" in patch:
                self.settings["max_concurrent"] = clamp_int(patch["max_concurrent"], 1, 16, self.settings["max_concurrent"])
            if "default_connections" in patch:
                new_conns = clamp_int(patch["default_connections"], 1, 16, self.settings["default_connections"])
                self.settings["default_connections"] = new_conns
                for t in self.tasks:
                    if t["status"] in ("queued", "paused", "error") and not t.get("custom_conns"):
                        t["connections"] = new_conns
                        if t.get("segments") and t.get("supports_range"):
                            self._rebalance_segments_locked(t)
            if "speed_limit" in patch:
                lim = max(0, int(patch["speed_limit"]))
                self.settings["speed_limit"] = lim
                self.limiter.set_limit(lim)
            if "user_agent" in patch and isinstance(patch["user_agent"], str) and patch["user_agent"].strip():
                self.settings["user_agent"] = patch["user_agent"].strip()
            if "ignore_ssl" in patch:
                self.settings["ignore_ssl"] = bool(patch["ignore_ssl"])
            if "full_archive_verify" in patch:
                self.settings["full_archive_verify"] = bool(patch["full_archive_verify"])
            if "script_path" in patch and isinstance(patch["script_path"], str):
                sp = patch["script_path"].strip()
                if sp and not sp.lower().endswith(".py"):
                    raise ValueError("Script path must point to a .py file")
                if sp and not os.path.isfile(sp):
                    raise ValueError(f"Script file not found on disk: {sp}")
                self.settings["script_path"] = sp
                if sp:
                    RESTART_TARGET[0] = sp
                else:
                    RESTART_TARGET[0] = SCRIPT_PATH if os.path.isfile(SCRIPT_PATH) else DEFAULT_ROUTER_SCRIPT
                self._script_exists = os.path.isfile(RESTART_TARGET[0])

        with self.lock:
            cur_usb_setting = (self.settings.get("usb_path") or "").strip()
            cur_dl_setting = (self.settings.get("download_dir") or "").strip()
            if self.settings["archive_uuid"] and (
                    (has_usb_patch and patch["usb_path"].strip() != cur_usb_setting)
                    or (has_dl_patch and patch["download_dir"].strip() != cur_dl_setting)):
                raise ValueError("Turn off secondary archiving before changing the primary download folder.")

        storage_target = None
        if has_usb_patch:
            raw_usb = patch["usb_path"].strip()
            if raw_usb != cur_usb_setting:
                if raw_usb == "":
                    cur_mp = self._active_mountpoint or get_mount_info(BASE_DIR).get("mountpoint", "")
                    if not cur_mp:
                        raise RuntimeError("USB storage is not mounted")
                    t_base = os.path.join(os.path.normpath(cur_mp), "FastDL")
                    storage_target = (t_base, os.path.join(t_base, "Downloads"), "")
                else:
                    dl_ok, dl_err = check_storage_mounted(raw_usb)
                    if not dl_ok:
                        raise ValueError(dl_err)
                    t_base, t_dl = _resolve_custom_usb_path(raw_usb)
                    storage_target = (t_base, t_dl, raw_usb)
        elif has_dl_patch:
            raw_dl = patch["download_dir"].strip()
            if os.path.normcase(os.path.normpath(raw_dl)) != os.path.normcase(os.path.normpath(cur_dl_setting)):
                dl_ok, dl_err = check_storage_mounted(raw_dl)
                if not dl_ok:
                    raise ValueError(dl_err)
                t_base, t_dl = _resolve_custom_usb_path(raw_dl)
                storage_target = (t_base, t_dl, t_base)

        if storage_target is None:
            snap = None
            with self.lock:
                if not self.storage_ready:
                    raise RuntimeError(self.storage_error or "USB storage is not mounted")
                _apply_non_path_settings_locked()
                snap = self._prepare_state_save_locked()
            if snap:
                self._flush_state_snapshot(snap)
            return

        target_base, target_dl, new_usb_setting = storage_target
        with self._probe_lock:
            with self.lock:
                if not self.storage_ready:
                    raise RuntimeError(self.storage_error or "USB storage is not mounted")
                old_base = BASE_DIR
                old_inc = INCOMPLETE_DIR
                old_mp = self._active_mountpoint or get_mount_info(old_base).get("mountpoint", "")
                sid = self._active_storage_id
                base_changed = (os.path.normcase(os.path.normpath(target_base)) != os.path.normcase(os.path.normpath(old_base)))
                if base_changed and self.active_runs:
                    raise RuntimeError("Please pause active downloads/verifications before changing the USB storage folder.")
                tasks_to_move = [
                    (t["id"], t.get("part_path", ""))
                    for t in self.tasks
                    if t.get("status") != "completed" and t.get("part_path")
                ] if base_changed else []
                has_tasks_now = bool(self.tasks)

            target_info = get_mount_info(target_base)
            new_mp = os.path.normpath(target_info["mountpoint"]) if target_info.get("mountpoint") else ""
            if not new_mp:
                raise ValueError(f"USB storage is not mounted ({target_base})")

            new_inc = os.path.join(target_base, "incomplete")
            new_st = os.path.join(target_base, "state")
            same_drive = bool(old_mp and new_mp and os.path.normcase(os.path.normpath(old_mp)) == os.path.normcase(new_mp))

            if base_changed and not same_drive:
                target_sid = read_storage_id_from_base(target_base)
                target_tf = os.path.join(new_st, "tasks.json")
                if has_tasks_now and os.path.exists(target_tf) and target_sid and target_sid != sid:
                    raise RuntimeError("Target USB drive already contains another FastDL state; avoid mixing drives.")

            os.makedirs(target_dl, exist_ok=True)
            os.makedirs(new_inc, exist_ok=True)
            os.makedirs(new_st, exist_ok=True)

            moved_pairs = []
            try:
                for _, old_pp in tasks_to_move:
                    new_pp = os.path.join(new_inc, os.path.basename(old_pp))
                    if os.path.normcase(os.path.normpath(old_pp)) != os.path.normcase(os.path.normpath(new_pp)) and os.path.exists(old_pp):
                        safe_move_file(old_pp, new_pp)
                        moved_pairs.append((old_pp, new_pp))
            except Exception:
                for old_pp, new_pp in reversed(moved_pairs):
                    try:
                        if os.path.exists(new_pp) and not os.path.exists(old_pp):
                            safe_move_file(new_pp, old_pp)
                    except Exception:
                        pass
                raise

            snap = None
            with self.lock:
                if not sid:
                    sid = read_storage_id_from_base(target_base) or uuid.uuid4().hex
                elif base_changed and not same_drive and not has_tasks_now:
                    existing_sid = read_storage_id_from_base(target_base)
                    if existing_sid:
                        sid = existing_sid
                self._active_storage_id = sid
                if base_changed:
                    for t in self.tasks:
                        pp = t.get("part_path", "")
                        if t.get("status") != "completed" and pp:
                            t["part_path"] = os.path.join(new_inc, os.path.basename(pp))
                        t["storage_id"] = sid
                    _set_storage_paths(target_base)
                self._active_mountpoint = new_mp
                self._saved_mountpoint = new_mp
                if not same_drive:
                    self._active_fs_uuid = _get_fs_uuid_for_device(target_info.get("device", ""))
                self.settings["usb_path"] = new_usb_setting
                self.settings["download_dir"] = target_dl
                self.storage_error = ""
                self._last_disk_check = 0.0
                _apply_non_path_settings_locked()
                self._mark_dirty_locked()
                snap = self._prepare_state_save_locked()

            if base_changed:
                write_storage_id(new_st, sid)
            if snap:
                self._flush_state_snapshot(snap)
            if base_changed:
                self._loaded_state_file = STATE_FILE
            _write_base_redirect(new_mp, target_base)
            self._refresh_disk_cache()

    def _other_active_remaining_locked(self, exclude_tid):
        rem = 0
        for ot in self.tasks:
            if ot["id"] != exclude_tid and ot["status"] == "downloading":
                ts = ot.get("total_size", 0)
                if ts > 0:
                    dl = max(0, ot.get("downloaded", 0))
                    rem += max(0, ts - min(ts, dl))
        return rem

    def _other_active_remaining(self, exclude_tid):
        with self.lock:
            return self._other_active_remaining_locked(exclude_tid)

    def configure_archive(self, secondary_uuid, threshold):
        from fastdl_usb import UUID_PATTERN, configured_mounts
        if (not isinstance(secondary_uuid, str) or (secondary_uuid and not UUID_PATTERN.fullmatch(secondary_uuid))
                or type(threshold) is not int or not 1 <= threshold <= 128):
            raise ValueError("Invalid secondary drive or free-space threshold.")
        with self._probe_lock, self.lock:
            if self.archive_task:
                raise ValueError("Wait for the current archive move to finish.")
            if not self.storage_ready or self.usb_hold:
                raise ValueError("Mount the primary drive before changing archive settings.")
            primary_mount = self._active_mountpoint
            primary_uuid = self._active_fs_uuid
            config = {}
            if secondary_uuid:
                candidate = configured_mounts().get(secondary_uuid)
                if not primary_uuid or not candidate or candidate["target"] == primary_mount or secondary_uuid == primary_uuid:
                    raise ValueError("Choose a configured secondary drive different from the primary.")
                download_dir = self.settings.get("download_dir") or DEFAULT_DL_DIR
                if get_mount_info(download_dir)["mountpoint"] != primary_mount:
                    raise ValueError("The download folder must be on the primary drive.")
                config.update(primary_mount=primary_mount, primary_uuid=primary_uuid, secondary_mount=candidate["target"])
            config.update(secondary_uuid=secondary_uuid, threshold_gib=threshold,
                          paused=self.archive_config.get("paused", False),
                          priority=self.archive_config.get("priority", "low"))
            self._save_archive_config_locked(config)
            self.settings.update(archive_uuid=secondary_uuid, archive_threshold_gib=threshold)
            self.archive_check_at = 0.0
            self.archive_move_requested = False
            self.archive_status = ""
            self.archive_error = ""
            self.archive_skipped.clear()

    def _save_archive_config_locked(self, config):
        temp = self.archive_config_path + ".new"
        with open(temp, "w", encoding="utf-8") as file:
            json.dump(config, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, self.archive_config_path)
        fsync_dir(os.path.dirname(self.archive_config_path))
        self.archive_config = config

    def set_archive_paused(self, paused):
        if type(paused) is not bool:
            raise ValueError("Invalid archive pause state.")
        with self.archive_wake:
            if not self.settings["archive_uuid"]:
                raise ValueError("Configure a secondary USB drive first.")
            if paused != bool(self.archive_config.get("paused")):
                self._save_archive_config_locked({**self.archive_config, "paused": paused})
            self.archive_check_at = 0.0
            self.archive_wake.notify_all()

    def request_archive_move(self):
        with self.lock:
            if not self.settings["archive_uuid"]:
                raise ValueError("Configure a secondary USB drive first.")
            if self.usb_hold or not self.storage_ready:
                raise ValueError("Mount the primary USB drive before starting a move.")
            if self.archive_config.get("paused"):
                raise ValueError("Resume automatic moves before starting a move.")
            if self.archive_task:
                raise ValueError("A USB move is already in progress.")
            self.archive_move_requested = True
            self.archive_status = "Preparing USB move…"
            self.archive_check_at = 0.0

    def set_archive_priority(self, priority):
        if not isinstance(priority, str) or priority not in ARCHIVE_ACTIVE_RATES:
            raise ValueError("Invalid archive transfer priority.")
        with self.lock:
            if not self.settings["archive_uuid"]:
                raise ValueError("Configure a secondary USB drive first.")
            if priority != self.archive_config.get("priority", "low"):
                self._save_archive_config_locked({**self.archive_config, "priority": priority})

    def _wait_for_space_locked(self, task, message):
        capacity = self._cached_disk.get("total", 0)
        if capacity and is_space_error(message) and task.get("total_size", 0) + DISK_SAFETY_MARGIN > capacity:
            task["status"] = "error"
            task.pop("waiting_space", None)
            task["error"] = "This file is larger than the usable capacity of the primary USB drive."
            return
        if self.settings["archive_uuid"] and is_space_error(message):
            task["status"] = "paused"
            task["waiting_space"] = True
            self.archive_check_at = 0.0
        else:
            task["status"] = "error"
        task["error"] = message

    def _next_size_probe_locked(self):
        if self.size_probe_active or time.monotonic() < self.size_probe_at:
            return
        checked = self.size_probe_checked
        for task in reversed(self.tasks):
            url = task["url"]
            token = (task["id"], url)
            if (task["status"] not in ("queued", "paused") or task.get("size_known")
                    or task.get("size_hint") or token in checked or task.get("ff_page") or task.get("dn_page")
                    or task.get("gofile_browser") or task.get("req_headers") or urllib.parse.urlsplit(url).query):
                continue
            self.size_probe_active = True
            checked.add(token)
            threading.Thread(target=self._probe_task_size, args=(token, self.settings["user_agent"],
                              self.settings["ignore_ssl"]), daemon=True).start()
            return

    def _probe_task_size(self, token, agent, ignore_ssl):
        tid, url = token
        try:
            size = probe_size_hint(url, agent, ignore_ssl)
        except (OSError, ValueError, http.client.HTTPException):
            size = None
        finally:
            with self.lock:
                self.size_probe_active = False
                self.size_probe_at = time.monotonic() + 0.65
        if size:
            with self.lock:
                _, task = self._find_task_locked(tid)
                if task and task["url"] == url and not task.get("size_known"):
                    task["size_hint"] = size
                    self._mark_dirty_locked()

    def _archive_tick(self, now):
        with self.lock:
            if self.usb_hold or not self.storage_ready or now < self.archive_check_at:
                return
            active_archive = bool(self.archive_task)
            if not self.settings["archive_uuid"] and not any(t.get("waiting_space") or t.get("archive_source") for t in self.tasks):
                return
            self.archive_check_at = now + 5.0
            config = dict(self.archive_config)
            waiting = [dict(t) for t in self.tasks if t.get("waiting_space") and t["id"] not in self.active_runs]
            remaining = self._other_active_remaining_locked(None)
            dl_dir = self.settings.get("download_dir") or DEFAULT_DL_DIR
            primary = self._active_mountpoint
            free = self._cached_disk.get("free", 0)
            cleanup = None if active_archive else next((dict(t) for t in self.tasks if t.get("archive_source")), None)
        if cleanup:
            self._cleanup_archived_source(cleanup)
        for task in waiting:
            size = task.get("total_size") or task.get("size_hint") or 0
            if not size and free - remaining < 256 * 1024**2:
                continue
            available, _ = check_disk_space(size + remaining, task["part_path"], dl_dir)
            if available:
                with self.lock:
                    _, current = self._find_task_locked(task["id"])
                    if current and current.get("waiting_space"):
                        current.pop("waiting_space", None)
                        current["status"] = "queued"
                        current["error"] = ""
                        self._mark_dirty_locked()
                break
        with self.archive_wake:
            needs_space = any(t.get("waiting_space") for t in self.tasks)
            if self.archive_task:
                if needs_space and not self.archive_for_space:
                    self.archive_for_space = True
                    self.archive_wake.notify_all()
                return
            if active_archive or self.archive_config != config or not config.get("secondary_uuid"):
                return
            if config.get("paused") and not needs_space:
                self.archive_status = ""
                return
            manual_move = self.archive_move_requested
            threshold_gib = config["threshold_gib"]
            threshold = threshold_gib * 1024**3
            reached_target = manual_move and free >= threshold
            if reached_target:
                self.archive_move_requested = manual_move = False
                self.archive_status = f"Primary USB reached the {threshold_gib} GiB free-space target."
            if not manual_move and not needs_space:
                active_downloads = any(t["status"] in ("queued", "downloading", "verifying") for t in self.tasks)
                if not active_downloads:
                    return
                if free - remaining > threshold:
                    if not reached_target:
                        self.archive_status = ""
                    return
        target = config["secondary_mount"]
        volume = get_mount_info(target)
        if (target == primary or volume["mountpoint"] != target
                or _get_fs_uuid_for_device(volume["device"]) != config["secondary_uuid"]):
            with self.lock:
                self.archive_status = "Waiting for the configured secondary USB drive."
                self.archive_move_requested = False
            return
        secondary_free = get_disk_info(target)["free"]
        with self.lock:
            if self.archive_task or self.usb_hold or self.archive_config != config:
                return
            needs_space = any(t.get("waiting_space") for t in self.tasks)
            if config.get("paused") and not needs_space:
                return
            if manual_move and not self.archive_move_requested and not needs_space:
                return
            # Only completed downloads that still belong to the primary drive can move.
            eligible = [t for t in self.tasks if t["status"] == "completed" and not t.get("archive_uuid")
                        and not t.get("verify_status") in ("corrupt", "fail")
                        and t["id"] not in self.active_runs and t.get("total_size", 0) > 0
                        and t.get("dest_path") and t["dest_path"].startswith(primary.rstrip("/") + "/")]
            candidates = []
            for entry in eligible:
                try:
                    info = os.stat(entry["dest_path"], follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_size == entry["total_size"]:
                    candidates.append((entry.get("completed_at") or info.st_mtime, entry))
            fits = [(completed, entry) for completed, entry in candidates
                    if entry["total_size"] + DISK_SAFETY_MARGIN <= secondary_free]
            if not fits:
                self.archive_move_requested = False
                self.archive_status = ("Secondary USB has no space for a completed file." if candidates else
                                       "Waiting for an eligible completed file to move.")
                return
            _, chosen = min(fits, key=lambda pair: (pair[0], pair[1].get("created_at", 0)))
            if now < self.archive_skipped.get(chosen["id"], 0):
                self.archive_status = "Waiting to retry the oldest completed file."
                return
            self.archive_task = chosen["id"]
            self.archive_for_space = needs_space
            self.archive_progress = {"filename": chosen["filename"], "copied": 0, "total": chosen["total_size"],
                                     "phase": "copying", "speed": 0}
            self.archive_status = "Moving " + chosen["filename"] + " to secondary USB…"
            threading.Thread(target=self._archive_completed, args=(dict(chosen), config, primary), daemon=True).start()

    def _wait_archive_copy_locked(self, tid):
        waited = False
        while not self.shutting_down and self.archive_config.get("paused") and not self.archive_for_space:
            self.archive_progress.update(phase="paused", speed=0)
            waited = True
            self.archive_wake.wait()
        if self.shutting_down:
            raise InterruptedError("FastDL is shutting down. The original file is safe on primary USB.")
        _, current = self._find_task_locked(tid)
        if not current or current["status"] != "completed":
            raise InterruptedError("The completed download record changed during copying.")
        self.archive_progress["phase"] = "copying"
        return waited

    def _archive_completed(self, task, config, primary):
        source = task["dest_path"]
        target = config["secondary_mount"]
        tid = task["id"]
        staging = dest_key = None
        try:
            if os.path.realpath(source) != source or get_mount_info(source)["mountpoint"] != primary:
                raise OSError("Completed file no longer belongs to primary USB.")
            flags = os.O_DIRECTORY | os.O_NOFOLLOW
            with contextlib.ExitStack() as stack:
                root_fd = os.open(target, flags)
                stack.callback(os.close, root_fd)
                target_device = os.fstat(root_fd).st_dev
                mount = get_mount_info(target)
                if mount["mountpoint"] != target or _get_fs_uuid_for_device(mount["device"]) != config["secondary_uuid"]:
                    raise OSError("The secondary drive changed.")
                try:
                    os.mkdir("FastDL-Archive", dir_fd=root_fd)
                    os.fsync(root_fd)
                except FileExistsError:
                    pass
                folder = os.path.join(target, "FastDL-Archive")
                folder_fd = os.open("FastDL-Archive", flags, dir_fd=root_fd)
                stack.callback(os.close, folder_fd)
                if os.fstat(folder_fd).st_dev != target_device:
                    raise OSError("The archive folder is on a different drive.")
                if game_folder := task.get("game_folder"):
                    child = child_download_folder(folder, game_folder)
                    os.fsync(folder_fd)
                    folder_fd = os.open(game_folder, flags, dir_fd=folder_fd)
                    stack.callback(os.close, folder_fd)
                    if os.fstat(folder_fd).st_dev != target_device:
                        raise OSError("The game folder is on a different drive.")
                    folder = child
                source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
                src = stack.enter_context(os.fdopen(source_fd, "rb"))
                original = os.fstat(source_fd)
                if not stat.S_ISREG(original.st_mode) or original.st_size != task["total_size"] or original.st_dev == target_device:
                    raise OSError("Completed file changed before copying.")
                disk = os.fstatvfs(folder_fd)
                if disk.f_frsize * disk.f_bavail < original.st_size + DISK_SAFETY_MARGIN:
                    raise OSError("Not enough space on secondary USB.")
                dest, dest_key = reserve_unique_dest_path(folder, os.path.basename(source))
                staging = ".fastdl-archive-" + uuid.uuid4().hex
                output = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder_fd)
                stack.callback(unlink_at, folder_fd, staging)
                with os.fdopen(output, "wb") as dst:
                    deadline = time.monotonic()
                    speed_at = deadline
                    speed_bytes = 0
                    copied = 0
                    while chunk := src.read(262144):
                        with self.lock:
                            if self._wait_archive_copy_locked(tid):
                                deadline = speed_at = time.monotonic()
                                speed_bytes = copied
                            rate = ARCHIVE_ACTIVE_RATES.get(self.archive_config.get("priority"), ARCHIVE_ACTIVE_RATES["low"])
                            if rate:
                                downloads = [t for t in self.tasks if t["status"] == "downloading"]
                                buffered = sum(max(0, t.get("_received", 0) - t["downloaded"]) for t in downloads)
                                if not downloads:
                                    rate = 0
                                elif buffered >= BUFFERED_WRITE_BYTES // 2:
                                    rate //= 2
                        if rate:
                            deadline = max(deadline, time.monotonic()) + len(chunk) / rate
                            time.sleep(max(0, deadline - time.monotonic()))
                        else:
                            deadline = time.monotonic()
                        dst.write(chunk)
                        copied += len(chunk)
                        now = time.monotonic()
                        elapsed = now - speed_at
                        if elapsed >= 1 or copied - self.archive_progress["copied"] >= 1024**2:
                            with self.lock:
                                self.archive_progress["copied"] = copied
                                if elapsed >= 1:
                                    self.archive_progress["speed"] = int((copied - speed_bytes) / elapsed)
                                    speed_at, speed_bytes = now, copied
                    with self.lock:
                        self._wait_archive_copy_locked(tid)
                        self.archive_progress.update(copied=copied, phase="finalizing", speed=0)
                    dst.flush()
                    os.fsync(dst.fileno())
                stamp = file_identity(original)
                if copied != original.st_size or file_identity(os.stat(source, follow_symlinks=False)) != stamp:
                    raise OSError("Completed file changed during archive copy.")
                with self._part_lock, self.lock:
                    _, current = self._find_task_locked(tid)
                    if not current or current["status"] != "completed" or current["dest_path"] != source:
                        raise InterruptedError("The completed download record changed before publishing the archive.")
                    os.link(staging, os.path.basename(dest), src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
                    unlink_at(folder_fd, staging)
                    os.fsync(folder_fd)
                    published = os.stat(os.path.basename(dest), dir_fd=folder_fd, follow_symlinks=False)
                    current["dest_path"] = dest
                    current["archive_uuid"] = config["secondary_uuid"]
                    current["archive_sync_version"] = (
                        f"{current.get('storage_id') or self._active_storage_id}:{original.st_ino}:{original.st_ctime_ns}:{original.st_size}"
                    )
                    current["archive_file_stamp"] = file_identity(published)
                    current["archive_source"] = {"path": source, "stamp": stamp, "destination_stamp": current["archive_file_stamp"]}
                    current["verify_sig"] = ""
                    self._mark_dirty_locked()
                self._cleanup_archived_source(dict(current))
        except (OSError, ValueError, RuntimeError) as error:
            with self.lock:
                self.archive_status = "Archive move interrupted."
                self.archive_error = f"{task['filename']}: {error}"
                self.archive_skipped[tid] = time.monotonic() + 60
        finally:
            if dest_key is not None:
                release_dest_path(dest_key)
            try:
                self._refresh_disk_cache()
            finally:
                with self.lock:
                    self.archive_task = None
                    self.archive_progress = None
                    self.archive_for_space = False
                    if self.archive_move_requested:
                        self.archive_check_at = 0.0

    def _cleanup_archived_source(self, task):
        record = task["archive_source"]
        source, dest = record["path"], task["dest_path"]
        try:
            mount = get_mount_info(dest)
            if _get_fs_uuid_for_device(mount["device"]) != task["archive_uuid"]:
                return
            destination = os.stat(dest, follow_symlinks=False)
            if not stat.S_ISREG(destination.st_mode) or file_identity(destination) != record["destination_stamp"]:
                return
            with self.lock:
                _, current = self._find_task_locked(task["id"])
                if not current or current.get("archive_source") != record:
                    return
                snapshot = self._prepare_state_save_locked()
            self._flush_state_snapshot(snapshot)
            with self._part_lock, self.lock:
                _, current = self._find_task_locked(task["id"])
                if not current or current.get("archive_source") != record or current["dest_path"] != dest:
                    return
                if get_mount_info(source)["mountpoint"] != self._active_mountpoint or os.path.realpath(source) != source:
                    return
                if file_identity(os.stat(dest, follow_symlinks=False)) != record["destination_stamp"]:
                    return
                if os.path.exists(source) and file_identity(os.stat(source, follow_symlinks=False)) == record["stamp"]:
                    os.unlink(source)
                    fsync_dir(os.path.dirname(source))
                current.pop("archive_source", None)
                self.archive_skipped.pop(task["id"], None)
                self.archive_error = ""
                self._mark_dirty_locked()
                self.archive_status = "Moved " + current["filename"] + " to secondary USB."
        except (OSError, ValueError):
            return

    def dismiss_state_warning(self):
        with self.lock:
            self.state_warning = ""

    def get_snapshot(self):
        with self.lock:
            speeds = {
                t["id"]: t.get("speed", 0) if t["status"] == "downloading" else 0
                for t in self.tasks
            }
            rate = sum(speeds.values())
            limit = self.settings["speed_limit"]
            if limit and rate > limit:
                # A chunk can cross the averaging boundary. Keep the displayed task
                # rates and their aggregate within the configured display ceiling.
                speeds = {tid: speed * limit // rate for tid, speed in speeds.items()}
            ff_progress = fuckingfast.preparation_state(self.tasks) if fuckingfast else None
            dn_progress = datanodes.preparation_state(self.tasks) if datanodes else None
            return {
                "settings": dict(self.settings),
                "archive_status": self.archive_status,
                "archive_error": self.archive_error,
                "archive_progress": dict(self.archive_progress) if self.archive_progress else None,
                "archive_paused": bool(self.archive_config.get("paused")),
                "archive_for_space": self.archive_for_space,
                "archive_move_requested": self.archive_move_requested,
                "archive_priority": self.archive_config.get("priority", "low"),
                "primary_mount": self._active_mountpoint,
                "service_instance_id": SERVICE_INSTANCE_ID,
                "base_dir": BASE_DIR,
                "active_script_path": RESTART_TARGET[0],
                "script_exists": self._script_exists,
                "storage_ready": self.storage_ready,
                "storage_error": self.storage_error,
                "storage_mismatch": self.storage_mismatch,
                "state_warning": self.state_warning,
                "disk": dict(self._cached_disk),
                "secondary_disk": self._cached_secondary_disk,
                "total_speed": sum(speeds.values()),
                **({"ff_progress": ff_progress,
                    "ff_pending": bool(ff_progress and ff_progress["pending"])} if fuckingfast else {}),
                **({"dn_progress": dn_progress,
                    "dn_pending": bool(dn_progress and dn_progress["pending"])} if datanodes else {}),
                "tasks": [
                    {
                        "id": t["id"],
                        "url": t["url"],
                        **({"source_page": t["source_page"]} if t.get("source_page") else {}),
                        "filename": t["filename"],
                        "total_size": t["total_size"],
                        "size_known": t.get("size_known", t["total_size"] > 0),
                        "size_hint": t.get("size_hint"),
                        "waiting_space": bool(t.get("waiting_space")),
                        "archived": bool(t.get("archive_uuid")),
                        "downloaded": t["downloaded"],
                        "received": (max(t["downloaded"], t.get("_received", 0))
                                     if t["status"] == "downloading" else t["downloaded"]),
                        "supports_range": t["supports_range"],
                        "connections": t["connections"],
                        "status": t["status"],
                        "error": t["error"],
                        "speed": speeds[t["id"]],
                        "active_conns": t.get("active_conns", 0),
                        "dest_path": t.get("dest_path", ""),
                        "etag": t.get("etag", ""),
                        "verify_status": t.get("verify_status", ""),
                        "verify_note": t.get("verify_note", ""),
                        "move_failed": bool(t.get("move_failed", False)),
                    }
                    for t in self.tasks
                    if not t.get("hidden_completed")
                ],
            }

    def verify_task(self, tid):
        """Manually run/re-run integrity verification on a completed or errored task (low priority, cancelable)."""
        finish_wait_run = None
        with self.lock:
            if self.archive_task == tid:
                return False, "Wait for the archive move to finish."
            _, t = self._find_task_locked(tid)
            if not t:
                return False, "Task not found"
            run = self.active_runs.get(tid)
            if run is not None:
                th_old = run.get("thread")
                if th_old and not th_old.is_alive():
                    self.active_runs.pop(tid, None)
                elif t["status"] in ("completed", "error"):
                    finish_wait_run = run
                else:
                    return False, "Task is already running or verifying"
        if finish_wait_run is not None:
            th_old = finish_wait_run.get("thread")
            if th_old and th_old.is_alive():
                th_old.join(timeout=3.0)
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t:
                return False, "Task not found"
            run = self.active_runs.get(tid)
            if run is not None:
                th_old = run.get("thread")
                if th_old and not th_old.is_alive():
                    self.active_runs.pop(tid, None)
                else:
                    return False, "Task is already running or verifying"
            if t["status"] not in ("completed", "error"):
                return False, f"Cannot verify task in state '{t['status']}'"
            target_path = t.get("dest_path") if t["status"] == "completed" else t.get("part_path")
            if not target_path:
                return False, "File path not available"
            prev_status = t["status"]
            t["_verify_prev_status"] = prev_status
            t["status"] = "verifying"
            t["error"] = ""
            stop_ev = threading.Event()
            run_info = {"thread": None, "stop": stop_ev, "conn_lock": threading.Lock(), "conns": set()}
            th = threading.Thread(
                target=self._run_manual_verify,
                args=(tid, prev_status, target_path, stop_ev, run_info),
                daemon=True,
            )
            run_info["thread"] = th
            self.active_runs[tid] = run_info
            th.start()
        return True, "Verification started"

    def _run_manual_verify(self, tid, prev_status, target_path, stop_ev, run_info=None):
        try:
            with self.lock:
                _, t = self._find_task_locked(tid)
                if not t or stop_ev.is_set() or self.shutting_down:
                    return
                fname = t["filename"]
                total_size = t["total_size"]
                size_known = bool(t.get("size_known", total_size > 0))
                server_hash = dict(t["server_hash"]) if isinstance(t.get("server_hash"), dict) else None
                full_arch = True
                game_folder = t.get("game_folder", "")
                dl_dir = os.path.dirname(target_path) if prev_status == "completed" else self.settings.get("download_dir") or DEFAULT_DL_DIR
                segments = [] if prev_status == "completed" else [dict(s) for s in t.get("segments", [])]
                identity_unverified = bool(t.get("identity_unverified", False))

            if not os.path.exists(target_path):
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if t:
                        t["status"] = prev_status
                        t["verify_status"] = "unverified"
                        t["verify_note"] = "File missing on disk"
                return

            mp = parse_multipart_name(fname)
            mp_fam = self._find_multipart_family(fname, dl_dir, game_folder) if prev_status == "completed" else None
            if prev_status == "completed" and (mp_fam or fname.lower().endswith((".zip", ".rar", ".7z"))):
                # Check if part of a multi-part set in dl_dir or verify completed single file against expected total_size
                v_st, v_note = self._verify_completed_or_multipart(tid, target_path, fname, dl_dir, full_arch, stop_ev)
            else:
                ok, v_st, v_note = lightweight_verify_file(
                    target_path, fname, total_size,
                    segments, server_hash,
                    skip_hash=False, size_known=size_known,
                    stop_ev=stop_ev, abort_check=lambda: self.shutting_down,
                    full_archive_verify=full_arch,
                    mp_info=mp,
                    identity_unverified=identity_unverified,
                    verify_segments=(prev_status != "completed"),
                    force_archive_check=True,
                )
                if not ok and v_st == "fail":
                    v_st = "corrupt"

            snap = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["verify_status"] = v_st
                    t["verify_note"] = v_note
                    if v_st == "corrupt" and prev_status != "completed":
                        t["status"] = "error"
                        t["error"] = f"{v_note} (file preserved at {target_path})"
                    else:
                        t["status"] = prev_status
                    self._mark_dirty_locked()
                    snap = self._prepare_state_save_locked()
            if snap:
                try:
                    self._flush_state_snapshot(snap)
                except Exception:
                    pass
        except InterruptedError:
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t and (t["status"] == "verifying" or prev_status == "completed"):
                    t["status"] = prev_status
        except Exception as e:
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["status"] = prev_status
                    t["verify_status"] = "unverified"
                    t["verify_note"] = f"Verification error: {e}"
        finally:
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t.pop("_verify_prev_status", None)
                if run_info is not None and self.active_runs.get(tid) is run_info:
                    self.active_runs.pop(tid, None)

    def _find_multipart_family(self, fname, dl_dir, game_folder=""):
        mp = parse_multipart_name(fname)
        if mp:
            return mp
        low = (fname or "").lower()
        base = None
        kind = None
        if low.endswith(".zip"):
            base = low[:-4]
            kind = "zip_split"
        elif low.endswith(".rar"):
            base = low[:-4]
            kind = "rar_old"
        else:
            return None
        target_fam = (kind, base)
        with self.lock:
            for ot in self.tasks:
                if ot.get("game_folder", "") != game_folder:
                    continue
                omp = parse_multipart_name(ot.get("filename", ""))
                if omp and omp["family"] == target_fam:
                    return {"family": target_fam, "part_num": 0, "is_first": True, "is_slice": False, "kind": kind.split("_")[0]}
        if dl_dir and os.path.isdir(dl_dir):
            try:
                for entry in os.listdir(dl_dir):
                    omp = parse_multipart_name(entry)
                    if omp and omp["family"] == target_fam:
                        return {"family": target_fam, "part_num": 0, "is_first": True, "is_slice": False, "kind": kind.split("_")[0]}
            except Exception:
                pass
        return None

    def _verify_completed_or_multipart(self, tid, dest_path, fname, dl_dir, full_arch, stop_ev, part_result=None):
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t:
                return "unverified", "Task no longer exists"
            expected_total = t.get("total_size", 0)
            sh = t.get("server_hash")
            sk = bool(t.get("size_known", expected_total > 0))
            iu = bool(t.get("identity_unverified"))
            hash_sig = t.get("verify_sig", "") if t.get("hash_verified") else ""
            game_folder = t.get("game_folder", "")

        mp = self._find_multipart_family(fname, dl_dir, game_folder)
        if part_result is None:
            ok_part, st_part, note_part = lightweight_verify_file(
                dest_path, fname, expected_total, [], sh, size_known=sk,
                stop_ev=stop_ev, abort_check=lambda: self.shutting_down,
                full_archive_verify=full_arch, mp_info=mp, identity_unverified=iu,
                verify_segments=False, force_archive_check=True,
            )
        else:
            ok_part = True
            st_part, note_part = part_result
        if not ok_part or not mp:
            return st_part, note_part

        fam = mp["family"]
        with self.lock:
            siblings = {}
            for ot in self.tasks:
                if (ot["id"] == tid or ot.get("game_folder", "") != game_folder
                        or not _multipart_member(ot.get("filename", ""), fam)):
                    continue
                status = ot.get("_verify_prev_status", ot["status"])
                if status != "completed":
                    return "unverified", f"{note_part} | Waiting for remaining archive volumes"
                siblings[ot["id"]] = (
                    ot.get("dest_path", ""), ot.get("total_size", 0),
                    ot.get("server_hash"), ot.get("verify_sig", "") if ot.get("hash_verified") else "",
                )

        parts = {}
        try:
            with os.scandir(dl_dir) as entries:
                for entry in entries:
                    member = _multipart_member(entry.name, fam)
                    if not member or not entry.is_file():
                        continue
                    num = member["part_num"]
                    if num in parts:
                        return "unverified", f"{note_part} | Duplicate archive volume number {num}"
                    parts[num] = (entry.path, entry.name, member, entry.stat().st_size)
        except OSError as e:
            return "unverified", f"{note_part} | Cannot list archive volumes: {e}"

        def finish(status, message, digests=None):
            digests = digests or {}
            def with_digest(path):
                digest = digests.get(os.path.normcase(os.path.abspath(path)))
                return f"Server {digest['algo'].upper()} digest matched | {message}" if digest else message

            with self.lock:
                for ot in self.tasks:
                    sibling = siblings.get(ot["id"])
                    if not sibling or ot["status"] != "completed" or ot.get("dest_path") != sibling[0]:
                        continue
                    ot["verify_status"] = status
                    ot["verify_note"] = with_digest(sibling[0])
                    self._mark_dirty_locked()
            return status, with_digest(dest_path)

        for _, name, _, size in parts.values():
            if size == 0:
                return finish("corrupt", f"Empty archive volume: {name} (0 bytes)")

        first_num = 0 if fam[0] in ("zip_split", "rar_old") else 1
        for expected, found in enumerate(sorted(parts), start=first_num):
            if expected != found:
                return "unverified", f"{note_part} | Missing archive volume {expected}"
        if len(parts) < 2:
            return "unverified", f"{note_part} | Waiting for remaining archive volumes"

        entry_path, entry_name, entry_info, entry_size = parts[first_num]
        paths = {os.path.normcase(os.path.abspath(part[0])): part for part in parts.values()}
        current_path = os.path.normcase(os.path.abspath(dest_path))
        if current_path not in paths:
            return "unverified", f"{note_part} | Saved file name does not match the archive set"
        digests = {}
        if _valid_server_hash(sh):
            if part_result is None:
                digests[current_path] = sh
            elif hash_sig:
                try:
                    if hash_sig == _server_hash_signature(dest_path, sh):
                        digests[current_path] = sh
                except OSError:
                    pass
        for path, expected_size, digest, signature in siblings.values():
            key = os.path.normcase(os.path.abspath(path))
            if key not in paths:
                return "unverified", f"{note_part} | A saved archive volume is missing or was renamed"
            if expected_size > 0 and paths[key][3] != expected_size:
                return finish("corrupt", f"Archive volume size changed: {paths[key][1]}", digests)
            if signature:
                try:
                    if signature == _server_hash_signature(path, digest):
                        digests[key] = digest
                except OSError:
                    pass

        for num, (path, name, info, _) in parts.items():
            if stop_ev.is_set() or self.shutting_down:
                raise InterruptedError("Verification cancelled")
            if num != first_num and os.path.normcase(os.path.abspath(path)) != current_path:
                status, note = verify_archive_file(path, name, mp_info=info)
                if status == "corrupt":
                    return finish("corrupt", f"{name}: {note}", digests)

        extra_bytes = sum(part[3] for part in parts.values()) - entry_size
        all_digests_match = len(digests) == len(parts)
        run_full = full_arch and (part_result is None or not all_digests_match)
        status, note = verify_archive_file(
            entry_path, entry_name, full_content=run_full, mp_info=entry_info,
            stop_ev=stop_ev, abort_check=lambda: self.shutting_down, extra_bytes=extra_bytes,
        )
        message = f"Multi-part ({len(parts)} parts): {note}"
        if all_digests_match and not run_full:
            message += " | All volumes matched their server digests"
        return finish(status, message, digests)

    def _coordinator_loop(self):
        last_save = time.monotonic()
        while not self.shutting_down:
            try:
                with self.lock:
                    usb_held = bool(self.usb_hold)
                if usb_held:
                    time.sleep(0.5)
                    continue
                wait_longer = False
                idle_sleep = False
                to_abort = []
                to_flush = None
                with self.lock:
                    done_ids = [tid for tid, r in self.active_runs.items() if not r["thread"].is_alive()]
                    for tid in done_ids:
                        self.active_runs.pop(tid, None)
                        self._deleted_part_ids.discard(tid)
                        self._last_disk_check = 0.0
                    cur_base = BASE_DIR
                    cur_ready = self.storage_ready
                    cur_mismatch = self.storage_mismatch
                    cur_sid = self._active_storage_id
                    last_dc = self._last_disk_check
                    has_active = bool(self.active_runs) or any(t["status"] in ("queued", "downloading", "verifying") for t in self.tasks)

                ok_base, err_base = check_storage_mounted(cur_base)
                if ok_base and cur_sid:
                    disk_sid = read_storage_id_from_base(cur_base)
                    if disk_sid and disk_sid != cur_sid:
                        ok_base = False
                        err_base = "USB storage identity changed; stopping active tasks to protect data"
                if not ok_base:
                    with self.lock:
                        if self.storage_ready:
                            self.storage_ready = False
                        self.storage_error = err_base
                        to_abort = list(self.active_runs.values())
                        has_runs = bool(self.active_runs)
                    for r in to_abort:
                        self._abort_run(r)
                    if not has_runs:
                        ok_init, _ = self._probe_and_init_storage()
                        if not ok_init:
                            wait_longer = True
                    else:
                        wait_longer = True
                elif not cur_ready and not cur_mismatch:
                    ok_init, _ = self._probe_and_init_storage()
                    if not ok_init:
                        wait_longer = True

                now = time.monotonic()
                if now - last_dc >= (2.0 if has_active else 5.0):
                    self._refresh_disk_cache()

                if not wait_longer:
                    with self.lock:
                        if self.storage_ready and not self.storage_error and not self.usb_hold:
                            active_count = len(self.active_runs)
                            max_conc = self.settings["max_concurrent"]
                            if active_count < max_conc:
                                active_batches = {t["ff_batch"] for t in self.tasks
                                                  if t.get("ff_staged") and t["id"] in self.active_runs}
                                for t in self.tasks:
                                    if active_count >= max_conc:
                                        break
                                    if (
                                        t["status"] == "queued"
                                        and t["id"] not in self.active_runs
                                        and t["id"] not in self._updating_links
                                        and not (fuckingfast and fuckingfast.needs_link(t))
                                        and not (datanodes and datanodes.needs_link(t))
                                        and not (t.get("ff_staged") and t["ff_batch"] in active_batches)
                                    ):
                                        if not t.get("custom_conns"):
                                            t["connections"] = self.settings["default_connections"]
                                        t.pop("_received", None)
                                        stop_ev = threading.Event()
                                        run_info = {
                                            "thread": None,
                                            "stop": stop_ev,
                                            "conn_lock": threading.Lock(),
                                            "conns": set(),
                                        }
                                        t["status"] = "downloading"
                                        t["error"] = ""
                                        th = threading.Thread(
                                            target=self._run_task,
                                            args=(t["id"], stop_ev, run_info),
                                            daemon=True,
                                        )
                                        run_info["thread"] = th
                                        self.active_runs[t["id"]] = run_info
                                        if t.get("ff_staged"):
                                            active_batches.add(t["ff_batch"])
                                        th.start()
                                        active_count += 1
                                        self._mark_dirty_locked()
                                        has_active = True
                        self._next_size_probe_locked()
                        if self._dirty and (time.monotonic() - last_save >= 3.0):
                            to_flush = self._prepare_state_save_locked()
                        idle_sleep = not has_active and not self._dirty

                if to_flush:
                    self._flush_state_snapshot(to_flush)
                    last_save = time.monotonic()
                if not wait_longer:
                    self._archive_tick(now)

                time.sleep(1.0 if (wait_longer or idle_sleep) else 0.35)
            except Exception:
                time.sleep(0.5)

    def shutdown(self):
        with self.lock:
            self.shutting_down = True
            self.archive_wake.notify_all()
            runs = list(self.active_runs.values())
        for r in runs:
            self._abort_run(r)
        for r in runs:
            if r["thread"] and r["thread"].is_alive():
                r["thread"].join(timeout=10)
        snap = None
        with self.lock:
            for t in self.tasks:
                if t["status"] in ("downloading", "verifying"):
                    t["status"] = "queued"
                t["speed"] = 0
                t["active_conns"] = 0
            if self.storage_ready:
                snap = self._prepare_state_save_locked()
        if snap:
            try:
                self._flush_state_snapshot(snap)
            except Exception:
                pass

    def _init_segments_locked(self, t, info):
        t["filename"] = info["filename"]
        t["total_size"] = info["total_size"]
        t["size_known"] = bool(info.get("size_known", info["total_size"] > 0))
        t["supports_range"] = info["supports_range"]
        t["etag"] = info.get("etag", "")
        t["etag_weak"] = bool(info.get("etag_weak", False))
        t["last_modified"] = info.get("last_modified", "")
        t["server_hash"] = info.get("server_hash")
        t["verify_status"] = ""
        t["verify_note"] = ""
        t["verify_sig"] = ""
        t["identity_unverified"] = False
        t["pending_dest_path"] = ""
        t["moved_to_dest"] = False
        total = info["total_size"]
        if not info["supports_range"] or total <= 0:
            t["segments"] = [{"start": 0, "end": max(0, total - 1), "cur": 0, "flushed": 0}]
            t["downloaded"] = 0
            return
        conns = t["connections"]
        max_by_size = max(1, total // MIN_SPLIT_SIZE)
        n = min(conns, max_by_size)
        chunk = total // n
        segs = []
        pos = 0
        for i in range(n):
            end = (total - 1) if (i == n - 1) else (pos + chunk - 1)
            segs.append({"start": pos, "end": end, "cur": pos, "flushed": pos})
            pos = end + 1
        t["segments"] = segs
        t["downloaded"] = 0

    def _validate_and_clamp_segments_locked(self, t, actual_part_size):
        segs = t.get("segments") or []
        total = t.get("total_size", 0)
        if total <= 0 or not segs:
            return False
        ordered = sorted(segs, key=lambda s: s["start"])
        pos = 0
        for s in ordered:
            if s.get("start") != pos:
                return False
            end = s.get("end", -1)
            if end < pos or end >= total:
                return False
            cur = s.get("cur", pos)
            if cur < pos or cur > end + 1:
                return False
            if actual_part_size is not None and cur > pos and actual_part_size < cur:
                cur = max(pos, actual_part_size)
                s["cur"] = cur
            s["flushed"] = min(s.get("flushed", pos), s["cur"])
            pos = end + 1
        if pos != total:
            return False
        t["segments"] = ordered
        t["downloaded"] = sum(max(0, s["cur"] - s["start"]) for s in ordered)
        return True

    def _run_task(self, tid, stop_ev, run_info=None):
        fd = None
        disk_writer = None
        session = None
        if run_info is None:
            run_info = {"stop": stop_ev, "conn_lock": threading.Lock(), "conns": set()}
        try:
            with self.lock:
                _, t = self._find_task_locked(tid)
                if not t or tid in self._deleted_part_ids or stop_ev.is_set() or t["status"] != "downloading":
                    return
                t["_sync_failed"] = False
                url = t["url"]
                ff_expected_name = t["filename"] if t.get("ff_page") else None
                fk_page = t.get("fk_page", "")
                dn_referer = "https://datanodes.to/" if t.get("dn_page") else None
                download_referer = "https://filekeeper.net/" if fk_page else dn_referer
                part_path = t["part_path"]
                dl_dir = self.settings["download_dir"] or DEFAULT_DL_DIR
                ua = self.settings["user_agent"]
                ignore_ssl = self.settings["ignore_ssl"]
                browser_required = t.get("gofile_browser")
                session = t.get("_gofile_session")
                task_req_headers = dict(t.get("req_headers") or {})
                total_size_saved = t["total_size"]
                task_sid = t.get("storage_id", "")
                active_sid = self._active_storage_id
                move_failed_flag = bool(t.get("move_failed"))
                pending_dest = t.get("pending_dest_path", "")
                has_segs = bool(t.get("segments"))

            if active_sid and task_sid and task_sid != active_sid:
                raise RuntimeError("Task belongs to a different USB drive; refusing to mix storage units.")
            inc_ok, inc_err = check_storage_mounted(INCOMPLETE_DIR)
            if not inc_ok:
                raise OSError(inc_err)
            if active_sid:
                disk_sid = read_storage_id_from_base(BASE_DIR)
                if disk_sid and disk_sid != active_sid:
                    raise OSError("USB storage identity mismatch; stopping task.")

            # Check if move completed before a previous power loss
            if pending_dest and not os.path.exists(part_path) and os.path.exists(pending_dest):
                self._reconcile_interrupted_moves(dl_dir)
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if t and t["status"] == "completed":
                        return

            part_exists = os.path.exists(part_path)
            move_only = move_failed_flag and part_exists
            if not move_only and move_failed_flag:
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if t:
                        t["move_failed"] = False
            need_probe = (total_size_saved <= 0 or not has_segs)
            if not move_only and not need_probe and not part_exists:
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if t:
                        t["segments"] = []
                        t["downloaded"] = 0
                        self._mark_dirty_locked()
                need_probe = True

            if move_only:
                dl_ok, dl_err = check_storage_mounted(dl_dir)
                if not dl_ok:
                    raise OSError(dl_err)
                with self._part_lock:
                    if not os.path.exists(part_path):
                        raise OSError("Partial file missing before retry move")
                    fd_move = os.open(part_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
                snap_mv = None
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if not t or tid in self._deleted_part_ids or stop_ev.is_set():
                        try:
                            os.close(fd_move)
                        except Exception:
                            pass
                        return
                    t["status"] = "verifying"
                    t["speed"] = 0
                    t["active_conns"] = 0
                    snap_mv = self._prepare_state_save_locked()
                if snap_mv:
                    try:
                        self._flush_state_snapshot(snap_mv)
                    except Exception:
                        pass
                self._finalize_task(tid, fd_move, part_path, total_size_saved, stop_ev=stop_ev)
                return

            if browser_required and not session:
                raise RuntimeError(GOFILE_SESSION_ERROR)
            if fk_page and (url == fk_page or not part_exists or (os.path.getsize(part_path) == 0)):
                if not filekeeper:
                    raise RuntimeError("FileKeeper module (fastdl_filekeeper.py) is missing.")
                resolved_fk = filekeeper.resolve_direct_url(fk_page, ua, ignore_ssl, stop_ev=stop_ev)
                with self.lock:
                    _, cur_t = self._find_task_locked(tid)
                    if not cur_t or tid in self._deleted_part_ids or stop_ev.is_set() or cur_t["status"] != "downloading":
                        return
                    cur_t["url"] = resolved_fk
                    url = resolved_fk
                    self._mark_dirty_locked()
            truncate_part = False
            effective_url = url
            if need_probe:
                info = probe_url(url, ua, ignore_ssl, run_info=run_info, session=session, referer=download_referer, extra_headers=task_req_headers)
                if ff_expected_name and info["filename"].casefold() != ff_expected_name.casefold():
                    raise ValueError("FuckingFast returned a different file name.")
                effective_url = info["final_url"]
                reserved_other = self._other_active_remaining(tid)
                with self.lock:
                    dl_dir = self.settings["download_dir"] or DEFAULT_DL_DIR
                if info["total_size"] > 0:
                    space_ok, space_err = check_disk_space(info["total_size"] + reserved_other, part_path, dl_dir)
                else:
                    inc_ok, inc_err = check_storage_mounted(INCOMPLETE_DIR)
                    dst_ok, dst_err = check_storage_mounted(dl_dir)
                    if not inc_ok:
                        space_ok, space_err = False, inc_err
                    elif not dst_ok:
                        space_ok, space_err = False, dst_err
                    else:
                        inc_info = get_disk_info(INCOMPLETE_DIR)
                        if inc_info["total"] > 0 and inc_info["free"] < reserved_other + DISK_SAFETY_MARGIN:
                            space_ok, space_err = False, "Insufficient USB space (less than 50 MB free after active tasks)"
                        else:
                            space_ok, space_err = True, ""
                snap_init = None
                space_err_snap = None
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if not t or tid in self._deleted_part_ids or stop_ev.is_set() or t["status"] != "downloading":
                        return
                    if not space_ok:
                        t["filename"] = info["filename"]
                        t["total_size"] = info["total_size"]
                        t["size_known"] = info["size_known"]
                        self._wait_for_space_locked(t, space_err)
                        t["speed"] = 0
                        t["active_conns"] = 0
                        space_err_snap = self._prepare_state_save_locked()
                    else:
                        self._init_segments_locked(t, info)
                        snap_init = self._prepare_state_save_locked()
                if space_err_snap:
                    try:
                        self._flush_state_snapshot(space_err_snap)
                    except Exception:
                        pass
                    return
                if snap_init:
                    self._flush_state_snapshot(snap_init)
                truncate_part = True
            else:
                actual_part_size = None
                try:
                    if os.path.exists(part_path):
                        actual_part_size = os.path.getsize(part_path)
                except Exception:
                    actual_part_size = None
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    old_downloaded = t.get("downloaded", 0) if t else 0
                    raw_old_etag = (t.get("etag") or "") if t else ""
                    old_etag, parsed_old_weak = parse_etag_info(raw_old_etag)
                    old_etag_weak = bool(t.get("etag_weak", False)) or parsed_old_weak if t else False
                    old_lm = (t.get("last_modified") or "") if t else ""
                    old_hash = dict(t["server_hash"]) if (t and isinstance(t.get("server_hash"), dict)) else None
                if old_downloaded > 0 and actual_part_size and actual_part_size > 0:
                    try:
                        resume_info = probe_url(url, ua, ignore_ssl, run_info=run_info, session=session,
                                                referer=download_referer, extra_headers=task_req_headers)
                    except Exception as probe_err:
                        if not (fk_page and filekeeper and filekeeper.is_expired_error(probe_err)):
                            raise
                        new_fk = filekeeper.resolve_direct_url(fk_page, ua, ignore_ssl, stop_ev=stop_ev)
                        resume_info = probe_url(new_fk, ua, ignore_ssl, run_info=run_info, session=session,
                                                referer=download_referer)
                        with self.lock:
                            _, cur_t = self._find_task_locked(tid)
                            if cur_t and cur_t["status"] == "downloading":
                                cur_t["url"] = new_fk
                                url = new_fk
                                effective_url = new_fk
                                self._mark_dirty_locked()
                    effective_url = resume_info["final_url"]
                    if resume_info["total_size"] > 0 and resume_info["total_size"] != total_size_saved:
                        raise ValueError(
                            f"Server file size changed while resuming ({resume_info['total_size']} != {total_size_saved}). "
                            "Existing partial data preserved; restart task to re-download safely."
                        )
                    if old_etag and resume_info["etag"] and resume_info["etag"] != old_etag:
                        raise ValueError(
                            f"Server ETag changed while resuming ({resume_info['etag']} != {old_etag}). "
                            "File changed on server; restart task to re-download safely."
                        )
                    if old_lm and resume_info["last_modified"] and resume_info["last_modified"] != old_lm:
                        raise ValueError(
                            f"Server Last-Modified changed while resuming ({resume_info['last_modified']} != {old_lm}). "
                            "File changed on server; restart task to re-download safely."
                        )
                    new_rhash = resume_info.get("server_hash")
                    if old_hash and new_rhash and old_hash.get("algo") == new_rhash.get("algo"):
                        if (old_hash.get("value") or "").lower() != (new_rhash.get("value") or "").lower():
                            raise ValueError(
                                "Server file digest changed while resuming. File changed on server; restart task to re-download safely."
                            )
                else:
                    resume_info = None

                reserved_other = self._other_active_remaining(tid)
                space_ok, space_err = check_disk_space(total_size_saved + reserved_other, part_path, dl_dir)
                snap_res = None
                space_err_snap = None
                with self.lock:
                    _, t = self._find_task_locked(tid)
                    if not t or tid in self._deleted_part_ids or stop_ev.is_set() or t["status"] != "downloading":
                        return
                    if not space_ok:
                        self._wait_for_space_locked(t, space_err)
                        t["speed"] = 0
                        t["active_conns"] = 0
                        space_err_snap = self._prepare_state_save_locked()
                    else:
                        if resume_info is not None:
                            new_rhash = resume_info.get("server_hash")
                            hash_matched = bool(
                                old_hash and new_rhash
                                and old_hash.get("algo") == new_rhash.get("algo")
                                and (old_hash.get("value") or "").lower() == (new_rhash.get("value") or "").lower()
                            )
                            strong_etag_matched = bool(
                                old_etag and resume_info["etag"] and old_etag == resume_info["etag"]
                                and not old_etag_weak and not resume_info.get("etag_weak", False)
                            )
                            lm_matched = bool(
                                old_lm and resume_info["last_modified"] and old_lm == resume_info["last_modified"]
                            )
                            if not (hash_matched or strong_etag_matched or lm_matched):
                                t["identity_unverified"] = True
                            if not t.get("etag") and resume_info["etag"]:
                                t["etag"] = resume_info["etag"]
                                t["etag_weak"] = bool(resume_info.get("etag_weak", False))
                            if not t.get("last_modified") and resume_info["last_modified"]:
                                t["last_modified"] = resume_info["last_modified"]
                            if not t.get("server_hash") and new_rhash:
                                t["server_hash"] = new_rhash
                            if not resume_info["supports_range"]:
                                t["supports_range"] = False
                        if t["supports_range"]:
                            if not self._validate_and_clamp_segments_locked(t, actual_part_size):
                                t["segments"] = [{"start": 0, "end": max(0, t["total_size"] - 1), "cur": 0, "flushed": 0}]
                                t["downloaded"] = 0
                                truncate_part = True
                            self._rebalance_segments_locked(t)
                        else:
                            t["segments"] = [{"start": 0, "end": max(0, t["total_size"] - 1), "cur": 0, "flushed": 0}]
                            t["downloaded"] = 0
                            truncate_part = True
                        snap_res = self._prepare_state_save_locked()
                if space_err_snap:
                    try:
                        self._flush_state_snapshot(space_err_snap)
                    except Exception:
                        pass
                    return
                if snap_res:
                    self._flush_state_snapshot(snap_res)

            inc_ok, inc_err = check_storage_mounted(INCOMPLETE_DIR)
            if not inc_ok:
                raise OSError(inc_err)
            os.makedirs(os.path.dirname(part_path), exist_ok=True)
            with self._part_lock:
                with self.lock:
                    _, cur_t = self._find_task_locked(tid)
                    if not cur_t or tid in self._deleted_part_ids or stop_ev.is_set() or cur_t["status"] != "downloading":
                        return
                fd = os.open(part_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o666)
                with self.lock:
                    _, cur_t = self._find_task_locked(tid)
                    aborted_open = (not cur_t or tid in self._deleted_part_ids or stop_ev.is_set() or cur_t["status"] != "downloading")
                    was_deleted = (tid in self._deleted_part_ids)
                if aborted_open:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                    fd = None
                    if was_deleted and os.path.exists(part_path):
                        try:
                            os.remove(part_path)
                        except Exception:
                            pass
                    return
                if truncate_part:
                    os.ftruncate(fd, 0)
                    os.fsync(fd)

            with self.lock:
                _, t = self._find_task_locked(tid)
                if not t or tid in self._deleted_part_ids or stop_ev.is_set() or t["status"] != "downloading":
                    return
                total_size = t["total_size"]
                supports_range = t["supports_range"]
                norm_task_etag, _ = parse_etag_info(t.get("etag", ""))
                task_etag_box = [norm_task_etag]
                task_lm_box = [t.get("last_modified", "")]
                task_hash_box = [dict(t["server_hash"]) if isinstance(t.get("server_hash"), dict) else None]
                size_known_init = bool(t.get("size_known", total_size > 0))
                conns = t["connections"] if supports_range else 1
                pending = [s for s in t["segments"] if (total_size == 0 or s["cur"] <= s["end"])]

            if not pending and total_size > 0:
                if not stop_ev.is_set():
                    snap_ver = None
                    with self.lock:
                        _, t = self._find_task_locked(tid)
                        if not t or tid in self._deleted_part_ids or stop_ev.is_set():
                            return
                        t["status"] = "verifying"
                        t["speed"] = 0
                        t["active_conns"] = 0
                        snap_ver = self._prepare_state_save_locked()
                    if snap_ver:
                        try:
                            self._flush_state_snapshot(snap_ver)
                        except Exception:
                            pass
                    fd_to_close = fd
                    fd = None
                    self._finalize_task(tid, fd_to_close, part_path, total_size, stop_ev=stop_ev)
                return

            seg_lock = threading.Lock()
            chunk_read_size = BUFFERED_WRITE_CHUNK if conns > 1 and is_ext4_path(part_path) else CHUNK_READ_SIZE
            initial_seg_count = len(pending)
            total_size_box = [total_size]
            supports_range_box = [supports_range]
            size_known_box = [size_known_init]
            active_segs = set()
            read_ends = {}  # Exclusive end of the worker's read reservation, including in-flight reads.
            active_data_segs = set()
            last_writer_seg = [None]
            last_progress_ts = [0.0]
            got_206 = [initial_seg_count > 1]
            unknown_size_done = [False]
            yield_count = [0]
            errors = []
            sync_errors = []
            active_workers = [0]
            receive_rate = _ReceiveRate()
            unwritten_bytes = [0]
            last_tick = [time.monotonic()]
            write_epoch = [0]

            def write_chunk(pos, seg, data):
                written = 0
                view = memoryview(data)
                while written < len(view):
                    try:
                        if hasattr(os, "pwrite"):
                            n = os.pwrite(fd, view[written:], pos + written)
                        else:
                            with self._part_lock:
                                os.lseek(fd, pos + written, os.SEEK_SET)
                                n = os.write(fd, view[written:])
                    except OSError as exc:
                        raise ValueError(f"Disk write error: {exc}") from exc
                    if n <= 0:
                        raise ValueError("Disk write error")
                    written += n

                with seg_lock:
                    seg["cur"] += written
                    unwritten_bytes[0] -= written
                    active_data_segs.add(id(seg))
                    last_writer_seg[0] = id(seg)
                    last_progress_ts[0] = time.monotonic()

            segment_buffer_size = 0
            if initial_seg_count > 1 and chunk_read_size == BUFFERED_WRITE_CHUNK:
                budget = self._write_budget.limit
                if budget >= 3 * BUFFERED_WRITE_CHUNK:
                    per_worker = (budget // conns // BUFFERED_WRITE_CHUNK - 1) * BUFFERED_WRITE_CHUNK
                    segment_buffer_size = min(1024 * 1024, max(2 * BUFFERED_WRITE_CHUNK, per_worker))
                    disk_writer = _BufferedDiskWriter(write_chunk, stop_ev)

            def acquire_next_seg(prev_seg):
                with self.lock:
                    _, cur_t = self._find_task_locked(tid)
                    with seg_lock:
                        if prev_seg is not None:
                            active_segs.discard(id(prev_seg))
                            read_ends.pop(id(prev_seg), None)
                        if stop_ev.is_set() or not cur_t:
                            return None
                        segs = cur_t["segments"]
                        if total_size_box[0] == 0:
                            if prev_seg is None and not unknown_size_done[0] and segs:
                                s = segs[0]
                                active_segs.add(id(s))
                                return s
                            return None

                        unowned = [
                            s for s in segs
                            if s["cur"] <= s["end"] and id(s) not in active_segs
                        ]
                        if unowned:
                            s = unowned[0]
                            active_segs.add(id(s))
                            return s

                        if not supports_range_box[0] or conns <= 1 or not got_206[0]:
                            return None

                        min_split = max(MIN_SPLIT_SIZE, chunk_read_size * 4)
                        best = None
                        best_rem = 0
                        for s in segs:
                            if id(s) not in active_segs:
                                continue
                            read_pos = max(s["cur"], read_ends.get(id(s), s["cur"]))
                            rem = s["end"] - read_pos + 1
                            if rem >= min_split and rem > best_rem:
                                mid = read_pos + (rem // 2) - 1
                                if mid >= read_pos + chunk_read_size * 2 and mid < s["end"]:
                                    best = s
                                    best_rem = rem

                        if best is None:
                            return None

                        mid = best["end"] - best_rem + best_rem // 2
                        new_seg = {
                            "start": mid + 1,
                            "end": best["end"],
                            "cur": mid + 1,
                            "flushed": mid + 1,
                        }
                        best["end"] = mid
                        segs.append(new_seg)
                        segs.sort(key=lambda x: x["start"])
                        active_segs.add(id(new_seg))
                        self._dirty = True
                        return new_seg

            def worker():
                with seg_lock:
                    active_workers[0] += 1
                seg = None
                buffer = scratch = None
                reserved_bytes = 0
                try:
                    if disk_writer is not None:
                        size = segment_buffer_size + chunk_read_size
                        if not self._write_budget.reserve(size, stop_ev):
                            return
                        reserved_bytes = size
                        try:
                            buffer = _SegmentWriteBuffer(segment_buffer_size)
                            scratch = memoryview(bytearray(chunk_read_size))
                        except MemoryError:
                            with seg_lock:
                                errors.append("Not enough memory for the download write buffer")
                            self._abort_run(run_info)
                            return
                    while not stop_ev.is_set():
                        seg = acquire_next_seg(seg)
                        if seg is None:
                            return
                        retries = 0
                        non_range_resets = 0
                        while not stop_ev.is_set():
                            with seg_lock:
                                cur_sr = supports_range_box[0]
                                cur_ts = total_size_box[0]
                            if not cur_sr:
                                with self.lock:
                                    _, cur_t = self._find_task_locked(tid)
                                    with seg_lock:
                                        need_reset = seg["cur"] > 0
                                        if need_reset:
                                            write_epoch[0] += 1
                                            seg["cur"] = 0
                                            seg["flushed"] = 0
                                            if cur_t:
                                                cur_t["downloaded"] = 0
                                                self._dirty = True
                                if need_reset:
                                    non_range_resets += 1
                                    if non_range_resets > 5:
                                        with seg_lock:
                                            errors.append("Server does not support resume and disconnected repeatedly")
                                        self._abort_run(run_info)
                                        return
                                    try:
                                        os.ftruncate(fd, 0)
                                        os.fsync(fd)
                                    except Exception as fe:
                                        raise ValueError(f"Disk reset error: {fe}")

                            with seg_lock:
                                cur = seg["cur"]
                                end = seg["end"]
                                cur_sr = supports_range_box[0]
                                cur_ts = total_size_box[0]
                            if cur_ts > 0 and cur > end:
                                break
                            cur_seg_id = id(seg)
                            conn = None
                            try:
                                req_url = effective_url
                                resp = None
                                for _hop in range(10):
                                    if stop_ev.is_set():
                                        return
                                    parsed = urllib.parse.urlsplit(req_url)
                                    conn = open_http_conn(parsed, 20, ignore_ssl and not session)
                                    _register_conn(run_info, conn)
                                    if stop_ev.is_set():
                                        return
                                    headers = {
                                        "User-Agent": ua,
                                        "Accept": "*/*",
                                        "Accept-Encoding": "identity",
                                        "Connection": "close",
                                    }
                                    if cur_sr and cur_ts > 0:
                                        headers["Range"] = f"bytes={cur}-{end}"
                                    if task_req_headers:
                                        for hk, hv in task_req_headers.items():
                                            if hk in ("User-Agent", "Accept-Language", "Referer") and isinstance(hv, str) and hv:
                                                headers[hk] = hv
                                    if download_referer:
                                        headers["Referer"] = download_referer
                                    add_gofile_cookie(headers, parsed, session)
                                    conn.request("GET", build_req_path(parsed), headers=headers)
                                    resp = conn.getresponse()
                                    if stop_ev.is_set():
                                        return

                                    if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                                        loc = resp.getheader("Location").strip()
                                        req_url = urllib.parse.urljoin(req_url, loc)
                                        _unregister_conn(run_info, conn)
                                        try:
                                            conn.close()
                                        except Exception:
                                            pass
                                        conn = None
                                        resp = None
                                        continue
                                    break

                                if resp is None:
                                    raise RuntimeError("Too many redirects")

                                resp_end = None
                                with seg_lock:
                                    cur_ts = total_size_box[0]
                                    cur_sr = supports_range_box[0]
                                ctype = (resp.getheader("Content-Type") or "").lower()
                                if resp.status in (429, 500, 502, 503, 504):
                                    raise RuntimeError(f"HTTP {resp.status}")
                                if session and (resp.status in (401, 403) or "text/html" in ctype):
                                    raise ValueError(GOFILE_SESSION_ERROR)
                                if resp.status in (403, 404, 410):
                                    raise ValueError(f"Link expired or invalid (HTTP {resp.status}). Update Link.")
                                if resp.status not in (200, 206):
                                    raise RuntimeError(f"HTTP {resp.status}")
                                if "text/html" in ctype:
                                    raise ValueError("Link expired (received webpage). Right-click -> Update Link.")

                                cl_hdr = resp.getheader("Content-Length")
                                cl_val = None
                                if cl_hdr is not None and cl_hdr.strip() != "":
                                    if not cl_hdr.strip().isdigit():
                                        raise RuntimeError(f"Invalid Content-Length header: {cl_hdr!r}")
                                    cl_val = int(cl_hdr.strip())

                                if resp.status == 206:
                                    if not (cur_sr and cur_ts > 0) and cur_ts > 0 and cur != 0:
                                        raise RuntimeError(f"Unexpected HTTP 206 when range unsupported at offset {cur}")
                                    cr = (resp.getheader("Content-Range") or "").strip()
                                    m_cr = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr, re.IGNORECASE)
                                    if not m_cr:
                                        raise RuntimeError(f"Missing or invalid Content-Range on HTTP 206: {cr or '(empty)'}")
                                    cr_start = int(m_cr.group(1))
                                    cr_end = int(m_cr.group(2))
                                    cr_total_raw = m_cr.group(3)
                                    cr_total = int(cr_total_raw) if cr_total_raw != "*" else None
                                    if cr_start != cur:
                                        raise RuntimeError(f"Unexpected Content-Range start ({cr_start} != {cur})")
                                    if cr_end < cr_start or (cr_total is not None and cr_end >= cr_total):
                                        raise RuntimeError(f"Invalid Content-Range bounds ({cr_start}-{cr_end}/{cr_total_raw})")
                                    if cur_ts > 0 and cr_end >= cur_ts:
                                        raise RuntimeError(f"Content-Range end exceeds known size ({cr_end} >= {cur_ts})")
                                    if cur_ts > 0 and cr_total is not None and cr_total != cur_ts:
                                        raise ValueError(f"Server file size changed ({cr_total} != {cur_ts})")
                                    cr_len = cr_end - cr_start + 1
                                    if cl_val is not None and cl_val > cr_len:
                                        raise RuntimeError(f"HTTP 206 Content-Length ({cl_val}) exceeds Content-Range ({cr_len})")
                                    resp_end = cr_end
                                    if cl_val is not None:
                                        if cl_val == 0:
                                            raise RuntimeError("Empty HTTP 206 response body (0 bytes)")
                                        resp_end = min(cr_end, cr_start + cl_val - 1)
                                    if cur_ts == 0:
                                        if cr_total is None:
                                            raise RuntimeError(f"Partial HTTP 206 without known total size: {cr}")
                                        with self.lock:
                                            _, cur_t = self._find_task_locked(tid)
                                            if not cur_t or stop_ev.is_set():
                                                return
                                            dl_dir_cur = self.settings["download_dir"] or DEFAULT_DL_DIR
                                            reserved_other = self._other_active_remaining_locked(tid)
                                            space_ok, space_err = check_disk_space(cr_total + reserved_other, part_path, dl_dir_cur)
                                            if not space_ok:
                                                raise ValueError(space_err)
                                            with seg_lock:
                                                total_size_box[0] = cr_total
                                                size_known_box[0] = True
                                                supports_range_box[0] = True
                                                seg["end"] = cr_total - 1
                                                cur_ts = cr_total
                                                cur_sr = True
                                                cur_t["total_size"] = cr_total
                                                cur_t["size_known"] = True
                                                cur_t["supports_range"] = True
                                                got_206[0] = True
                                                self._dirty = True
                                    elif not cur_sr:
                                        if (resp_end + 1) < cur_ts and cr_total is None:
                                            raise RuntimeError(f"Partial HTTP 206 without total size cannot verify completeness: {cr}")
                                        if cr_total is not None:
                                            with self.lock:
                                                _, cur_t = self._find_task_locked(tid)
                                                if cur_t:
                                                    with seg_lock:
                                                        supports_range_box[0] = True
                                                        cur_sr = True
                                                        cur_t["supports_range"] = True
                                                        got_206[0] = True
                                                        self._dirty = True
                                        else:
                                            with seg_lock:
                                                got_206[0] = True
                                    else:
                                        with seg_lock:
                                            got_206[0] = True
                                else:
                                    if cur_sr and cur_ts > 0 and not (cur == 0 and initial_seg_count == 1):
                                        raise RuntimeError("Expected HTTP 206, got HTTP 200")
                                    if cur_sr and cur == 0 and initial_seg_count == 1:
                                        with self.lock:
                                            _, cur_t = self._find_task_locked(tid)
                                            with seg_lock:
                                                supports_range_box[0] = False
                                                cur_sr = False
                                                if cur_t:
                                                    cur_t["supports_range"] = False
                                                    self._dirty = True
                                    if cur_ts > 0 or size_known_box[0]:
                                        if cl_val is not None and cl_val != cur_ts:
                                            raise ValueError(f"Server Content-Length mismatch ({cl_val} != {cur_ts})")
                                        resp_end = cur_ts - 1
                                    elif cl_val is not None and cl_val > 0:
                                        with self.lock:
                                            _, cur_t = self._find_task_locked(tid)
                                            if not cur_t or stop_ev.is_set():
                                                return
                                            dl_dir_cur = self.settings["download_dir"] or DEFAULT_DL_DIR
                                            reserved_other = self._other_active_remaining_locked(tid)
                                            space_ok, space_err = check_disk_space(cl_val + reserved_other, part_path, dl_dir_cur)
                                            if not space_ok:
                                                raise ValueError(space_err)
                                            with seg_lock:
                                                total_size_box[0] = cl_val
                                                size_known_box[0] = True
                                                seg["end"] = cl_val - 1
                                                cur_ts = cl_val
                                                cur_t["total_size"] = cl_val
                                                cur_t["size_known"] = True
                                                self._dirty = True
                                        resp_end = cl_val - 1
                                    elif cl_val == 0:
                                        with self.lock:
                                            _, cur_t = self._find_task_locked(tid)
                                            if cur_t:
                                                with seg_lock:
                                                    size_known_box[0] = True
                                                    cur_t["size_known"] = True
                                                    self._dirty = True
                                        resp_end = -1

                                resp_etag, resp_etag_weak = parse_etag_info(resp.getheader("ETag"))
                                resp_lm = (resp.getheader("Last-Modified") or "").strip()
                                resp_hash = extract_server_hash(resp)
                                has_reliable_resp_id = bool(
                                    resp_hash or (resp_etag and not resp_etag_weak) or resp_lm
                                )
                                with seg_lock:
                                    cur_etag = task_etag_box[0]
                                    if cur_etag and resp_etag and resp_etag != cur_etag:
                                        raise ValueError(f"Server ETag changed ({resp_etag} != {cur_etag}). File changed on server.")
                                    if not cur_etag and resp_etag:
                                        task_etag_box[0] = resp_etag
                                    cur_lm = task_lm_box[0]
                                    if cur_lm and resp_lm and resp_lm != cur_lm:
                                        raise ValueError(f"Server Last-Modified changed ({resp_lm} != {cur_lm}). File changed on server.")
                                    if not cur_lm and resp_lm:
                                        task_lm_box[0] = resp_lm
                                    cur_hash = task_hash_box[0]
                                    if cur_hash and resp_hash and cur_hash.get("algo") == resp_hash.get("algo"):
                                        if (cur_hash.get("value") or "").lower() != (resp_hash.get("value") or "").lower():
                                            raise ValueError("Server file digest changed on server. Update Link or restart task.")
                                    if not cur_hash and resp_hash:
                                        task_hash_box[0] = resp_hash
                                    resumed_seg = (cur > seg["start"])
                                if resp_etag or resp_lm or resp_hash or (resumed_seg and not has_reliable_resp_id):
                                    with self.lock:
                                        _, cur_t = self._find_task_locked(tid)
                                        if cur_t:
                                            if not cur_t.get("etag") and resp_etag:
                                                cur_t["etag"] = resp_etag
                                                cur_t["etag_weak"] = resp_etag_weak
                                            if not cur_t.get("last_modified") and resp_lm:
                                                cur_t["last_modified"] = resp_lm
                                            if not cur_t.get("server_hash") and resp_hash:
                                                cur_t["server_hash"] = resp_hash
                                            if resumed_seg and not has_reliable_resp_id:
                                                cur_t["identity_unverified"] = True

                                reached_resp_end = False
                                checked_resp_eof = False
                                read_pos = cur
                                try:
                                    while not stop_ev.is_set():
                                        read_size = chunk_read_size
                                        if buffer is not None:
                                            read_size = min(read_size, disk_writer.room(buffer))
                                            if not read_size:
                                                break
                                        with seg_lock:
                                            cur_pos = read_pos if buffer is not None else seg["cur"]
                                            cur_end = seg["end"]
                                            ts_now = total_size_box[0]
                                            limit_end = cur_end if ts_now > 0 else None
                                            if resp_end is not None:
                                                limit_end = resp_end if limit_end is None else min(limit_end, resp_end)
                                            if limit_end is not None:
                                                rem = limit_end - cur_pos + 1
                                                if rem <= 0:
                                                    if resp_end is not None and cur_pos > resp_end and (ts_now == 0 or cur_pos <= cur_end):
                                                        reached_resp_end = True
                                                    break
                                                read_size = min(read_size, rem)
                                            if buffer is not None:
                                                read_ends[cur_seg_id] = cur_pos + read_size
                                        if buffer is not None:
                                            nread = resp.readinto(scratch[:read_size])
                                            data = scratch[:nread]
                                        else:
                                            data = resp.read(read_size)
                                        if not data:
                                            with seg_lock:
                                                ts_now = total_size_box[0]
                                                if ts_now == 0:
                                                    seg["end"] = seg["cur"] - 1
                                                    unknown_size_done[0] = True
                                                    early_eof = False
                                                else:
                                                    early_eof = (cur_pos <= seg["end"]) and (resp_end is None or cur_pos <= resp_end)
                                            if early_eof:
                                                raise IOError("Connection closed early")
                                            break

                                        self.limiter.consume(len(data), stop_ev)
                                        if stop_ev.is_set():
                                            break

                                        check_overflow = False
                                        with seg_lock:
                                            if stop_ev.is_set():
                                                break
                                            pos = read_pos if buffer is not None else seg["cur"]
                                            cur_end = seg["end"]
                                            ts_now = total_size_box[0]
                                            limit_end = cur_end if ts_now > 0 else None
                                            if resp_end is not None:
                                                limit_end = resp_end if limit_end is None else min(limit_end, resp_end)
                                            if limit_end is not None:
                                                avail = limit_end - pos + 1
                                                if avail <= 0:
                                                    if resp_end is not None and pos > resp_end and (ts_now == 0 or pos <= cur_end):
                                                        reached_resp_end = True
                                                    break
                                                if len(data) > avail:
                                                    data = memoryview(data)[:avail]
                                                if resp_end is not None and resp.length is None and (pos + len(data) - 1) == resp_end:
                                                    check_overflow = True

                                        if check_overflow:
                                            if resp.read(1):
                                                raise RuntimeError(f"HTTP {resp.status} body exceeded declared range")
                                            checked_resp_eof = True

                                        size = len(data)
                                        with seg_lock:
                                            unwritten_bytes[0] += size
                                            receive_rate.measure(time.monotonic(), size)
                                        accepted = False
                                        try:
                                            if buffer is not None:
                                                if not disk_writer.append(buffer, pos, seg, data):
                                                    break
                                                read_pos = pos + size
                                            else:
                                                write_chunk(pos, seg, data)
                                            accepted = True
                                        finally:
                                            if not accepted:
                                                with seg_lock:
                                                    unwritten_bytes[0] -= size
                                        retries = 0
                                finally:
                                    if buffer is not None:
                                        data = None
                                        disk_writer.drain(buffer)
                                        with seg_lock:
                                            read_ends.pop(cur_seg_id, None)

                                if reached_resp_end and not checked_resp_eof and resp.length is None:
                                    if resp.read(1):
                                        raise RuntimeError(f"HTTP {resp.status} body exceeded declared range")

                                with seg_lock:
                                    ts_now = total_size_box[0]
                                    if reached_resp_end and ts_now == 0:
                                        seg["end"] = seg["cur"] - 1
                                        unknown_size_done[0] = True
                                    seg_done = (ts_now == 0 and unknown_size_done[0]) or (ts_now > 0 and seg["cur"] > seg["end"])
                                if seg_done:
                                    break
                            except ValueError as fatal_err:
                                if not stop_ev.is_set():
                                    with seg_lock:
                                        errors.append(str(fatal_err))
                                    self._abort_run(run_info)
                                return
                            except Exception as e:
                                if stop_ev.is_set():
                                    return
                                retries += 1
                                err_msg = str(e)
                                is_rate_lim = ("HTTP 429" in err_msg or "HTTP 503" in err_msg)
                                yielded = False
                                with seg_lock:
                                    active_data_segs.discard(cur_seg_id)
                                    if last_writer_seg[0] == cur_seg_id:
                                        last_writer_seg[0] = None
                                    others_active = any(x != id(seg) for x in active_segs)
                                    others_transferring = any(x != id(seg) for x in active_data_segs) or (
                                        last_writer_seg[0] not in (None, id(seg))
                                        and (time.monotonic() - last_progress_ts[0]) < 3.0
                                    )
                                    can_yield = others_active and others_transferring and yield_count[0] < max(1, conns)
                                    limit = 2 if (is_rate_lim and can_yield) else 5
                                    if retries > limit and can_yield:
                                        active_segs.discard(id(seg))
                                        yield_count[0] += 1
                                        seg = None
                                        yielded = True
                                if yielded:
                                    return
                                if retries > 5:
                                    with seg_lock:
                                        errors.append(err_msg)
                                    self._abort_run(run_info)
                                    return
                                stop_ev.wait(min(6, retries * 1.5))
                            finally:
                                with seg_lock:
                                    active_data_segs.discard(cur_seg_id)
                                if resp is not None:
                                    try:
                                        resp.close()
                                    except Exception:
                                        pass
                                _unregister_conn(run_info, conn)
                                if conn:
                                    try:
                                        conn.close()
                                    except Exception:
                                        pass
                finally:
                    if reserved_bytes:
                        if buffer is not None:
                            buffer.data = None
                        scratch = None
                        self._write_budget.release(reserved_bytes)
                    with seg_lock:
                        if seg is not None:
                            active_segs.discard(id(seg))
                            read_ends.pop(id(seg), None)
                        active_workers[0] -= 1

            ckpt_stop = threading.Event()
            sync_checkpoint_data = getattr(os, "fdatasync", os.fsync)

            def checkpoint_loop():
                last_synced_cur = None
                while not ckpt_stop.wait(4.0):
                    if stop_ev.is_set() or self.shutting_down:
                        break
                    with self.lock:
                        _, t_cur = self._find_task_locked(tid)
                        if not t_cur:
                            return
                        with seg_lock:
                            snap_cur = {id(s): s["cur"] for s in t_cur["segments"]}
                            snap_epoch = write_epoch[0]
                    if (snap_epoch, snap_cur) == last_synced_cur:
                        continue
                    try:
                        try:
                            sync_checkpoint_data(fd)
                        except OSError as exc:
                            if sync_checkpoint_data is os.fsync or exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL):
                                raise
                            os.fsync(fd)
                    except Exception as fe:
                        msg = f"Disk sync failed: {fe}"
                        with seg_lock:
                            sync_errors.append(msg)
                            errors.append(msg)
                        with self.lock:
                            _, t_cur = self._find_task_locked(tid)
                            if t_cur:
                                t_cur["_sync_failed"] = True
                                t_cur["error"] = msg
                        self._abort_run(run_info)
                        return
                    state_snap = None
                    with self.lock:
                        _, t_cur = self._find_task_locked(tid)
                        if t_cur:
                            with seg_lock:
                                if snap_epoch != write_epoch[0]:
                                    continue
                                for s in t_cur["segments"]:
                                    if id(s) in snap_cur:
                                        s["flushed"] = min(s["cur"], snap_cur[id(s)])
                                t_cur["downloaded"] = sum(max(0, s["cur"] - s["start"]) for s in t_cur["segments"])
                            state_snap = self._prepare_state_save_locked()
                    if state_snap:
                        try:
                            self._flush_state_snapshot(state_snap)
                            last_synced_cur = (snap_epoch, snap_cur)
                        except Exception as se:
                            msg = f"State save failed: {se}"
                            with seg_lock:
                                sync_errors.append(msg)
                                errors.append(msg)
                            with self.lock:
                                _, t_cur = self._find_task_locked(tid)
                                if t_cur:
                                    t_cur["_sync_failed"] = True
                                    t_cur["error"] = msg
                            self._abort_run(run_info)
                            return

            workers = []
            ckpt_th = None
            try:
                for _ in range(max(1, conns)):
                    thread = threading.Thread(target=worker, daemon=True)
                    thread.start()
                    workers.append(thread)
                ckpt_th = threading.Thread(target=checkpoint_loop, daemon=True)
                ckpt_th.start()

                while any(w.is_alive() for w in workers):
                    if stop_ev.wait(0.25):
                        time.sleep(0.25)
                    with self.lock:
                        _, t = self._find_task_locked(tid)
                        if t:
                            with seg_lock:
                                t["downloaded"] = sum(max(0, s["cur"] - s["start"]) for s in t["segments"])
                                t["_received"] = t["downloaded"] + unwritten_bytes[0]
                                t["speed"] = receive_rate.measure(time.monotonic())
                                t["active_conns"] = active_workers[0]

            finally:
                if any(w.is_alive() for w in workers):
                    self._abort_run(run_info)
                ckpt_stop.set()
                if ckpt_th is not None and ckpt_th.ident is not None:
                    ckpt_th.join()
                for w in workers:
                    w.join()
                if disk_writer is not None:
                    disk_writer.close()
                    disk_writer = None

            final_fsync_ok = False
            try:
                if not sync_errors:
                    os.fsync(fd)
                    final_fsync_ok = True
            except Exception as fe:
                msg = f"Disk sync failed: {fe}"
                with seg_lock:
                    sync_errors.append(msg)
                    errors.append(msg)

            snap_ver = None
            all_done = False
            final_total = 0
            with self.lock:
                _, t = self._find_task_locked(tid)
                if not t or tid in self._deleted_part_ids:
                    return
                if final_fsync_ok:
                    for s in t["segments"]:
                        s["flushed"] = s["cur"]
                    t["_sync_failed"] = False
                else:
                    t["_sync_failed"] = True
                    for s in t["segments"]:
                        s["cur"] = s.get("flushed", s["start"])
                t["downloaded"] = sum(max(0, s["cur"] - s["start"]) for s in t["segments"])
                t["speed"] = 0
                t["active_conns"] = 0
                final_total = total_size_box[0]
                all_done = (
                    final_fsync_ok
                    and not self.shutting_down
                    and not errors
                    and not stop_ev.is_set()
                    and t["status"] == "downloading"
                    and (
                        final_total == 0
                        or all(s["cur"] > s["end"] for s in t["segments"])
                    )
                )
                if all_done:
                    t["status"] = "verifying"
                    snap_ver = self._prepare_state_save_locked()

            if all_done:
                if snap_ver:
                    self._flush_state_snapshot(snap_ver)
                fd_to_close = fd
                fd = None
                self._finalize_task(tid, fd_to_close, part_path, final_total, stop_ev=stop_ev, data_synced=True)
                return

            snap_end = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    if sync_errors and t["status"] == "downloading":
                        self._wait_for_space_locked(t, sync_errors[0])
                    elif errors and not self.shutting_down and t["status"] == "downloading":
                        if (fk_page and filekeeper and t.get("fk_retries", 0) < 3
                                and any(filekeeper.is_expired_error(err) for err in errors)):
                            t["url"] = fk_page
                            t["fk_retries"] = t.get("fk_retries", 0) + 1
                            t["status"] = "queued"
                            t["error"] = ""
                        else:
                            self._wait_for_space_locked(t, next((error for error in errors if is_space_error(error)), errors[0]))
                    elif t["status"] == "downloading":
                        t["status"] = "queued" if self.shutting_down else "paused"
                    snap_end = self._prepare_state_save_locked()
            if snap_end:
                try:
                    self._flush_state_snapshot(snap_end)
                except Exception:
                    pass

        except InterruptedError:
            snap_int = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["speed"] = 0
                    t["active_conns"] = 0
                    if t["status"] == "downloading":
                        t["status"] = "queued" if self.shutting_down else "paused"
                        snap_int = self._prepare_state_save_locked()
            if snap_int:
                try:
                    self._flush_state_snapshot(snap_int)
                except Exception:
                    pass
        except Exception as e:
            snap_exc = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["_sync_failed"] = True
                    for s in t.get("segments", []):
                        s["cur"] = s.get("flushed", s["start"])
                    t["downloaded"] = sum(max(0, s["cur"] - s["start"]) for s in t.get("segments", []))
                    t["speed"] = 0
                    t["active_conns"] = 0
                    if not self.shutting_down and (t["status"] in ("downloading", "verifying") or not stop_ev.is_set()):
                        self._wait_for_space_locked(t, str(e))
                        snap_exc = self._prepare_state_save_locked()
            if snap_exc:
                try:
                    self._flush_state_snapshot(snap_exc)
                except Exception:
                    pass
        finally:
            if disk_writer is not None:
                self._abort_run(run_info)
                disk_writer.close()
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            with self.lock:
                if self.active_runs.get(tid) is run_info:
                    self.active_runs.pop(tid, None)
                if session:
                    _, t = self._find_task_locked(tid)
                    if t and t["status"] == "completed":
                        t.pop("_gofile_session", None)
                self._deleted_part_ids.discard(tid)

    def _finalize_task(self, tid, fd, part_path, total_size, stop_ev, data_synced=False):
        try:
            if not data_synced:
                os.fsync(fd)
        finally:
            try:
                os.close(fd)
            except Exception:
                pass

        def _is_aborted():
            return bool((stop_ev is not None and stop_ev.is_set()) or self.shutting_down)

        snap_abort = None
        fname = None
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t or tid in self._deleted_part_ids or _is_aborted():
                if t and t.get("status") == "verifying":
                    t["status"] = "queued" if self.shutting_down else "paused"
                    t["speed"] = 0
                    t["active_conns"] = 0
                    snap_abort = self._prepare_state_save_locked()
            else:
                for s in t.get("segments", []):
                    s["flushed"] = s["cur"]
                t["_sync_failed"] = False
                fname = t["filename"]
                segments = [dict(s) for s in t.get("segments", [])]
                server_hash = dict(t["server_hash"]) if isinstance(t.get("server_hash"), dict) else None
                skip_hash = bool(t.get("hash_verified", False))
                size_known = bool(t.get("size_known", total_size > 0))
                identity_unverified = bool(t.get("identity_unverified", False))
                prev_sig = t.get("verify_sig", "")
                dl_dir = self.settings["download_dir"] or DEFAULT_DL_DIR
                game_folder = t.get("game_folder", "")
                full_arch = bool(self.settings.get("full_archive_verify", False))

        if fname is None:
            if snap_abort:
                try:
                    self._flush_state_snapshot(snap_abort)
                except Exception:
                    pass
            return

        if not os.path.exists(part_path):
            snap_miss = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["status"] = "error"
                    t["verify_status"] = "fail"
                    t["error"] = "Incomplete file missing on disk"
                    snap_miss = self._prepare_state_save_locked()
            if snap_miss:
                try:
                    self._flush_state_snapshot(snap_miss)
                except Exception:
                    pass
            return

        actual_size = os.path.getsize(part_path)
        verify_dir = os.path.join(dl_dir, game_folder) if game_folder else dl_dir
        mp_info = self._find_multipart_family(fname, verify_dir, game_folder)
        cur_sig = _server_hash_signature(part_path, server_hash)

        try:
            # Repeat the lightweight check on move retries; reuse a digest only for the same file.
            ok, v_status, note = lightweight_verify_file(
                part_path, fname, total_size, segments, server_hash,
                skip_hash=bool(skip_hash and prev_sig and prev_sig == cur_sig), size_known=size_known,
                stop_ev=stop_ev, abort_check=lambda: self.shutting_down,
                full_archive_verify=full_arch, mp_info=mp_info,
                identity_unverified=identity_unverified,
            )
        except InterruptedError:
            snap_int = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t and t.get("status") == "verifying":
                    t["status"] = "queued" if self.shutting_down else "paused"
                    t["speed"] = 0
                    t["active_conns"] = 0
                    snap_int = self._prepare_state_save_locked()
            if snap_int:
                try:
                    self._flush_state_snapshot(snap_int)
                except Exception:
                    pass
            return

        if not ok:
            # Keep corrupted/failed file intact on disk without deleting or auto-re-downloading
            snap_fail = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["status"] = "error"
                    t["verify_status"] = v_status
                    t["verify_note"] = note
                    t["verify_sig"] = ""
                    t["hash_verified"] = False
                    t["move_failed"] = False
                    t["speed"] = 0
                    t["active_conns"] = 0
                    t["error"] = f"{note} (file preserved at {part_path})"
                    snap_fail = self._prepare_state_save_locked()
            if snap_fail:
                try:
                    self._flush_state_snapshot(snap_fail)
                except Exception:
                    pass
            return

        snap_cancel = None
        cancelled = False
        with self.lock:
            _, t = self._find_task_locked(tid)
            if not t or tid in self._deleted_part_ids or _is_aborted():
                if t and t.get("status") == "verifying":
                    t["status"] = "queued" if self.shutting_down else "paused"
                    t["speed"] = 0
                    t["active_conns"] = 0
                    snap_cancel = self._prepare_state_save_locked()
                cancelled = True
            else:
                t["verify_status"] = v_status
                t["verify_note"] = note
                t["verify_sig"] = cur_sig
                t["hash_verified"] = bool(cur_sig)
        if cancelled:
            if snap_cancel:
                try:
                    self._flush_state_snapshot(snap_cancel)
                except Exception:
                    pass
            return

        dl_ok, dl_err = check_storage_mounted(dl_dir)
        if not dl_ok:
            snap_dlerr = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["status"] = "error"
                    t["move_failed"] = True
                    t["speed"] = 0
                    t["active_conns"] = 0
                    t["error"] = f"Move to destination failed (file verified & intact): {dl_err}"
                    snap_dlerr = self._prepare_state_save_locked()
            if snap_dlerr:
                try:
                    self._flush_state_snapshot(snap_dlerr)
                except Exception:
                    pass
            return

        dest_path = ""
        dest_key = ""
        tmp_dest = ""
        moved = False
        aborted_move = False
        try:
            if game_folder:
                dl_dir = child_download_folder(dl_dir, game_folder)
            dest_path, dest_key = reserve_unique_dest_path(dl_dir, fname)
            # Persist pending_dest_path BEFORE moving so crash during move never loses or re-downloads file
            snap_premove = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if not t or tid in self._deleted_part_ids or _is_aborted():
                    aborted_move = True
                else:
                    t["pending_dest_path"] = dest_path
                    snap_premove = self._prepare_state_save_locked()
            if snap_premove and not aborted_move:
                self._flush_state_snapshot(snap_premove)

            if not aborted_move:
                with self._part_lock:
                    with self.lock:
                        _, t = self._find_task_locked(tid)
                        if not t or tid in self._deleted_part_ids or _is_aborted():
                            aborted_move = True
                    if not aborted_move:
                        try:
                            os.replace(part_path, dest_path)
                            fsync_dir(os.path.dirname(dest_path))
                            fsync_dir(os.path.dirname(part_path))
                            moved = True
                        except OSError as oe:
                            if oe.errno != errno.EXDEV:
                                raise
            if not aborted_move and not moved:
                tmp_dest = dest_path + ".moving_" + tid
                with open(part_path, "rb") as src_f, open(tmp_dest, "wb") as dst_f:
                    while True:
                        if _is_aborted():
                            aborted_move = True
                            break
                        buf = src_f.read(262144)
                        if not buf:
                            break
                        dst_f.write(buf)
                    if not aborted_move:
                        dst_f.flush()
                        os.fsync(dst_f.fileno())
                if not aborted_move:
                    with self._part_lock:
                        with self.lock:
                            _, t = self._find_task_locked(tid)
                            if not t or tid in self._deleted_part_ids or _is_aborted():
                                aborted_move = True
                        if not aborted_move:
                            os.replace(tmp_dest, dest_path)
                            fsync_dir(os.path.dirname(dest_path))
                            tmp_dest = ""
                            os.remove(part_path)
                            fsync_dir(os.path.dirname(part_path))
                            moved = True
        except Exception as me:
            if tmp_dest and os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except Exception:
                    pass
            snap_merr = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    if not (dest_path and os.path.exists(dest_path)):
                        t["pending_dest_path"] = ""
                    t["status"] = "error"
                    t["move_failed"] = True
                    t["speed"] = 0
                    t["active_conns"] = 0
                    t["error"] = f"Move to destination failed (file verified & intact): {me}"
                    snap_merr = self._prepare_state_save_locked()
            if snap_merr:
                try:
                    self._flush_state_snapshot(snap_merr)
                except Exception:
                    pass
            return
        finally:
            if aborted_move and tmp_dest and os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except Exception:
                    pass
            release_dest_path(dest_key)

        if aborted_move and not moved:
            snap_ab = None
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t:
                    t["pending_dest_path"] = ""
                    if t.get("status") == "verifying":
                        t["status"] = "queued" if self.shutting_down else "paused"
                        t["speed"] = 0
                        t["active_conns"] = 0
                        snap_ab = self._prepare_state_save_locked()
            if snap_ab:
                try:
                    self._flush_state_snapshot(snap_ab)
                except Exception:
                    pass
            return

        try:
            saved_sig = _server_hash_signature(dest_path, server_hash)
        except OSError:
            saved_sig = ""
        snap_ok = None
        check_group = False
        with self.lock:
            _, t = self._find_task_locked(tid)
            if t:
                t["status"] = "completed"
                t["completed_at"] = time.time()
                t["move_failed"] = False
                t["pending_dest_path"] = ""
                t["moved_to_dest"] = False
                t["downloaded"] = actual_size
                t["total_size"] = actual_size
                t["speed"] = 0
                t["active_conns"] = 0
                t["error"] = ""
                t["verify_status"] = v_status
                t["verify_note"] = note
                t["verify_sig"] = saved_sig
                t["dest_path"] = dest_path
                if mp_info:
                    # Elect the last published volume while holding the task lock.
                    check_group = not any(
                        ot["id"] != tid
                        and ot.get("_verify_prev_status", ot["status"]) != "completed"
                        and _multipart_member(ot.get("filename", ""), mp_info["family"])
                        for ot in self.tasks
                    )
                    if not check_group:
                        t["verify_note"] += " | Waiting for remaining archive volumes"
                    else:
                        t["_verify_prev_status"] = "completed"
                        t["status"] = "verifying"
                self._last_disk_check = 0.0
                self._mark_dirty_locked()
                snap_ok = self._prepare_state_save_locked()
        if snap_ok:
            try:
                self._flush_state_snapshot(snap_ok)
            except OSError:
                # Keep the published destination in memory; the coordinator can retry the save.
                pass
        if check_group:
            try:
                v_status, note = self._verify_completed_or_multipart(
                    tid, dest_path, fname, dl_dir, full_arch, stop_ev, part_result=(v_status, note),
                )
            except InterruptedError:
                v_status, note = "unverified", f"{note} | Archive set verification cancelled"
            except (OSError, MemoryError) as e:
                v_status, note = "unverified", f"{note} | Archive set verification could not finish: {e}"
            with self.lock:
                _, t = self._find_task_locked(tid)
                if t and t.get("_verify_prev_status") == "completed" and t.get("dest_path") == dest_path:
                    t.pop("_verify_prev_status")
                    t["status"] = "completed"
                    t["verify_status"] = v_status
                    t["verify_note"] = note
                    self._mark_dirty_locked()
                    snap_group = self._prepare_state_save_locked()
                else:
                    snap_group = None
            if snap_group:
                try:
                    self._flush_state_snapshot(snap_group)
                except OSError:
                    pass


class _ThemeStylesheet:
    def __init__(self):
        self.path = os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl_themes.css")
        self.signature = None
        self.payload = (b"", b"", "0-0")
        self.next_check = 0
        self.lock = threading.Lock()
        self.get()

    def get(self):
        if time.monotonic() >= self.next_check and self.lock.acquire(blocking=False):
            try:
                now = time.monotonic()
                if now >= self.next_check:
                    self.next_check = now + 10
                    self._refresh()
            finally:
                self.lock.release()
        return self.payload

    def _refresh(self):
        limit = 64 * 1024
        try:
            st = os.stat(self.path)
            signature = (st.st_mtime_ns, st.st_size)
            if signature == self.signature:
                return
            if st.st_size > limit:
                raise OSError("Theme stylesheet exceeds size limit")
            with open(self.path, "rb") as file:
                st = os.fstat(file.fileno())
                raw = file.read(limit + 1)
            if len(raw) > limit:
                raise OSError("Theme stylesheet exceeds size limit")
            compressor = zlib.compressobj(wbits=31)
            compressed = compressor.compress(raw) + compressor.flush()
            self.signature = (st.st_mtime_ns, st.st_size)
            self.payload = (raw, compressed, f"{st.st_mtime_ns:x}-{st.st_size:x}")
        except OSError:
            self.signature = None
            self.payload = (b"", b"", "0-0")


# The Aurora brand icon, embedded in both favicon formats.
FAVICON_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
  <defs>
    <linearGradient id="aurora">
      <stop stop-color="#8b7cff"/>
      <stop offset="1" stop-color="#36d1dc"/>
    </linearGradient>
  </defs>
  <rect width="32" height="32" rx="10" fill="url(#aurora)"/>
  <svg x="7.5" y="7.5" width="17" height="17" viewBox="0 0 24 24">
    <path fill="#fff" d="M13 2L4 14h7l-1 8 9-12h-7z"/>
  </svg>
</svg>"""
FAVICON_ICO = base64.b64decode(
    b"AAABAAIAEBAAAAEAIAAkAQAAJgAAACAgAAABACAAEAIAAEoBAACJUE5HDQoaCgAAAA1JSERSAAAA"
    b"EAAAABAIBgAAAB/z/2EAAADrSURBVHjaY2CAgtqunwEV/d/3F0/5+j9v5uf/GfM//k9e8v5/3Mo3"
    b"/yPXvfofvOXFf7+dz/577nuy3+XwowAGZNDU+nt+Xeev/0AD/hNhwH/nIw//2594MB+sub3hb0Bz"
    b"y5//pBpgd/L+f6uz9wIYOur/7SfXAMtzd/eDDPiPz4CM9e/wGfAfrwErTn/737b/I3kGtG748h8E"
    b"yHJB+fwv/998/gs24PqrX/+vvv71v/jQG+INWHf0x/+bz3/DDdl25xt5YbDp4vf/D97/Jj8QQQYU"
    b"bXlPvgHl6z8SSgf/KU9IFCdlijMTpdkZAEAF0uosfBvCAAAAAElFTkSuQmCCiVBORw0KGgoAAAAN"
    b"SUhEUgAAACAAAAAgCAYAAABzenr0AAAB10lEQVR42s3X/UtTYRQH8P1XSiFKIIEgDSGCQBohCDIU"
    b"Uyii0qWb1hAUEYRVE0QRl93aWiyhGIKv5Fvppj9sz5wvw6ab03vv3vf12Wy+QJpwu/fZ9x84H+7h"
    b"nuccleqSPO2KaR53R7nmXpE86hPQ0M9DazpE3dsIagcOUDMYxsOhEB6M7KN6dA/3x4K49/E37lp3"
    b"UWUP4I5jB5Xj26Ti2xZ327mpUV03LZ0J9TNjnFAAKAAUAAkAUAAoAOUTfnJrckN9ZXGdIWmmAFAA"
    b"ZACAAlA27TP/tXh7W8r8Up+E3IDSGR9K5shFhEGXVlMAFATg5g/vWTs6WtNEacCNeS/JFX/1IqOh"
    b"ADAAoHjRo8kCOIYATvX6eYawAhQteUgWACkA0ywvBQBJgE8/o+BWRDYA49cjZMPkCzQORyDEMzlA"
    b"x/eI8oD1QBL5NNnCygLsCzGcD/dLxIdVAe9dAixuHuaVQ/kAPTYR/0rLVEgewJN3PMQ/fb8sljVe"
    b"vha8cUTxZT6Oz7QFtsUYrMtRBPn0aXFXMKH8HPCHUrniQiKDGuue8oB89M6I8oOofuTg5C9gOQnd"
    b"u0mpj5E0gNYS/i8Ats8x84WE+UrGfCktiLWc+WFSEKdZQRynLM7zY0TlImSU1qxgAAAAAElFTkSu"
    b"QmCC"
)


HTML_PAGE = r'''<!DOCTYPE html>
<html lang="en" data-ui="n-aurora">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>FastDL - Router Download Manager</title>
<link rel="icon" href="/favicon.ico?v=2" type="image/vnd.microsoft.icon" sizes="16x16 32x32">
<link rel="icon" href="/favicon.svg" type="image/svg+xml" sizes="any">
<style>
  :root {
    --bg: #0d1117;
    --panel: #161b22;
    --panel2: #1f2630;
    --border: #30363d;
    --hover-border: #48505a;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #2f81f7;
    --dl-text: #58a6ff;
    --green: #3fb950;
    --yellow: #d29922;
    --red: #f85149;
    --shadow: rgba(0,0,0,0.55);
  }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.45;
  }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 14px; }
  .topbar {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 12px 16px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
    margin-bottom: 12px;
  }
  #downloadsView .topbar, #fastdlFiles .topbar { position: relative; padding-right: 60px; }
  .fastdl-settings-button {
    position: absolute; top: 10px; right: 12px; width: 36px; height: 34px;
    display: grid; place-items: center; padding: 0; font-size: 21px; line-height: 1;
  }
  #downloadsView .topbar { padding-inline-end: 176px; }
  .fastdl-header-actions {
    position: absolute; top: 10px; right: 12px;
    display: flex; align-items: center; gap: 6px;
  }
  .fastdl-header-actions .fastdl-settings-button { position: static; flex: none; }
  #fastdlUpdateBtn {
    display: inline-flex; align-items: center; gap: 5px; height: 34px; padding: 0 9px;
    border-color: var(--yellow); color: var(--text); white-space: nowrap; font-size: 12px;
  }
  #fastdlUpdateBtn[hidden] { display: none; }
  #fastdlUpdateBtn[data-state="available"] { background: color-mix(in srgb, var(--yellow) 18%, var(--panel)); }
  #fastdlUpdateBtn[data-state="busy"] { opacity: .7; }
  #downloadsView .aq-shell #fastdlUpdateBtn { width: 100%; justify-content: center; }
  html[data-ui="n-aurora"] #downloadsView .aq-shell #fastdlUpdateBtn {
    box-sizing: border-box; min-width: 0; max-width: 100%; height: auto; min-height: 40px;
    padding: 8px; line-height: 1.25; white-space: normal; text-align: center; overflow-wrap: anywhere;
  }
  #fileManagerBtn {
    height: 34px; padding: 0 8px; white-space: nowrap;
    background: #1d4ed8; border-color: #1d4ed8; color: #fff; font-size: 12px;
  }
  #fileManagerBtn.fastdl-screen-switch:not(:disabled):is(:hover, :focus-visible),
  #fastdlFiles .fastdl-screen-switch:not(:disabled):is(:hover, :focus-visible) {
    background: color-mix(in srgb, var(--solid, var(--panel)) 85%, var(--accent));
    border-color: var(--accent); color: var(--text);
  }
  @media (hover: hover) and (pointer: fine) {
    :where(#downloadsView, #fastdlFiles, #settingsModal) button:not(:disabled):hover {
      box-shadow: 0 3px 10px color-mix(in srgb, var(--accent) 19%, transparent);
    }
  }
  @media (hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference) {
    :where(#downloadsView, #fastdlFiles, #settingsModal) button {
      transition: translate 150ms ease-out, box-shadow 150ms ease-out,
                  background-color 150ms ease-out, border-color 150ms ease-out, color 150ms ease-out;
    }
    :where(#downloadsView, #fastdlFiles, #settingsModal) button:not(:disabled):hover { translate: 0 -1px; }
    :where(#downloadsView, #fastdlFiles, #settingsModal) button:not(:disabled):active { translate: 0; }
  }
  @media (max-width: 700px) {
    #downloadsView .topbar { padding-top: 52px; padding-inline-end: 12px; }
    #downloadsView .brand { flex-wrap: wrap; }
  }
  @media (min-width: 800px) {
    html[data-ui="sidebar"] #downloadsView .topbar { padding: 52px 10px 10px; }
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 17px; }
  #fastdlFiles .brand { flex-wrap: wrap; }
  .fastdl-brand-name { display: inline-flex; align-items: center; gap: 10px; }
  .fastdl-brand-name::before {
    content: ""; flex: 0 0 32px; width: 32px; height: 32px; border-radius: 10px;
    background: url("/favicon.svg") center / contain no-repeat;
  }
  .pill { background: var(--panel2); border: 1px solid var(--border); padding: 4px 10px; border-radius: 999px; font-size: 12px; color: var(--muted); }
  .pill strong { color: var(--green); }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .ctrl-group {
    display: flex; align-items: center; gap: 6px; background: var(--panel2);
    border: 1px solid var(--border); padding: 4px 8px; border-radius: 8px; font-size: 12px;
  }
  .ctrl-group label { color: var(--muted); white-space: nowrap; }
  select, input[type="number"], input[type="text"], textarea {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 8px; font-size: 13px; outline: none;
  }
  select:focus, input:focus, textarea:focus { border-color: var(--accent); }
  button {
    background: var(--panel2); color: var(--text); border: 1px solid var(--border);
    border-radius: 7px; padding: 6px 12px; font-size: 13px; font-weight: 600; cursor: pointer;
  }
  button:hover { border-color: var(--muted); }
  .fastdl-folder-icon {
    display: inline-block; position: relative; width: 14px; height: 10px;
    margin-right: 4px; border: 1.5px solid currentColor; border-radius: 2px; vertical-align: -1px;
  }
  .fastdl-folder-icon::before {
    content: ""; position: absolute; top: -4px; left: -1px; width: 6px; height: 3px;
    background: currentColor; border-radius: 2px 2px 0 0;
  }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { filter: brightness(1.1); }
  button.danger { color: var(--red); }
  button.danger-solid { background: var(--red); border-color: var(--red); color: #fff; }
  button.danger-solid:hover { filter: brightness(1.1); }
  #settingsModal #restartBtn {
    background: var(--red); border-color: var(--red); color: #fff;
  }
  #settingsModal #restartBtn:not(:disabled):hover { filter: brightness(1.1); }

  /* Multi-Select Bar */
  .select-bar {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 9px 14px; margin-bottom: 10px; display: none; flex-wrap: wrap;
    align-items: center; justify-content: space-between; gap: 10px;
  }
  .select-left { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .chk-wrap { display: flex; align-items: center; gap: 8px; cursor: pointer; font-weight: 600; font-size: 13px; user-select: none; }
  .chk-wrap input[type="checkbox"], .task-chk {
    width: 16px; height: 16px; accent-color: var(--accent); cursor: pointer; flex-shrink: 0;
  }
  .select-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .select-actions button, .select-left button { padding: 4px 10px; font-size: 12px; }

  .task-list { display: flex; flex-direction: column; gap: 8px; }
  .empty {
    background: var(--panel); border: 1px dashed var(--border); border-radius: 10px;
    padding: 40px 20px; text-align: center; color: var(--muted);
  }
  .task-row {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 12px 14px; transition: border-color 0.15s, background-color 0.15s; user-select: none;
  }
  .task-row:hover { border-color: var(--hover-border); }
  .task-row.selected { border-color: var(--accent); background: rgba(47, 129, 247, 0.08); }
  .row-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
  .row-title { display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1; }
  .fname { font-weight: 600; font-size: 14px; word-break: break-all; }
  .badge { font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; text-transform: uppercase; flex-shrink: 0; }
  .b-downloading { background: rgba(47,129,247,0.18); color: var(--dl-text); }
  .b-queued { background: rgba(139,148,158,0.18); color: var(--muted); }
  .b-paused { background: rgba(210,153,34,0.18); color: var(--yellow); }
  .b-completed { background: rgba(63,185,80,0.18); color: var(--green); }
  .b-error { background: rgba(248,81,73,0.18); color: var(--red); }
  .b-verifying { background: rgba(163,113,247,0.18); color: #a371f7; }
  .verify-note { color: var(--green); font-size: 11px; margin-top: 5px; font-weight: 600; }
  .verify-note.warn { color: var(--yellow); }
  .verify-note.corrupt { color: var(--red); }
  .verify-note.encrypted { color: var(--dl-text); }
  .pbar { width: 100%; height: 7px; background: var(--bg); border-radius: 999px; overflow: hidden; margin-bottom: 8px; }
  .pfill { height: 100%; background: var(--accent); transition: width 0.3s; }
  .pfill.done { background: var(--green); }
  .pfill.err { background: var(--red); }
  .row-meta { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--muted); }
  .row-actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .row-actions button { padding: 3px 9px; font-size: 12px; }
  .err-msg { color: var(--red); font-size: 12px; margin-top: 6px; }
  .hint { color: var(--muted); font-size: 12px; margin-top: 10px; text-align: center; }

  /* Context Menu */
  .ctx {
    position: fixed; z-index: 9999; background: var(--panel); border: 1px solid var(--border);
    border-radius: 8px; padding: 5px; min-width: 190px; box-shadow: 0 10px 28px var(--shadow); display: none;
  }
  .ctx-item {
    padding: 8px 12px; border-radius: 6px; cursor: pointer; font-size: 13px; display: flex; justify-content: space-between;
  }
  .ctx-item:hover { background: var(--accent); color: #fff; }
  .ctx-sep { height: 1px; background: var(--border); margin: 4px 0; }
  .ctx-item.danger { color: var(--red); }
  .ctx-item.danger:hover { background: var(--red); color: #fff; }

  /* Modals */
  .modal-bg {
    position: fixed; inset: 0; background: rgba(0,0,0,0.65); z-index: 9998;
    display: none; align-items: center; justify-content: center; padding: 14px;
  }
  .modal {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    width: 100%; max-width: 540px; padding: 18px;
  }
  .modal h3 { margin-bottom: 12px; font-size: 16px; }
  .field { margin-bottom: 12px; }
  .field label { display: block; color: var(--muted); font-size: 12px; margin-bottom: 5px; }
  .field input, .field textarea { width: 100%; }
  .modal-foot { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
  #settingsModal .modal {
    display: flex; flex-direction: column; overflow: hidden; padding: 0;
    max-width: 560px; max-height: calc(100vh - 28px); max-height: calc(100dvh - 28px);
    border-radius: 16px; background: var(--solid, var(--panel)); box-shadow: 0 16px 48px var(--shadow);
  }
  #settingsModal .settings-head, #settingsModal .modal-foot {
    flex: none; padding: 12px 18px;
  }
  #settingsModal .settings-head { border-bottom: 1px solid var(--border); }
  #settingsModal h3 { margin: 0; font-size: 16px; line-height: 1.25; }
  #settingsModal .settings-body {
    min-height: 0; overflow: auto; overscroll-behavior: contain; padding: 12px 18px;
  }
  #settingsModal .settings-section + .settings-section { margin-top: 10px; }
  #settingsModal .settings-section h4 {
    margin: 0 0 6px; font-size: 12px; font-weight: 650; color: var(--muted);
  }
  #settingsModal .settings-disclosure + .settings-disclosure { margin-top: 8px; }
  #settingsModal .settings-disclosure > summary {
    padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px;
    background: var(--panel2); color: var(--text); cursor: pointer;
    font-size: 13px; font-weight: 650;
  }
  #settingsModal .settings-disclosure > summary:focus-visible {
    outline: 2px solid var(--accent); outline-offset: 2px;
  }
  #settingsModal .settings-disclosure[open] > summary { margin-bottom: 6px; }
  #fastdlDiagnosticsReport {
    display: block; width: 100%; min-height: 9em; box-sizing: border-box;
    padding: 8px; resize: vertical; font: 12px/1.5 monospace;
    color: var(--text); background: var(--panel); border: 1px solid var(--border);
  }
  #fastdlDiagnosticsReport[hidden] { display: none; }
  #fastdlDiagnosticsPathsText { white-space: pre-wrap; overflow-wrap: anywhere; }
  #settingsModal .settings-panel {
    display: grid; gap: 9px; padding: 10px 11px;
    background: var(--panel2); border: 1px solid var(--border); border-radius: 10px;
  }
  #settingsModal .settings-row, #settingsModal .settings-inline {
    display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
  }
  #settingsModal .settings-row { justify-content: space-between; }
  #settingsModal .settings-row > div { flex: 1 1 135px; min-width: 0; }
  #settingsModal label, #settingsModal .settings-label { font-size: 12px; font-weight: 600; }
  #settingsModal .settings-field label { display: block; margin-bottom: 3px; }
  #settingsModal .settings-note {
    display: block; color: var(--muted); font-size: 11px; overflow-wrap: anywhere;
  }
  #settingsModal .settings-note:not(:empty) { margin-top: 3px; }
  #settingsModal .settings-inline .settings-note { margin-top: 0; }
  #settingsModal .settings-pair { display: grid; grid-template-columns: 10rem minmax(0, 1fr); gap: 9px; }
  #settingsModal :is(input:not([type="checkbox"]), select) {
    min-width: 0; min-height: 30px; width: 100%; padding: 4px 8px;
    background: var(--solid, var(--bg)); border-radius: 7px; font-size: 12px;
  }
  #settingsModal select { width: auto; max-width: 100%; }
  #settingsModal .settings-inline > input { flex: 1 1 140px; width: auto; }
  #settingsModal .settings-checks { display: grid; gap: 4px; }
  #settingsModal .settings-checks label {
    display: flex; align-items: center; gap: 7px; width: fit-content; font-weight: 500; cursor: pointer;
  }
  #settingsModal input[type="checkbox"] { flex: none; accent-color: var(--accent); }
  #settingsModal button {
    min-height: 30px; padding: 4px 9px; border-radius: 7px; font-size: 12px; box-shadow: none;
  }
  #settingsModal button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  #settingsModal .modal-foot {
    margin: 0; border-top: 1px solid var(--border); background: var(--solid, var(--panel));
  }
  @media (max-width: 460px) {
    #settingsModal .settings-head, #settingsModal .settings-body, #settingsModal .modal-foot { padding-inline: 12px; }
    #settingsModal .settings-pair { grid-template-columns: minmax(0, 1fr); }
  }
  @media (pointer: coarse) {
    #settingsModal button, #settingsModal :is(input:not([type="checkbox"]), select) { min-height: 40px; }
    #settingsModal .settings-checks label { min-height: 28px; }
  }

  #fastdlHomeProxy[hidden], #fastdlHomeProxy [hidden] { display: none; }
  #fastdlHomeProxy {
    display: grid; grid-template-columns: auto minmax(0, 1fr);
    align-items: center; gap: 12px; width: 100%; max-width: 402px; min-width: 0;
    padding: 8px 11px; border: 1px solid var(--border); border-radius: 12px; background: var(--panel2);
  }
  #fastdlHomeProxy .hp-controls {
    display: flex; align-items: center; gap: 5px;
    padding-inline-end: 9px; border-inline-end: 1px solid var(--border);
  }
  #fastdlHomeProxy button {
    display: inline-flex; align-items: center; justify-content: center; gap: 6px;
    min-height: 30px; padding: 3px 5px; border: 1px solid transparent; background: transparent;
    border-radius: 7px; font-size: 12px; white-space: nowrap;
  }
  #fastdlHomeProxy .hp-controls button:hover:enabled {
    background: color-mix(in srgb, var(--panel2) 75%, var(--accent)); border-color: var(--border);
  }
  #fastdlHomeProxy .hp-state { min-inline-size: 17px; color: var(--muted); font-size: 11px; }
  #fastdlHomeProxy [aria-checked="true"] .hp-state { color: var(--green); }
  #fastdlHomeProxy .hp-label {
    position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap;
  }
  #fastdlHomeProxy .hp-track {
    position: relative; width: 26px; height: 14px; flex: none;
    border-radius: 999px; background: var(--muted);
  }
  #fastdlHomeProxy .hp-track::before {
    content: ""; position: absolute; inset-block-start: 2px; inset-inline-start: 2px;
    width: 10px; height: 10px; border-radius: 50%; background: var(--solid, var(--bg));
  }
  #fastdlHomeProxy [aria-checked="true"] .hp-track { background: var(--green); }
  #fastdlHomeProxy [aria-checked="true"] .hp-track::before { inset-inline-start: 14px; }
  #fastdlHomeProxy .hp-flag { min-width: 29px; }
  #fastdlHomeProxy .hp-flag img { width: 21px; height: auto; border-radius: 3px; }
  #fastdlHomeProxy .hp-readout { min-width: 0; line-height: 1.2; }
  #fastdlHomeProxy .hp-quota-line {
    display: flex; flex-wrap: wrap; column-gap: 5px;
    justify-content: space-between; align-items: baseline;
  }
  #fastdlHomeProxy .hp-quota-caption { color: var(--muted); font-size: 11px; }
  #fastdlHomeProxy button.hp-quota-text:not([hidden]) {
    display: inline; min-height: 0; max-width: 100%; padding: 0;
    background: transparent; box-shadow: none; translate: none; text-align: start;
    color: var(--muted); font-weight: 500; font-variant-numeric: tabular-nums;
  }
  #fastdlHomeProxy .hp-quota-left { color: var(--text); font-weight: 650; }
  #fastdlHomeProxy button.hp-quota-text:hover:enabled { text-decoration: underline; }
  #fastdlHomeProxy progress {
    display: block; width: 100%; height: 5px; margin-top: 5px; border: 0;
    appearance: none; border-radius: 99px; overflow: hidden;
  }
  :is(#fastdlHomeProxy, #fastdlIsp) progress {
    --quota-status: var(--green);
    --quota-track: color-mix(in srgb, var(--border) 80%, var(--accent));
    --quota-fill: linear-gradient(90deg, var(--quota-status) 35%, color-mix(in srgb, var(--quota-status) 72%, var(--accent)));
    background: var(--quota-track);
  }
  :is(#fastdlHomeProxy, #fastdlIsp) progress[data-level="low"] { --quota-status: var(--yellow); }
  :is(#fastdlHomeProxy, #fastdlIsp) progress[data-level="critical"] { --quota-status: var(--red); }
  :is(#fastdlHomeProxy, #fastdlIsp) progress::-webkit-progress-bar { background: var(--quota-track); }
  :is(#fastdlHomeProxy, #fastdlIsp) progress::-webkit-progress-value {
    background: var(--quota-status); background-image: var(--quota-fill); border-radius: 99px;
  }
  :is(#fastdlHomeProxy, #fastdlIsp) progress::-moz-progress-bar {
    background: var(--quota-status); background-image: var(--quota-fill); border-radius: 99px;
  }
  html[data-ui="sidebar"] #fastdlHomeProxy {
    order: 1; grid-template-columns: minmax(0, 1fr); gap: 5px; padding: 6px;
  }
  html[data-ui="sidebar"] #fastdlHomeProxy .hp-controls { border: 0; padding: 0; }
  html:not([data-ui="sidebar"]) #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) {
    display: grid; grid-template-columns: minmax(0, 1fr) minmax(300px, 402px) minmax(0, 1fr); padding: 12px;
  }
  html:not([data-ui="sidebar"]) #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) > .brand {
    display: contents;
  }
  #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) .fastdl-brand-name {
    grid-column: 1; grid-row: 1; justify-self: start;
  }
  #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) .fastdl-header-actions {
    position: static; grid-column: 3; grid-row: 1; justify-self: end;
  }
  #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) > .controls { grid-column: 1 / -1; }
  html:not([data-ui="sidebar"]) #fastdlHomeProxy { grid-column: 2; grid-row: 1; justify-self: center; }
  @media (max-width: 760px) {
    html:not([data-ui="sidebar"]) #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) {
      grid-template-columns: minmax(0, 1fr) auto;
    }
    #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) .fastdl-header-actions { grid-column: 2; }
    html:not([data-ui="sidebar"]) #fastdlHomeProxy { grid-column: 1 / -1; grid-row: 2; }
  }
  @media (max-width: 410px) {
    #fastdlHomeProxy { gap: 7px; padding: 6px; }
    #fastdlHomeProxy .hp-controls { gap: 2px; padding-inline-end: 5px; }
    #fastdlHomeProxy .hp-quota-line { justify-content: flex-start; row-gap: 3px; }
    #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) .fastdl-brand-name { font-size: 18px; gap: 7px; }
    #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) .fastdl-brand-name::before {
      flex-basis: 26px; width: 26px; height: 26px;
    }
    #downloadsView .topbar:has(> #fastdlHomeProxy:not([hidden])) #fileManagerBtn { padding-inline: 6px; }
  }
  @media (pointer: coarse) {
    #fastdlHomeProxy .hp-controls button { min-height: 44px; }
  }
  @media (prefers-reduced-motion: no-preference) {
    #fastdlHomeProxy .hp-track::before { transition: inset-inline-start 150ms ease; }
  }
  .ui-extra { display: none; }
  .ui-quick-controls { display: contents; }
</style>
<link rel="stylesheet" href="/static/fastdl_themes.css?v=12">
<link rel="stylesheet" href="/static/fastdl_isp.css?v=7">
<style media="(max-width: 600px) and (orientation: portrait) and (pointer: coarse)">
  html #downloadsView { padding: 10px 12px 16px; }
  html #downloadsView > #downloadsHeader {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr)) !important;
    grid-area: auto;
    position: relative;
    inset: auto;
    gap: 8px;
    padding: 0;
    margin: 0 0 10px;
    border: 0;
    background: transparent;
  }
  #downloadsHeader > .brand { display: contents; }
  #downloadsView #downloadsHeader .fastdl-brand-name {
    grid-column: 1 / 4;
    grid-row: 1 !important;
    order: -6;
    font-size: 21px;
    gap: 7px;
  }
  #downloadsView #downloadsHeader .fastdl-brand-name::before { flex-basis: 28px; width: 28px; height: 28px; }
  #downloadsView #downloadsHeader .fastdl-header-actions {
    grid-column: 4 / -1 !important;
    grid-row: 1 !important;
    position: static;
    order: -5;
    justify-self: end;
    gap: 5px;
  }
  #downloadsHeader :is(#fileManagerBtn, #settingsBtn) { min-height: 42px; }
  #downloadsHeader #fileManagerBtn { padding-inline: 8px; }
  #downloadsHeader #settingsBtn { min-width: 42px; }
  #downloadsHeader :is(#fastdlIsp, #fastdlHomeProxy) {
    grid-area: auto / 1 / auto / -1 !important;
    width: 100%;
    max-width: none !important;
    min-block-size: 0 !important;
    justify-self: stretch;
  }
  #downloadsHeader #fastdlIsp { order: -4; }
  #downloadsHeader #fastdlHomeProxy { order: -3; padding: 6px 10px; }
  #downloadsHeader #fastdlHomeProxy:has(.hp-quota-text[hidden]) {
    grid-template-columns: minmax(0, 1fr);
  }
  #downloadsHeader #fastdlHomeProxy:has(.hp-quota-text[hidden]) .hp-controls {
    padding-inline-end: 0;
    border-inline-end: 0;
  }
  #downloadsHeader #fastdlHomeProxy:has(.hp-quota-text[hidden]) .hp-readout { display: none; }
  #downloadsHeader #fastdlIsp .isp-card {
    grid-template-columns: minmax(0, 1fr);
    min-block-size: 0 !important;
    padding: 7px 10px 9px;
    gap: 5px;
  }
  #downloadsHeader #fastdlIsp .isp-controls {
    flex-direction: row;
    justify-content: space-between;
    padding: 0 0 2px;
    border: 0;
    border-bottom: 1px solid var(--border);
  }
  #downloadsHeader #fastdlIsp .isp-logo { width: 29px; height: 29px; }
  #downloadsHeader #fastdlIsp .isp-line { font-size: 11px; }
  #downloadsHeader #fastdlIsp .isp-quota-line { justify-content: space-between; }
  #downloadsHeader > .brand > .pill {
    display: block;
    grid-row: auto !important;
    order: -2;
    align-self: stretch;
    min-width: 0;
    padding: 7px 8px;
    border-radius: 10px;
    font-size: 9px;
    line-height: 1.3;
    letter-spacing: .02em;
    overflow-wrap: anywhere;
  }
  #downloadsHeader > .brand > :nth-child(2) { grid-column: 1 / 3 !important; }
  #downloadsHeader #countPill { grid-column: 3 / 5 !important; }
  #downloadsHeader #diskPill { grid-column: 5 / 7 !important; }
  #downloadsHeader #countPill,
  #downloadsHeader .pill strong {
    font-size: clamp(13px, 4vw, 17px);
    font-variant-numeric: tabular-nums;
    font-weight: 700;
    letter-spacing: -.02em;
  }
  #downloadsHeader .pill strong { display: block; margin-top: 3px; }
  #downloadsHeader #countPill::before {
    content: "Activity";
    display: block;
    margin-bottom: 3px;
    color: var(--muted);
    font-size: 9px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: .02em;
  }
  #downloadsHeader #diskPill::after { margin-top: 4px; height: 3px; }
  #downloadsHeader .ui-filters {
    display: grid;
    grid-area: auto / 1 / auto / -1;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    order: -1;
    gap: 4px;
    margin: 0;
    padding: 3px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--panel);
  }
  #downloadsHeader .ui-filters button {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 1px;
    min-width: 0;
    min-height: 40px;
    padding: 3px 1px;
    border-radius: 7px;
    font-size: 10px;
  }
  #downloadsHeader .ui-filters button span { margin: 0; }
  #downloadsHeader .ui-filters button[aria-pressed="true"] {
    border-color: color-mix(in srgb, var(--border) 60%, var(--accent));
    background: var(--selection, var(--panel2));
    color: var(--text);
  }
  #downloadsView #downloadsHeader > .controls {
    display: grid;
    grid-area: auto / 1 / auto / -1;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    order: 0;
    gap: 6px;
  }
  #downloadsView #downloadsHeader .controls > .primary {
    display: block;
    grid-column: 1 / -1;
    order: 0;
    min-height: 44px;
    margin: 0;
  }
  #downloadsView #downloadsHeader .controls > button:not(.primary) {
    width: 100%;
    height: auto;
    min-height: 44px;
    order: 1;
    padding: 4px;
    font-size: 11px;
  }
  html[data-ui^="n-"] #downloadsView #downloadsHeader .controls > button:not(.primary) {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    font-size: 0;
  }
  html[data-ui^="n-"] #downloadsHeader .controls > button:not(.primary)::after {
    content: attr(aria-label);
    font-size: 10px;
    white-space: nowrap;
  }
  #downloadsHeader .ui-quick-controls {
    grid-column: 1 / -1;
    order: 2;
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1.55fr) minmax(0, 1fr);
    gap: 6px;
  }
  #downloadsHeader .ctrl-group {
    display: grid;
    min-width: 0;
    gap: 2px;
    padding: 5px 7px;
    border-radius: 9px;
  }
  #downloadsHeader .ctrl-group label { font-size: 10px; }
  #downloadsHeader .ctrl-group select { width: 100%; min-width: 0; min-height: 30px; font-size: 11px; }
  #downloadsView .ui-toolbar { margin-bottom: 10px; }
  #downloadsView .ui-toolbar > .primary, #downloadsView .hint { display: none; }
  #downloadsView .task-row.ui-filtered { display: none; }
  #downloadsView .row-actions button { min-height: 38px; }
</style>
<style>html[data-ui="n-aurora"]{--aq-wallpaper:url(data:image/webp;base64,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)}</style>
<style>/* Aurora Settings shares the workspace glass preferences. */
html[data-ui="n-aurora"] #settingsModal{background:rgba(4,9,16,.24);backdrop-filter:none;-webkit-backdrop-filter:none}
html[data-ui="n-aurora"] #settingsModal .modal{--panel:rgba(190,209,222,var(--aq-panel-alpha,.065));--panel2:rgba(196,216,232,var(--aq-panel2-alpha,.1));max-width:640px;border-radius:20px;border-color:rgba(221,239,250,.23);background:linear-gradient(rgba(6,11,18,var(--aq-glass-shade,0)),rgba(6,11,18,var(--aq-glass-shade,0))),linear-gradient(var(--aq-frost-wash,transparent),var(--aq-frost-wash,transparent)),rgba(16,24,33,.62);backdrop-filter:blur(var(--aq-glass-blur,44px)) saturate(115%);-webkit-backdrop-filter:blur(var(--aq-glass-blur,44px)) saturate(115%);box-shadow:inset 0 1px 0 rgba(242,250,255,.2),0 28px 100px rgba(0,0,0,.42)}
html[data-ui="n-aurora"] #settingsModal .settings-head{padding:20px 24px;background:linear-gradient(120deg,rgba(222,243,255,.07),transparent)}
html[data-ui="n-aurora"] #settingsModal .settings-head::before{content:"ROUTER WORKSPACE";display:block;margin-bottom:7px;font-size:9px;letter-spacing:.16em;color:var(--muted)}
html[data-ui="n-aurora"] #settingsModal h3{font-size:22px;font-weight:600;letter-spacing:-.035em}
html[data-ui="n-aurora"] #settingsModal .settings-body{padding:20px 24px}
html[data-ui="n-aurora"] #settingsModal .settings-section+.settings-section{margin-top:18px}
html[data-ui="n-aurora"] #settingsModal .settings-section h4{margin-bottom:9px;font-size:11px;letter-spacing:.06em;color:var(--muted)}
html[data-ui="n-aurora"] #settingsModal .settings-panel{padding:14px;gap:12px;border-radius:13px;background:linear-gradient(135deg,rgba(236,248,255,.045),transparent),var(--panel);border-color:var(--border);box-shadow:inset 0 1px 0 rgba(239,249,255,.07)}
html[data-ui="n-aurora"] #settingsModal :is(input:not([type="range"]):not([type="checkbox"]),select){background:rgba(8,16,24,.25);border:1px solid var(--border);border-radius:9px;min-height:34px;color:var(--text)}
html[data-ui="n-aurora"] #settingsModal :is(input,select):focus-visible{outline:1px solid #9bcbd9;box-shadow:0 0 0 3px rgba(130,209,224,.12)}
html[data-ui="n-aurora"] #settingsModal option{background:var(--solid);color:var(--text)}
html[data-ui="n-aurora"] #settingsModal button{border-radius:9px;min-height:34px;background:var(--panel2);border-color:var(--border);color:var(--text)}
html[data-ui="n-aurora"] #settingsModal button.primary{background:linear-gradient(120deg,#d5e6ed,#adc8d6);border-color:transparent;color:#172630;box-shadow:inset 0 1px 0 rgba(255,255,255,.45),0 4px 18px rgba(163,209,229,.08)}
html[data-ui="n-aurora"] #settingsModal .modal-foot{padding:14px 24px;background:rgba(169,205,225,.045);border-color:var(--border);gap:8px}
@media(max-width:460px){html[data-ui="n-aurora"] #settingsModal :is(.settings-head,.settings-body,.modal-foot){padding-left:14px;padding-right:14px}html[data-ui="n-aurora"] #settingsModal .settings-panel{padding:11px}}
#downloadsView .disk-pill[hidden] { display:none !important; }
#downloadsView #diskSecondaryPill::after {
  content:"";
  display:block;
  margin-top:5px;
  height:4px;
  border-radius:999px;
  background:linear-gradient(to right,var(--accent) var(--disk-used,0%),var(--border) var(--disk-used,0%));
}
.usb-mount-list {
  display:grid;
  gap:8px;
  margin-top:10px;
}
.usb-mount-list .settings-row { min-width:0; gap:8px; }
.usb-mount-list .settings-row > div { min-width:0; overflow-wrap:anywhere; }
.usb-mount-list button { flex:none; }
#usbMountSettings > summary { cursor:pointer; font-weight:600; }
#queueSizeSummary { margin:0; color:var(--muted); font-size:12px; overflow-wrap:anywhere; }
#downloadsHeader > #fastdlAutoSyncControl { grid-column:1/-1; justify-self:start; }
#downloadsView .aq-rail-tools { display:grid; gap:8px; min-width:0; }
#downloadsView .aq-rail-tools > button.primary {
  min-width:0; width:100%; min-height:32px; padding:4px 9px; font-size:12px; text-align:start;
}
#downloadsView .aq-rail-tools .rail-disclosure,
#downloadsView .aq-rail-tools .rail-disclosure > summary { width:100%; }
#downloadsView .aq-rail-tools .rail-disclosure > summary { min-height:32px; }
#downloadsView .aq-shell:has(#fastdlFiles:not([hidden])) .aq-rail-tools > button.primary { display:none; }
.rail-disclosure { position:relative; width:max-content; max-width:100%; min-width:0; }
.rail-disclosure > summary {
  display:flex; align-items:center; gap:6px; min-height:32px; width:max-content; max-width:100%;
  padding:4px 9px; border:1px solid var(--border); border-radius:8px;
  background:var(--solid,var(--bg)); color:var(--text); font-size:12px; list-style:none; cursor:pointer;
}
.rail-disclosure > summary::-webkit-details-marker { display:none; }
.rail-disclosure > summary:hover, .rail-disclosure[open] > summary { border-color:var(--hover-border); }
.rail-disclosure summary svg { width:14px; height:14px; flex:none; }
.rail-disclosure .rail-tool-status { margin-inline-start:auto; color:var(--muted); font-size:11px; }
.rail-disclosure[data-active="true"] .rail-tool-status { color:var(--accent); }
.rail-disclosure .rail-tool-panel {
  position:absolute; z-index:20; inset-block-start:calc(100% + 6px); inset-inline-start:0;
  width:min(340px, calc(100vw - 48px)); box-sizing:border-box; padding:12px;
  border:1px solid var(--border); border-radius:12px; background:var(--solid,var(--bg)); color:var(--text);
  box-shadow:0 12px 24px var(--shadow); font-size:12px; overflow-wrap:anywhere;
}
#downloadsView .aq-rail-tools .rail-tool-panel:not([popover]) { position:static; width:100%; margin-top:6px; }
.rail-disclosure .rail-tool-panel[popover] {
  position:fixed; inset:auto; margin:0; max-width:calc(100vw - 24px);
  max-height:calc(100dvh - 24px); overflow:auto;
}
#fastdlAutoSyncControl .sync-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:10px; }
#fastdlAutoSyncControl .sync-actions[hidden] { display:none; }
#fastdlAutoSyncControl .sync-actions :is(button,select) { padding:5px 8px; border-radius:8px; font-size:12px; }
#fastdlAutoSyncControl .sync-progress { margin:8px 0; }
#fastdlAutoSyncControl .sync-progress progress { display:block; width:100%; height:7px; margin:6px 0; accent-color:var(--accent); }
#fastdlAutoSyncControl :is([data-sync-device],[data-sync-source],[data-sync-amount]) { color:var(--muted); }
#fastdlAutoSyncControl [data-sync-device]:not([hidden]) { margin-top:4px; }
@media (max-width:760px) {
  #downloadsView .aq-rail-tools {
    grid-column:1/-1; grid-template-columns:repeat(3,minmax(0,1fr)); align-items:start; margin-block-start:6px;
  }
}
@media (max-width:480px) {
  #downloadsView .aq-rail-tools > button.primary { min-height:44px; text-align:center; }
  #downloadsView .aq-rail-tools .rail-disclosure > summary {
    display:grid; justify-items:center; align-content:center; gap:0; min-height:44px;
  }
  #downloadsView .aq-rail-tools .rail-disclosure svg { display:none; }
  #downloadsView .aq-rail-tools .rail-tool-status { margin-inline-start:0; }
}
@media (pointer:coarse) {
  .rail-disclosure > summary, #downloadsView .aq-rail-tools .rail-disclosure > summary,
  #downloadsView .aq-rail-tools > button.primary { min-height:44px; }
  #fastdlAutoSyncControl .sync-actions select { font-size:16px; }
}
#archiveTransfer {
  display:grid; gap:6px; padding:10px 12px; border:1px solid var(--border);
  border-radius:12px; background:var(--panel); font-size:12px; overflow-wrap:anywhere;
}
#archiveTransfer[hidden] { display:none; }
#fastdlMoveControl #archiveTransfer { padding:0; border:0; border-radius:0; background:none; }
#archiveTransfer .archive-header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; }
#archiveTransfer .archive-title { flex:1 1 16rem; min-width:0; }
#archiveTransfer .archive-controls,
#archiveTransfer #archivePriorityControl:not([hidden]) {
  display:flex; flex-wrap:wrap; align-items:center; gap:6px;
}
#archiveTransfer .archive-controls :is(button, select) {
  min-height:30px; padding:4px 9px; border:1px solid var(--border);
  border-radius:8px; background:var(--panel2, var(--panel)); color:var(--text); font-size:12px;
  line-height:1.2; white-space:nowrap;
}
#archiveTransfer .archive-controls :is(button, select):not(:disabled):hover {
  border-color:var(--hover-border, var(--accent));
}
#archiveTransfer #archivePriorityControl { color:var(--muted); font-size:12px; }
#archiveTransfer #archiveStartBtn {
  background:color-mix(in srgb, var(--accent) 15%, var(--panel));
  border-color:color-mix(in srgb, var(--accent) 37%, var(--border));
}
@media (pointer:coarse) {
  #archiveTransfer .archive-controls :is(button, select) { min-height:44px; }
  #archiveTransfer .archive-controls select { font-size:16px; }
}
#archiveTransfer .archive-detail { color:var(--muted); }
#archiveTransfer .archive-error { color:var(--danger, #f49898); }
#archiveTransfer progress { width:100%; height:7px; accent-color:var(--accent); }
.usb-combined-free { display:block; margin-top:5px; font-size:10px; color:var(--muted); letter-spacing:normal; }
html[data-ui="n-aurora"] #downloadsView .aq-storage-holder #diskSecondaryPill::after { display:none; }
html[data-ui="n-aurora"] #downloadsView .aq-stats:has(#diskSecondaryPill:not([hidden])) {
  grid-template-columns:repeat(4,minmax(0,1fr));
}
@media (max-width:760px) {
  html[data-ui="n-aurora"] #downloadsView .aq-stats:has(#diskSecondaryPill:not([hidden])) {
    grid-template-columns:repeat(2,minmax(0,1fr));
  }
}
@media (max-width:600px) and (orientation:portrait) and (pointer:coarse) {
  #downloadsHeader > .brand:has(#diskSecondaryPill:not([hidden])) > :is(:nth-child(2),#countPill,#diskPill,#diskSecondaryPill) {
    grid-column:span 3 !important;
  }
}
/* Aurora keeps the touch layout compact on portrait phones. */
@media (max-width:600px) and (orientation:portrait) {
  html[data-ui="n-aurora"] #downloadsView.wrap { padding:8px; }
  html[data-ui="n-aurora"] #downloadsView .aq-rail {
    grid-template-columns:minmax(0,1fr) auto;
    align-items:center;
    gap:6px 8px;
    padding:10px;
  }
  html[data-ui="n-aurora"] #downloadsView .aq-rail-foot { grid-column:2; grid-row:1; }
  html[data-ui="n-aurora"] #downloadsView .aq-brand .fastdl-brand-name { font-size:clamp(16px,5vw,22px); }
  html[data-ui="n-aurora"] #downloadsView .aq-shell #settingsBtn::after { content:none; }
  html[data-ui="n-aurora"] #downloadsView .aq-shell .ui-filters:not([hidden]) {
    display:grid;
    grid-template-columns:repeat(4,minmax(0,1fr));
    gap:3px;
  }
  html[data-ui="n-aurora"] #downloadsView .aq-shell .ui-filters button {
    flex-direction:column;
    justify-content:center;
    gap:2px;
    min-width:0;
    padding:4px 1px;
    font-size:clamp(9px,2.7vw,12px);
  }
  html[data-ui="n-aurora"] #downloadsView .aq-main { padding:10px; gap:10px; }
  html[data-ui="n-aurora"] #downloadsView .aq-heading { gap:8px; }
  html[data-ui="n-aurora"] #downloadsView .aq-heading :is(.aq-eyebrow,.aq-subtitle) { display:none; }
  html[data-ui="n-aurora"] #downloadsView .aq-stats { grid-template-columns:repeat(3,minmax(0,1fr)); gap:5px; }
  html[data-ui="n-aurora"] #downloadsView .aq-stats .pill { padding:8px 6px; font-size:9px; }
  html[data-ui="n-aurora"] #downloadsView .aq-stats .aq-storage-holder > .pill { padding-bottom:19px; }
  html[data-ui="n-aurora"] #downloadsView .aq-storage-holder .aq-meter { inset:auto 6px 6px; }
  html[data-ui="n-aurora"] #downloadsView .aq-storage-holder .pbar { height:7px; }
  html[data-ui="n-aurora"] #downloadsView .aq-stats :is(.pill strong,#countPill) { font-size:clamp(13px,3.8vw,18px); }
  html[data-ui="n-aurora"] #downloadsView .aq-stats .pill strong,
  html[data-ui="n-aurora"] #downloadsView .aq-stats #countPill::before { margin:3px 0; }
  html[data-ui="n-aurora"] #downloadsView .aq-tools { gap:6px; }
  html[data-ui="n-aurora"] #downloadsView .aq-tools .ui-toolbar { flex-basis:130px; }
  html[data-ui="n-aurora"] #downloadsView .aq-shell #uiSearch { font-size:16px; padding:8px; }
  html[data-ui="n-aurora"] #downloadsView :is(.aq-queue,.aq-inspector,.aq-side-panel) { gap:8px; }
  html[data-ui="n-aurora"] #downloadsView .aq-inspector { padding:10px; }
  html[data-ui="n-aurora"] #downloadsView .aq-main > .aq-connections { padding:0; border:0; background:none; box-shadow:none; }
  html[data-ui="n-aurora"] #downloadsView .aq-main > .aq-connections h2 { display:none; }
  html[data-ui="n-aurora"] #downloadsView .aq-connections #fastdlHomeProxy,
  html[data-ui="n-aurora"] #downloadsView .aq-connections .isp-card {
    grid-template-columns:minmax(0,1fr) minmax(0,1.35fr);
    align-items:center;
    gap:6px;
    padding:7px;
  }
  html[data-ui="n-aurora"] #downloadsView .aq-connections .isp-card .isp-controls { flex-wrap:wrap; gap:4px; }
  html[data-ui="n-aurora"] #downloadsView .aq-shell .task-row { padding:10px; }
  html[data-ui="n-aurora"] #downloadsView .aq-shell .row-title { flex-basis:0; }
  html[data-ui="n-aurora"] #downloadsView .task-row .pbar { height:14px; margin-bottom:8px; }
  html[data-ui="n-aurora"] #downloadsView .aq-queue > .settings-row { gap:6px; padding:6px 8px; }
  html[data-ui="n-aurora"] #downloadsView .aq-queue > .settings-row [role="status"] { flex-basis:108px; font-size:12px; }

  html[data-ui="n-aurora"] #downloadsView .aq-shell:has(#fastdlFiles:not([hidden])) > :is(.aq-rail,.aq-inspector) { display:none; }
  html[data-ui="n-aurora"] #downloadsView .aq-center > #fastdlFiles { padding:10px; gap:10px; }
  html[data-ui="n-aurora"] #downloadsView #fastdlFiles .topbar { padding:8px; gap:6px; }
  html[data-ui="n-aurora"] #downloadsView #fastdlFiles .fm-toolbar { padding:8px; gap:6px; }
  html[data-ui="n-aurora"] #downloadsView #fastdlFiles .fm-toolbar .fm-controls { gap:4px; }
  html[data-ui="n-aurora"] #downloadsView #fastdlFiles .fm-toolbar button {
    padding-inline:5px;
    font-size:clamp(10px,2.9vw,13px);
  }
  html[data-ui="n-aurora"] #downloadsView #fastdlFiles .fm-toolbar .fm-summary { flex-basis:100%; min-width:0; }
  html[data-ui="n-aurora"] #downloadsView #fastdlFiles .fm-actions { padding-top:6px; }
}
#fileManagerBtn .fastdl-back-label { display:none; }
@media not all and (max-width:600px) and (orientation:portrait) {
  html[data-ui="n-aurora"] #downloadsView .aq-shell #fastdlFiles .topbar > [data-action="back"],
  html[data-ui="n-aurora"] .aq-shell:has(#fastdlFiles:not([hidden])) #fileManagerBtn :is(.fastdl-folder-icon,.fastdl-files-label) {
    display:none;
  }
  html[data-ui="n-aurora"] .aq-shell:has(#fastdlFiles:not([hidden])) #fileManagerBtn .fastdl-back-label {
    display:inline;
  }
}
</style>
</head>
<body>
<div class="wrap" id="downloadsView">
  <div class="topbar" id="downloadsHeader">
    <div class="fastdl-header-actions">
      <button type="button" id="fastdlUpdateBtn" hidden data-state="checking" aria-live="polite">Checking for updates…</button>
      <button type="button" id="fileManagerBtn" class="fastdl-screen-switch">
        <span class="fastdl-folder-icon" aria-hidden="true"></span> <span class="fastdl-files-label">File Manager</span>
        <span class="fastdl-back-label"><span aria-hidden="true">←</span> Back to Downloads</span>
      </button>
      <button type="button" id="settingsBtn" class="fastdl-settings-button" aria-label="Settings" title="Settings">⚙︎</button>
    </div>
    <div class="hp-toolbar" id="fastdlHomeProxy" aria-label="HomeProxy" hidden>
      <div class="hp-controls">
        <button type="button" class="hp-toggle" role="switch" aria-label="HomeProxy VPN" aria-checked="false" disabled>
          <span class="hp-track" aria-hidden="true"></span>
          <span>VPN</span>
          <span class="hp-state" aria-hidden="true">Checking…</span>
        </button>
        <span class="hp-label" role="status">Checking HomeProxy…</span>
        <button type="button" class="hp-flag" aria-label="Check router public IP" title="Check router public IP">
          <span>IP</span><img alt="" referrerpolicy="no-referrer" hidden>
        </button>
      </div>
      <div class="hp-readout">
        <div class="hp-quota-line">
          <span class="hp-quota-caption" hidden>Data left</span>
          <button type="button" class="hp-quota-text" aria-label="Refresh subscription quota" title="Click to refresh quota">
            <strong class="hp-quota-left">Quota</strong><span class="hp-quota-total"></span>
          </button>
        </div>
        <progress value="0" max="1" aria-label="Subscription data remaining" hidden></progress>
      </div>
    </div>
    <div class="isp-toolbar" id="fastdlIsp" aria-label="ISP Quota" hidden></div>
    <div class="brand">
      <span class="fastdl-brand-name">FastDL</span>
      <span class="pill" title="Received data averaged over the last 3 seconds">Total Speed: <strong id="totalSpeed">0 B/s</strong></span>
      <span class="pill" id="countPill">0 active</span>
      <span class="pill disk-pill" id="diskPill">USB: -</span>
      <span class="pill disk-pill" id="diskSecondaryPill" hidden>Secondary USB: -</span>
    </div>
    <details id="fastdlMoveControl" class="rail-disclosure" hidden>
      <summary>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 12h16m-6-6 6 6-6 6"/></svg>
        <span>Move</span><strong id="fastdlMoveStatus" class="rail-tool-status">Ready</strong>
      </summary>
      <section class="rail-tool-panel" aria-label="Move details"></section>
    </details>
    <details id="fastdlAutoSyncControl" class="rail-disclosure" hidden>
      <summary>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 7v5h-5M4 17v-5h5"/><path d="M6 8a7 7 0 0 1 11-2l3 3m-16 6 3 3a7 7 0 0 0 11-2"/></svg>
        <span>Sync</span><strong class="rail-tool-status" data-sync-label>Checking…</strong>
      </summary>
      <section class="sync-panel rail-tool-panel" aria-label="Auto-sync details">
        <div data-sync-status role="status"></div>
        <div data-sync-device hidden></div>
        <div class="sync-progress" data-sync-progress hidden>
          <div data-sync-source></div>
          <strong data-sync-file></strong>
          <progress max="100" value="0" aria-label="Auto-sync progress"></progress>
          <div data-sync-amount></div>
        </div>
        <div class="sync-actions">
          <button type="button" data-sync-toggle disabled>Pause auto-sync</button>
        </div>
      </section>
    </details>
    <div class="ui-extra ui-filters" role="group" aria-label="Filter downloads">
      <button type="button" data-filter="all" aria-pressed="true">All <span>0</span></button>
      <button type="button" data-filter="downloading" aria-pressed="false">Downloading <span>0</span></button>
      <button type="button" data-filter="completed" aria-pressed="false">Completed <span>0</span></button>
      <button type="button" data-filter="paused" aria-pressed="false">Paused <span>0</span></button>
    </div>
    <div class="controls">
      <div class="ui-quick-controls">
      <div class="ctrl-group">
        <label>Speed Limit:</label>
        <select id="speedPreset" onchange="onSpeedPreset()">
          <option value="0">Unlimited</option>
          <option value="524288">500 KB/s</option>
          <option value="1048576">1 MB/s</option>
          <option value="1572864">1.5 MB/s</option>
          <option value="2097152">2 MB/s</option>
          <option value="2621440">2.5 MB/s</option>
          <option value="3145728">3 MB/s</option>
          <option value="custom">Custom...</option>
        </select>
      </div>
      <div class="ctrl-group">
        <label>Files at once:</label>
        <select id="maxConc" onchange="saveQuick('max_concurrent', this.value)">
          <option value="1">1 (One by One)</option>
          <option value="2">2</option>
          <option value="3">3</option>
          <option value="4">4</option>
          <option value="6">6</option>
          <option value="8">8</option>
        </select>
      </div>
      <div class="ctrl-group">
        <label>Conns / file:</label>
        <select id="defConns" onchange="saveQuick('default_connections', this.value)">
          <option value="1">1</option>
          <option value="4">4</option>
          <option value="8">8</option>
          <option value="12">12</option>
          <option value="16">16</option>
        </select>
      </div>
      </div>
      <button class="primary" onclick="openAddModal()">+ Add Links</button>
      <button id="resumeAllBtn" onclick="globalAction('resume_all')" aria-label="Resume All" title="Resume All">Resume All</button>
      <button id="pauseAllBtn" onclick="globalAction('pause_all')" aria-label="Pause All" title="Pause All">Pause All</button>
      <button onclick="clearDone()" aria-label="Clear Done" title="Clear Done">Clear Done</button>
    </div>
  </div>

  <div class="ui-extra ui-toolbar">
    <input type="text" id="uiSearch" aria-label="Search by filename" placeholder="Search by filename">
    <button class="primary" onclick="openAddModal()">+ Add Links</button>
  </div>
  <div id="storageAlert" style="display:none; background:rgba(248,81,73,0.14); border:1px solid var(--red); color:var(--red); border-radius:10px; padding:10px 14px; margin-bottom:12px; font-weight:600; font-size:13px; align-items:center; justify-content:space-between; gap:10px;">
    <span id="storageAlertText"></span>
    <button type="button" id="switchStorageBtn" onclick="switchStorage()" style="display:none; padding:3px 9px; font-size:12px;">Use Connected USB</button>
  </div>
  <div id="stateAlert" style="display:none; background:rgba(210,153,34,0.14); border:1px solid var(--yellow); color:var(--yellow); border-radius:10px; padding:10px 14px; margin-bottom:12px; font-weight:600; font-size:13px; align-items:center; justify-content:space-between; gap:10px;">
    <span id="stateAlertText"></span>
    <button type="button" onclick="dismissStateWarning()" style="padding:3px 9px; font-size:12px;">Dismiss</button>
  </div>
  <div class="select-bar" id="selectBar">
    <div class="select-left">
      <label class="chk-wrap">
        <input type="checkbox" id="selectAllChk" onchange="toggleSelectAll(this.checked)">
        <span id="selectLabel">Select All (0)</span>
      </label>
      <button id="clearSelBtn" type="button" data-bulk-action="clear" data-bulk-tip="Clear selection" aria-label="Clear selection" style="display:none;" onclick="clearSelection()"><span class="bulk-full">Clear Selection</span><svg class="bulk-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="m9 9 6 6m0-6-6 6"/></svg></button>
    </div>
    <div class="select-actions" id="selectActions" style="display:none;">
      <button id="bulkPauseBtn" type="button" data-bulk-action="pause" data-bulk-tip="Pause selected downloads" aria-label="Pause selected downloads" onclick="bulkAction('pause')" hidden><span class="bulk-full">Pause Selected</span><svg class="bulk-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5v14m6-14v14"/></svg></button>
      <button id="bulkResumeBtn" type="button" data-bulk-action="resume" data-bulk-tip="Resume selected downloads" aria-label="Resume selected downloads" onclick="bulkAction('start')" hidden><span class="bulk-full">Resume Selected</span><svg class="bulk-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m8 5 12 7-12 7z"/></svg></button>
      <button type="button" data-bulk-action="remove" data-bulk-tip="Remove from the list and keep files" aria-label="Remove from the list and keep files" onclick="bulkRemove(false)"><span class="bulk-full">Remove Selected</span><svg class="bulk-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h8m-8 6h8m3-3h6"/></svg></button>
      <button id="bulkDeletePartsBtn" type="button" class="danger-solid" data-bulk-action="delete" data-bulk-tip="Remove from the list and delete partial files" aria-label="Remove from the list and delete partial files" onclick="bulkRemove(true)" hidden><span class="bulk-full">Delete Selected (+ Partial Files)</span><svg class="bulk-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3m3 0-1 13H7L6 7m4 4v5m4-5v5"/></svg></button>
    </div>
  </div>

  <div class="ui-extra ui-table-head" aria-hidden="true">
    <span>Name</span><span>Progress</span><span>Speed</span><span>ETA</span><span>Actions</span>
  </div>
  <div id="queueSizeSummary" hidden></div>
  <div id="archiveTransfer" hidden aria-label="USB archive transfer">
    <div class="archive-header">
      <strong class="archive-title"></strong>
      <div class="archive-controls">
        <label id="archivePriorityControl" hidden>
          Priority
          <select id="archivePriority" aria-label="Move priority">
            <option value="low">Low</option>
            <option value="medium">Medium</option>
            <option value="high">High</option>
          </select>
        </label>
        <button type="button" id="archiveStartBtn" hidden>Start move</button>
        <button type="button" id="archivePauseBtn" aria-label="Pause automatic moves" hidden>Pause auto</button>
      </div>
    </div>
    <progress max="100" value="0" aria-label="Archive copy progress"></progress>
    <span class="archive-detail"></span>
    <span class="archive-error"></span>
  </div>
  <div class="task-list" id="taskList"></div>
  <div class="hint">Tip: Use checkboxes (Shift+Click for range, Ctrl+A for all) to manage or delete multiple items. Right-click any download to refresh expired links.</div>
</div>

<div id="bulkActionTip" role="tooltip" hidden></div>
<!-- Context Menu -->
<div class="ctx" id="ctxMenu">
  <div class="ctx-item" id="ctxToggle" onclick="ctxAction('toggle')">Pause / Resume</div>
  <div class="ctx-item" id="ctxVerify" onclick="ctxAction('verify')">Verify Integrity</div>
  <div class="ctx-item" onclick="ctxAction('updateLink')">Update Link (Refresh URL)</div>
  <div class="ctx-item" onclick="ctxAction('setConns')">Set Connections</div>
  <div class="ctx-sep"></div>
  <div class="ctx-item" onclick="ctxAction('up')">Move Up</div>
  <div class="ctx-item" onclick="ctxAction('down')">Move Down</div>
  <div class="ctx-sep"></div>
  <div class="ctx-item" onclick="ctxAction('remove')">Remove from List</div>
  <div class="ctx-item danger" onclick="ctxAction('delete')">Delete Task & Partial File</div>
</div>

<!-- Add Links Modal -->
<style>
  #addModal > .modal > button { display: none !important; }
  #addModal .dn-modal-foot { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
</style>
<div class="modal-bg" id="addModal">
  <div class="modal">
    <h3>Add Download Links</h3>
    <div id="addFieldsWrap">
      <div class="field">
        <label>URLs (one link per line, or a FitGirl game page):</label>
        <textarea id="addUrls" rows="6" placeholder="https://fitgirl-repacks.site/... or direct/hoster links"></textarea>
      </div>
      <div class="field" style="display:flex; gap:12px; align-items:center;">
        <div style="flex:1;">
          <label>Connections for these files (1-16):</label>
          <input type="number" id="addConns" min="1" max="16" value="12">
        </div>
        <label style="display:flex; align-items:center; gap:6px; margin-top:16px; cursor:pointer;">
          <input type="checkbox" id="addStartNow" checked style="width:auto;"> Start immediately
        </label>
      </div>
    </div>
    <div id="addBrowserStatus" role="status"></div>
    <div id="fkServerChoice" style="display:none; margin-top:10px;">
      <div style="font-size:13px; font-weight:600; margin-bottom:8px;">Multiple servers found on this FitGirl page. Choose one:</div>
      <div id="fkServerButtons" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(140px, 1fr)); gap:8px;"></div>
      <div class="dn-modal-foot">
        <button type="button" onclick="resetAddModalView()">Back</button>
      </div>
    </div>
    <div id="fkPicker" style="display:none; margin-top:10px;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:6px;">
        <span id="fkPickerInfo" style="font-size:12px; font-weight:600;"></span>
        <div style="display:flex; gap:5px;">
          <button type="button" onclick="fkSelectMode('all')">All</button>
          <button type="button" onclick="fkSelectMode('main')">Main Parts</button>
          <button type="button" onclick="fkSelectMode('none')">None</button>
        </div>
      </div>
      <div id="fkList" style="max-height:220px; overflow-y:auto; border:1px solid var(--border); border-radius:8px; padding:6px; display:grid; gap:4px; background:var(--bg);"></div>
      <div id="fkDestination" class="field" hidden></div>
      <div class="dn-modal-foot">
        <button type="button" onclick="resetAddModalView()">Back</button>
        <button type="button" class="primary" id="fkQueueBtn" onclick="submitFileKeeperQueue()">Queue Selected</button>
      </div>
    </div>
    <div class="modal-foot" id="addModalFoot">
      <button onclick="closeModal('addModal')">Cancel</button>
      <button class="primary" id="addDownloadsBtn" onclick="submitAdd()">Add Downloads</button>
    </div>
  </div>
</div>

<!-- Update Link Modal -->
<div class="modal-bg" id="linkModal">
  <div class="modal">
    <h3>Update Download Link</h3>
    <div class="field">
      <label>File:</label>
      <div id="linkFileInfo" style="color:var(--text); font-weight:600; word-break:break-all;"></div>
    </div>
    <div class="field">
      <label>New URL (file size will be verified before resuming):</label>
      <input type="text" id="newLinkInput" placeholder="Paste new download link here...">
    </div>
    <div id="linkModalErr" class="err-msg"></div>
    <div class="modal-foot">
      <button onclick="closeModal('linkModal')">Cancel</button>
      <button class="primary" id="updateLinkBtn" onclick="submitUpdateLink()">Verify & Update Link</button>
    </div>
  </div>
</div>

<!-- Settings Modal -->
<div class="modal-bg" id="settingsModal">
  <div class="modal" role="dialog" aria-labelledby="settingsTitle">
    <header class="settings-head">
      <h3 id="settingsTitle">FastDL Settings</h3>
    </header>
    <div class="settings-body">
      <section class="settings-section">
        <h4>Storage</h4>
        <div class="settings-panel">
          <details id="usbMountSettings" hidden>
            <summary>Connected USB drives</summary>
            <div id="usbMountList" class="usb-mount-list"></div>
            <p id="usbMountStatus" class="settings-note" role="status"></p>
          </details>
          <div class="settings-pair" id="archiveSettings" hidden>
            <div class="settings-field">
              <label for="archiveDrive">Secondary archive drive</label>
              <select id="archiveDrive" disabled><option value="">Off</option></select>
            </div>
            <div class="settings-field">
              <label for="archiveThreshold">Move when primary free space falls below</label>
              <input id="archiveThreshold" type="number" min="1" max="128" step="1" value="8" aria-describedby="archiveUnits">
              <div id="archiveUnits" class="settings-note">GiB free on primary USB</div>
            </div>
          </div>
          <div class="settings-row">
            <div>
              <span class="settings-label">Sync destination on this computer</span>
              <span id="fastdlSyncDestinationStatus" class="settings-note" role="status"></span>
            </div>
            <button type="button" id="fastdlSyncDestination">Choose folder</button>
          </div>
          <div class="settings-row">
            <label for="fastdlAutoSync">Auto-sync completed downloads</label>
            <input id="fastdlAutoSync" type="checkbox" disabled>
          </div>
          <div class="settings-row">
            <label for="fastdlAutoSyncTransport">Sync transport</label>
            <select id="fastdlAutoSyncTransport" disabled>
              <option value="auto">Auto (prefer SMB)</option><option value="https">HTTPS</option><option value="smb">SMB</option>
            </select>
          </div>
          <div class="settings-row">
            <label for="fastdlAutoSyncPriority">Auto-sync priority</label>
            <select id="fastdlAutoSyncPriority" disabled>
              <option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option>
            </select>
          </div>
          <div class="settings-row">
            <label for="fastdlWindowsPair">Windows sync client</label>
            <button type="button" class="button" id="fastdlWindowsPair">Copy pairing code</button>
          </div>
          <div id="fastdlWindowsPairStatus" class="settings-note" role="status"></div>
          <div id="fastdlWindowsPairCodeField" class="settings-field" hidden style="display: none">
            <label for="fastdlWindowsPairCode">Pairing code</label>
            <input id="fastdlWindowsPairCode" readonly autocomplete="off" spellcheck="false">
          </div>
          <div id="fastdlAutoSyncSettingsStatus" class="settings-note" role="status"></div>
          <div class="settings-field">
            <label for="setDir">USB storage folder</label>
            <input type="text" id="setDir" placeholder="Auto-detect USB (&lt;USB&gt;/FastDL)" aria-describedby="activeStorageInfo">
            <div id="activeStorageInfo" class="settings-note"></div>
          </div>
        </div>
      </section>
      <section class="settings-section">
        <h4>Downloads</h4>
        <div class="settings-panel">
          <div class="settings-pair">
            <div class="settings-field">
              <label for="setSpeedKbps">Speed limit (KB/s)</label>
              <input type="number" id="setSpeedKbps" min="0" step="100" aria-describedby="settingsSpeedHint">
              <span id="settingsSpeedHint" class="settings-note">0 = Unlimited</span>
            </div>
            <div class="settings-field">
              <label for="setUA">User-Agent</label>
              <input type="text" id="setUA">
            </div>
          </div>
          <div class="settings-checks">
            <label><input type="checkbox" id="setIgnoreSsl"> Ignore SSL certificate errors</label>
            <label><input type="checkbox" id="setFullArchiveVerify"> Full archive content verification (ZIP / RAR / 7z)</label>
          </div>
        </div>
      </section>
      <section class="settings-section">
        <details class="settings-disclosure">
          <summary>Appearance</summary>
          <div id="fastdlAppearanceSettings" class="settings-panel">
            <div class="settings-row">
              <label for="ispDisplayProvider">Quota provider</label>
              <select id="ispDisplayProvider">
                <option value="etisalat">e&amp; Egypt (Etisalat)</option>
                <option value="we">WE</option>
              </select>
            </div>
          </div>
        </details>
      </section>
      <section class="settings-section">
        <h4>Service</h4>
        <div class="settings-panel">
          <div class="settings-field">
            <label for="setScriptPath">Script path for restart</label>
            <div class="settings-inline">
              <input type="text" id="setScriptPath" placeholder="/root/fastdl/FastDL.py" aria-describedby="scriptPathStatus">
              <button type="button" onclick="validateScriptPath()">Check</button>
            </div>
            <div id="scriptPathStatus" class="settings-note"></div>
          </div>
          <div class="settings-row">
            <div>
              <span class="settings-label">Service control</span>
              <span class="settings-note">Pause active tasks, save state, and restart cleanly</span>
            </div>
            <button type="button" class="danger" id="restartBtn" onclick="restartService()" title="Safe Restart Service">Safe Restart</button>
          </div>
          <div id="restartStatus" class="settings-note" role="status"></div>
          <div class="settings-row">
            <label for="fastdlUpdateChannel" class="settings-label">Update channel</label>
            <select id="fastdlUpdateChannel" disabled>
              <option value="stable">Stable</option>
              <option value="beta">Beta</option>
            </select>
            <button type="button" id="fastdlCheckUpdate">Check for updates</button>
          </div>
          <div id="fastdlUpdateStatus" class="settings-note" role="status"></div>
          <button type="button" id="fastdlSettingsInstallUpdate" hidden></button>
          <div class="settings-row">
            <div>
              <span class="settings-label">Diagnostics</span>
              <span class="settings-note">Check FastDL, the browser extension, and Windows Sync.</span>
            </div>
            <button type="button" id="fastdlDiagnosticsStart">Run checks</button>
            <button type="button" id="fastdlDiagnosticsCopy" hidden>Copy report</button>
          </div>
          <div id="fastdlDiagnosticsStatus" class="settings-note" role="status"></div>
          <textarea id="fastdlDiagnosticsReport" aria-label="Diagnostics report" readonly hidden></textarea>
          <details id="fastdlDiagnosticsPaths" hidden>
            <summary>Storage paths on this router</summary>
            <div class="settings-note" id="fastdlDiagnosticsPathsText"></div>
          </details>
        </div>
      </section>
    </div>
    <footer class="modal-foot">
      <button type="button" id="settingsCancelBtn" onclick="closeModal('settingsModal')">Cancel</button>
      <button type="button" id="settingsSaveBtn" class="primary" onclick="submitSettings()">Save Settings</button>
    </footer>
  </div>
</div>

<script>
let lastState = null;
let ctxTaskId = null;
let editLinkTaskId = null;
let selectedIds = new Set();
let lastClickedId = null;
let lastOrderKey = "";
let pollTimer = null;
let pollCtrl = null;
let activePollId = 0;
let stateEpoch = 0;
let isRestarting = false;

function fmtSize(b) {
  if (!b || b <= 0) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(u.length - 1, Math.floor(Math.log(b) / Math.log(1024)));
  return (b / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 2) + " " + u[i];
}
function fmtEta(remBytes, bps) {
  if (!bps || bps <= 0 || !remBytes || remBytes <= 0) return "-";
  let s = Math.floor(remBytes / bps);
  const h = Math.floor(s / 3600); s %= 3600;
  const m = Math.floor(s / 60); s %= 60;
  return (h > 0 ? h + "h " : "") + String(m).padStart(2, "0") + "m " + String(s).padStart(2, "0") + "s";
}
function esc(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

async function api(path, body, timeoutMs) {
  if (body !== undefined) {
    stateEpoch++;
    if (pollCtrl) {
      try { pollCtrl.abort(); } catch (e) {}
    }
  }
  const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
  const ms = timeoutMs || (path === "/api/task/update_link" ? 25000 : 10000);
  const timer = ctrl ? setTimeout(() => ctrl.abort(), ms) : null;
  const opt = body !== undefined
    ? { method: "POST", headers: {"Content-Type": "application/json", "X-FastDL-UI": "1"}, body: JSON.stringify(body), cache: "no-store" }
    : { headers: {"X-FastDL-UI": "1"}, cache: "no-store" };
  if (ctrl) opt.signal = ctrl.signal;
  try {
    const r = await fetch(path, opt);
    return await r.json();
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function dismissStateWarning() {
  await api("/api/dismiss_warning", {});
  refresh(true);
}

async function switchStorage() {
  if (!confirm("Switch FastDL to the currently connected USB drive?\nTasks from the previous drive will not be modified on it.")) return;
  const res = await api("/api/storage/switch", {});
  if (!res || !res.ok) {
    alert((res && res.error) ? res.error : "Could not switch USB drive.");
    return;
  }
  refresh(true);
}

function scheduleNextRefresh(delayMs) {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  if (isRestarting) return;
  const targetDelay = document.hidden ? Math.max(5000, delayMs) : delayMs;
  pollTimer = setTimeout(() => refresh(false), targetDelay);
}

async function refresh(immediate = true) {
  if (isRestarting) return;
  if (!immediate && pollCtrl !== null) return;
  if (immediate && pollCtrl !== null) {
    try { pollCtrl.abort(); } catch (e) {}
  }
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  const myPollId = ++activePollId;
  const myEpoch = stateEpoch;
  const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
  pollCtrl = ctrl;
  const t0 = Date.now();
  const abortTimer = ctrl ? setTimeout(() => ctrl.abort(), 4000) : null;
  try {
    const opt = { headers: {"X-FastDL-UI": "1"}, cache: "no-store" };
    if (ctrl) opt.signal = ctrl.signal;
    const r = await fetch("/api/state", opt);
    if (!r.ok) throw new Error("HTTP " + r.status);
    const st = await r.json();
    if (myEpoch === stateEpoch && !isRestarting) {
      lastState = st;
      render(st);
      window.fastdlDataNodesState?.(st);
      window.fastdlFuckingFastState?.(st);
    }
  } catch (e) {
  } finally {
    if (abortTimer) clearTimeout(abortTimer);
    if (myPollId === activePollId) {
      pollCtrl = null;
      const elapsed = Date.now() - t0;
      scheduleNextRefresh(Math.max(250, 1000 - elapsed));
    }
  }
}

function receivedBytes(t) {
  return t.status === "downloading" ? Math.max(t.downloaded, t.received || 0) : t.downloaded;
}

function progressPercent(t) {
  return t.total_size > 0 ? Math.min(100, 100 * receivedBytes(t) / t.total_size) : 0;
}

function buildMetaHtml(t) {
  const received = receivedBytes(t);
  const pending = received - t.downloaded;
  const pct = progressPercent(t);
  const pctTxt = pct.toFixed(1) + "%";
  const eta = t.status === "downloading" && t.total_size > received ? fmtEta(t.total_size - received, t.speed) : "-";
  const speedTxt = t.status === "downloading" ? fmtSize(t.speed) + "/s" : "-";
  const pendingTxt = pending ? ` &nbsp;|&nbsp; Written: ${fmtSize(t.downloaded)} · In RAM: ${fmtSize(pending)}` : "";
  const speedTitle = pending ? ` title="${fmtSize(pending)} received and awaiting disk write"` : "";
  return `<span class="ui-inline-meta"><strong>${pctTxt}</strong> &nbsp;|&nbsp; ` +
    `${pending ? "Received: " : ""}${fmtSize(received)} / ${t.total_size > 0 ? fmtSize(t.total_size) : "?"} &nbsp;|&nbsp; ` +
    `Speed: <strong>${speedTxt}</strong> &nbsp;|&nbsp; ` +
    `Conns: ${t.status === "downloading" ? t.active_conns : t.connections} &nbsp;|&nbsp; ` +
    `ETA: ${eta}${pendingTxt}</span><span class="ui-extra ui-speed"${speedTitle}>${speedTxt}</span>` +
    `<span class="ui-extra ui-eta">${eta}</span>` +
    `<span class="aq-phone-meta"><strong>${pctTxt}</strong><span>${fmtSize(received)} / ${t.total_size > 0 ? fmtSize(t.total_size) : "?"}</span>` +
    `<span>Speed <strong>${speedTxt}</strong></span><span>ETA <strong>${eta}</strong></span>` +
    `<span>Connections <strong>${t.status === "downloading" ? t.active_conns : t.connections}</strong></span>` +
    (pending ? `<span>Written <strong>${fmtSize(t.downloaded)}</strong> · In RAM <strong>${fmtSize(pending)}</strong></span>` : "") + `</span>`;
}

function buildActionsHtml(t) {
  const isRun = (t.status === "downloading" || t.status === "queued" || t.status === "verifying");
  const resumeLbl = (t.status === "error" && t.move_failed) ? "Retry Move" : "Resume";
  const resumeCls = (t.status === "error" && t.move_failed) ? ' class="primary"' : "";
  const toggleBtn = isRun
    ? `<button onclick="taskAction('${t.id}','pause')">${t.status === "verifying" ? "Stop Verify" : "Pause"}</button>`
    : (t.status !== "completed" ? `<button${resumeCls} onclick="taskAction('${t.id}','start')">${resumeLbl}</button>` : "");
  const updateBtn = t.status !== "completed"
    ? `<button onclick="openUpdateLink('${t.id}')">Update Link</button>` : "";
  return `${toggleBtn}${updateBtn}` +
    `<button onclick="promptConns('${t.id}')" title="Connections" aria-label="Connections">Conns</button>` +
    `<button class="danger" onclick="deleteTaskPrompt('${t.id}')" title="Remove" aria-label="Remove">Remove</button>`;
}

function getVerifyDisplay(t) {
  const vs = t.verify_status || "";
  if (vs === "corrupt" || vs === "fail") {
    return { cls: "verify-note corrupt", prefix: "Corrupt (Kept): " };
  }
  if (vs === "encrypted") {
    return { cls: "verify-note encrypted", prefix: "Password-Protected: " };
  }
  if (vs === "unverified" || vs === "warn") {
    return { cls: "verify-note warn", prefix: "Unverified: " };
  }
  return { cls: "verify-note", prefix: "Verified: " };
}

const layoutFilters = document.querySelectorAll(".ui-filters [data-filter]");
const layoutSearch = document.getElementById("uiSearch");
let layoutFilter = "all";

function syncLayoutFilter() {
  const query = layoutSearch.value.trim().toLowerCase();
  const counts = {all: 0, downloading: 0, completed: 0, paused: 0};
  for (const row of document.querySelectorAll("#taskList .task-row")) {
    const status = row.dataset.status.split(":")[0];
    counts.all++;
    if (Object.hasOwn(counts, status)) counts[status]++;
    row.classList.toggle("ui-filtered", (layoutFilter !== "all" && status !== layoutFilter) ||
      (query !== "" && !row.querySelector(".fname").textContent.toLowerCase().includes(query)));
  }
  for (const button of layoutFilters) {
    button.lastElementChild.textContent = counts[button.dataset.filter];
    button.setAttribute("aria-pressed", String(layoutFilter === button.dataset.filter));
  }
}

for (const button of layoutFilters) {
  button.addEventListener("click", () => {
    layoutFilter = button.dataset.filter;
    syncLayoutFilter();
  });
}
layoutSearch.addEventListener("input", syncLayoutFilter);

function renderDisk(pill, label, disk) {
  const mounted = disk?.mounted === true;
  const total = mounted ? disk.total : 0;
  const used = total > 0 ? Math.max(0, Math.min(100, 100 * (1 - disk.free / total))) : 0;
  pill.style.setProperty("--disk-used", used + "%");
  pill.dataset.mounted = String(mounted);
  if (!mounted) {
    pill.innerHTML = label + ': <strong style="color:var(--red)">NOT MOUNTED</strong>';
  } else if (total > 0) {
    const color = disk.free < 1073741824 ? "var(--red)" : disk.free < 5368709120 ? "var(--yellow)" : "var(--green)";
    pill.innerHTML = label + ' free: <strong style="color:' + color + '">' + fmtSize(disk.free) + '</strong> / ' + fmtSize(total);
  } else {
    pill.textContent = label + ": -";
  }
}

const archivePauseButton = document.getElementById("archivePauseBtn");
const archiveStartButton = document.getElementById("archiveStartBtn");
const archivePriorityControl = document.getElementById("archivePriorityControl");
const archivePriority = document.getElementById("archivePriority");
archiveStartButton.addEventListener("click", async () => {
  archiveStartButton.disabled = true;
  try {
    const result = await api("/api/archive/start", {});
    if (!result?.ok) throw new Error(result?.error || "Could not start the USB move.");
  } catch (error) {
    alert(error.message);
  } finally {
    await refresh(true);
    archiveStartButton.disabled = false;
  }
});
archivePriority.addEventListener("change", async () => {
  archivePriority.disabled = true;
  try {
    const result = await api("/api/archive/priority", { priority: archivePriority.value });
    if (!result?.ok) throw new Error(result?.error || "Could not change archive transfer priority.");
  } catch (error) {
    alert(error.message);
  } finally {
    await refresh(true);
    archivePriority.value = lastState?.archive_priority || "low";
    archivePriority.disabled = false;
  }
});
archivePauseButton.addEventListener("click", async () => {
  if (!lastState) return;
  archivePauseButton.disabled = true;
  try {
    const result = await api("/api/archive/pause", { paused: !lastState.archive_paused });
    if (!result?.ok) throw new Error(result?.error || "Could not change archive pause state.");
  } catch (error) {
    alert(error.message);
  } finally {
    await refresh(true);
    archivePauseButton.disabled = false;
  }
});

function renderQueueSize(st) {
  const element = document.getElementById("queueSizeSummary");
  let total = 0, remaining = 0, unknown = 0, estimates = 0;
  for (const task of st.tasks) {
    const confirmed = task.size_known ?? task.total_size > 0;
    const size = confirmed ? task.total_size : task.size_hint;
    if (!Number.isFinite(size)) {
      unknown++;
      continue;
    }
    if (!confirmed) estimates++;
    total += size;
    if (task.status !== "completed") remaining += Math.max(0, size - (task.downloaded || 0));
  }
  const notes = [
    fmtSize(total) + (unknown ? " known" : " total"), fmtSize(remaining) + " remaining",
    unknown ? unknown + " unknown" : "", estimates ? estimates + " estimated" : ""
  ];
  element.textContent = notes.filter(Boolean).join(" · ");
  element.hidden = !st.tasks.length;
  const transfer = document.getElementById("archiveTransfer");
  const active = st.archive_progress;
  const progress = transfer.querySelector("progress");
  const error = transfer.querySelector(".archive-error");
  const canPause = Boolean(st.settings.archive_uuid) && location.protocol === "https:";
  transfer.hidden = !canPause && !active && !st.archive_status && !st.archive_error;
  const moveControl = document.getElementById("fastdlMoveControl");
  moveControl.hidden = transfer.hidden || !moveControl.closest(".aq-rail-tools");
  if (moveControl.hidden) moveControl.open = false;
  archivePauseButton.hidden = !canPause;
  archiveStartButton.hidden = !canPause || Boolean(active) || st.archive_paused || st.archive_move_requested;
  archivePriorityControl.hidden = !canPause;
  if (!archivePriority.disabled) archivePriority.value = st.archive_priority || "low";
  const canPauseCurrentMove = active?.phase === "copying" && !st.archive_for_space;
  const pauseAction = st.archive_paused
    ? (active?.phase === "paused" ? "Resume move" : "Resume automatic moves")
    : (canPauseCurrentMove ? "Pause move" : "Pause automatic moves");
  archivePauseButton.textContent = pauseAction.replace("automatic moves", "auto");
  archivePauseButton.setAttribute("aria-label", pauseAction);
  archivePauseButton.title = pauseAction;
  transfer.querySelector(".archive-title").textContent = active
    ? "Primary → Secondary · " + active.filename : st.archive_status || "USB archive";
  progress.hidden = !active;
  error.textContent = st.archive_error || "";
  const detail = transfer.querySelector(".archive-detail");
  const pauseNote = st.archive_paused
    ? (st.archive_for_space ? "Moving automatically to free space for downloads."
      : "Automatic moves are paused unless downloads need space.")
    : "";
  detail.textContent = pauseNote || (canPause && !active && !st.archive_status && !st.archive_error
    ? "No move in progress." : "");
  if (active) {
    const percent = Math.min(active.phase === "finalizing" ? 100 : 99, Math.floor(100 * active.copied / active.total));
    progress.value = percent;
    const phaseNote = active.phase === "finalizing" ? "Saving the copy before freeing primary space."
      : active.phase === "paused" ? "Move paused." : "Original stays on primary during copying.";
    const speed = active.phase === "finalizing" ? "" : "USB move " + fmtSize(active.speed || 0) + "/s";
    const target = st.archive_move_requested ? "Free-space target: " + st.settings.archive_threshold_gib + " GiB" : "";
    detail.textContent = [percent + "%", fmtSize(active.copied) + " / " + fmtSize(active.total), speed, phaseNote, target, pauseNote]
      .filter(Boolean).join(" · ");
  }
  moveControl.dataset.active = String(active?.phase === "copying");
  document.getElementById("fastdlMoveStatus").textContent =
    active?.phase === "copying" ? progress.value + "%" : active?.phase === "finalizing" ? "Saving"
    : st.archive_error ? "Check" : st.archive_paused ? "Paused" : st.archive_move_requested ? "Queued" : "Ready";
}

function taskStatusLabel(task) {
  return task.waiting_space ? "Waiting for space" : task.archived ? "Archived" : task.status;
}

function render(st) {
  renderQueueSize(st);
  document.getElementById("totalSpeed").textContent = fmtSize(st.total_speed) + "/s";
  const active = st.tasks.filter(t => t.status === "downloading").length;
  const queued = st.tasks.filter(t => t.status === "queued").length;
  document.getElementById("countPill").textContent = active + " active" + (queued ? ", " + queued + " waiting" : "");
  const hasRun = st.tasks.some(t => t.status === "downloading" || t.status === "queued" || t.status === "verifying" || t.waiting_space);
  const hasPaused = st.tasks.some(t => t.status === "paused" || t.status === "error");
  const rAllBtn = document.getElementById("resumeAllBtn");
  if (rAllBtn) rAllBtn.disabled = !hasPaused;
  const pAllBtn = document.getElementById("pauseAllBtn");
  if (pAllBtn) pAllBtn.disabled = !hasRun;
  const secondary = document.getElementById("diskSecondaryPill");
  secondary.hidden = !st.secondary_disk;
  renderDisk(document.getElementById("diskPill"), secondary.hidden ? "USB" : "Primary USB", st.storage_ready ? st.disk : null);
  if (!secondary.hidden) {
    renderDisk(secondary, "Secondary USB", st.secondary_disk);
    if (st.storage_ready && st.disk?.mounted && st.secondary_disk.mounted) {
      const combined = document.createElement("span");
      combined.className = "usb-combined-free";
      combined.textContent = fmtSize(st.disk.free + st.secondary_disk.free) + " free across both";
      secondary.append(combined);
    }
  }
  const sa = document.getElementById("storageAlert");
  const saTxt = document.getElementById("storageAlertText");
  const swBtn = document.getElementById("switchStorageBtn");
  if (sa && saTxt) {
    if (!st.storage_ready || st.storage_error) {
      sa.style.display = "flex";
      saTxt.textContent = "Storage warning: " + (st.storage_error || "USB storage is not mounted. Waiting for USB drive...");
      if (swBtn) swBtn.style.display = st.storage_mismatch ? "inline-block" : "none";
    } else {
      sa.style.display = "none";
      saTxt.textContent = "";
      if (swBtn) swBtn.style.display = "none";
    }
  }
  const sw = document.getElementById("stateAlert");
  const swTxt = document.getElementById("stateAlertText");
  if (sw && swTxt) {
    if (st.state_warning) {
      sw.style.display = "flex";
      swTxt.textContent = "Recovery Notice: " + st.state_warning;
    } else {
      sw.style.display = "none";
      swTxt.textContent = "";
    }
  }

  const sp = document.getElementById("speedPreset");
  if (document.activeElement !== sp) {
    const lim = String(st.settings.speed_limit || 0);
    const hasOpt = Array.from(sp.options).some(o => o.value === lim);
    sp.value = hasOpt ? lim : "custom";
  }
  const mc = document.getElementById("maxConc");
  if (document.activeElement !== mc) mc.value = String(st.settings.max_concurrent);
  const dc = document.getElementById("defConns");
  if (document.activeElement !== dc) dc.value = String(st.settings.default_connections);

  const validIds = new Set(st.tasks.map(t => t.id));
  for (const id of Array.from(selectedIds)) {
    if (!validIds.has(id)) selectedIds.delete(id);
  }
  if (lastClickedId && !validIds.has(lastClickedId)) {
    lastClickedId = null;
  }

  const list = document.getElementById("taskList");
  if (!st.tasks.length) {
    lastOrderKey = "";
    list.innerHTML = '<div class="empty">No downloads yet. Click <strong>+ Add Links</strong> to start.</div>';
    syncSelectionUI();
    syncLayoutFilter();
    return;
  }

  const orderKey = st.tasks.map(t => t.id).join(",");
  if (orderKey !== lastOrderKey) {
    lastOrderKey = orderKey;
    let html = "";
    for (const t of st.tasks) {
      const pct = progressPercent(t);
      const pctTxt = pct.toFixed(1) + "%";
      const fillCls = t.status === "completed" ? "pfill done" : (t.status === "error" ? "pfill err" : "pfill");
      const selCls = selectedIds.has(t.id) ? " selected" : "";
      const chkAttr = selectedIds.has(t.id) ? " checked" : "";
      const vd = getVerifyDisplay(t);

      html += `<div class="task-row${selCls}" data-id="${t.id}" data-status="${t.status}:${t.move_failed ? 1 : 0}" oncontextmenu="showCtx(event, '${t.id}')">
        <div class="row-top">
          <div class="row-title">
            <input type="checkbox" class="task-chk" data-id="${t.id}" onclick="onTaskCheck(event, '${t.id}')"${chkAttr}>
            <div class="fname">${esc(t.filename)}</div>
          </div>
          <span class="badge b-${t.status}">${taskStatusLabel(t)}</span>
        </div>
        <div class="pbar"><div class="${fillCls}" style="width:${pctTxt};--p:${pctTxt}"></div></div>
        <div class="row-meta">
          <div class="meta-info">${buildMetaHtml(t)}</div>
          <div class="row-actions">${buildActionsHtml(t)}</div>
        </div>
        <div class="err-msg" style="display:${t.error ? "block" : "none"}">${t.error ? "Error: " + esc(t.error) : ""}</div>
        <div class="${vd.cls}" title="${esc(t.verify_note || "")}" style="display:${t.status === "completed" && t.verify_note ? "block" : "none"}">${t.status === "completed" && t.verify_note ? vd.prefix + esc(t.verify_note) : ""}</div>
      </div>`;
    }
    list.innerHTML = html;
  } else {
    for (const t of st.tasks) {
      const row = list.querySelector('.task-row[data-id="' + t.id + '"]');
      if (!row) continue;
      const pct = progressPercent(t);
      const pctTxt = pct.toFixed(1) + "%";
      const fillCls = t.status === "completed" ? "pfill done" : (t.status === "error" ? "pfill err" : "pfill");

      const fnameEl = row.querySelector(".fname");
      if (fnameEl && fnameEl.textContent !== t.filename) fnameEl.textContent = t.filename;

      const badgeEl = row.querySelector(".badge");
      if (badgeEl) {
        badgeEl.className = "badge b-" + t.status;
        badgeEl.textContent = taskStatusLabel(t);
      }

      const pfillEl = row.querySelector(".pfill");
      if (pfillEl) {
        pfillEl.className = fillCls;
        pfillEl.style.width = pctTxt;
        pfillEl.style.setProperty("--p", pctTxt);
      }

      const metaEl = row.querySelector(".meta-info");
      if (metaEl) metaEl.innerHTML = buildMetaHtml(t);

      const stKey = t.status + ":" + (t.move_failed ? "1" : "0");
      if (row.getAttribute("data-status") !== stKey) {
        row.setAttribute("data-status", stKey);
        const actEl = row.querySelector(".row-actions");
        if (actEl) actEl.innerHTML = buildActionsHtml(t);
      }

      const errEl = row.querySelector(".err-msg");
      if (errEl) {
        errEl.style.display = t.error ? "block" : "none";
        errEl.textContent = t.error ? ("Error: " + t.error) : "";
      }
      const verEl = row.querySelector(".verify-note");
      if (verEl) {
        const showVer = (t.status === "completed" && !!t.verify_note);
        const vd = getVerifyDisplay(t);
        verEl.className = vd.cls;
        verEl.style.display = showVer ? "block" : "none";
        verEl.textContent = showVer ? (vd.prefix + t.verify_note) : "";
        verEl.title = showVer ? t.verify_note : "";
      }
    }
  }
  syncSelectionUI();
  syncLayoutFilter();
}

function onTaskCheck(e, tid) {
  e.stopPropagation();
  const checked = !!e.target.checked;
  if (e.shiftKey && lastClickedId && lastState && lastState.tasks.length) {
    const idx1 = lastState.tasks.findIndex(t => t.id === lastClickedId);
    const idx2 = lastState.tasks.findIndex(t => t.id === tid);
    if (idx1 >= 0 && idx2 >= 0) {
      const lo = Math.min(idx1, idx2);
      const hi = Math.max(idx1, idx2);
      for (let i = lo; i <= hi; i++) {
        if (checked) selectedIds.add(lastState.tasks[i].id);
        else selectedIds.delete(lastState.tasks[i].id);
      }
    }
  } else {
    if (checked) selectedIds.add(tid);
    else selectedIds.delete(tid);
  }
  lastClickedId = tid;
  syncSelectionUI();
}

function toggleSelectAll(checked) {
  if (!lastState) return;
  if (checked) {
    for (const t of lastState.tasks) selectedIds.add(t.id);
  } else {
    selectedIds.clear();
  }
  syncSelectionUI();
}

function clearSelection() {
  selectedIds.clear();
  lastClickedId = null;
  syncSelectionUI();
}

function syncSelectionUI() {
  const total = lastState ? lastState.tasks.length : 0;
  const bar = document.getElementById("selectBar");
  bar.style.display = total > 0 ? "flex" : "none";

  const selCount = selectedIds.size;
  bar.classList.toggle("bulk-sticky", selCount > 1);
  queueBulkBarUpdate();
  const chkAll = document.getElementById("selectAllChk");
  chkAll.checked = total > 0 && selCount === total;
  chkAll.indeterminate = selCount > 0 && selCount < total;

  document.getElementById("selectLabel").textContent =
    selCount > 0 ? (selCount + " of " + total + " selected") : ("Select All (" + total + ")");
  document.getElementById("clearSelBtn").style.display = selCount > 0 ? "inline-block" : "none";
  document.getElementById("selectActions").style.display = selCount > 0 ? "flex" : "none";
  const selectedTasks = (lastState?.tasks || []).filter(t => selectedIds.has(t.id));
  document.getElementById("bulkPauseBtn").hidden = !selectedTasks.some(t => canBulkAction(t, "pause"));
  document.getElementById("bulkResumeBtn").hidden = !selectedTasks.some(t => canBulkAction(t, "start"));
  document.getElementById("bulkDeletePartsBtn").hidden = !selectedTasks.some(t => t.status !== "completed");

  document.querySelectorAll(".task-row").forEach(row => {
    const id = row.getAttribute("data-id");
    const isSel = selectedIds.has(id);
    row.classList.toggle("selected", isSel);
    const chk = row.querySelector(".task-chk");
    if (chk && chk.checked !== isSel) chk.checked = isSel;
  });
}

let bulkBarFrame = 0;
function queueBulkBarUpdate() {
  if (bulkBarFrame) return;
  bulkBarFrame = requestAnimationFrame(() => {
    bulkBarFrame = 0;
    const bar = document.getElementById("selectBar");
    const scrollingPanel = matchMedia("(min-width:1251px)").matches ? bar.closest(".aq-main") : null;
    const top = scrollingPanel
      ? scrollingPanel.getBoundingClientRect().top + parseFloat(getComputedStyle(scrollingPanel).paddingTop) + 8
      : 8;
    const pinned = bar.classList.contains("bulk-sticky") && bar.getClientRects().length > 0
      && bar.getBoundingClientRect().top <= top + 1;
    bar.classList.toggle("bulk-pinned", pinned);
  });
}
window.addEventListener("scroll", queueBulkBarUpdate, { capture: true, passive: true });
window.addEventListener("resize", queueBulkBarUpdate);

function canBulkAction(task, action) {
  if (action === "pause") return task.waiting_space || ["downloading", "queued", "verifying"].includes(task.status);
  return action === "start" && ["paused", "error"].includes(task.status);
}

function mountBulkActionTips() {
  const bar = document.getElementById("selectBar");
  const tip = document.getElementById("bulkActionTip");
  const popover = typeof tip.showPopover === "function";
  if (popover) tip.setAttribute("popover", "manual");
  let owner = null;
  function hide() {
    if (!owner) return;
    owner = null;
    if (popover) tip.hidePopover();
    tip.hidden = true;
  }
  function show(button) {
    if (button.hidden || (!bar.classList.contains("bulk-pinned") && !button.closest(".select-actions"))) return;
    owner = button;
    tip.textContent = button.dataset.bulkTip;
    tip.hidden = false;
    if (popover && !tip.matches(":popover-open")) tip.showPopover();
    const anchor = button.getBoundingClientRect();
    const margin = 8;
    const left = anchor.left + (anchor.width - tip.offsetWidth) / 2;
    const below = anchor.bottom + margin;
    tip.style.left = Math.max(margin, Math.min(left, innerWidth - tip.offsetWidth - margin)) + "px";
    tip.style.top = (below + tip.offsetHeight <= innerHeight - margin
      ? below : Math.max(margin, anchor.top - tip.offsetHeight - margin)) + "px";
  }
  for (const button of bar.querySelectorAll("[data-bulk-tip]")) {
    button.addEventListener("mouseenter", () => show(button));
    button.addEventListener("focus", () => show(button));
    button.addEventListener("mouseleave", () => {
      if (owner === button && !button.matches(":focus-visible")) hide();
    });
    button.addEventListener("blur", () => { if (owner === button) hide(); });
    button.addEventListener("click", hide);
  }
  bar.addEventListener("keydown", event => { if (event.key === "Escape") hide(); });
  window.addEventListener("scroll", hide, { capture: true, passive: true });
  window.addEventListener("resize", hide);
}
mountBulkActionTips();

async function bulkAction(act) {
  const ids = (lastState?.tasks || []).filter(t => selectedIds.has(t.id) && canBulkAction(t, act)).map(t => t.id);
  if (!ids.length) return;
  await api("/api/tasks/" + act, { ids: ids });
  refresh();
}

async function bulkRemove(deleteFiles) {
  const ids = Array.from(selectedIds);
  if (!ids.length) return;
  const tasks = lastState ? lastState.tasks.filter(t => selectedIds.has(t.id)) : [];
  const incompleteCount = tasks.filter(t => t.status !== "completed").length;

  if (deleteFiles) {
    const msg = incompleteCount > 0
      ? `Remove ${ids.length} selected task(s) and delete ${incompleteCount} incomplete .part file(s) from USB?\n(Completed files in the download folder will be kept.)`
      : `Remove ${ids.length} selected completed task(s) from the list?\n(Completed files in the download folder will be kept.)`;
    if (!confirm(msg)) return;
  } else {
    if (!confirm(`Remove ${ids.length} selected task(s) from the list?\n(Files on USB will be kept.)`)) return;
  }

  await api("/api/tasks/remove", { ids: ids, delete_files: deleteFiles });
  for (const id of ids) selectedIds.delete(id);
  lastClickedId = null;
  refresh();
}

function showCtx(e, tid) {
  e.preventDefault();
  ctxTaskId = tid;
  const t = lastState && lastState.tasks.find(x => x.id === tid);
  const tg = document.getElementById("ctxToggle");
  const cv = document.getElementById("ctxVerify");
  if (t) {
    if (t.status === "completed") tg.style.display = "none";
    else {
      tg.style.display = "flex";
      tg.textContent = (t.status === "downloading" || t.status === "queued" || t.status === "verifying") ? "Pause / Stop" : "Resume / Start";
    }
    if (cv) {
      cv.style.display = (t.status === "completed" || t.status === "error") ? "flex" : "none";
    }
  }
  const menu = document.getElementById("ctxMenu");
  menu.style.display = "block";
  const x = Math.min(e.clientX, window.innerWidth - 210);
  const y = Math.min(e.clientY, window.innerHeight - 280);
  menu.style.left = Math.max(8, x) + "px";
  menu.style.top = Math.max(8, y) + "px";
}

window.addEventListener("click", () => { document.getElementById("ctxMenu").style.display = "none"; });
window.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    document.getElementById("ctxMenu").style.display = "none";
    ["addModal", "linkModal", "settingsModal"].forEach(closeModal);
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a") {
    const tag = (document.activeElement && document.activeElement.tagName) || "";
    const modalOpen = ["addModal", "linkModal", "settingsModal"].some(
      id => document.getElementById(id).style.display === "flex"
    );
    if (!modalOpen && tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") {
      if (lastState && lastState.tasks.length) {
        e.preventDefault();
        toggleSelectAll(true);
      }
    }
  }
});

async function ctxAction(act) {
  const tid = ctxTaskId;
  if (!tid) return;
  const t = lastState && lastState.tasks.find(x => x.id === tid);
  if (act === "toggle" && t) {
    await taskAction(tid, (t.status === "downloading" || t.status === "queued" || t.status === "verifying") ? "pause" : "start");
  } else if (act === "verify") {
    const res = await api("/api/task/verify", { id: tid });
    if (!res || !res.ok) alert((res && res.error) ? res.error : "Could not start verification.");
    refresh();
  } else if (act === "updateLink") {
    openUpdateLink(tid);
  } else if (act === "setConns") {
    promptConns(tid);
  } else if (act === "up" || act === "down") {
    await api("/api/task/move", { id: tid, dir: act });
    refresh();
  } else if (act === "remove") {
    await api("/api/task/remove", { id: tid, delete_files: false });
    selectedIds.delete(tid);
    refresh();
  } else if (act === "delete") {
    if (confirm("Remove task and delete incomplete file from USB?")) {
      await api("/api/task/remove", { id: tid, delete_files: true });
      selectedIds.delete(tid);
      refresh();
    }
  }
}

async function taskAction(tid, act) {
  await api("/api/task/" + act, { id: tid });
  refresh();
}

async function deleteTaskPrompt(tid) {
  const t = lastState && lastState.tasks.find(x => x.id === tid);
  if (t && t.status === "completed") {
    await api("/api/task/remove", { id: tid, delete_files: false });
  } else if (confirm("Also delete the incomplete .part file from USB?\n(Click Cancel to keep files and remove from list only, or OK to delete)")) {
    await api("/api/task/remove", { id: tid, delete_files: true });
  } else {
    await api("/api/task/remove", { id: tid, delete_files: false });
  }
  selectedIds.delete(tid);
  refresh();
}

async function promptConns(tid) {
  const t = lastState && lastState.tasks.find(x => x.id === tid);
  const val = prompt("Connections for this file (1 - 16):", t ? t.connections : 12);
  if (val === null) return;
  await api("/api/task/conns", { id: tid, connections: Number(val) });
  refresh();
}

let fkScannedFiles = [];
let dnScannedFiles = [];
let activePickerHost = "filekeeper";
let fkLastInspectUrl = "";
let fkAnchorIdx = null;
let fitgirlScanId = 0;
const fkDestination = setupGameDestination(document.getElementById("fkDestination"));

function setupGameDestination(field) {
  field.innerHTML = `
    <span style="font-size:12px;font-weight:600">Save to</span>
    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:4px">
      <output style="flex:1;min-width:12ch;overflow-wrap:anywhere" aria-live="polite"></output>
      <button type="button" data-edit>Edit</button>
      <button type="button" data-root>Use Downloads</button>
    </div>
    <input type="text" aria-label="Game folder name" maxlength="100" placeholder="Game folder name" hidden>
  `;
  const output = field.querySelector("output");
  const input = field.querySelector("input");
  const edit = field.querySelector("[data-edit]");
  const root = field.querySelector("[data-root]");
  let page = "", folder = "", suggested = "";
  let generation = 0;

  function show() {
    output.textContent = folder ? "Downloads / " + folder : "Downloads";
    root.textContent = folder ? "Use Downloads" : "Use game folder";
    root.hidden = !folder && !suggested;
  }

  edit.onclick = () => {
    input.hidden = false;
    input.value = folder || suggested;
    input.focus();
    input.select();
  };
  input.onkeydown = event => {
    if (event.key === "Escape") input.hidden = true;
    if (event.key === "Enter") {
      event.preventDefault();
      input.blur();
    }
  };
  root.onclick = () => {
    input.hidden = true;
    folder = folder ? "" : suggested;
    show();
  };

  async function resolve(requested) {
    const result = await api("/api/game-destination", { game_page: page, game_folder: requested });
    if (!result?.ok) throw new Error(result?.error || "Could not check the download folder.");
    return result.game_folder;
  }

  return {
    async open(url) {
      const request = ++generation;
      page = /^https?:\/\/(?:www\.)?fitgirl-repacks\.site\//i.test(url) ? url : "";
      field.hidden = !page;
      input.hidden = true;
      folder = suggested = "";
      const name = page ? await resolve() : "";
      if (request !== generation) return;
      folder = suggested = name;
      show();
    },
    async payload() {
      if (!page) return {};
      if (!input.hidden) {
        const requested = input.value.trim();
        if (!requested) throw new Error("Enter a folder name or choose Use Downloads.");
        folder = await resolve(requested);
        input.hidden = true;
        show();
        if (folder !== requested) throw new Error("Check the updated folder name, then select Queue again.");
      }
      return { game_page: page, game_folder: folder };
    }
  };
}

function resetAddModalView() {
  document.getElementById("addFieldsWrap").style.display = "";
  document.getElementById("addModalFoot").style.display = "";
  document.getElementById("fkServerChoice").style.display = "none";
  document.getElementById("fkPicker").style.display = "none";
  document.getElementById("addBrowserStatus").textContent = "";
}
function openAddModal() {
  fitgirlScanId++;
  document.getElementById("addDownloadsBtn").disabled = false;
  document.getElementById("addUrls").value = "";
  fkScannedFiles = [];
  dnScannedFiles = [];
  activePickerHost = "filekeeper";
  fkLastInspectUrl = "";
  fkAnchorIdx = null;
  document.getElementById("fkList").replaceChildren();
  resetAddModalView();
  if (lastState) document.getElementById("addConns").value = lastState.settings.default_connections;
  document.getElementById("addModal").style.display = "flex";
  document.getElementById("addUrls").focus();
}

let browserDownloadPending = false;

function requestBrowserDownload(data) {
  if (location.protocol !== "https:") {
    return Promise.resolve({ ok: false, error: "Open FastDL over HTTPS to use your browser session." });
  }
  if (browserDownloadPending) {
    return Promise.resolve({ ok: false, error: "A browser download request is already in progress." });
  }
  browserDownloadPending = true;
  const requestId = crypto.randomUUID();
  return new Promise(resolve => {
    function finish(result) {
      clearTimeout(timer);
      window.removeEventListener("message", onMessage);
      browserDownloadPending = false;
      resolve(result);
    }
    function onMessage(event) {
      const message = event.data;
      if (event.source === window && event.origin === location.origin &&
          message?.source === "fastdl-isp-ext" && message.type === "FASTDL_GOFILE_RESULT" &&
          message.requestId === requestId) finish(message.result);
    }
    const timer = setTimeout(() => finish({
      ok: false,
      error: "No reply from the FastDL extension. Check the task list, extension and configured HTTPS address."
    }), 85000);
    window.addEventListener("message", onMessage);
    window.postMessage({ source: "fastdl-page", type: "FASTDL_GOFILE_DOWNLOAD", requestId, ...data }, location.origin);
  });
}

function isGofileUrl(u) {
  return /^https:\/\/(?:[^/]+\.)?gofile\.io\/(?:d\/|download\/web\/)/i.test(u);
}
function isStreamRubyPageUrl(u) {
  return /^https?:\/\/(?:www\.)?streamruby\.com\/d\/[A-Za-z0-9_-]+/i.test(u);
}
function isStreamRubyDirectUrl(u) {
  return /^https?:\/\/[^/]+\.streamruby\.net\//i.test(u);
}
function isDataNodesPageUrl(u) {
  return /^https?:\/\/(?:www\.)?datanodes\.to\//i.test(u);
}
function isFileKeeperPageUrl(u) {
  return /^https?:\/\/(?:www\.)?filekeeper\.net\//i.test(u);
}
function isKnownUniversalPageUrl(u) {
  return isStreamRubyPageUrl(u);
}
function extractStreamRubySourcePage(u) {
  try {
    const p = new URL(u);
    if (!/^[^/]+\.streamruby\.net$/i.test(p.hostname)) return null;
    const m = p.pathname.match(/^\/v\/\d+\/\d+\/([A-Za-z0-9_-]{6,32})\//i);
    return m ? ("https://streamruby.com/d/" + m[1]) : null;
  } catch {
    return null;
  }
}
function formatAcceptLanguage() {
  const langs = Array.isArray(navigator.languages) && navigator.languages.length
    ? navigator.languages.filter(Boolean)
    : [navigator.language || "en-US"];
  return langs.map((l, i) => i === 0 ? l : `${l};q=${Math.max(0.1, (1 - i * 0.1)).toFixed(1)}`).join(",");
}
function browserReqHeaders() {
  return {
    "User-Agent": navigator.userAgent,
    "Accept-Language": formatAcceptLanguage()
  };
}
function hasExtensionBridge() {
  if (location.protocol !== "https:") return Promise.resolve(false);
  const requestId = crypto.randomUUID();
  return new Promise(resolve => {
    function finish(ok) {
      clearTimeout(timer);
      window.removeEventListener("message", onMsg);
      resolve(ok);
    }
    function onMsg(event) {
      const m = event.data;
      if (event.source === window && event.origin === location.origin &&
          m?.source === "fastdl-isp-ext" && m.type === "FASTDL_BRIDGE_READY" &&
          (!m.requestId || m.requestId === requestId)) {
        finish(true);
      }
    }
    const timer = setTimeout(() => finish(false), 350);
    window.addEventListener("message", onMsg);
    window.postMessage({ source: "fastdl-page", type: "FASTDL_BRIDGE_PING", requestId }, location.origin);
  });
}
function requestCachedWireHeaders(url) {
  if (location.protocol !== "https:") return Promise.resolve(null);
  const requestId = crypto.randomUUID();
  return new Promise(resolve => {
    function finish(hdrs) {
      clearTimeout(timer);
      window.removeEventListener("message", onMsg);
      resolve(hdrs || null);
    }
    function onMsg(event) {
      const m = event.data;
      if (event.source === window && event.origin === location.origin &&
          m?.source === "fastdl-isp-ext" && m.type === "FASTDL_WIRE_HEADERS_RESULT" &&
          m.requestId === requestId) {
        finish(m.headers);
      }
    }
    const timer = setTimeout(() => finish(null), 500);
    window.addEventListener("message", onMsg);
    window.postMessage({ source: "fastdl-page", type: "FASTDL_GET_WIRE_HEADERS", requestId, url }, location.origin);
  });
}
function requestUniversalDownload(data) {
  if (location.protocol !== "https:") {
    return Promise.resolve({ ok: false, error: "Open FastDL over HTTPS to use the browser resolver." });
  }
  if (browserDownloadPending) {
    return Promise.resolve({ ok: false, error: "A browser download request is already in progress." });
  }
  browserDownloadPending = true;
  const requestId = crypto.randomUUID();
  return new Promise(resolve => {
    function finish(result) {
      clearTimeout(timer);
      window.removeEventListener("message", onMessage);
      browserDownloadPending = false;
      resolve(result);
    }
    function onMessage(event) {
      const message = event.data;
      if (event.source === window && event.origin === location.origin &&
          message?.source === "fastdl-isp-ext" && message.type === "FASTDL_UNIVERSAL_RESULT" &&
          message.requestId === requestId) finish(message.result);
    }
    const timer = setTimeout(() => finish({
      ok: false,
      error: "No reply from the FastDL extension. Check the extension and configured HTTPS address."
    }), 140000);
    window.addEventListener("message", onMessage);
    window.postMessage({ source: "fastdl-page", type: "FASTDL_UNIVERSAL_DOWNLOAD", requestId, ...data }, location.origin);
  });
}

function openFuckingFastFlow(text) {
  const ffBtn = document.querySelector("#addModal > .modal > button");
  const ffInput = document.getElementById("ff-game");
  const ffScan = document.getElementById("ff-scan");
  if (!ffBtn || !ffInput || !ffScan) {
    return false;
  }
  ffBtn.click();
  ffInput.value = text;
  ffInput.dispatchEvent(new Event("input", { bubbles: true }));
  ffScan.click();
  return true;
}
function showFkPicker(files, host = "filekeeper") {
  activePickerHost = host === "datanodes" ? "datanodes" : "filekeeper";
  if (activePickerHost === "datanodes") dnScannedFiles = files || [];
  else fkScannedFiles = files || [];
  const activeList = files || [];
  fkAnchorIdx = null;
  const list = document.getElementById("fkList");
  list.replaceChildren();
  for (let i = 0; i < activeList.length; i++) {
    const item = activeList[i];
    const row = document.createElement("label");
    row.style.cssText = "display:flex; align-items:center; gap:8px; font-size:12px; cursor:pointer; word-break:break-all;";
    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.className = "fk-chk";
    chk.checked = !/(?:^|[-_.])optional(?:[-_.]|$)/i.test(item.name || "");
    chk.dataset.idx = String(i);
    chk.style.width = "auto";
    chk.addEventListener("click", ev => {
      const idx = Number(chk.dataset.idx);
      if (ev.shiftKey && fkAnchorIdx !== null) {
        const chks = list.querySelectorAll(".fk-chk");
        for (let k = Math.min(fkAnchorIdx, idx); k <= Math.max(fkAnchorIdx, idx); k++) chks[k].checked = chk.checked;
      }
      fkAnchorIdx = idx;
      updateFkPickerInfo();
    });
    const span = document.createElement("span");
    span.textContent = item.name;
    row.append(chk, span);
    list.append(row);
  }
  document.getElementById("addFieldsWrap").style.display = "none";
  document.getElementById("addModalFoot").style.display = "none";
  document.getElementById("fkServerChoice").style.display = "none";
  document.getElementById("fkPicker").style.display = "block";
  updateFkPickerInfo();
}
function updateFkPickerInfo() {
  const chks = document.querySelectorAll("#fkList .fk-chk");
  const sel = Array.from(chks).filter(c => c.checked).length;
  const label = activePickerHost === "datanodes" ? "DataNodes" : "FileKeeper";
  document.getElementById("fkPickerInfo").textContent = `${label}: ${sel} / ${chks.length} selected`;
  document.getElementById("fkQueueBtn").disabled = sel === 0;
}
function fkSelectMode(mode) {
  const activeList = activePickerHost === "datanodes" ? dnScannedFiles : fkScannedFiles;
  document.querySelectorAll("#fkList .fk-chk").forEach(chk => {
    const name = activeList[Number(chk.dataset.idx)]?.name || "";
    if (mode === "all") chk.checked = true;
    else if (mode === "none") chk.checked = false;
    else chk.checked = !/(?:^|[-_.])optional(?:[-_.]|$)/i.test(name);
  });
  fkAnchorIdx = null;
  updateFkPickerInfo();
}
async function chooseMirrorServer(server) {
  const status = document.getElementById("addBrowserStatus");
  if (server === "fuckingfast") {
    if (!openFuckingFastFlow(fkLastInspectUrl)) {
      status.textContent = "FuckingFast requires HTTPS with the FastDL browser extension.";
      return;
    }
  } else {
    const scanId = fitgirlScanId;
    try {
      await fkDestination.open(fkLastInspectUrl);
    } catch (error) {
      status.textContent = error.message;
      return;
    }
    if (scanId !== fitgirlScanId || document.getElementById("addModal").style.display !== "flex") return;
    if (server === "datanodes") {
      status.textContent = `DataNodes: ${dnScannedFiles.length} file(s) found.`;
      showFkPicker(dnScannedFiles, "datanodes");
    } else {
      status.textContent = `FileKeeper: ${fkScannedFiles.length} file(s) found.`;
      showFkPicker(fkScannedFiles, "filekeeper");
    }
  }
}
async function submitFileKeeperQueue() {
  const activeList = activePickerHost === "datanodes" ? dnScannedFiles : fkScannedFiles;
  const hostLabel = activePickerHost === "datanodes" ? "DataNodes" : "FileKeeper";
  const endpoint = activePickerHost === "datanodes" ? "/api/datanodes/queue" : "/api/filekeeper/queue";
  const chosen = Array.from(document.querySelectorAll("#fkList .fk-chk:checked"))
    .map(c => activeList[Number(c.dataset.idx)]).filter(Boolean);
  if (!chosen.length) return;
  const btn = document.getElementById("fkQueueBtn");
  const status = document.getElementById("addBrowserStatus");
  btn.disabled = true;
  status.textContent = `Adding ${chosen.length} ${hostLabel} file(s)...`;
  try {
    const res = await api(endpoint, {
      ...await fkDestination.payload(),
      files: chosen,
      connections: Number(document.getElementById("addConns").value || 12),
      start_now: document.getElementById("addStartNow").checked
    }, 20000);
    if (!res || !res.ok) {
      status.textContent = (res && res.error) ? res.error : `Failed to queue ${hostLabel} files.`;
      btn.disabled = false;
      return;
    }
    closeModal("addModal");
    refresh();
  } catch (e) {
    status.textContent = e.message || "Queue request failed.";
    btn.disabled = false;
  }
}
async function submitAdd() {
  const raw = document.getElementById("addUrls").value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  if (!raw.length) return;
  const conns = Number(document.getElementById("addConns").value || 12);
  const startNow = document.getElementById("addStartNow").checked;
  const btn = document.getElementById("addDownloadsBtn");
  const status = document.getElementById("addBrowserStatus");
  if (raw.length === 1 && isGofileUrl(raw[0])) {
    btn.disabled = true;
    status.textContent = "Connecting to Gofile via browser session...";
    try {
      const result = await requestBrowserDownload({ url: raw[0], connections: conns, startNow });
      if (result.ok) { closeModal("addModal"); refresh(true); }
      else { status.textContent = result.error || "Could not add the Gofile download."; }
    } finally { btn.disabled = false; }
    return;
  }
  if (raw.every(isKnownUniversalPageUrl)) {
    btn.disabled = true;
    try {
      for (let i = 0; i < raw.length; i++) {
        status.textContent = raw.length > 1
          ? `Resolving link ${i + 1} / ${raw.length} via FastDL browser extension...`
          : "Resolving download link via FastDL browser extension...";
        const result = await requestUniversalDownload({ url: raw[i], connections: conns, startNow });
        if (!result.ok) {
          status.textContent = result.error || "Could not resolve the download link.";
          return;
        }
      }
      closeModal("addModal");
      refresh(true);
    } finally { btn.disabled = false; }
    return;
  }
  if (raw.every(u => /^https?:\/\/(?:www\.)?fuckingfast\.co\/[A-Za-z0-9]{8,32}(?:[?#].*)?$/i.test(u))) {
    if (!openFuckingFastFlow(raw.join("\n"))) {
      status.textContent = "FuckingFast requires HTTPS with the FastDL browser extension.";
    }
    return;
  }
  if (raw.length === 1 && /^https?:\/\/(?:www\.)?fitgirl-repacks\.site\/[A-Za-z0-9-]+\/?(?:\?[^#]*)?(?:#.*)?$/i.test(raw[0])) {
    btn.disabled = true;
    status.textContent = "Scanning FitGirl page...";
    const scanId = ++fitgirlScanId;
    try {
      let res = await api("/api/datanodes/inspect", { url: raw[0] }, 30000);
      if (!res || (!res.ok && res.error === "Unknown endpoint")) {
        res = await api("/api/filekeeper/inspect", { url: raw[0] }, 30000);
      }
      if (!res || !res.ok) {
        status.textContent = (res && res.error) ? res.error : "Could not scan FitGirl page.";
        return;
      }
      if (scanId !== fitgirlScanId || document.getElementById("addModal").style.display !== "flex") return;
      fkLastInspectUrl = raw[0];
      fkScannedFiles = res.filekeeper || [];
      dnScannedFiles = res.datanodes || [];
      const ffCount = res.fuckingfast_count || 0;
      const servers = [];
      if (ffCount > 0) servers.push({ id: "fuckingfast", label: `FuckingFast (${ffCount} files)` });
      if (fkScannedFiles.length > 0) servers.push({ id: "filekeeper", label: `FileKeeper (${fkScannedFiles.length} files)` });
      if (dnScannedFiles.length > 0) servers.push({ id: "datanodes", label: `DataNodes (${dnScannedFiles.length} files)` });
      if (servers.length > 1) {
        const box = document.getElementById("fkServerButtons");
        box.replaceChildren();
        for (const srv of servers) {
          const b = document.createElement("button");
          b.type = "button";
          b.className = "primary";
          b.style.padding = "10px";
          b.textContent = srv.label;
          b.onclick = () => chooseMirrorServer(srv.id);
          box.append(b);
        }
        document.getElementById("addFieldsWrap").style.display = "none";
        document.getElementById("addModalFoot").style.display = "none";
        document.getElementById("fkServerChoice").style.display = "block";
        status.textContent = "";
      } else if (servers.length === 1) {
        await chooseMirrorServer(servers[0].id);
      } else {
        status.textContent = "No supported download links found on that FitGirl page.";
      }
    } catch (e) {
      if (scanId === fitgirlScanId) status.textContent = "Scan failed or timed out.";
    } finally {
      if (scanId === fitgirlScanId) btn.disabled = false;
    }
    return;
  }
  btn.disabled = true;
  status.textContent = "Checking link...";
  try {
    const addPayload = { urls: raw, connections: conns, start_now: startNow };
    if (raw.length === 1 && isStreamRubyDirectUrl(raw[0])) {
      const cachedHdrs = await requestCachedWireHeaders(raw[0]);
      const fallbackHdrs = browserReqHeaders();
      const srcPage = extractStreamRubySourcePage(raw[0]);
      let chosenHdrs = cachedHdrs || fallbackHdrs;
      let probe = await api("/api/probe-url", { url: raw[0], req_headers: chosenHdrs }, 15000).catch(() => null);
      if (probe && !probe.ok && cachedHdrs && cachedHdrs["Accept-Language"] !== fallbackHdrs["Accept-Language"]) {
        const probe2 = await api("/api/probe-url", { url: raw[0], req_headers: fallbackHdrs }, 15000).catch(() => null);
        if (probe2 && probe2.ok) {
          probe = probe2;
          chosenHdrs = fallbackHdrs;
        }
      }
      if (probe && !probe.ok && probe.kind === "challenge" && srcPage && await hasExtensionBridge()) {
        status.textContent = "Direct link rejected (403); refreshing via FastDL browser extension...";
        const resolved = await requestUniversalDownload({ url: srcPage, connections: conns, startNow });
        if (resolved.ok) { closeModal("addModal"); refresh(true); return; }
        status.textContent = resolved.error || "Could not refresh the StreamRuby download.";
        return;
      }
      addPayload.req_headers = chosenHdrs;
      if (srcPage) addPayload.source_page = srcPage;
    } else if (raw.length === 1 && !isDataNodesPageUrl(raw[0]) && !isFileKeeperPageUrl(raw[0]) &&
               /^https?:\/\//i.test(raw[0]) && await hasExtensionBridge()) {
      const probe = await api("/api/probe-url", { url: raw[0] }, 15000).catch(() => null);
      if (probe && !probe.ok && (probe.kind === "webpage" || probe.kind === "challenge")) {
        status.textContent = "Page or protection detected; resolving via FastDL browser extension...";
        const resolved = await requestUniversalDownload({ url: raw[0], connections: conns, startNow });
        if (resolved.ok) { closeModal("addModal"); refresh(true); return; }
        status.textContent = resolved.error || "Could not resolve the download link.";
        return;
      }
    } else if (raw.some(isStreamRubyDirectUrl)) {
      addPayload.req_headers = browserReqHeaders();
    }
    status.textContent = "Adding links...";
    const res = await api("/api/add", addPayload, 30000);
    if (!res || !res.ok) {
      status.textContent = (res && res.error) ? res.error : "Failed to add downloads.";
      return;
    }
    closeModal("addModal");
    refresh();
  } catch (e) {
    status.textContent = "Request failed or timed out.";
  } finally {
    btn.disabled = false;
  }
}

function openUpdateLink(tid) {
  editLinkTaskId = tid;
  const t = lastState && lastState.tasks.find(x => x.id === tid);
  document.getElementById("linkFileInfo").textContent = t ? (t.filename + " (" + fmtSize(t.downloaded) + " / " + fmtSize(t.total_size) + ")") : "";
  document.getElementById("newLinkInput").value = "";
  document.getElementById("linkModalErr").textContent = "";
  document.getElementById("updateLinkBtn").disabled = false;
  document.getElementById("linkModal").style.display = "flex";
  document.getElementById("newLinkInput").focus();
}

async function submitUpdateLink(forceFlag) {
  const currentTask = lastState?.tasks.find(task => task.id === editLinkTaskId);
  const typedUrl = document.getElementById("newLinkInput").value.trim();
  const url = typedUrl || currentTask?.source_page || currentTask?.url || "";
  const errEl = document.getElementById("linkModalErr");
  const btn = document.getElementById("updateLinkBtn");
  btn.disabled = true;
  const autoGofile = isGofileUrl(url);
  const autoUniversal = isKnownUniversalPageUrl(url) || (!typedUrl && !!currentTask?.source_page && currentTask.source_page === url);
  errEl.textContent = autoGofile
    ? "Connecting to Gofile via browser session..."
    : (autoUniversal ? "Resolving link via FastDL browser extension..." : "Checking new link...");
  try {
    let res;
    if (autoGofile) {
      res = await requestBrowserDownload({ url, taskId: editLinkTaskId, force: !!forceFlag });
    } else if (autoUniversal) {
      res = await requestUniversalDownload({ url, taskId: editLinkTaskId, force: !!forceFlag });
    } else {
      const payload = { id: editLinkTaskId, url, force: !!forceFlag };
      if (isStreamRubyDirectUrl(url)) {
        const cachedHdrs = await requestCachedWireHeaders(url);
        const fallbackHdrs = browserReqHeaders();
        const srcPage = extractStreamRubySourcePage(url);
        let chosenHdrs = cachedHdrs || fallbackHdrs;
        let probe = await api("/api/probe-url", { url, req_headers: chosenHdrs }, 15000).catch(() => null);
        if (probe && !probe.ok && cachedHdrs && cachedHdrs["Accept-Language"] !== fallbackHdrs["Accept-Language"]) {
          const probe2 = await api("/api/probe-url", { url, req_headers: fallbackHdrs }, 15000).catch(() => null);
          if (probe2 && probe2.ok) {
            probe = probe2;
            chosenHdrs = fallbackHdrs;
          }
        }
        if (probe && !probe.ok && probe.kind === "challenge" && srcPage && await hasExtensionBridge()) {
          errEl.textContent = "Direct link rejected (403); refreshing via FastDL browser extension...";
          res = await requestUniversalDownload({ url: srcPage, taskId: editLinkTaskId, force: !!forceFlag });
        } else {
          payload.req_headers = chosenHdrs;
          if (srcPage) payload.source_page = srcPage;
          res = await api("/api/task/update_link", payload);
        }
      } else if (!isDataNodesPageUrl(url) && !isFileKeeperPageUrl(url) && /^https?:\/\//i.test(url) && await hasExtensionBridge()) {
        const probe = await api("/api/probe-url", { url }, 15000).catch(() => null);
        if (probe && !probe.ok && (probe.kind === "webpage" || probe.kind === "challenge")) {
          errEl.textContent = "Page or protection detected; resolving via FastDL browser extension...";
          res = await requestUniversalDownload({ url, taskId: editLinkTaskId, force: !!forceFlag });
        } else {
          res = await api("/api/task/update_link", payload);
        }
      } else {
        res = await api("/api/task/update_link", payload);
      }
    }
    if (res.ok) {
      closeModal("linkModal");
      refresh();
    } else if (res.can_force && !forceFlag) {
      if (confirm((res.error || "Server metadata changed.") + "\n\nAre you sure this link points to the exact same file? Click OK to force update.")) {
        return await submitUpdateLink(true);
      }
      errEl.textContent = res.error || "Update cancelled.";
    } else {
      errEl.textContent = res.error || "Update failed.";
    }
  } catch (e) {
    errEl.textContent = "Request failed.";
  } finally {
    btn.disabled = false;
  }
}

const usbMountSettings = document.getElementById("usbMountSettings");
const usbMountHandlersAvailable = location.protocol === "https:";
usbMountSettings.hidden = !usbMountHandlersAvailable;

if (usbMountHandlersAvailable) {
  const list = document.getElementById("usbMountList");
  const status = document.getElementById("usbMountStatus");
  let busy = false;

  function renderUSBDrives(drives) {
    list.replaceChildren();
    for (const drive of drives) {
      const row = document.createElement("div");
      row.className = "settings-row";
      const description = document.createElement("div");
      const name = document.createElement("strong");
      name.textContent = drive.label;
      const details = document.createElement("div");
      details.className = "settings-note";
      details.textContent = [drive.total ? fmtSize(drive.total) : "", drive.target,
        drive.connected ? (drive.mounted ? "Mounted" : "Unmounted") : "Disconnected"].filter(Boolean).join(" · ");
      description.append(name, details);
      const button = document.createElement("button");
      button.type = "button";
      const mount = !drive.mounted || drive.restore_pending;
      button.textContent = mount ? "Mount" : "Unmount";
      button.setAttribute("aria-label", button.textContent + " " + drive.label);
      button.disabled = !drive.connected;
      button.addEventListener("click", () => updateUSB(drives, { uuid: drive.uuid, mounted: mount }));
      row.append(description, button);
      list.append(row);
    }
  }

  async function updateUSB(previous, change) {
    if (busy) return;
    busy = true;
    list.querySelectorAll("button").forEach(button => button.disabled = true);
    status.textContent = change ? (change.mounted ? "Mounting…" : "Safely unmounting…") : "Checking USB drives…";
    try {
      let result = await api("/api/files/storage", change, change ? 90000 : undefined);
      if (!result?.ok && change) {
        const error = result?.error || "USB operation failed.";
        result = await api("/api/files/storage");
        previous = result?.ok ? result.drives : previous;
        throw new Error(error);
      }
      if (!result?.ok) throw new Error(result?.error || "Could not read the USB drives.");
      renderUSBDrives(result.drives);
      status.textContent = change ? (change.mounted ? "Mounted." : "Unmounted. You can unplug the drive.")
        : result.drives.length ? "" : "No configured USB drives.";
      if (change) refresh(true);
    } catch (error) {
      renderUSBDrives(previous);
      status.textContent = error.message || "USB operation failed.";
    } finally {
      busy = false;
    }
  }

  usbMountSettings.addEventListener("toggle", () => {
    if (usbMountSettings.open) updateUSB([]);
  });
}

async function loadArchiveSettings() {
  const panel = document.getElementById("archiveSettings");
  const drive = document.getElementById("archiveDrive");
  const threshold = document.getElementById("archiveThreshold");
  if (location.protocol !== "https:") return;
  drive.disabled = true;
  panel.hidden = true;
  try {
    const result = await api("/api/files/storage");
    if (!result?.ok || !lastState) return;
    const selected = lastState.settings.archive_uuid || "";
    drive.replaceChildren(new Option("Off", ""));
    for (const item of result.drives) {
      if (item.target !== lastState.primary_mount) {
        drive.add(new Option(item.label + " · " + item.target, item.uuid));
      }
    }
    if (selected && ![...drive.options].some(option => option.value === selected)) {
      drive.add(new Option("Configured drive (unavailable)", selected));
    }
    drive.value = selected;
    threshold.value = lastState.settings.archive_threshold_gib || 8;
    drive.disabled = false;
    panel.hidden = false;
  } catch (error) {
    // Other settings stay usable if OpenWrt storage controls are unavailable.
  }
}

function openSettingsModal() {
  if (!lastState || isRestarting) return;
  loadArchiveSettings();
  const stEl = document.getElementById("restartStatus");
  if (stEl) stEl.textContent = "";
  const rBtn = document.getElementById("restartBtn");
  if (rBtn) rBtn.disabled = false;
  document.getElementById("setDir").value = lastState.settings.usb_path || "";
  const stInfo = document.getElementById("activeStorageInfo");
  if (stInfo) {
    if (lastState.storage_ready) {
      stInfo.style.color = "var(--muted)";
      stInfo.textContent = "Active: " + (lastState.settings.download_dir || lastState.base_dir || "") + " (temp & state inside base folder)";
    } else {
      stInfo.style.color = "var(--red)";
      stInfo.textContent = lastState.storage_error || "USB storage not mounted";
    }
  }
  document.getElementById("setSpeedKbps").value = Math.round((lastState.settings.speed_limit || 0) / 1024);
  document.getElementById("setUA").value = lastState.settings.user_agent;
  document.getElementById("setIgnoreSsl").checked = !!lastState.settings.ignore_ssl;
  document.getElementById("setFullArchiveVerify").checked = !!lastState.settings.full_archive_verify;
  const spEl = document.getElementById("setScriptPath");
  spEl.value = lastState.settings.script_path || "";
  spEl.placeholder = lastState.active_script_path || "/root/fastdl/FastDL.py";
  const spStatus = document.getElementById("scriptPathStatus");
  if (spStatus) {
    if (lastState.script_exists === false) {
      spStatus.style.color = "var(--red)";
      spStatus.textContent = "⚠ Script not found: " + (lastState.active_script_path || "(none)") + " — enter the correct path and press Check";
    } else if (lastState.active_script_path) {
      spStatus.style.color = "var(--green, #4caf50)";
      spStatus.textContent = "✓ Found: " + lastState.active_script_path;
    } else {
      spStatus.style.color = "var(--muted)";
      spStatus.textContent = "Enter the full path to FastDL.py on your router, e.g. /root/fastdl/FastDL.py";
    }
  }
  const modal = document.getElementById("settingsModal");
  modal.querySelectorAll("details.settings-disclosure[open]").forEach(section => {
    section.open = false;
  });
  modal.style.display = "flex";
  refreshSyncDestination();
}

async function validateScriptPath() {
  const spEl = document.getElementById("setScriptPath");
  const spStatus = document.getElementById("scriptPathStatus");
  const sp = spEl ? spEl.value.trim() : "";
  if (!sp) {
    if (spStatus) { spStatus.style.color = "var(--red)"; spStatus.textContent = "⚠ Please enter a path first."; }
    spEl && spEl.focus();
    return false;
  }
  if (spStatus) { spStatus.style.color = "var(--muted)"; spStatus.textContent = "Checking…"; }
  const res = await api("/api/settings", { script_path: sp });
  if (!res || !res.ok) {
    if (spStatus) { spStatus.style.color = "var(--red)"; spStatus.textContent = "⚠ " + ((res && res.error) ? res.error : "Path rejected by server"); }
    return false;
  }
  if (spStatus) { spStatus.style.color = "var(--green, #4caf50)"; spStatus.textContent = "✓ Path saved and verified: " + sp; }
  if (lastState && lastState.settings) lastState.settings.script_path = sp;
  return true;
}

async function submitSettings() {
  const button = document.getElementById("settingsSaveBtn");
  if (isRestarting || button.disabled) return;
  const kbps = Math.max(0, Number(document.getElementById("setSpeedKbps").value || 0));
  button.disabled = true;
  try {
    const drive = document.getElementById("archiveDrive");
    const threshold = Number(document.getElementById("archiveThreshold").value);
    if (!drive.disabled && (drive.value !== (lastState.settings.archive_uuid || "")
        || threshold !== (lastState.settings.archive_threshold_gib || 8))) {
      if (!Number.isInteger(threshold) || threshold < 1 || threshold > 128) {
        alert("Enter a free-space threshold between 1 and 128 GiB.");
        return;
      }
      const archive = await api("/api/archive", { uuid: drive.value, threshold_gib: threshold });
      if (!archive?.ok) {
        alert(archive?.error || "Could not save archive settings.");
        return;
      }
    }
    const res = await api("/api/settings", {
      usb_path: document.getElementById("setDir").value.trim(),
      speed_limit: Math.round(kbps * 1024),
      user_agent: document.getElementById("setUA").value.trim(),
      ignore_ssl: document.getElementById("setIgnoreSsl").checked,
      full_archive_verify: document.getElementById("setFullArchiveVerify").checked,
      script_path: document.getElementById("setScriptPath").value.trim()
    });
    if (!res?.ok) {
      alert(res?.error || "Failed to save settings.");
      return;
    }
    closeModal("settingsModal");
    refresh();
  } catch (error) {
    alert("Could not save settings. Check the connection and try again.");
  } finally {
    button.disabled = isRestarting;
  }
}

async function onSpeedPreset() {
  const v = document.getElementById("speedPreset").value;
  if (v === "custom") {
    openSettingsModal();
    return;
  }
  await api("/api/settings", { speed_limit: Number(v) });
  refresh();
}

async function saveQuick(key, val) {
  const body = {};
  body[key] = Number(val);
  await api("/api/settings", body);
  refresh();
}

async function clearDone() {
  await api("/api/clear_done", {});
  refresh();
}

async function globalAction(act) {
  const btnId = act === "pause_all" ? "pauseAllBtn" : "resumeAllBtn";
  const btn = document.getElementById(btnId);
  if (btn) btn.disabled = true;
  try {
    await api("/api/" + act, {});
    await refresh();
  } catch (e) {
    if (btn) btn.disabled = false;
  }
}

function closeModal(id) {
  if (id === "settingsModal" && isRestarting) return;
  document.getElementById(id).style.display = "none";
}

async function restartService() {
  if (isRestarting) return;
  // Guard: script path must be known and valid before attempting restart
  const spEl = document.getElementById("setScriptPath");
  const stEl = document.getElementById("restartStatus");
  const sp = spEl ? spEl.value.trim() : "";
  const scriptOk = lastState && lastState.script_exists !== false;
  if (!scriptOk && !sp) {
    stEl.style.color = "var(--red)";
    stEl.textContent = "⚠ Script path not set — enter the path above and press Check first.";
    spEl && spEl.focus();
    return;
  }
  if (!confirm("Safely restart FastDL?\nActive downloads will pause cleanly and automatically resume after restart.")) return;
  const controls = ["restartBtn", "settingsSaveBtn", "settingsCancelBtn"].map(id => document.getElementById(id));
  const previous = lastState?.service_instance_id;
  controls.forEach(button => { button.disabled = true; });
  isRestarting = true;
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  if (pollCtrl) { try { pollCtrl.abort(); } catch (e) {} pollCtrl = null; }
  stEl.style.color = "var(--yellow)";
  stEl.textContent = "Stopping active connections and saving state...";
  let response;
  try {
    response = await api("/api/restart", sp ? { script_path: sp } : {}, 8000);
  } catch (error) {
    // A disconnected POST may still have reached the service.
  }
  if (response && !response.ok) {
    isRestarting = false;
    stEl.style.color = "var(--red)";
    stEl.textContent = response.error || "Restart request failed.";
    controls.forEach(button => { button.disabled = false; });
    scheduleNextRefresh(1000);
    return;
  }
  const oldInstance = response?.service_instance_id || previous;
  stEl.textContent = "Restarting FastDL… Waiting for the service to come back online.";
  const deadline = Date.now() + 90000;
  while (isRestarting && Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 1200));
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3000);
    try {
      const state = await fetch("/api/state", { cache: "no-store", signal: controller.signal });
      if (!state.ok) continue;
      const next = await state.json();
      if (!oldInstance || !next.service_instance_id || next.service_instance_id === oldInstance
          || !next.settings || !Array.isArray(next.tasks)) continue;
      lastState = next;
      isRestarting = false;
      stEl.style.color = "var(--green)";
      stEl.textContent = "FastDL restarted successfully.";
      controls.forEach(button => { button.disabled = false; });
      scheduleNextRefresh(1000);
      render(next);
    } catch (error) {
      // Keep waiting while the old listener is down or the new one is starting.
    } finally {
      clearTimeout(timeout);
    }
  }
  if (isRestarting) {
    isRestarting = false;
    stEl.style.color = "var(--red)";
    stEl.textContent = "FastDL restart could not be confirmed. Check the connection before retrying.";
    controls.forEach(button => { button.disabled = false; });
    scheduleNextRefresh(1000);
  }
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !isRestarting) refresh(true);
});

document.getElementById("settingsBtn").addEventListener("click", openSettingsModal);
const fastdlUpdateButton = document.getElementById("fastdlUpdateBtn");
const channelSelect = document.getElementById("fastdlUpdateChannel");
const updateStatus = document.getElementById("fastdlUpdateStatus");
const settingsInstall = document.getElementById("fastdlSettingsInstallUpdate");
const updateCheck = document.getElementById("fastdlCheckUpdate");
let updateState, updateCheckId = 0, changingChannel = false;
function showUpdateTarget(state) {
  updateState = state?.update_available ? state : null;
  fastdlUpdateButton.hidden = settingsInstall.hidden = !updateState;
  if (updateState) {
    const label = state.rollback ? "Return to Stable" : "Update available";
    fastdlUpdateButton.dataset.state = "available";
    fastdlUpdateButton.textContent = settingsInstall.textContent = `${label} · ${state.latest_version}`;
  }
}
async function checkFastDLUpdate() {
  if (fastdlUpdateButton.disabled || changingChannel) return;
  const checkId = ++updateCheckId;
  try {
    const local = await fetch("/api/update/version", {cache: "no-store"}).then(response => response.json());
    if (checkId !== updateCheckId) return;
    channelSelect.value = local.channel;
    channelSelect.disabled = false;
    const installed = `Installed: ${local.version} (${local.installed_channel})`;
    updateStatus.textContent = installed;
    const response = await fetch("/api/update", { cache: "no-store" });
    const state = await response.json();
    if (checkId !== updateCheckId || fastdlUpdateButton.disabled) return;
    if (!response.ok || !state.ok) throw new Error(state.error || "Update check failed.");
    showUpdateTarget(state);
    updateStatus.textContent = `${installed} · ${state.channel}: ${state.latest_version}`;
  } catch (error) {
    if (checkId === updateCheckId && !fastdlUpdateButton.disabled) {
      showUpdateTarget(null);
      updateStatus.textContent = error.message;
    }
  }
}
async function postFastDLUpdate(body) {
  const response = await fetch("/api/update", {
    method: "POST", headers: { "Content-Type": "application/json", "X-FastDL-UI": "1" },
    body: JSON.stringify(body)
  });
  const result = await response.json();
  if (!response.ok || !result.ok) throw new Error(result.error || "Update request failed.");
  return result;
}
channelSelect.addEventListener("change", async () => {
  ++updateCheckId;
  changingChannel = true;
  channelSelect.disabled = true;
  showUpdateTarget(null);
  try {
    await postFastDLUpdate({action: "channel", channel: channelSelect.value});
  } catch (error) {
    alert(error.message);
  } finally {
    changingChannel = false;
    await checkFastDLUpdate();
  }
});
updateCheck.addEventListener("click", checkFastDLUpdate);
settingsInstall.addEventListener("click", () => fastdlUpdateButton.click());
async function waitForFastDLVersion(version) {
  const deadline = Date.now() + 120000;
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 2000));
    try {
      const response = await fetch("/api/update/version", {
        cache: "no-store", signal: AbortSignal.timeout(4000)
      });
      if (response.ok && (await response.json()).version === version) return;
    } catch (error) {
      // The service may be offline while restarting.
    }
  }
  throw new Error("FastDL could not confirm the update. Reopen this page to check the installed version.");
}
fastdlUpdateButton.addEventListener("click", async () => {
  if (!updateState) return;
  const {latest_version: version, channel, rollback} = updateState;
  const action = rollback ? "Return to" : "Install";
  if (!confirm(`${action} FastDL ${version} (${channel})? FastDL will restart and active downloads will pause.`)) return;
  settingsInstall.disabled = channelSelect.disabled = true;
  fastdlUpdateButton.disabled = true;
  fastdlUpdateButton.dataset.state = "busy";
  fastdlUpdateButton.textContent = "Updating…";
  try {
    const result = await postFastDLUpdate({version, channel});
    await waitForFastDLVersion(result.version);
    location.reload();
  } catch (error) {
    alert(error.message);
    fastdlUpdateButton.disabled = settingsInstall.disabled = false;
    checkFastDLUpdate();
  }
});
checkFastDLUpdate();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) checkFastDLUpdate();
});
const fastdlUpdateTopic = "__FASTDL_UPDATE_TOPIC__";
if (fastdlUpdateTopic) {
  for (const channel of ["stable", "beta"]) {
    const topic = channel === "beta" ? fastdlUpdateTopic.replace(/^fastdl-update-/, "fastdl-beta-") : fastdlUpdateTopic;
    const releaseEvents = new EventSource(`https://ntfy.sh/${topic}/sse`);
    const checkChannel = () => {
      if (channelSelect.value === channel) checkFastDLUpdate();
    };
    releaseEvents.addEventListener("open", checkChannel);
    releaseEvents.addEventListener("message", event => {
      try {
        if (JSON.parse(event.data).event === "message") checkChannel();
      } catch (error) {}
    });
  }
}

const fileManagerButton = document.getElementById("fileManagerBtn");
const syncDestinationButton = document.getElementById("fastdlSyncDestination");
const syncDestinationStatus = document.getElementById("fastdlSyncDestinationStatus");
let syncModule;
function refreshSyncDestination() {
  syncDestinationButton.disabled = true;
  if (window.location.protocol !== "https:" || !window.isSecureContext) {
    syncDestinationStatus.textContent = "Open FastDL over trusted HTTPS to choose a folder.";
    return;
  }
  if (typeof window.showDirectoryPicker !== "function") {
    syncDestinationStatus.textContent = "Folder access is unavailable. In Brave, open brave://flags/#file-system-access-api, select Enabled, and relaunch.";
    return;
  }
  syncModule ??= import("/static/fastdl_sync.js");
  syncModule.then(async sync => {
    const folder = await sync.savedDestination();
    syncDestinationStatus.textContent = folder ? folder.name : "No folder selected";
    syncDestinationButton.disabled = false;
  }).catch(() => {
    syncDestinationStatus.textContent = "Sync is unavailable.";
  });
}
syncDestinationButton.addEventListener("click", async () => {
  try {
    const sync = await syncModule;
    const folder = await sync.chooseDestination();
    syncDestinationStatus.textContent = folder.name;
  } catch (error) {
    if (error.name !== "AbortError") syncDestinationStatus.textContent = error.message;
  }
});
async function openFileManager(restore = false) {
  fileManagerButton.disabled = true;
  try {
    const files = await import("/static/fastdl_files.js?v=addons-8");
    await files.open(document.getElementById("downloadsView"), fileManagerButton, restore);
  } catch (error) {
    if (!restore) alert("File Manager is unavailable. Check that its files are installed alongside FastDL.py.");
  } finally {
    fileManagerButton.disabled = false;
    if (!restore && fileManagerButton.closest(".aq-shell")?.querySelector("#fastdlFiles:not([hidden])")
        && fileManagerButton.getClientRects().length) {
      fileManagerButton.focus({ preventScroll: true });
    }
  }
}
fileManagerButton.addEventListener("click", () => {
  const files = fileManagerButton.closest(".aq-shell")?.querySelector("#fastdlFiles:not([hidden])");
  if (files) files.querySelector('[data-action="back"]').click();
  else openFileManager();
});
if (window.location.protocol === "https:") import("/static/fastdl_homeproxy.js?v=header-4").catch(() => {});
import("/static/fastdl_isp.js?v=10").catch(() => {});
import("/static/fastdl_fuckingfast.js?v=4").catch(() => {});
if (window.location.protocol === "https:") import("/static/fastdl_datanodes.js?v=3").catch(() => {});
import("/static/fastdl_auto_sync.js?v=12").catch(() => {});
import("/static/fastdl_diagnostics.js?v=3").catch(() => {});
try {
  if (localStorage.getItem("fastdl-files-view")) openFileManager(true);
} catch (error) {}

// Tooltips for icon-only buttons (new designs)
function addIconTitles() {
  document.querySelectorAll("#taskList button:not([title]), #downloadsView .controls button:not([title])").forEach(b => {
    b.title = b.textContent.trim();
  });
}
new MutationObserver(addIconTitles).observe(document.getElementById("downloadsView"), { childList: true, subtree: true });
addIconTitles();
refresh(true);
</script>

<script>
function mountAuroraWallpaper(){
 const wallpaper=document.createElement('div');
 wallpaper.className='aq-live-wallpaper';wallpaper.setAttribute('aria-hidden','true');
 wallpaper.innerHTML='<div class="aq-wallpaper-art"></div><div class="aq-wallpaper-light"></div><div class="aq-wallpaper-reflection"></div><div class="aq-wallpaper-shade"></div>';
 const art=wallpaper.querySelector('.aq-wallpaper-art');
 const row=document.createElement('div');row.className='settings-row aq-wallpaper-setting';
 const label=document.createElement('label');label.htmlFor='auroraWallpaperMotion';label.textContent='Live wallpaper';
 const select=document.createElement('select');select.id='auroraWallpaperMotion';
 for(const [value,text]of [['on','Living Glass'],['off','Still wallpaper']]){const option=document.createElement('option');option.value=value;option.textContent=text;select.append(option);}
 let enabled=true;try{enabled=localStorage.getItem('fastdl_aurora_wallpaper_motion')!=='off';}catch{}
 select.value=enabled?'on':'off';row.append(label,select);
 document.body.prepend(wallpaper);
 document.getElementById('fastdlAppearanceSettings').append(row);
 const reduced=matchMedia('(prefers-reduced-motion: reduce)');let paused=true;
 function sync(){
  paused=!enabled||reduced.matches||document.hidden;
  wallpaper.dataset.paused=String(paused);
  if(paused)art.style.translate='0px 0px';
 }
 select.addEventListener('change',()=>{enabled=select.value==='on';try{localStorage.setItem('fastdl_aurora_wallpaper_motion',select.value);}catch{}sync();});
 window.addEventListener('pointermove',e=>{if(!paused)art.style.translate=((e.clientX/innerWidth-.5)*14)+'px '+((e.clientY/innerHeight-.5)*10)+'px';},{passive:true});
 document.addEventListener('pointerleave',()=>art.style.translate='0px 0px');
 reduced.addEventListener('change',sync);document.addEventListener('visibilitychange',sync);sync();
}

mountAuroraWallpaper();
/* Reuses the download and File Manager controls in Aurora. */
function mountAuroraWorkspace(view) {
  const phone=matchMedia('(max-width:760px), (max-width:940px) and (hover:none) and (pointer:coarse)');
  const root=document.documentElement;
  let shell=null, center=null, main=null, fileView=null, flipping=false;
  const phoneScroll={downloads:0,files:0};
  const phoneNav=document.createElement('nav');
  phoneNav.className='aq-phone-nav';
  phoneNav.setAttribute('aria-label','FastDL navigation');
  phoneNav.innerHTML=`
    <button type="button" data-phone-view="downloads" aria-current="page">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/></svg>Downloads
    </button>
    <button type="button" data-phone-view="files">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>Files
    </button>
    <button type="button" data-phone-view="settings"><span class="aq-phone-gear" aria-hidden="true"></span>Settings</button>`;
  const downloadsTab=phoneNav.querySelector('[data-phone-view="downloads"]');
  const filesTab=phoneNav.querySelector('[data-phone-view="files"]');
  downloadsTab.addEventListener('click',()=>{if(fileView&&!fileView.hidden)fileView.querySelector('[data-action="back"]').click();});
  filesTab.addEventListener('click',()=>{if(!fileView||fileView.hidden)fileManagerButton.click();});
  phoneNav.querySelector('[data-phone-view="settings"]').addEventListener('click',openSettingsModal);
  document.body.append(phoneNav);

  function updatePhoneNavigation() {
    const filesOpen=Boolean(fileView&&!fileView.hidden);
    downloadsTab.toggleAttribute('aria-current',!filesOpen);
    filesTab.toggleAttribute('aria-current',filesOpen);
    (filesOpen?filesTab:downloadsTab).setAttribute('aria-current','page');
  }

  function positionWorkspace() {
    root.toggleAttribute('data-fastdl-phone',phone.matches);
    if (!shell) return;
    if (phone.matches) {
      shell.querySelector('.aq-brand').after(fastdlUpdateButton);
    } else {
      shell.querySelector('.aq-rail-foot .fastdl-header-actions').prepend(fastdlUpdateButton);
    }
    const connections=shell.querySelector('.aq-connections');
    const limits=shell.querySelector('.aq-transfer-settings');
    const inspector=shell.querySelector('.aq-inspector');
    const tools=main.querySelector('.aq-phone-tools');
    main.querySelector('#uiSearch').placeholder=phone.matches?'Search files':'Search by filename';
    tools.hidden=!phone.matches;
    if(phone.matches) tools.append(connections,limits);
    else inspector.append(connections,limits);
    updatePhoneNavigation();
  }
  phone.addEventListener('change',positionWorkspace);
  const el=(tag,cls,text)=>{const n=document.createElement(tag);n.className=cls;if(text)n.textContent=text;return n;};
  const move=(node,destination)=>{
    if(node)destination.append(node);
  };
  const transitionSetting=el('div','settings-row aq-transition-setting');
  const transitionLabel=el('label','','File Manager transition');transitionLabel.htmlFor='auroraTransition';
  const transitionPicker=el('select','');transitionPicker.id='auroraTransition';
  for(const [value,text]of [['crack','Eggshell Crack'],['flip','Panel Flip'],['slide','Smooth Slide'],['zoom','Soft Zoom']]){const option=el('option','',text);option.value=value;transitionPicker.append(option);}
  let transition='crack';try{const saved=localStorage.getItem('fastdl_aurora_transition');if(['crack','flip','slide','zoom'].includes(saved))transition=saved;}catch{}
  transitionPicker.value=transition;transitionSetting.append(transitionLabel,transitionPicker);
  document.getElementById('fastdlAppearanceSettings').append(transitionSetting);
  transitionPicker.addEventListener('change',()=>{transition=transitionPicker.value;try{localStorage.setItem('fastdl_aurora_transition',transition);}catch{}});
  async function play(node,frames,options){const a=node.animate(frames,options);try{await a.finished;}finally{a.cancel();}}
  function freezePanel(source){
    const viewport=source.getBoundingClientRect(),scrolls=[];
    const frozenStyle=(node,pseudo)=>{
      const cs=getComputedStyle(node,pseudo);
      return [...cs].filter(k=>!k.startsWith('--')&&!k.startsWith('animation')&&!k.startsWith('transition')).map(k=>k+':'+cs.getPropertyValue(k)+';').join('')+'animation:none!important;transition:none!important;';
    };
    function pseudo(node,type){
      const cs=getComputedStyle(node,type),content=cs.content;
      if(content==='none'||content==='normal'||cs.display==='none')return null;
      const span=document.createElement('span');span.style.cssText=frozenStyle(node,type);
      if(content.startsWith('"')){try{span.textContent=JSON.parse(content);}catch{span.textContent=content.slice(1,-1);}}
      return span;
    }
    function copy(node,isRoot=false){
      if(node.nodeType!==1)return node.cloneNode(true);
      const box=node.getBoundingClientRect();
      if(!isRoot&&box.height>0&&(box.bottom<viewport.top-2||box.top>viewport.bottom+2)){
        const placeholder=document.createElement('div'),cs=getComputedStyle(node);
        placeholder.style.cssText='height:'+box.height+'px;width:'+box.width+'px;box-sizing:border-box;flex-shrink:0;margin:'+cs.margin+';visibility:hidden;';return placeholder;
      }
      let clone;
      if(node.tagName==='CANVAS'){
        clone=document.createElement('img');clone.src=node.toDataURL();clone.alt='';
      }else if(node.tagName==='PROGRESS')clone=document.createElement('span');
      else{
        clone=node.cloneNode(false);
        // Frozen pieces are visual snapshots, with no live IDs, handlers or controls.
        for(const attr of [...clone.attributes])if(!['src','alt','viewBox','d','points','fill','stroke','stroke-width','type','placeholder','width','height'].includes(attr.name))clone.removeAttribute(attr.name);
      }
      clone.style.cssText=frozenStyle(node);
      if(node.tagName!=='CANVAS'&&node.tagName!=='PROGRESS'){
        const before=pseudo(node,'::before');if(before)clone.append(before);
        for(const child of node.childNodes)clone.append(copy(child));
        const after=pseudo(node,'::after');if(after)clone.append(after);
        if('value' in node&&'value' in clone)clone.value=node.value;
        if('checked' in node)clone.checked=node.checked;
      }
      if(node.scrollTop||node.scrollLeft)scrolls.push([clone,node.scrollTop,node.scrollLeft]);
      return clone;
    }
    const snapshot=copy(source,true);snapshot.className='aq-panel-snapshot';
    Object.assign(snapshot.style,{position:'absolute',inset:'0',width:viewport.width+'px',height:viewport.height+'px',margin:'0',transform:'none',visibility:'visible',opacity:'1',overflow:'hidden',pointerEvents:'none'});
    return {snapshot,restoreScroll(){for(const [node,top,left]of scrolls){node.scrollTop=top;node.scrollLeft=left;}}};
  }
  async function crackTransition(previous,next,opening,host){
    const layer=el('div','aq-crack-layer');layer.setAttribute('aria-hidden','true');layer.inert=true;
    const oldHeight=host.style.height;host.style.height=host.getBoundingClientRect().height+'px';
    const target=opening?previous:next;
    const savedStyle=target.getAttribute('style'),wasHidden=target.hidden;
    let frozen;
    try{
      // Measure the real returning Downloads view without shifting the live layout.
      if(!opening){target.hidden=false;Object.assign(target.style,{position:'absolute',inset:'0',height:'100%',opacity:'0',pointerEvents:'none'});await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));}
      if(!host.isConnected)throw new DOMException('Transition canceled','AbortError');
      frozen=freezePanel(target);
    }catch(error){host.style.height=oldHeight;throw error;}finally{
      if(savedStyle===null)target.removeAttribute('style');else target.setAttribute('style',savedStyle);
      target.hidden=wasHidden;
    }
    const left=el('div','aq-crack-half aq-crack-left'),right=el('div','aq-crack-half aq-crack-right');
    left.append(frozen.snapshot);right.append(frozen.snapshot.cloneNode(true));layer.append(left,right);host.append(layer);
    frozen.restoreScroll();
    // Cloning an element does not retain its scroll offsets.
    const originals=[frozen.snapshot,...frozen.snapshot.querySelectorAll('*')],duplicates=[right.firstChild,...right.firstChild.querySelectorAll('*')];
    originals.forEach((node,i)=>{duplicates[i].scrollTop=node.scrollTop;duplicates[i].scrollLeft=node.scrollLeft;});
    const joined={transform:'translateX(0) rotate(0deg)',opacity:1};
    const split=sign=>({transform:'translateX('+sign*76+'%) rotate('+sign*7+'deg)',opacity:0});
    const frames=sign=>[joined,{transform:'translateX('+sign*28+'%) rotate('+sign*3+'deg)',opacity:1,offset:.65},split(sign)];
    try{
      if(opening){
        previous.hidden=true;next.hidden=false;
        await Promise.all([play(left,frames(-1),{duration:900,easing:'cubic-bezier(.35,0,.2,1)',fill:'forwards'}),play(right,frames(1),{duration:900,easing:'cubic-bezier(.35,0,.2,1)',fill:'forwards'}),play(next,[{opacity:0,transform:'scale(.97)'},{opacity:1,transform:'scale(1)'}],{duration:850})]);
      }else{
        await Promise.all([play(left,[split(-1),{transform:'translateX(-28%) rotate(-3deg)',opacity:1,offset:.35},joined],{duration:900,easing:'cubic-bezier(.25,.1,.2,1)',fill:'forwards'}),play(right,[split(1),{transform:'translateX(28%) rotate(3deg)',opacity:1,offset:.35},joined],{duration:900,easing:'cubic-bezier(.25,.1,.2,1)',fill:'forwards'})]);
        previous.hidden=true;next.hidden=false;
      }
    }finally{layer.remove();host.style.height=oldHeight;}
  }
  function build(){
    shell=el('div','aq-shell');
    const rail=el('aside','aq-rail');rail.setAttribute('aria-label','Download navigation');
    const railBrand=el('div','aq-brand');rail.append(railBrand);
    move(view.querySelector('.brand > :first-child'),railBrand);
    const railTools=el('div','aq-rail-tools');rail.append(railTools);
    move(view.querySelector('.controls > .primary'),railTools);
    const moveControl=document.getElementById('fastdlMoveControl');
    move(moveControl,railTools);
    move(document.getElementById('archiveTransfer'),moveControl.querySelector('.rail-tool-panel'));
    move(view.querySelector('#fastdlAutoSyncControl'),railTools);
    const railTitle=el('div','aq-eyebrow','WORKSPACE');rail.append(railTitle);
    move(view.querySelector('.ui-filters'),rail);
    const railFoot=el('div','aq-rail-foot');rail.append(railFoot);
    move(view.querySelector('.fastdl-header-actions'),railFoot);
    railFoot.append(el('div','aq-build-label','v__FASTDL_VERSION__'));
    main=el('main','aq-main');center=el('div','aq-center');center.append(main);
    const header=el('header','aq-heading'),title=el('div','');
    title.append(el('div','aq-eyebrow','ROUTER WORKSPACE'),el('h1','','Downloads'),el('p','aq-subtitle','Manage transfers and storage from one place.'));
    header.append(title);main.append(header);
    const stats=el('div','aq-stats');
    for(const pill of [...view.querySelectorAll('.brand > .pill')])move(pill,stats);
    main.append(stats);
    const tools=el('section','aq-tools');tools.setAttribute('aria-label','Search and download controls');
    move(view.querySelector('.ui-toolbar'),tools);
    const controls=view.querySelector('.controls'),quick=controls.querySelector('.ui-quick-controls');
    const inspector=el('aside','aq-inspector');inspector.setAttribute('aria-label','Connection and transfer settings');
    const connectionPanel=el('section','aq-side-panel aq-connections');
    connectionPanel.append(el('h2','','Connections'));
    move(document.getElementById('fastdlHomeProxy'),connectionPanel);
    move(document.getElementById('fastdlIsp'),connectionPanel);
    inspector.append(connectionPanel);
    const settingsPanel=el('section','aq-side-panel aq-transfer-settings');settingsPanel.append(el('h2','','Transfer settings'));
    move(quick,settingsPanel);inspector.append(settingsPanel);
    move(controls,tools);main.append(tools);
    const phoneTools=el('details','aq-phone-tools');
    phoneTools.append(el('summary','','Connections & limits'));
    main.append(phoneTools);
    const queue=el('section','aq-queue');queue.setAttribute('aria-label','Download queue');
    const queueHeading=el('div','aq-queue-heading');queueHeading.append(el('h2','','Transfer queue'),el('span','aq-subtitle','Progress and file actions'));
    queue.append(queueHeading);
    for(const selector of ['#storageAlert','#stateAlert','#queueSizeSummary','#selectBar','.ui-table-head','#taskList','.hint'])move(view.querySelector(selector),queue);
    main.append(queue);
    shell.append(rail,center,inspector);view.prepend(shell);
    if(lastState)renderQueueSize(lastState);
    const existing=document.getElementById("fastdlFiles");
    if(existing&&!existing.hidden){attachFiles(existing);view.hidden=false;main.hidden=true;}
    positionWorkspace();
    rail.querySelector(".ui-filters").addEventListener("click",()=>{if(fileView&&!fileView.hidden)fileView.querySelector("[data-action=back]").click();});
  }
  function attachFiles(files){
    if(fileView===files&&files.parentElement===center)return;
    fileView=files;center.append(files);
  }
  window.fastdlAuroraWorkspace={async showFiles(files,showFiles,instant=false){
    if(!shell||flipping)return false;
    flipping=true;attachFiles(files);view.hidden=false;
    const previous=showFiles?main:files,next=showFiles?files:main;
    const direction=showFiles?-1:1;
    const animate=!phone.matches&&!instant&&!matchMedia('(prefers-reduced-motion: reduce)').matches;
    if(phone.matches) phoneScroll[showFiles?'downloads':'files']=window.scrollY;
    const host=center;
    host.style.minHeight=host.getBoundingClientRect().height+'px';host.setAttribute('aria-busy','true');
    try{
      if(animate&&transition==='crack')await crackTransition(previous,next,showFiles,host);
      else if(animate){
        const flat={transform:'none',opacity:1};
        const turned=angle=>({transform:'perspective(1400px) rotateY('+angle+'deg) scale(.98)',opacity:0});
        const exits={flip:turned(direction*65),slide:{transform:'translateX('+direction*60+'px)',opacity:0},zoom:{transform:'scale(.92)',opacity:0}};
        const enters={flip:turned(-direction*65),slide:{transform:'translateX('+(-direction)*60+'px)',opacity:0},zoom:{transform:'scale(1.06)',opacity:0}};
        if(!previous.hidden)await play(previous,[flat,exits[transition]],{duration:210,easing:'ease-in'});
        previous.hidden=true;next.hidden=false;
        await play(next,[enters[transition],flat],{duration:320,easing:'cubic-bezier(0,0,.2,1)'});
      }else{previous.hidden=true;next.hidden=false;}
      updatePhoneNavigation();
      if(phone.matches){
        host.style.minHeight='';
        window.scrollTo({top:phoneScroll[showFiles?'files':'downloads'],behavior:'instant'});
        (showFiles?filesTab:downloadsTab).focus({preventScroll:true});
        return true;
      }
      const launcher=document.getElementById('fileManagerBtn');
      const focusTarget=showFiles&&!launcher.getClientRects().length?files.querySelector('[data-action=back]'):launcher;
      focusTarget.focus({preventScroll:true});
      return true;
    }catch(error){
      previous.hidden=true;next.hidden=false;
      updatePhoneNavigation();
      if(error.name!=='AbortError')throw error;
      return false;
    }finally{host.style.minHeight='';host.removeAttribute('aria-busy');flipping=false;}
  }};
  const mobileDefaults=document.querySelector('style[media*="pointer: coarse"]');
  if(mobileDefaults?.sheet)mobileDefaults.sheet.disabled=true;
  const labelFiles=()=>{for(const n of view.querySelectorAll('.fname'))if(n.title!==n.textContent)n.title=n.textContent;};
  new MutationObserver(labelFiles).observe(document.getElementById('taskList'),{childList:true,subtree:true});
  build();
  labelFiles();
}

function mountRailDisclosures() {
  const tools = [...document.querySelectorAll(".rail-disclosure")].map(control => ({
    control, trigger: control.querySelector("summary"), panel: control.querySelector(".rail-tool-panel")
  }));
  function positionPanels() {
    for (const { control, trigger, panel } of tools) {
      if (!control.open || !panel.hasAttribute("popover") || !panel.matches(":popover-open")) continue;
      if (!trigger.getClientRects().length) {
        control.open = false;
        continue;
      }
      const anchor = trigger.getBoundingClientRect();
      const rail = control.closest(".aq-rail")?.getBoundingClientRect();
      const width = panel.offsetWidth;
      const height = panel.offsetHeight;
      const side = rail && rail.right + 8 + width <= innerWidth - 12;
      const left = side ? rail.right + 8 : anchor.left;
      const top = side ? anchor.top : anchor.bottom + 6;
      panel.style.left = Math.max(12, Math.min(left, innerWidth - width - 12)) + "px";
      panel.style.top = Math.max(12, Math.min(top, innerHeight - height - 12)) + "px";
    }
  }
  const observer = typeof ResizeObserver === "function" ? new ResizeObserver(positionPanels) : null;
  for (const { control, trigger, panel } of tools) {
    if (typeof panel.showPopover === "function") panel.setAttribute("popover", "manual");
    control.addEventListener("toggle", () => {
      if (control.open) {
        for (const other of tools) {
          if (other.control !== control) other.control.open = false;
        }
        if (panel.showPopover) {
          panel.showPopover();
          observer?.observe(panel);
          positionPanels();
        }
      } else if (panel.hidePopover) {
        observer?.unobserve(panel);
        panel.hidePopover();
      }
    });
    control.addEventListener("keydown", event => {
      if (control.open && event.key === "Escape") {
        event.preventDefault();
        control.open = false;
        trigger.focus();
      }
    });
  }
  document.addEventListener("pointerdown", event => {
    for (const { control } of tools) {
      if (control.open && !control.contains(event.target)) control.open = false;
    }
  });
  window.addEventListener("resize", positionPanels);
  window.addEventListener("scroll", positionPanels, true);
}
mountRailDisclosures();
mountAuroraWorkspace(document.getElementById("downloadsView"));
/* Aurora-only appearance controls; local browser preferences, never router settings. */
function mountAuroraAppearance(){
 const root=document.documentElement,key='fastdl_aurora_appearance';
 const fields=[['wallBlur','Wallpaper blur',0,24,0,'px'],['wallDim','Wallpaper dimming',0,80,8,'%'],['frost','Workspace frost',0,100,25,'%'],['glassBlur','Workspace blur',0,80,44,'px'],['shade','Workspace dark shade',0,80,0,'%']];
 let saved={};try{saved=JSON.parse(localStorage.getItem(key)||'{}')||{};}catch{}
 const values=Object.fromEntries(fields.map(([id,,min,max,initial])=>[id,Number.isFinite(saved[id])?Math.max(min,Math.min(max,Math.round(saved[id]))):initial]));
 const disclosure=document.createElement('details');disclosure.className='settings-disclosure';
 const title=document.createElement('summary');title.textContent='Aurora glass & wallpaper';
 const section=document.createElement('div');section.className='settings-panel aq-appearance-settings';
 disclosure.append(title,section);
 const controls=new Map(),variables=['--aq-wall-blur','--aq-wall-dim','--aq-glass-blur','--aq-inner-blur','--aq-frost-wash','--aq-panel-alpha','--aq-panel2-alpha','--aq-glass-shade'];
 function apply(){
  const active=root.dataset.ui==='n-aurora';
  if(!active){for(const name of variables)root.style.removeProperty(name);return;}
  const props=[values.wallBlur+'px',values.wallDim/100,values.glassBlur+'px',(values.glassBlur*.7)+'px','rgba(205,225,240,'+(values.frost*.00065)+')',.025+values.frost*.0016,.05+values.frost*.002,values.shade/100];
  variables.forEach((name,i)=>{const value=String(props[i]);if(root.style.getPropertyValue(name)!==value)root.style.setProperty(name,value);});
 }
 const persist=()=>{try{localStorage.setItem(key,JSON.stringify(values));}catch{}};
 for(const [id,text,min,max,initial,unit]of fields){
  const row=document.createElement('div');row.className='aq-appearance-row';
  const label=document.createElement('label');label.htmlFor='aqAppearance-'+id;label.textContent=text;
  const output=document.createElement('output');output.htmlFor=label.htmlFor;
  const range=document.createElement('input');range.type='range';range.id=label.htmlFor;range.min=min;range.max=max;range.step=1;range.value=values[id];
  const render=()=>{output.textContent=values[id]+unit;range.setAttribute('aria-valuetext',values[id]+(unit==='px'?' pixels':' percent'));};
  range.addEventListener('input',()=>{values[id]=Number(range.value);render();apply();});range.addEventListener('change',persist);
  row.append(label,output,range);section.append(row);controls.set(id,{range,render});render();
 }
 const reset=document.createElement('button');reset.type='button';reset.textContent='Reset Aurora appearance';
 reset.addEventListener('click',()=>{for(const [id,,, ,initial]of fields){values[id]=initial;const control=controls.get(id);control.range.value=initial;control.render();}apply();persist();});
 const note=document.createElement('p');note.className='settings-note';note.textContent='Preview instantly. Saved in this browser when you release a slider.';section.append(reset,note);
 function sync(){
  if(root.dataset.ui==='n-aurora'){
   if(!disclosure.isConnected)document.getElementById('fastdlAppearanceSettings').parentElement.after(disclosure);
  }else disclosure.remove();
  apply();
 }
 new MutationObserver(sync).observe(root,{attributes:true,attributeFilter:['data-ui']});sync();
}

mountAuroraAppearance();
/* Adapt native quota/sync meters to the same renderer, retaining their semantics. */
function mountAuroraMeters(){
 const wrappers=new Map(),storage=new Map();
 const write=(node,key,value)=>{if(node.style.getPropertyValue(key)!==value)node.style.setProperty(key,value);};
 function sync(){
  const enabled=document.documentElement.dataset.ui==='n-aurora';
  // Workspace restoration may already have moved the native pill out of its holder.
  // Never replace a detached holder with that live control: doing so detaches it.
  for(const [pill,{holder}] of storage){
   if(!holder.isConnected||!holder.contains(pill)){
    if(holder.isConnected)holder.remove();
    storage.delete(pill);
   }
  }
  if(!enabled){
   for(const [p,w]of wrappers){if(w.isConnected)w.replaceWith(p);}wrappers.clear();
   for(const [pill,{holder}] of storage)holder.replaceWith(pill);
   storage.clear();
   return;
  }
  for(const pill of document.querySelectorAll('.aq-stats .disk-pill')){
   if(storage.has(pill))continue;
   const holder=document.createElement('div');holder.className='aq-storage-holder';
   const progress=document.createElement('progress');progress.max=100;
   progress.setAttribute('aria-label',pill.id==='diskPill'?'Primary USB space used':'Secondary USB space used');
   pill.before(holder);holder.append(pill,progress);storage.set(pill,{holder,progress});
  }
  for(const [pill,{holder,progress}] of storage){
   if(holder.hidden!==pill.hidden)holder.hidden=pill.hidden;
   const unavailable=pill.dataset.mounted!=='true';
   if(progress.hidden!==unavailable)progress.hidden=unavailable;
   const used=parseFloat(pill.style.getPropertyValue('--disk-used'))||0;
   if(progress.value!==used)progress.value=used;
  }
  for(const [p,w]of wrappers)if(!p.isConnected){wrappers.delete(p);}
  for(const p of document.querySelectorAll('#downloadsView progress,#fastdlFiles progress')){
   let w=wrappers.get(p);
   if(!w){
    w=document.createElement('span');w.className='aq-meter';
    const bar=document.createElement('span');bar.className='pbar';
    const fill=document.createElement('span');fill.className='pfill';bar.append(fill);
    p.before(w);w.append(p,bar);wrappers.set(p,w);
   }
   if(w.hidden!==p.hidden)w.hidden=p.hidden;
   const value=Math.max(0,Math.min(100,p.max>0?100*p.value/p.max:0));
   write(w.querySelector('.pfill'),'width',value+'%');
   const stage=p.closest('.fm-sync-panel')?.querySelector('[role="status"]')?.textContent||'';
   const running=!!p.closest('.fm-sync-panel')&&!/paused|stopped|cancel|completed/i.test(stage)&&value<100;
   const mode=running?'true':'false';if(w.dataset.auroraRunning!==mode)w.dataset.auroraRunning=mode;
  }
 }
 new MutationObserver(sync).observe(document.body,{childList:true,subtree:true,attributes:true,attributeFilter:['value','max','hidden','style','class','data-mounted']});
 new MutationObserver(sync).observe(document.documentElement,{attributes:true,attributeFilter:['data-ui']});
 sync();
}

mountAuroraMeters();
/* Aurora liquid renderer. No network access or changes to download state. */
function mountAuroraWater(scope, isAurora) {
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  const records = new Map();
  let frame = 0, last = 0, disposed = false;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  function remove(bar, r) {
    r.resize.disconnect();
    r.canvas.remove();
    bar.classList.remove('aq-water-ready');
    records.delete(bar);
  }
  function colors(r) {
    const s = getComputedStyle(r.bar);
    r.water = s.getPropertyValue('--aq-water').trim() || '#59caff';
    r.blue = s.getPropertyValue('--aq-blue').trim() || '#5268ff';
    r.purple = s.getPropertyValue('--aq-purple').trim() || '#b46dff';
    r.teal = s.getPropertyValue('--aq-teal').trim() || '#50f4d2';
    r.pink = s.getPropertyValue('--aq-pink').trim() || '#ff8cdd';
    r.foam = s.getPropertyValue('--aq-foam').trim() || '#eee7ff';
  }
  function sync() {
    if (disposed) return;
    const enabled = isAurora() && !document.hidden;
    const hosts=scope.id==='downloadsView'?[scope,document.getElementById('fastdlFiles')].filter(Boolean):[scope];
    const active = new Set(enabled?hosts.flatMap(host=>[...host.querySelectorAll('.task-row:not(.ui-filtered) .pbar,.aq-meter .pbar')].filter(bar=>!bar.closest('[hidden]'))):[]);
    for (const [bar, r] of records) if (!active.has(bar) || !bar.isConnected) remove(bar, r);
    for (const bar of active) {
      if (records.has(bar)) continue;
      const fill = bar.querySelector('.pfill');
      if (!fill) continue;
      const canvas = document.createElement('canvas');
      canvas.className = 'aq-water-canvas';
      canvas.setAttribute('aria-hidden', 'true');
      const ctx = canvas.getContext('2d');
      if (!ctx) continue;
      const r = {bar, fill, canvas, ctx, width:0, height:24, running:false, ratio:clamp(parseFloat(fill.style.width) / 100 || 0,0,1), drops:[], ripples:[], elapsed:0, nextDrop:0, previousLanding:null};
      r.resize = new ResizeObserver(entries => {
        r.width = entries[0].contentRect.width;
        r.height = entries[0].contentRect.height;
        const dpr = Math.min(devicePixelRatio || 1,2);
        canvas.width = Math.max(1,Math.round(r.width * dpr));
        canvas.height = 64 * dpr;
        ctx.setTransform(dpr,0,0,dpr,0,0);
        paint(r,0);
      });
      bar.append(canvas);bar.classList.add('aq-water-ready');
      colors(r);r.resize.observe(bar);records.set(bar,r);
    }
    for (const r of records.values()) {
      const task=r.bar.closest('.task-row'),meter=r.bar.closest('.aq-meter');
      r.running=(task?task.dataset.status.startsWith('downloading:'):meter?.dataset.auroraRunning==='true')&&!motion.matches;
      colors(r);
      if(!r.running){r.drops.length=0;r.ripples.length=0;if(r.width)paint(r,0);}
    }
    const animating=[...records.values()].some(r=>r.running);
    if (animating && !frame) {last=0;frame=requestAnimationFrame(draw);}
    if (!animating && frame) {cancelAnimationFrame(frame);frame=0;last=0;}
  }
  function paint(r, dt) {
    const {ctx:c,width:w} = r;
    c.clearRect(0,0,w,64);
    if (!w) return;
    r.elapsed += dt;
    const t = r.elapsed;
    const target = clamp(parseFloat(r.fill.style.width) / 100 || 0,0,1);
    if(!r.running)r.ratio=target;
    r.ratio += (target-r.ratio) * Math.min(1,dt*7);
    if (Math.abs(target-r.ratio)<.00005) r.ratio=target;
    const end=w*r.ratio, mid=32;
    const ceiling=mid-r.height/2, floor=mid+r.height/2;
    if(end<1) return;
    // Confine every particle, highlight and shadow to the actual rounded track.
    c.save();c.beginPath();c.roundRect(0,(64-r.height)/2,w,r.height,r.height/2);c.clip();
    // The volume touches both track edges; motion lives inside the full fill.
    const top=()=>ceiling-1;
    const bottom=()=>floor+1;
    const phase=t*2.5, strength=Math.min(1,end/28);
    const upperLip=(13+Math.sin(phase)*4)*strength;
    const lowerLip=(13+Math.sin(phase-.9)*4)*strength;
    const shoulder=Math.max(0,end-upperLip),lowerShoulder=Math.max(0,end-lowerLip);
    const centerInset=(4+Math.sin(phase+.7)*2.5)*strength;
    c.beginPath();c.moveTo(0,top(0));
    for(let x=3;x<shoulder;x+=3)c.lineTo(x,top(x));
    c.lineTo(shoulder,top(shoulder));
    // Phase-lagged curves visibly squash and stretch the front without a blob.
    c.bezierCurveTo(Math.min(end,shoulder+8*strength),ceiling,end,mid-8-Math.sin(phase)*2,end-centerInset,mid);
    c.bezierCurveTo(end-8*strength,mid+6+Math.sin(phase-.6)*3,end,floor,lowerShoulder,bottom(lowerShoulder));
    for(let x=lowerShoulder;x>0;x-=3)c.lineTo(x,bottom(x));
    c.lineTo(0,bottom(0));c.closePath();
    // Preserve the current path while clipping all internal waves to the water.
    const gradient=c.createLinearGradient(0,0,Math.max(1,end),0);
    gradient.addColorStop(0,r.teal);gradient.addColorStop(.23,r.water);gradient.addColorStop(.48,r.blue);
    gradient.addColorStop(.74,r.purple);gradient.addColorStop(1,r.pink);
    c.fillStyle=gradient;c.globalAlpha=1;c.shadowColor=r.water;c.shadowBlur=17;c.fill();
    c.shadowColor=r.pink;c.shadowBlur=12;c.fill();c.shadowBlur=0;
    c.globalAlpha=.55;c.lineWidth=1;c.strokeStyle=r.foam;c.shadowColor=r.purple;c.shadowBlur=5;c.stroke();c.shadowBlur=0;
    c.save();c.clip();
    c.globalAlpha=1;
    const depth=c.createLinearGradient(0,ceiling,0,floor);
    depth.addColorStop(0,'rgba(245,235,255,.5)');depth.addColorStop(.35,'rgba(180,200,255,.12)');depth.addColorStop(.65,'rgba(110,130,255,0)');depth.addColorStop(1,'rgba(38,18,110,.32)');
    c.fillStyle=depth;c.fillRect(0,ceiling,end,r.height);
    // Large refracted highlights stretch and slide through a softly wobbling gel.
    for(let i=0;i<2;i++){
      const travel=((t*70+i*Math.max(1,end)*.52)%(Math.max(1,end)+180))-90;
      const cy=mid+Math.sin(t*2+i*2)*3,rx=68+Math.sin(t*2.3+i)*15;
      c.save();c.translate(travel,cy);c.scale(rx,8+Math.sin(t*2+i)*1.8);
      const bloom=c.createRadialGradient(0,0,0,0,0,1);
      bloom.addColorStop(0,i?'rgba(234,196,255,.42)':'rgba(210,249,255,.5)');bloom.addColorStop(.55,'rgba(178,184,255,.16)');bloom.addColorStop(1,'rgba(178,184,255,0)');
      c.fillStyle=bloom;c.beginPath();c.arc(0,0,1,0,Math.PI*2);c.fill();c.restore();
    }
    // Two broad moving reflections keep the jelly fluid without dense lines.
    for(let layer=0;layer<2;layer++){
      c.beginPath();
      for(let x=0;x<=end;x+=3){
        const y=mid+(layer?4.5:-4.5)+Math.sin(x*.014-t*(2.2+layer*.4)+layer*2)*2.1;
        if(x===0)c.moveTo(x,y);else c.lineTo(x,y);
      }
      c.strokeStyle=layer?r.water:r.foam;c.globalAlpha=layer?.2:.28;
      c.lineWidth=4;c.stroke();
    }
    c.restore();
    if(!r.running){c.restore();c.globalAlpha=1;return;}
    // Gentle ballistic flights land on the floor in the far end of the track.
    r.nextDrop-=dt;
    if(r.nextDrop<=0 && end<w-8 && r.drops.filter(d=>!d.secondary).length<64){
      r.nextDrop=.24+Math.random()*.08;
      const flightTime=.8+Math.random()*.25,vy0=-6-Math.random()*8;
      const landingMax=Math.max((end+4)/w,.98),landingMin=Math.max((end+4)/w,.8);
      const high=Math.min((w-3)/w,landingMax),low=Math.min(landingMin,high);
      const gap=(high-low)*.28;
      let targetFraction=low+Math.random()*(high-low);
      if(r.previousLanding!==null && high>low){
        const leftEnd=Math.min(high,r.previousLanding-gap),rightStart=Math.max(low,r.previousLanding+gap);
        const leftSize=Math.max(0,leftEnd-low),rightSize=Math.max(0,high-rightStart);
        const pick=Math.random()*(leftSize+rightSize);
        if(leftSize+rightSize>0)targetFraction=pick<leftSize?low+pick:rightStart+pick-leftSize;
      }
      r.previousLanding=targetFraction;
      r.drops.push({x:end-1,y:mid-2,startFraction:(end-1)/w,targetFraction,flightTime,vy0,vx:0,vy:vy0,age:0,life:Infinity,size:.6+Math.random()*.5,tone:Math.random(),secondary:false});
      r.ripples.push({x:end,y:mid,age:0,life:.24,launch:true});
    }
    r.drops=r.drops.filter(d=>d.age<d.life && d.x>=0 && d.x<w+4);
    const spray=[];
    for(const d of r.drops){
      d.age+=dt;
      if(d.secondary){d.x+=d.vx*dt;d.y+=d.vy*dt;d.vy+=260*dt;}
      else {
        const elapsed=Math.min(d.age,d.flightTime),u=elapsed/d.flightTime;
        const gravity=2*(floor-1.8-(mid-2)-d.vy0*d.flightTime)/(d.flightTime*d.flightTime);
        d.x=w*(d.startFraction+(d.targetFraction-d.startFraction)*u);
        d.y=mid-2+d.vy0*elapsed+.5*gravity*elapsed*elapsed;
        d.vx=w*(d.targetFraction-d.startFraction)/d.flightTime;d.vy=d.vy0+gravity*elapsed;
      }
      const hitTop=d.y-d.size*.7<=ceiling+1,hitBottom=d.y+d.size*.7>=floor-1,hitEnd=d.x+d.size>=w-1;
      if(d.secondary?(hitTop||hitBottom||hitEnd):(hitBottom||d.age>=d.flightTime)){
        if(!d.secondary){
          const normal=-1;
          const hitX=clamp(d.targetFraction*w,2,w-2),hitY=floor-1.5;
          if(!r.ripples.some(p=>!p.launch&&p.age<.15&&p.normal===normal&&Math.abs(p.x-hitX)<16)){
            r.ripples.push({x:hitX,y:hitY,normal,age:0,life:.42,launch:false});
            for(let i=0;i<2;i++)spray.push({x:hitX,y:hitY+normal,vx:(i-.5)*28+(Math.random()-.5)*8,vy:normal*(18+Math.random()*14),age:0,life:.22,size:.25+Math.random()*.2,tone:Math.random(),secondary:true});
          }
        }
        d.age=d.life;continue;
      }
      c.globalAlpha=.85*Math.min(1,d.age/.06)*Math.min(1,(d.life-d.age)*5);
      c.save();c.translate(d.x,d.y);c.rotate(Math.atan2(d.vy,d.vx));
      const length=d.size*2, radius=d.size*.6;
      c.beginPath();c.moveTo(-length,0);
      c.quadraticCurveTo(0,-radius*1.4,length*.6,-radius*.6);
      c.quadraticCurveTo(length,radius*.1,length*.55,radius*.65);
      c.quadraticCurveTo(0,radius*1.25,-length,0);
      c.shadowColor=d.tone>.5?r.purple:r.water;c.shadowBlur=1.6;
      c.fillStyle=d.tone>.5?r.purple:r.water;c.fill();c.shadowBlur=0;
      c.globalAlpha*=.5;c.strokeStyle=r.foam;c.lineWidth=.4;
      c.beginPath();c.moveTo(-d.size*.4,-radius*.4);c.lineTo(d.size*.5,-radius*.4);c.stroke();c.restore();
    }
    r.drops.push(...spray);
    r.drops=r.drops.filter(d=>!d.secondary&&d.age<d.life).concat(r.drops.filter(d=>d.secondary&&d.age<d.life).slice(-70));
    r.ripples=r.ripples.filter(p=>p.age<p.life).slice(-14);
    for(const p of r.ripples){
      p.age+=dt;const phase=clamp(p.age/p.life,0,1);
      const normal=p.normal||-1;
      c.globalAlpha=Math.pow(1-phase,1.3)*(p.launch?.08:.32);c.strokeStyle=r.purple;c.lineWidth=.55;
      c.shadowBlur=p.launch?0:1;c.shadowColor=r.purple;
      c.beginPath();c.ellipse(p.x,p.y+(p.launch?0:normal),p.launch?1+phase*2:2+phase*11,p.launch?.5+phase:.5+phase*1.2,0,0,Math.PI*2);c.stroke();
      if(!p.launch && phase<.5){
        const spread=2+phase*8,height=(1-phase/.5)*3.2;
        c.globalAlpha=(1-phase/.5)*.3;c.strokeStyle=r.water;c.lineWidth=.55;
        c.beginPath();c.moveTo(p.x-spread,p.y);
        c.quadraticCurveTo(p.x-spread*.7,p.y+normal*height,p.x-spread*.35,p.y+normal);
        c.quadraticCurveTo(p.x,p.y+normal*height*1.3,p.x+spread*.35,p.y+normal);
        c.quadraticCurveTo(p.x+spread*.7,p.y+normal*height,p.x+spread,p.y);c.stroke();
      }
      c.shadowBlur=0;
    }
    c.restore();c.globalAlpha=1;
  }
  function draw(now) {
    frame=0;
    if(disposed || !records.size)return;
    if(last && now-last<14){frame=requestAnimationFrame(draw);return;}
    const dt=last?Math.min(.06,(now-last)/1000):1/30;last=now;
    for(const r of records.values()) {
      const rect=r.bar.getBoundingClientRect();
      if(r.running&&rect.bottom>=0 && rect.top<=innerHeight && rect.width>0)paint(r,dt);
    }
    frame=requestAnimationFrame(draw);
  }
  const changes=new MutationObserver(sync);
  changes.observe(scope.id==='downloadsView'?document.body:scope,{childList:true,subtree:true,attributes:true,attributeFilter:['data-status','data-aurora-running','hidden','class','style']});
  motion.addEventListener('change',sync);document.addEventListener('visibilitychange',sync);
  sync();
  return ()=>{disposed=true;changes.disconnect();motion.removeEventListener('change',sync);document.removeEventListener('visibilitychange',sync);cancelAnimationFrame(frame);for(const [bar,r]of records)remove(bar,r);};
}

mountAuroraWater(document.getElementById("downloadsView"), () => document.documentElement.dataset.ui === "n-aurora");
</script>
</body>
</html>
'''


def _samba_share_paths(config_file=None):
    sections = {}
    seen = set()

    def read_config(path, section="global"):
        path = os.path.realpath(path)
        if path in seen or len(seen) >= 8:
            return
        seen.add(path)
        try:
            with open(path, encoding="utf-8", errors="replace") as source:
                lines = source.read(256 * 1024).splitlines()
        except OSError:
            return
        for line in lines:
            line = line.strip()
            if line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                continue
            key, _, value = line.partition("=")
            key, value = key.strip().lower(), value.strip().strip('"')
            if key == "include" and value.startswith("/") and "%" not in value:
                read_config(value, section)
            if key == "path" and section.lower() != "global" and value.startswith("/") and "%" not in value:
                sections[section] = os.path.realpath(value)

    if config_file is not None:
        read_config(config_file)
    else:
        for candidate in ("/etc/samba/smb.conf", "/var/etc/smb.conf", "/etc/ksmbd/ksmbd.conf"):
            read_config(candidate)
            if sections:
                break
    return sections


def _samba_paths_for(host, root, shares, mounts=()):
    if not root or root == "/":
        return []
    root = os.path.realpath(root)
    paths = []
    for name, share in sorted(shares.items(), key=lambda item: -len(item[1])):
        if share == "/" or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
            continue
        if fastdl_mounts:
            relative = fastdl_mounts.share_relative(root, share, mounts)
        else:
            relative = os.path.relpath(root, share) if root == share or root.startswith(share + "/") else None
        if relative is not None:
            unc = "\\\\" + host + "\\" + name
            paths.append(unc if relative in ("", ".") else unc + "\\" + relative.replace("/", "\\"))
    return paths


def _samba_source_resolver(host):
    shares = _samba_share_paths()
    mounts = fastdl_mounts.read_mounts() if shares and fastdl_mounts else ()

    @lru_cache(maxsize=256)
    def resolve(folder):
        return _samba_paths_for(host, folder, shares, mounts)

    return resolve


def _windows_sync_credential(key, client):
    return hmac.new(key, ("FastDL Windows Sync v1:" + client).encode("ascii"), "sha256").hexdigest()


class AutoSyncState:
    TRANSPORTS = ("auto", "https", "smb")
    PRIORITIES = ("low", "medium", "high")

    def __init__(self, path):
        self.path = path
        self.settings_path = path + ".json"
        self.lock = threading.Lock()
        self.enabled = os.path.isfile(path)
        self.transport = "auto"
        self.priority = "high"
        self.client = None
        self.client_until = 0
        self.client_ready_at = 0
        self.progress = None
        self.windows_client = None
        self.windows_client_until = 0
        self.manual_clients = {}
        self.manual = None
        self.pairing = None
        try:
            with open(self.settings_path, encoding="utf-8") as settings:
                options = json.load(settings)
            if isinstance(options, dict):
                if options.get("transport") in self.TRANSPORTS:
                    self.transport = options["transport"]
                if options.get("priority") in self.PRIORITIES:
                    self.priority = options["priority"]
        except (OSError, ValueError):
            pass

    def _active_transport(self, now):
        if self.transport != "https" and self.client_until > now:
            return "smb"
        return "https" if self.transport != "smb" else None

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            active = self._active_transport(now)
            return {"enabled": self.enabled, "transport": self.transport, "active": "smb" if self._manual_active() else active,
                    "priority": self.priority, "progress": self.progress if active == "smb" else None,
                    "windows_client": self.windows_client if self.windows_client_until > now else None}

    def create_pairing(self, endpoint):
        ticket = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii")
        with self.lock:
            self.pairing = (ticket, time.monotonic() + 300)
        payload = json.dumps({**endpoint, "ticket": ticket}, separators=(",", ":")).encode("ascii")
        return "FDL1-" + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    def redeem_pairing(self, ticket):
        if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", ticket):
            return False
        with self.lock:
            if (self.pairing and self.pairing[1] > time.monotonic()
                    and hmac.compare_digest(self.pairing[0], ticket)):
                self.pairing = None
                return True
        return False

    def browser_allowed(self):
        with self.lock:
            return self.enabled and not self._manual_active() and self._active_transport(time.monotonic()) == "https"

    def _manual_active(self):
        if not self.manual or self.manual["state"] not in ("queued", "running"):
            return False
        if self.manual["deadline"] < time.monotonic():
            if self.manual["client"] is None:
                message = "No paired Windows Sync client picked up this job. Check that the EXE is running and paired with this router."
            else:
                message = "Windows Sync accepted the job but did not finish checking the SMB source or reporting progress."
            self.manual.update(state="error", error=message)
            return False
        return True

    def manual_status(self, job=None, cancel=False, entries=None):
        now = time.monotonic()
        with self.lock:
            self._manual_active()
            if entries is not None:
                if self.transport == "https":
                    raise ValueError("The configured sync transport changed. Try again.")
                if self._manual_active():
                    raise ValueError("An SMB folder sync is already running.")
                if not any(until > now for until in self.manual_clients.values()):
                    raise ValueError("Windows FastDL Sync is not connected. Open or update the paired program, or select HTTPS in Settings.")
                self.manual = {"id": uuid.uuid4().hex, "state": "queued", "entries": entries,
                               "index": 0, "copied": 0, "skipped": 0, "client": None, "deadline": now + 30}
            current = self.manual
            if not current or (job is not None and current["id"] != job):
                raise ValueError("This SMB sync is no longer available. Start it again.")
            if cancel and self._manual_active():
                current["state"] = "canceled"
            result = {key: current.get(key) for key in ("id", "state", "index", "copied", "skipped", "error")}
            result["total"] = len(current["entries"])
            result["accepted"] = current["client"] is not None
            result["progress"] = self.progress if current["state"] == "running" and self.client == current["client"] else None
            return result

    def update_client(self, body):
        action, client = body.get("action"), body.get("client")
        if action not in ("status", "catalog", "claim", "release", "manual_step") or not isinstance(client, str) or not re.fullmatch(r"[a-f0-9]{32}", client):
            raise ValueError("Invalid SMB client request.")
        now = time.monotonic()
        with self.lock:
            busy = self.client_until > now and self.client != client
            available = self.enabled and self.transport != "https" and not busy
            self.manual_clients = {key: until for key, until in self.manual_clients.items() if until > now}
            capable = body.get("manual_smb") is True
            if capable:
                self.manual_clients[client] = now + 30
            manual = self.manual
            manual_active = self._manual_active()
            is_manual = bool(capable and manual_active
                             and self.transport != "https" and manual["client"] in (None, client) and not busy)
            job = body.get("job")
            if action == "catalog" and is_manual:
                manual["client"] = client
                manual["deadline"] = now + 30
                return {"available": True, "priority": self.priority, "transport": self.transport,
                        "manual_job": manual["id"], "index": manual["index"],
                        "entries": manual["entries"][manual["index"]:manual["index"] + 1]}
            if job is not None:
                available = bool(is_manual and job == manual["id"] and manual["client"] == client)
            elif manual_active:
                # Let the current automatic transfer yield at its next lease renewal.
                # An unrelated heartbeat must not keep an unclaimed manual job alive.
                available = False
            if action == "manual_step":
                if available and job and body.get("index") == manual["index"]:
                    outcome = body.get("outcome")
                    if outcome == "error":
                        manual.update(state="error", error=str(body.get("error", "SMB copy failed."))[:500])
                    elif outcome in ("copied", "skipped"):
                        manual[outcome] += 1
                        manual["index"] += 1
                        manual["deadline"] = now + 30
                        if manual["index"] == len(manual["entries"]):
                            manual["state"] = "done"
                    self.progress = None
                return {"ok": bool(available and job)}
            if action != "release" and not busy:
                name = body.get("device")
                self.windows_client = name if isinstance(name, str) and 0 < len(name) <= 64 and name.isprintable() else "Windows"
                self.windows_client_until = now + 30
            if action == "release" and self.client == client:
                self.client_until = 0
                self.progress = None
            if action == "claim" and available:
                if job:
                    manual.update(state="running", deadline=now + 30)
                if self.client_until <= now:
                    self.client_ready_at = now + 3
                self.client = client
                self.client_until = now + 15
                progress = body.get("progress")
                if isinstance(progress, dict):
                    name = progress.get("name")
                    size, done, speed = (progress.get(field) for field in ("total", "bytes", "speed"))
                    if (isinstance(name, str) and 0 < len(name) <= 255
                            and all(type(value) is int for value in (size, done, speed))
                            and 0 <= done <= size <= 2**53 - 1 and 0 <= speed <= 2**40):
                        self.progress = {"name": name, "total": size, "bytes": done, "speed": speed,
                                         "archived": progress.get("archived") is True,
                                         "stage": progress["stage"] if progress.get("stage") in ("checking", "waiting") else "copying"}
                    else:
                        self.progress = None
                else:
                    self.progress = None
            return {"available": available, "priority": self.priority,
                    "enabled": self.enabled, "transport": self.transport,
                    "manual_pending": manual_active,
                    "ready": action == "claim" and available and now >= self.client_ready_at}

    def set_options(self, body):
        if not body or set(body) - {"enabled", "transport", "priority"}:
            raise ValueError("Invalid auto-sync setting.")
        if "enabled" in body and type(body["enabled"]) is not bool:
            raise ValueError("Invalid auto-sync switch.")
        if "transport" in body and body["transport"] not in self.TRANSPORTS:
            raise ValueError("Invalid sync transport.")
        if "priority" in body and body["priority"] not in self.PRIORITIES:
            raise ValueError("Invalid sync priority.")
        with self.lock:
            if "enabled" in body:
                self._set_enabled(body["enabled"])
            transport = body.get("transport", self.transport)
            priority = body.get("priority", self.priority)
            if (transport, priority) != (self.transport, self.priority):
                temp = self.settings_path + ".tmp"
                with open(temp, "w", encoding="utf-8") as settings:
                    json.dump({"transport": transport, "priority": priority}, settings)
                os.replace(temp, self.settings_path)
                self.transport, self.priority = transport, priority
            if self.transport == "https" or (not self.enabled and not self._manual_active()):
                self.client_until = 0
                self.progress = None
            if self.transport == "https" and self._manual_active():
                self.manual.update(state="error", error="Sync transport changed to HTTPS.")

    def _set_enabled(self, enabled):
        if enabled:
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        else:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
        self.enabled = enabled


class Handler(http.server.BaseHTTPRequestHandler):
    ff_queue = None
    manager = None
    dn_queue = None
    main_server = None
    theme_stylesheet = None
    auto_sync = None
    diagnostics = Diagnostics() if Diagnostics else None
    usb_mounts = None
    file_manager = None
    file_manager_assets = {}
    file_manager_addon_assets = {}
    file_manager_error = None
    homeproxy = None
    homeproxy_error = None
    isp_manager = None
    isp_error = None
    isp_assets = {}
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.timeout = 15
        super().setup()

    def log_message(self, fmt, *args):
        return

    def _safe_write(self, data):
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _send_security_headers(self, wasm=False, blob_workers=False):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self' https://ntfy.sh; img-src 'self' data: https://flagcdn.com; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'" + (" 'wasm-unsafe-eval'" if wasm else "")
            + ("; worker-src 'self' blob:" if blob_workers else "") + "; frame-ancestors 'none'",
        )

    def _check_post_security(self, content_type="application/json"):
        if (self.headers.get("X-FastDL-UI") or "").strip() != "1":
            return False, "Forbidden: missing X-FastDL-UI header"
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != content_type:
            return False, f"Forbidden: Content-Type must be {content_type}"
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs != "same-origin":
            return False, f"Forbidden: cross-site request blocked ({sfs})"
        host_hdr = (self.headers.get("Host") or "").strip()
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not _same_origin_url(origin, host_hdr):
            return False, "Forbidden: Origin mismatch"
        referer = (self.headers.get("Referer") or "").strip()
        if referer and not _same_origin_url(referer, host_hdr):
            return False, "Forbidden: Referer mismatch"
        return True, ""

    def _send_json(self, obj, code=200, close_conn=False, session_cookie=None):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if session_cookie:
            self.send_header("Set-Cookie", session_cookie)
        if close_conn:
            self.send_header("Connection", "close")
            self.close_connection = True
        self._send_security_headers()
        self.end_headers()
        self._safe_write(raw)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 2 * 1024 * 1024:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_OPTIONS(self):
        p = self.path.split("?", 1)[0]
        origin = (self.headers.get("Origin") or "").strip()
        if p == "/api/isp/push" and origin and re.fullmatch(r"chrome-extension://[a-p]{32}", origin):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-FastDL-ISP-Token")
            if (self.headers.get("Access-Control-Request-Private-Network") or "").lower() == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self._send_security_headers()
            self.end_headers()
            return
        self._send_json({"ok": False, "error": "CORS preflight not allowed"}, 403)

    def do_GET(self):
        path_only = self.path.split("?", 1)[0]
        if path_only == "/" or path_only == "/index.html":
            app_directory = os.path.dirname(SCRIPT_PATH)
            version = fastdl_update.current_version(app_directory) if fastdl_update else "0.0.0"
            topic = fastdl_update.update_topic(app_directory) if fastdl_update else ""
            raw = HTML_PAGE.replace("__FASTDL_VERSION__", version).replace(
                "__FASTDL_UPDATE_TOPIC__", topic
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            assets = self.file_manager_addon_assets
            heic = "/static/fastdl_image_heic.js" in assets
            self._send_security_headers(
                wasm=heic or "/static/fastdl_player_ass.js" in assets or "/static/fastdl_image_jxl.wasm" in assets,
                blob_workers=heic,
            )
            self.end_headers()
            self._safe_write(raw)
        elif path_only in ("/favicon.ico", "/favicon.svg"):
            icon, media_type = ((FAVICON_SVG, "image/svg+xml") if path_only.endswith(".svg")
                                else (FAVICON_ICO, "image/vnd.microsoft.icon"))
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(icon)))
            self.send_header("Cache-Control", "max-age=3600")
            self._send_security_headers()
            self.end_headers()
            self._safe_write(icon)
        elif path_only == "/api/state":
            self._send_json(self.manager.get_snapshot())
        elif path_only == "/api/diagnostics":
            if self.diagnostics is None or not ipaddress.ip_address(self.client_address[0]).is_private:
                self._send_json({"ok": False}, 403)
            else:
                self._send_json({"ok": True, "run": self.diagnostics.snapshot(include_local=True)})
        elif path_only == "/api/update/version":
            directory = os.path.dirname(SCRIPT_PATH)
            self._send_json(fastdl_update.local_status(directory) if fastdl_update else
                            {"version": None, "channel": "stable", "installed_channel": "stable"})
        elif path_only == "/api/update":
            if not fastdl_update:
                self._send_json({"ok": False, "error": "Router updates are not installed on this FastDL version."}, 503)
            else:
                try:
                    self._send_json(fastdl_update.check_latest(os.path.dirname(SCRIPT_PATH)))
                except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                    self._send_json({"ok": False, "error": str(error)}, 502)
        elif path_only == "/api/auto-sync":
            self._send_json(self.auto_sync.snapshot())
        elif path_only == "/api/files/storage":
            self._handle_usb_storage()
        elif path_only.startswith("/api/files/download/"):
            self._handle_file_download(path_only.rsplit("/", 1)[-1])
        elif path_only.startswith("/api/files/play/"):
            self._handle_file_play(path_only.rsplit("/", 1)[-1])
        elif path_only == "/static/fastdl_themes.css":
            self._send_theme_stylesheet()
        elif path_only in self.isp_assets:
            raw, content_type = self.isp_assets[path_only]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers()
            self.end_headers()
            self._safe_write(raw)
        elif path_only in self.file_manager_assets:
            raw, content_type = self.file_manager_assets[path_only]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers()
            self.end_headers()
            self._safe_write(raw)
        elif path_only in self.file_manager_addon_assets:
            path, content_type = self.file_manager_addon_assets[path_only]
            try:
                asset = open(path, "rb")
            except OSError:
                self._send_json({"error": "Not found"}, 404)
                return
            with asset:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(os.fstat(asset.fileno()).st_size))
                self.send_header("Cache-Control", "no-cache")
                self._send_security_headers(wasm=path_only in (
                    "/static/fastdl_player_ass_worker.js", "/static/fastdl_hevc_worker.js", "/static/fastdl_player_aac_worker.js",
                ))
                self.end_headers()
                try:
                    while chunk := asset.read(CHUNK_READ_SIZE):
                        self.wfile.write(chunk)
                except OSError:
                    self.close_connection = True
        else:
            self._send_json({"error": "Not found"}, 404)

    def _send_theme_stylesheet(self):
        raw, compressed, tag = self.theme_stylesheet.get()
        if not raw:
            self.send_response(503)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            self.end_headers()
            return
        use_gzip = False
        for coding in (self.headers.get("Accept-Encoding") or "").split(","):
            name, _, parameters = coding.partition(";")
            if name.strip().lower() != "gzip":
                continue
            quality = re.search(r"(?:^|;)\s*q\s*=\s*([^;]+)", parameters, re.IGNORECASE)
            try:
                use_gzip = bool(compressed) and (quality is None or 0 < float(quality[1]) <= 1)
            except ValueError:
                pass
            break
        etag = f'"{tag}-gzip"' if use_gzip else f'"{tag}"'
        match = any(
            entry.strip().removeprefix("W/") in ("*", etag)
            for value in self.headers.get_all("If-None-Match", [])
            for entry in value.split(",")
        )
        self.send_response(304 if match else 200)
        self.send_header("ETag", etag)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Type", "text/css; charset=utf-8")
        self._send_security_headers()
        if match:
            self.end_headers()
            return
        data = compressed if use_gzip else raw
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self._safe_write(data)

    def do_POST(self):
        p = self.path.split("?", 1)[0]
        if p == "/api/isp/push":
            self._handle_isp_push()
            return
        upload = p == "/api/files/upload"
        sec_ok, sec_err = self._check_post_security("application/octet-stream" if upload else "application/json")
        if not sec_ok:
            self._send_json({"ok": False, "error": sec_err}, 403,
                            close_conn=p in ("/api/files", "/api/files/stream", "/api/files/upload", "/api/files/storage"))
            return
        try:
            if p == "/api/auto-sync/client":
                self._handle_auto_sync_client()
                return
            if p == "/api/diagnostics":
                if self.diagnostics is None or not ipaddress.ip_address(self.client_address[0]).is_private:
                    self._send_json({"ok": False}, 403, close_conn=True)
                    return
                if not 0 < int(self.headers.get("Content-Length", "0")) <= 1024:
                    self._send_json({"ok": False}, 400, close_conn=True)
                    return
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("Invalid diagnostics request.")
                if body.get("action") == "start":
                    run = self._start_diagnostics()
                    self._send_json({"ok": True, "run": run})
                elif body.get("action") == "extension":
                    self._send_json({"ok": self.diagnostics.submit("extension", body)})
                else:
                    raise ValueError("Unknown diagnostics action.")
                return
            if p == "/api/files/storage":
                self._handle_usb_storage(change=True)
                return
            if p == "/api/files/homeproxy":
                self._handle_homeproxy()
                return
            if p == "/api/isp":
                self._handle_isp()
                return
            if p in ("/api/files", "/api/files/stream", "/api/files/upload"):
                self._handle_file_manager(stream=p.endswith("/stream"), upload=upload)
                return
            if p.startswith("/api/filekeeper/") and filekeeper:
                try:
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise ValueError("Invalid FileKeeper request.")
                    response = filekeeper.handle_api(self.manager, p.rsplit("/", 1)[-1], body)
                except (ValueError, OSError, RuntimeError, http.client.HTTPException) as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                    return
                self._send_json(response)
                return
            if p.startswith("/api/datanodes/") and self.dn_queue:
                endpoint = p.rsplit("/", 1)[-1]
                if not isinstance(self.connection, ssl.SSLSocket):
                    self._send_json({"ok": False, "error": "DataNodes browser integration requires HTTPS."}, 403)
                    return
                try:
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise ValueError("Invalid DataNodes request.")
                    response = self.dn_queue.handle(endpoint, body)
                except (ValueError, OSError, RuntimeError, http.client.HTTPException) as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                    return
                self._send_json(response)
                return
            if p.startswith("/api/fuckingfast/") and self.ff_queue:
                if not isinstance(self.connection, ssl.SSLSocket):
                    self._send_json({"ok": False, "error": "FuckingFast browser integration requires HTTPS."}, 403)
                    return
                try:
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise ValueError("Invalid FuckingFast request.")
                    response = self.ff_queue.handle(p.rsplit("/", 1)[-1], body)
                except (ValueError, OSError, RuntimeError) as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                    return
                self._send_json(response)
                return
            body = self._read_json()
            gofile_token = body.get("gofile_token") if p in ("/api/add", "/api/task/update_link") else None
            raw_rh = body.get("req_headers") if p in ("/api/add", "/api/task/update_link", "/api/probe-url") and isinstance(body.get("req_headers"), dict) else None
            req_headers = {k: v.strip() for k, v in raw_rh.items() if k in ("User-Agent", "Accept-Language", "Referer") and isinstance(v, str) and 0 < len(v.strip()) <= 512} if raw_rh else None
            raw_sp = body.get("source_page") if p in ("/api/add", "/api/task/update_link") and isinstance(body.get("source_page"), str) else None
            source_page = raw_sp.strip() if raw_sp and raw_sp.strip().lower().startswith(("http://", "https://")) and len(raw_sp.strip()) <= 2048 else None
            if gofile_token is not None and not isinstance(self.connection, ssl.SSLSocket):
                self._send_json({"ok": False, "error": "Gofile browser sessions require HTTPS."}, 403)
                return
            if p == "/api/game-destination":
                name = self.manager.game_destination(body.get("game_page"), body.get("game_folder"))
                self._send_json({"ok": True, "game_folder": name})
            elif p == "/api/auto-sync":
                if not isinstance(self.connection, ssl.SSLSocket):
                    self._send_json({"error": "Auto-sync requires HTTPS."}, 403)
                    return
                if not isinstance(body, dict):
                    self._send_json({"error": "Invalid auto-sync setting."}, 400)
                    return
                self.auto_sync.set_options(body)
                self._send_json(self.auto_sync.snapshot())
            elif p == "/api/add":
                urls = body.get("urls", [])
                connections = body.get("connections")
                start_now = body.get("start_now", True)
                if self.dn_queue and gofile_token is None and isinstance(urls, list) and any(
                    isinstance(url, str) and datanodes.is_fitgirl_url(url.strip()) for url in urls
                ):
                    if not isinstance(self.connection, ssl.SSLSocket):
                        self._send_json({"ok": False, "error": "DataNodes browser integration requires HTTPS."}, 403)
                        return
                    ids = datanodes.add_from_urls(self.manager, urls, connections, start_now)
                else:
                    ids = self.manager.add_tasks(urls, connections, start_now, gofile_token=gofile_token, req_headers=req_headers, source_page=source_page)
                self._send_json({"ok": True, "added": ids})
            elif p == "/api/task/pause":
                self._send_json({"ok": self.manager.pause_task(body.get("id"))})
            elif p == "/api/task/start":
                self._send_json({"ok": self.manager.start_task(body.get("id"))})
            elif p == "/api/task/remove":
                self._send_json({"ok": self.manager.remove_task(body.get("id"), bool(body.get("delete_files")))})
            elif p == "/api/tasks/pause":
                cnt = self.manager.pause_tasks(body.get("ids", []))
                self._send_json({"ok": True, "count": cnt})
            elif p == "/api/tasks/start":
                cnt = self.manager.start_tasks(body.get("ids", []))
                self._send_json({"ok": True, "count": cnt})
            elif p == "/api/tasks/remove":
                cnt = self.manager.remove_tasks(body.get("ids", []), bool(body.get("delete_files")))
                self._send_json({"ok": True, "count": cnt})
            elif p == "/api/task/move":
                self._send_json({"ok": self.manager.move_task(body.get("id"), body.get("dir"))})
            elif p == "/api/task/conns":
                self._send_json({"ok": self.manager.set_task_connections(body.get("id"), body.get("connections"))})
            elif p == "/api/task/update_link":
                ok, msg, can_force = self.manager.update_link(
                    body.get("id"), body.get("url"), force=bool(body.get("force")), gofile_token=gofile_token, req_headers=req_headers, source_page=source_page
                )
                self._send_json({
                    "ok": ok,
                    "error": "" if ok else msg,
                    "message": msg if ok else "",
                    "can_force": can_force,
                })
            elif p == "/api/task/verify":
                ok, msg = self.manager.verify_task(body.get("id"))
                self._send_json({"ok": ok, "error": "" if ok else msg, "message": msg if ok else ""})
            elif p == "/api/probe-url":
                probe_target = (body.get("url") or "").strip() if isinstance(body, dict) else ""
                if not probe_target.lower().startswith(("http://", "https://")):
                    self._send_json({"ok": False, "kind": "error", "error": "Invalid URL. Must start with http:// or https://"})
                    return
                with self.manager.lock:
                    p_ua = self.manager.settings["user_agent"]
                    p_ssl = self.manager.settings["ignore_ssl"]
                try:
                    info = _probe_url_once(probe_target, p_ua, p_ssl, 8, None, extra_headers=req_headers)
                    self._send_json({
                        "ok": True,
                        "kind": "direct",
                        "final_url": info["final_url"],
                        "filename": info["filename"],
                        "total_size": info["total_size"],
                    })
                except Exception as e:
                    msg = str(e)
                    if "webpage instead of a file" in msg:
                        kind = "webpage"
                    elif any(code in msg for code in ("HTTP 401", "HTTP 403", "HTTP 429", "HTTP 503")):
                        kind = "challenge"
                    elif "Server returned HTTP " in msg:
                        kind = "error"
                    else:
                        kind = "network"
                    if self.diagnostics and kind in ("challenge", "error", "network"):
                        host_only = urllib.parse.urlsplit(probe_target).hostname or ""
                        self.diagnostics.record_probe_failure("probe_url", kind, host_only)
                    self._send_json({"ok": False, "kind": kind, "error": msg})
            elif p == "/api/storage/switch":
                ok, err = self.manager.switch_to_connected_storage()
                self._send_json({"ok": ok, "error": "" if ok else err})
            elif p in ("/api/archive", "/api/archive/pause", "/api/archive/priority", "/api/archive/start"):
                if not isinstance(self.connection, ssl.SSLSocket) or self.usb_mounts is None:
                    self._send_json({"ok": False, "error": "Archive settings require HTTPS on OpenWrt."}, 403)
                    return
                if p == "/api/archive/pause":
                    self.manager.set_archive_paused(body.get("paused"))
                elif p == "/api/archive/priority":
                    self.manager.set_archive_priority(body.get("priority"))
                elif p == "/api/archive/start":
                    self.manager.request_archive_move()
                else:
                    self.manager.configure_archive(body.get("uuid"), body.get("threshold_gib"))
                self._send_json({"ok": True})
            elif p == "/api/settings":
                self.manager.update_settings(body)
                self._send_json({"ok": True})
            elif p == "/api/update":
                if not fastdl_update:
                    self._send_json({"ok": False, "error": "Router updates are not installed on this FastDL version."}, 503)
                else:
                    try:
                        directory = os.path.dirname(SCRIPT_PATH)
                        if body.get("action") == "channel":
                            channel = body.get("channel")
                            if channel not in fastdl_update.CHANNELS:
                                raise ValueError("Invalid update channel.")
                            self._send_json({"ok": True, "channel": fastdl_update.update_preference(directory, channel)})
                        else:
                            self._send_json(fastdl_update.start_apply(directory, SCRIPT_PATH, body.get("version"), body.get("channel")))
                    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                        self._send_json({"ok": False, "error": str(error)}, 502)
            elif p == "/api/clear_done":
                self.manager.clear_completed()
                self._send_json({"ok": True})
            elif p == "/api/dismiss_warning":
                self.manager.dismiss_state_warning()
                self._send_json({"ok": True})
            elif p == "/api/pause_all":
                cnt = self.manager.pause_all()
                self._send_json({"ok": True, "count": cnt})
            elif p == "/api/resume_all":
                cnt = self.manager.start_all()
                self._send_json({"ok": True, "count": cnt})
            elif p == "/api/restart":
                req_sp = (body.get("script_path") or "").strip() if isinstance(body, dict) else ""
                if req_sp:
                    if not req_sp.lower().endswith(".py"):
                        self._send_json({"ok": False, "error": "Script path must point to a .py file"}, 400)
                        return
                    target_script = req_sp
                else:
                    target_script = self.manager.get_script_path() or RESTART_TARGET[0]
                if not target_script.lower().endswith(".py") or not os.path.isfile(target_script):
                    self._send_json({"ok": False, "error": f"Script file not found on disk: {target_script}"}, 500)
                    return
                with RESTART_LOCK:
                    already = RESTART_REQUESTED[0]
                    if not already:
                        if req_sp:
                            self.manager.set_script_path_if_ready(req_sp)
                        RESTART_TARGET[0] = target_script
                        RESTART_REQUESTED[0] = True
                try:
                    self._send_json({"ok": True, "message": "Restarting FastDL safely...",
                                     "service_instance_id": SERVICE_INSTANCE_ID}, close_conn=True)
                finally:
                    if not already:
                        threading.Thread(target=self.main_server.shutdown, daemon=True).start()
            else:
                self._send_json({"ok": False, "error": "Unknown endpoint"}, 404)
        except Exception as e:
            if not self.close_connection:
                self._send_json({"ok": False, "error": str(e)}, 400, close_conn=upload)

    def do_HEAD(self):
        path_only = self.path.split("?", 1)[0]
        if path_only.startswith("/api/files/play/"):
            self._handle_file_play(path_only.rsplit("/", 1)[-1])
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_file_play(self, ticket):
        player = self.file_manager and self.file_manager.addons.get("player")
        if (not player or not isinstance(self.connection, ssl.SSLSocket)
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        player.serve(self, ticket)

    def _handle_file_download(self, ticket):
        if self.file_manager is None or not isinstance(self.connection, ssl.SSLSocket):
            self._send_json({"error": "File downloads require HTTPS."}, 403)
            return
        if self.headers.get("Sec-Fetch-Site") == "cross-site" or not re.fullmatch(r"[a-f0-9]{32}", ticket):
            self._send_json({"error": "Invalid download link."}, 403)
            return
        started = False
        try:
            with self.file_manager.open_download(ticket) as (name, file, remaining, validate):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(remaining))
                filename = urllib.parse.quote_from_bytes(os.fsencode(name), safe="")
                self.send_header("Content-Disposition", f"attachment; filename=\"download\"; filename*=UTF-8''{filename}")
                self.send_header("Cache-Control", "private, no-store")
                self._send_security_headers()
                started = True
                self.end_headers()
                while remaining:
                    chunk = file.read(min(remaining, CHUNK_READ_SIZE))
                    if not chunk or (len(chunk) == remaining and not validate()):
                        self.close_connection = True
                        break
                    self._safe_write(chunk)
                    if self.close_connection:
                        break
                    remaining -= len(chunk)
        except self.file_manager_error as error:
            if started:
                self.close_connection = True
            else:
                self._send_json({"error": str(error)}, error.status)

    def _handle_auto_sync_client(self):
        if self.file_manager is None or not isinstance(self.connection, ssl.SSLSocket):
            self._send_json({"error": "SMB sync requires HTTPS and File Manager."}, 403, close_conn=True)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Invalid SMB request size.")
            body = self._read_json()
            if not isinstance(body, dict):
                raise ValueError("Invalid SMB client request.")
            client = body.get("client")
            if not isinstance(client, str) or not re.fullmatch(r"[a-f0-9]{32}", client):
                raise ValueError("Invalid SMB client ID.")
            if body.get("action") == "pair":
                address = ipaddress.ip_address(self.client_address[0])
                if not address.is_private or address.is_loopback or address.is_link_local:
                    self._send_json({"error": "Connect to FastDL on the local network to pair."}, 403)
                    return
                if not self.auto_sync.redeem_pairing(body.get("ticket")):
                    self._send_json({"error": "Pairing code expired or already used. Copy a new one in FastDL Settings."}, 403)
                    return
                config = self._windows_smb_paths()
                credential = _windows_sync_credential(self.file_manager._access_key(), client)
                self._send_json({"credential": credential, **config})
                return
            credential = self.headers.get("X-FastDL-Sync-Token", "")
            if credential:
                expected = _windows_sync_credential(self.file_manager._access_key(), client)
                if not hmac.compare_digest(credential.encode("utf-8"), expected.encode("ascii")):
                    self._send_json({"error": "Windows sync credentials expired. Pair with FastDL again."}, 401)
                    return
            else:
                self.file_manager._authorize(self.headers.get("X-FastDL-File-Key", ""))
            action = body.get("action")
            if action in ("diagnostics", "diagnostics-start", "diagnostics-report") and self.diagnostics:
                if action == "diagnostics-report":
                    self._send_json({"ok": self.diagnostics.submit("windows", body)})
                    return
                if action == "diagnostics-start":
                    self._start_diagnostics()
                run = self.diagnostics.snapshot()
                response = {"ok": True, "run": run, "archive_diagnostics": True}
                if run and (action == "diagnostics-start" or "windows" not in run["components"]):
                    response.update(self._windows_smb_paths())
                self._send_json(response)
                return
            result = self.auto_sync.update_client(body)
            if body["action"] == "status":
                result.update(self._windows_smb_paths())
            if body["action"] == "catalog" and result["available"] and not result.get("manual_job"):
                host = self.connection.getsockname()[0]
                result.update(self.file_manager._completed_sync_files(
                    include_archive=True, smb_paths=_samba_source_resolver(host)))
                if body.get("relative_paths") is not True:
                    result["entries"] = [entry for entry in result["entries"] if len(entry["relative"]) == 1]
        except self.file_manager_error as error:
            self._send_json({"error": str(error)}, error.status, close_conn=True)
            return
        except ValueError:
            self._send_json({"error": "Invalid Windows sync request."}, 400, close_conn=True)
            return
        self._send_json(result)

    def _windows_smb_paths(self):
        host = self.connection.getsockname()[0]
        resolve = _samba_source_resolver(host)
        primary, downloads, *_ = self.file_manager.snapshot()
        primary_share = next(iter(resolve(primary)), "")
        downloads_share = next(iter(resolve(downloads)), "")
        prefix = []
        if not primary_share and primary and downloads.startswith(primary + "/"):
            primary_share = downloads_share
            if primary_share:
                prefix = os.path.relpath(downloads, primary).split(os.sep)
        archives = {storage_id: next(iter(resolve(self.file_manager.archive_root(storage_id))), "")
                    for storage_id in self.file_manager.secondary_mounts()}
        return {"primary_share": primary_share, "downloads_share": downloads_share,
                "primary_path_prefix": prefix, "archive_shares": archives}

    def _start_diagnostics(self):
        return self.diagnostics.start(self.manager, os.path.dirname(SCRIPT_PATH),
                                      _samba_source_resolver(self.connection.getsockname()[0]))

    def _create_windows_pairing(self, key, session, trusted_device):
        if not trusted_device:
            self.file_manager._authorize(key, session)
        local_address = ipaddress.ip_address(self.connection.getsockname()[0])
        client_address = ipaddress.ip_address(self.client_address[0])
        if (local_address.version != 4 or not local_address.is_private or local_address.is_loopback
                or not client_address.is_private or client_address.is_loopback):
            raise self.file_manager_error("Open FastDL using the router's LAN address to pair.", 403)
        path = os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl-tls", "server.pem")
        with open(path, encoding="ascii") as certificate:
            pem = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                            certificate.read(65536), re.DOTALL)
        if not pem:
            raise self.file_manager_error("The FastDL HTTPS certificate is unavailable.", 503)
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.group())).hexdigest()
        endpoint = {"host": str(local_address), "port": APP_PORT, "certificate_sha256": fingerprint}
        return {"code": self.auto_sync.create_pairing(endpoint)}

    def _file_access_credentials(self, https):
        approved_cert = getattr(self.connection.context, "_fastdl_device_cert", None) if https else None
        trusted_device = approved_cert is not None and self.connection.getpeercert(binary_form=True) == approved_cert
        key = self.headers.get("X-FastDL-File-Key", "")
        cookie_name = self.file_manager.SESSION_COOKIE
        session = next((
            cookie[len(cookie_name) + 1:]
            for header in self.headers.get_all("Cookie", [])
            for part in header.split(";")
            if (cookie := part.strip()).startswith(cookie_name + "=")
        ), "") if https else ""
        return key, session, trusted_device

    def _handle_isp(self):
        if self.isp_manager is None:
            self._send_json({"ok": False, "error": "ISP module is unavailable."}, 503)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 32768:
            self._send_json({"ok": False, "error": "Invalid ISP request size."}, 400, close_conn=True)
            return
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        try:
            result = self.isp_manager.handle(body)
        except self.isp_error as error:
            self._send_json({"ok": False, "error": str(error)}, error.status)
        else:
            self._send_json(result)

    def _handle_isp_push(self):
        if self.isp_manager is None:
            self._send_json({"ok": False, "error": "ISP module is unavailable."}, 503, close_conn=True)
            return
        if getattr(self.server, "tls_context", None) is not None and not isinstance(self.connection, ssl.SSLSocket):
            self._send_json({"ok": False, "error": "ISP background push requires HTTPS."}, 403, close_conn=True)
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json({"ok": False, "error": "Content-Type must be application/json."}, 403, close_conn=True)
            return
        host_hdr = (self.headers.get("Host") or "").strip()
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not _same_origin_url(origin, host_hdr) and not re.fullmatch(r"chrome-extension://[a-p]{32}", origin):
            self._send_json({"ok": False, "error": "Forbidden: Origin mismatch."}, 403, close_conn=True)
            return
        token = self.headers.get("X-FastDL-ISP-Token", "")
        if not self.isp_manager.authorize_token(token):
            self._send_json({"ok": False, "error": "Invalid FastDL ISP sync token."}, 401, close_conn=True)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 32768:
            self._send_json({"ok": False, "error": "Invalid ISP payload size."}, 400, close_conn=True)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            result = self.isp_manager.update_provider(body)
        except self.isp_error as error:
            self._send_isp_push_json({"ok": False, "error": str(error)}, error.status, origin)
        except ValueError:
            self._send_isp_push_json({"ok": False, "error": "Invalid JSON payload."}, 400, origin)
        else:
            self._send_isp_push_json(result, 200, origin)

    def _send_isp_push_json(self, obj, code=200, origin=""):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if origin and re.fullmatch(r"chrome-extension://[a-p]{32}", origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self._send_security_headers()
        self.end_headers()
        self._safe_write(raw)

    def _handle_homeproxy(self):
        if not 0 < int(self.headers.get("Content-Length") or 0) <= 512:
            self._send_json({"error": "Invalid HomeProxy request size."}, 400, close_conn=True)
            return
        body = self._read_json()
        if not isinstance(body, dict) or body.get("action") not in ("status", "quota", "public-ip", "set"):
            self._send_json({"error": "Invalid HomeProxy action."}, 400)
            return
        if not isinstance(self.connection, ssl.SSLSocket):
            self._send_json({"error": "HomeProxy control requires HTTPS."}, 403)
            return
        if self.homeproxy is None or not self.homeproxy.available():
            self._send_json({"installed": False})
            return
        action = body["action"]
        try:
            can_control = False
            if action != "quota":
                if self.file_manager is not None:
                    key, session, trusted_device = self._file_access_credentials(True)
                    try:
                        if not trusted_device:
                            self.file_manager._authorize(key, session)
                        can_control = True
                    except self.file_manager_error:
                        if action != "status":
                            raise
                elif action != "status":
                    self._send_json({"error": "File Manager access is required for HomeProxy."}, 503)
                    return
            if action == "status":
                result = self.homeproxy.status()
                if not can_control:
                    result = {key: value for key, value in result.items() if key in ("running", "changing")}
                result = {**result, "can_control": can_control}
            elif action == "quota":
                result = self.homeproxy.subscription_quota(refresh=body.get("refresh") is True)
            elif action == "public-ip":
                result = self.homeproxy.public_ip(refresh=body.get("refresh") is True)
            elif type(body.get("enabled")) is bool:
                result = self.homeproxy.set_running(body["enabled"])
            else:
                self._send_json({"error": "A HomeProxy On or Off state is required."}, 400)
                return
        except (self.file_manager_error, self.homeproxy_error) as error:
            self._send_json({"error": str(error)}, error.status)
        else:
            self._send_json({"installed": True, **result})

    def _handle_file_manager(self, stream=False, upload=False):
        if self.file_manager is None:
            self._send_json({"ok": False, "error": "File Manager is unavailable."}, 503, close_conn=True)
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if upload:
            raw_length = self.headers.get("Content-Length", "")
            if (not raw_length.isascii() or not raw_length.isdecimal() or not 0 <= length < 2**63
                    or len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get("Transfer-Encoding")):
                self._send_json({"ok": False, "error": "Invalid upload body length."}, 400, close_conn=True)
                return
        elif not 0 < length <= 64 * 1024:
            self._send_json({"ok": False, "error": "Invalid file manager request size."}, 400, close_conn=True)
            return
        https = isinstance(self.connection, ssl.SSLSocket)
        if (stream or upload) and not https:
            self._send_json({"ok": False, "error": "File transfers require HTTPS."}, 403, close_conn=True)
            return

        if upload:
            metadata = self.headers.get("X-FastDL-Upload", "")
            try:
                if not 0 < len(metadata) <= 60 * 1024:
                    raise ValueError
                body = json.loads(urllib.parse.unquote(metadata, errors="strict"))
            except (ValueError, UnicodeError):
                self._send_json({"ok": False, "error": "Invalid upload metadata."}, 400, close_conn=True)
                return
        else:
            body = self._read_json()
        key, session, trusted_device = self._file_access_credentials(https)
        cookie_name = self.file_manager.SESSION_COOKIE
        started = False
        try:
            if upload:
                result = self.file_manager.upload(body, length, self.rfile.read, key, session, trusted_device=trusted_device)
            elif stream:
                automatic = isinstance(body, dict) and body.get("automatic") is True
                manual_sync = isinstance(body, dict) and body.get("manual_sync") is True
                if manual_sync and self.auto_sync.snapshot()["transport"] != "https":
                    self._send_json({"error": "Select HTTPS in FastDL Settings to use browser folder sync."}, 409)
                    return
                if automatic and not self.auto_sync.browser_allowed():
                    self._send_json({"error": "HTTPS auto-sync is inactive."}, 409)
                    return
                with self.file_manager.open_stream(body, key, session, trusted_device=trusted_device) as (file, remaining, validate):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(remaining))
                    self.send_header("X-FastDL-Offset", str(body.get("offset", 0)))
                    self.send_header("Cache-Control", "no-store")
                    self._send_security_headers()
                    started = True
                    self.end_headers()
                    while remaining:
                        if ((automatic and not self.auto_sync.browser_allowed()) or
                                (manual_sync and self.auto_sync.snapshot()["transport"] != "https")):
                            self.close_connection = True
                            break
                        chunk = file.read(min(remaining, CHUNK_READ_SIZE))
                        if not chunk or (len(chunk) == remaining and not validate()):
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            elif https and isinstance(body, dict) and body.get("action") == "auto-sync-pair":
                result = self._create_windows_pairing(key, session, trusted_device)
            elif https and isinstance(body, dict) and body.get("action") in ("smb-manual-start", "smb-manual-status", "smb-manual-cancel"):
                if not trusted_device:
                    self.file_manager._authorize(key, session)
                try:
                    if body["action"] == "smb-manual-start":
                        host = self.connection.getsockname()[0]
                        entries = self.file_manager.smb_manual_entries(body, _samba_source_resolver(host))
                        result = self.auto_sync.manual_status(entries=entries)
                    else:
                        result = self.auto_sync.manual_status(job=body.get("job", ""),
                                                              cancel=body["action"] == "smb-manual-cancel")
                except (ValueError, OSError) as error:
                    raise self.file_manager_error(str(error), 409) from error
                result = {"ok": True, **result}
            else:
                result = self.file_manager.handle(body, key, session, remember=https, trusted_device=trusted_device,
                                                  router_browse=https, auto_sync_enabled=self.auto_sync.browser_allowed())
        except self.file_manager_error as error:
            if started:
                self.close_connection = True
            else:
                self._send_json({"ok": False, "error": str(error)}, error.status, close_conn=upload)
        else:
            token = result.pop("_session", None)
            cookie = None
            if token:
                cookie = (f"{cookie_name}={token}; Max-Age={self.file_manager.SESSION_MAX_AGE}; "
                          "Path=/api/files; Secure; HttpOnly; SameSite=Strict")
            self._send_json(result, session_cookie=cookie)

    def _handle_usb_storage(self, change=False):
        if self.usb_mounts is None or self.file_manager is None:
            self._send_json({"ok": False, "error": "USB mount controls are unavailable."}, 503, close_conn=change)
            return
        https = isinstance(self.connection, ssl.SSLSocket)
        if not https:
            self._send_json({"ok": False, "error": "USB mount controls require HTTPS."}, 403, close_conn=change)
            return
        try:
            if not change:
                items = self.usb_mounts.list()
            else:
                length = int(self.headers.get("Content-Length", "") or 0)
                if not 0 < length <= 512:
                    self._send_json({"ok": False, "error": "Invalid USB request."}, 400, close_conn=True)
                    return
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("Invalid USB request.")
                key, session, trusted = self._file_access_credentials(https)
                if not trusted:
                    self.file_manager._authorize(key, session)
                with contextlib.ExitStack() as stack:
                    for gate in (self.file_manager.io_gate, self.file_manager.stream_gate):
                        if not gate.acquire(blocking=False):
                            raise ValueError("A File Manager operation is active. Try again after it completes.")
                        stack.callback(gate.release)
                    with self.manager.lock:
                        if self.manager.archive_task and body.get("mounted") is False:
                            raise ValueError("Wait for the current archive move to finish.")
                    items = self.usb_mounts.change(body.get("uuid"), body.get("mounted"), self.manager)
                self.manager._refresh_disk_cache()
        except self.file_manager_error as error:
            self._send_json({"ok": False, "error": str(error)}, error.status)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            self._send_json({"ok": False, "error": str(error)}, 409)
        else:
            self._send_json({"ok": True, "drives": items})


def _setup_file_manager(manager):
    directory = os.path.dirname(SCRIPT_PATH)
    try:
        from fastdl_files import FileError, FileManager, _inside
        assets = {}
        for name, media_type in (("fastdl_files.js", "text/javascript"), ("fastdl_files.css", "text/css")):
            with open(os.path.join(directory, name), "rb") as asset:
                assets["/static/" + name] = (asset.read(), media_type + "; charset=utf-8")
    except (ImportError, OSError):
        return
    try:
        with open(os.path.join(directory, "fastdl_diagnostics.js"), "rb") as asset:
            assets["/static/fastdl_diagnostics.js"] = (asset.read(), "text/javascript; charset=utf-8")
    except OSError:
        pass
    try:
        with open(os.path.join(directory, "fastdl_sync.js"), "rb") as asset:
            assets["/static/fastdl_sync.js"] = (asset.read(), "text/javascript; charset=utf-8")
    except OSError:
        pass
    try:
        with open(os.path.join(directory, "fastdl_auto_sync.js"), "rb") as asset:
            assets["/static/fastdl_auto_sync.js"] = (asset.read(), "text/javascript; charset=utf-8")
        with open(os.path.join(directory, "fastdl_auto_sync.html"), "rb") as asset:
            assets["/auto-sync"] = (asset.read(), "text/html; charset=utf-8")
    except OSError:
        pass

    def storage_snapshot():
        with manager.lock:
            root = manager._active_mountpoint if manager.storage_ready else ""
            return (
                root, manager.settings.get("download_dir") or DEFAULT_DL_DIR,
                manager._active_storage_id, (STATE_DIR, INCOMPLETE_DIR), bool(manager.active_runs),
            )

    def secondary_mounts():
        from fastdl_usb import configured_mounts
        if not Handler.usb_mounts:
            return {}
        held = Handler.usb_mounts.protected_mounts()
        primary = manager._active_mountpoint
        result = {}
        for storage_id, entry in configured_mounts().items():
            target = entry["target"]
            if target == primary or target in held:
                continue
            info = get_mount_info(target)
            if info["mountpoint"] == target and _get_fs_uuid_for_device(info["device"]) == storage_id:
                result[storage_id] = target
        return result

    @contextlib.contextmanager
    def mutation_guard(root, storage_id, paths):
        # Share the downloader's reservation lock only for the final directory-entry update.
        with manager._probe_lock, manager.lock, DEST_LOCK:
            primary = (manager.storage_ready and manager._active_mountpoint == root
                       and manager._active_storage_id == storage_id)
            protected = [BASE_DIR, manager.settings.get("download_dir") or DEFAULT_DL_DIR]
            destinations = [STATE_DIR, INCOMPLETE_DIR, *RESERVED_DESTS]
            if root != "/" and not primary:
                from fastdl_usb import active_swaps
                if secondary_mounts().get(storage_id) != root:
                    raise FileError("The USB drive changed. Reopen File Manager.", 409)
                destinations.extend(item["path"] for item in active_swaps(root))
            for task in manager.tasks:
                destinations.append(task.get("pending_dest_path"))
                if task.get("archive_source"):
                    destinations.extend((task["archive_source"].get("path"), task.get("dest_path")))
                if task["id"] in manager.active_runs or task["id"] == manager.archive_task:
                    destinations.append(task.get("dest_path"))

            def check(path):
                if (any(_inside(folder, path) for folder in protected)
                        or any(item and (_inside(item, path) or _inside(path, item)) for item in destinations)):
                    raise FileError("This item is in use or managed by FastDL.", 409)

            for path in paths:
                check(path)
            yield check

    def completed_downloads(storage_id):
        with manager.lock:
            return [(t["dest_path"], t["total_size"], t.get("completed_at"), t.get("game_folder", "")) for t in manager.tasks
                    if t["status"] == "completed" and t.get("dest_path") and t.get("storage_id") == storage_id
                    and not t.get("archive_uuid") and t.get("verify_status") != "corrupt"]

    def archived_downloads(storage_id):
        with manager.lock:
            return [(t["archive_uuid"], t["dest_path"], t["total_size"], t.get("archive_sync_version"),
                     t.get("archive_file_stamp"), t.get("completed_at"), t.get("game_folder", ""))
                    for t in manager.tasks if t["status"] == "completed" and t.get("dest_path")
                    and t.get("archive_uuid") and t.get("storage_id") == storage_id and t.get("verify_status") != "corrupt"]

    def archive_root(archive_uuid):
        from fastdl_usb import configured_mounts
        entry = configured_mounts().get(archive_uuid)
        if not entry:
            return None
        target = entry["target"]
        volume = get_mount_info(target)
        if volume["mountpoint"] == target and _get_fs_uuid_for_device(volume["device"]) == archive_uuid:
            return os.path.join(target, "FastDL-Archive")
        return None

    protect_mounts = Handler.usb_mounts.protected_mounts if Handler.usb_mounts else None
    Handler.file_manager = FileManager(storage_snapshot, mutation_guard,
                                       os.path.join(directory, "fastdl_files.key"), completed_downloads,
                                       protected_router_paths=protect_mounts,
                                       archived_downloads=archived_downloads, archive_root=archive_root,
                                       secondary_mounts=secondary_mounts)
    def sync_excluded():
        with manager.lock:
            return {path for task in manager.tasks
                    for path in (task.get("part_path"), task.get("pending_dest_path"),
                                 (task.get("archive_source") or {}).get("path"),
                                 task.get("dest_path") if task["status"] != "completed" or task.get("verify_status") == "corrupt" else None)
                    if path}

    Handler.file_manager.sync_excluded = sync_excluded
    Handler.file_manager_error = FileError
    Handler.file_manager_assets = assets
    threading.Thread(target=Handler.file_manager.heal_usb_smb_permissions, daemon=True).start()
    for name in ("player", "editor"):
        module = "fastdl_file_" + name
        entry = os.path.join(directory, module + ".js")
        if not os.path.isfile(entry):
            continue
        try:
            addon = __import__(module).Addon()
        except ImportError:
            continue
        required = (module + ".css", "fastdl_editor_code.js") if name == "editor" else (module + ".css",)
        if not all(os.path.isfile(os.path.join(directory, file)) for file in required):
            continue
        for filename, media_type in {module + ".js": "text/javascript", **addon.assets}.items():
            path = os.path.join(directory, filename)
            if os.path.isfile(path):
                Handler.file_manager_addon_assets["/static/" + filename] = (path, media_type)
        if name == "player":
            addon.images_enabled = all("/static/fastdl_file_images." + extension in Handler.file_manager_addon_assets
                                       for extension in ("js", "css"))
        Handler.file_manager.addons[name] = addon


def _setup_isp(manager):
    directory = os.path.dirname(SCRIPT_PATH)
    try:
        from fastdl_isp import ISPError, ISPQuotaManager
        assets = {}
        for name, media_type in (("fastdl_isp.js", "text/javascript"), ("fastdl_isp.css", "text/css")):
            with open(os.path.join(directory, name), "rb") as asset:
                assets["/static/" + name] = (asset.read(), media_type + "; charset=utf-8")
    except (ImportError, OSError):
        return
    Handler.isp_manager = ISPQuotaManager(
        directory,
        lambda: STATE_DIR,
        lambda: manager.storage_ready and check_storage_mounted(STATE_DIR)[0],
    )
    Handler.isp_error = ISPError
    Handler.isp_assets = assets


def _setup_homeproxy():
    try:
        from fastdl_homeproxy import HomeProxy, HomeProxyError
        with open(os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl_homeproxy.js"), "rb") as asset:
            frontend = asset.read()
    except (ImportError, OSError):
        return
    Handler.homeproxy = HomeProxy()
    Handler.homeproxy_error = HomeProxyError
    Handler.file_manager_assets["/static/fastdl_homeproxy.js"] = (frontend, "text/javascript; charset=utf-8")


class ReusableHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64
    tls_context = None
    tls_context_provider = None
    legacy_update_probe = False

    def _serve_legacy_update_probe(self, request):
        # FastDL 1.8.1–1.8.4 verify updates over plaintext HTTP on IPv4 loopback.
        with request.makefile("rb") as source:
            if source.readline(128) != b"GET /api/update/version HTTP/1.1\r\n":
                return
            remaining = 4096
            while remaining > 0:
                header = source.readline(remaining + 1)
                if header == b"\r\n":
                    break
                if not header:
                    return
                remaining -= len(header)
            else:
                return
        if fastdl_update:
            state = fastdl_update.local_status(os.path.dirname(SCRIPT_PATH))
            payload = json.dumps(state).encode("utf-8")
            headers = ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                       f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n")
            request.sendall(headers.encode("ascii") + payload)

    def process_request_thread(self, request, client_address):
        context = self.tls_context_provider() if self.tls_context_provider is not None else self.tls_context
        if context is not None:
            try:
                request.settimeout(10)
                if (self.legacy_update_probe and client_address[0] == "127.0.0.1"
                        and request.recv(1, socket.MSG_PEEK) == b"G"):
                    try:
                        request.settimeout(1)
                        self._serve_legacy_update_probe(request)
                    finally:
                        self.close_request(request)
                    return
                request = context.wrap_socket(request, server_side=True)
            except OSError:
                self.close_request(request)
                return
        super().process_request_thread(request, client_address)


def _fastdl_tls_context(script_path):
    directory = os.path.join(os.path.dirname(script_path), "fastdl-tls")
    if not os.path.isdir(directory):
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(os.path.join(directory, "server.pem"), os.path.join(directory, "server.key"))
    try:
        with open(os.path.join(directory, "fastdl-device.cer"), "rb") as certificate:
            device = certificate.read(65537)
        if not 0 < len(device) <= 65536:
            raise ValueError("Invalid certificate size")
        context.load_verify_locations(cadata=device)
        context.verify_mode = ssl.CERT_OPTIONAL
        context._fastdl_device_cert = device
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"FastDL: could not load the approved device certificate ({error})", file=sys.stderr)
    return context


def _fastdl_lan_https_server(script_path):
    directory = os.path.join(os.path.dirname(script_path), "fastdl-tls", "lan-domain")
    if not os.path.isdir(directory):
        return None
    certificate = os.path.join(directory, "server.pem")
    key = os.path.join(directory, "server.key")

    def load_context():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        return context

    try:
        with open(os.path.join(directory, "address"), encoding="ascii") as config:
            address = ipaddress.IPv4Address(config.read(64).strip())
        if not address.is_private or address.is_unspecified or address.is_reserved or address.is_loopback:
            raise ValueError("A private LAN IPv4 address is required")
        certificate_stat = os.stat(certificate)
        context = load_context()
        server = ReusableHTTPServer((str(address), 443), Handler)
    except (OSError, ValueError) as error:
        print(f"FastDL: could not start LAN domain HTTPS ({error})", file=sys.stderr)
        return None
    next_check = 0
    lock = threading.Lock()

    def current_context():
        nonlocal certificate_stat, context, next_check
        if time.monotonic() < next_check or not lock.acquire(blocking=False):
            return context
        try:
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + 10
                on_disk = os.stat(certificate)
                if (on_disk.st_ino, on_disk.st_mtime_ns) != (certificate_stat.st_ino, certificate_stat.st_mtime_ns):
                    context = load_context()
                    certificate_stat = on_disk
        except OSError as error:
            print(f"FastDL: keeping the previous LAN certificate ({error})", file=sys.stderr)
        finally:
            lock.release()
        return context

    server.tls_context_provider = current_context
    return server


def main():
    tls_context = _fastdl_tls_context(SCRIPT_PATH)
    if sys.platform.startswith("linux") and shutil.which("uci") and shutil.which("block"):
        try:
            from fastdl_usb import USBMounts
        except ImportError:
            pass
        else:
            Handler.usb_mounts = USBMounts()
    mgr = DownloadManager(usb_hold=Handler.usb_mounts.held_mount() if Handler.usb_mounts else "")
    Handler.manager = mgr
    Handler.theme_stylesheet = _ThemeStylesheet()
    Handler.auto_sync = AutoSyncState(os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl-auto-sync.enabled"))
    _setup_file_manager(mgr)
    _setup_homeproxy()
    _setup_isp(mgr)
    if fuckingfast:
        try:
            with open(os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl_fuckingfast.js"), "rb") as asset:
                Handler.file_manager_assets["/static/fastdl_fuckingfast.js"] = (asset.read(), "text/javascript; charset=utf-8")
            Handler.ff_queue = fuckingfast.BrowserQueue(mgr)
        except OSError:
            pass
    if datanodes:
        try:
            with open(os.path.join(os.path.dirname(SCRIPT_PATH), "fastdl_datanodes.js"), "rb") as asset:
                Handler.file_manager_assets["/static/fastdl_datanodes.js"] = (asset.read(), "text/javascript; charset=utf-8")
            Handler.dn_queue = datanodes.BrowserQueue(mgr)
        except OSError:
            pass
    srv = ReusableHTTPServer(("0.0.0.0", APP_PORT), Handler)
    srv.tls_context = tls_context
    srv.legacy_update_probe = True
    Handler.main_server = srv
    lan_server = _fastdl_lan_https_server(SCRIPT_PATH)

    def handle_sig(signum, frame):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    try:
        if lan_server is not None:
            threading.Thread(target=lan_server.serve_forever, daemon=True).start()
        srv.serve_forever()
    finally:
        if lan_server is not None:
            lan_server.shutdown()
            lan_server.server_close()
        mgr.shutdown()
        srv.server_close()
    if RESTART_REQUESTED[0]:
        time.sleep(0.3)
        target_script = RESTART_TARGET[0]
        args = [sys.executable]
        if sys.dont_write_bytecode:
            args.append("-B")
        if getattr(sys.stdout, "write_through", False):
            args.append("-u")
        args.append(target_script)
        args.extend(sys.argv[1:])
        os.execv(sys.executable, args)


if __name__ == "__main__":
    if len(sys.argv) > 4 and sys.argv[1] == "--verify-worker":
        _verify_worker(sys.argv[2], int(sys.argv[3]), sys.argv[4:])
    else:
        main()
