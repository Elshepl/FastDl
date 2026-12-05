"""Read Linux's live mount topology and resolve equivalent SMB paths."""

import os
import posixpath as path
import re
import shlex
import subprocess
from dataclasses import dataclass


_ESCAPE = re.compile(r"\\([0-7]{3})")
_INTERNAL_FILESYSTEMS = {"overlay", "rootfs", "tmpfs", "ramfs", "squashfs", "ubifs", "proc", "sysfs", "devtmpfs"}


def _decode(value):
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


@dataclass(frozen=True)
class Mount:
    mount_id: int
    device_id: str
    root: str
    target: str
    filesystem: str
    source: str
    read_only: bool


def read_mounts(filename="/proc/self/mountinfo"):
    mounts = []
    try:
        with open(filename, encoding="utf-8", errors="surrogateescape") as stream:
            for line in stream:
                before, separator, after = line.partition(" - ")
                left, right = before.split(), after.split()
                if not separator or len(left) < 6 or len(right) < 3 or not left[0].isdigit():
                    continue
                mounts.append(Mount(int(left[0]), left[2], _decode(left[3]), _decode(left[4]),
                                    right[0], _decode(right[1]),
                                    "ro" in left[5].split(",") or "ro" in right[2].split(",")))
    except OSError:
        pass
    return mounts


def relative_under(target, parent):
    if target == parent:
        return ""
    prefix = parent.rstrip("/") + "/"
    return target[len(prefix):] if target.startswith(prefix) else None


def mount_for(target, mounts):
    candidates = [item for item in mounts if relative_under(target, item.target) is not None]
    return max(candidates, key=lambda item: (len(item.target), item.mount_id), default=None)


def _underlying(target, mount):
    return path.normpath(path.join(mount.root, relative_under(target, mount.target)))


def share_relative(folder, share, mounts, samefile=os.path.samefile):
    direct = relative_under(folder, share)
    if direct is not None:
        return direct
    source, exported = mount_for(folder, mounts), mount_for(share, mounts)
    if not source or not exported or source.device_id != exported.device_id or source.filesystem != exported.filesystem:
        return None
    relative = relative_under(_underlying(folder, source), _underlying(share, exported))
    if relative is None:
        return None
    try:
        # A nested mount or symlink can hide the apparent backing directory.
        return relative if samefile(folder, path.join(share, relative)) else None
    except OSError:
        return None


def _command(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=2, check=False)
        return result.stdout if result.returncode == 0 else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def inspect_path(configured, mounts):
    resolved = os.path.realpath(configured)
    mount = mount_for(resolved, mounts)
    details = {"configured_path": configured, "resolved_path": resolved}
    checks = {"mount": "unknown", "filesystem": "unknown", "mount_setup": "unknown"}
    if not mount:
        return checks, details

    filesystem = mount.filesystem
    if filesystem == "fuseblk" and mount.source.startswith("/dev/"):
        for line in _command("block", "info").splitlines():
            device, _, options = line.partition(":")
            if device == mount.source:
                match = re.search(r'(?:^|\s)TYPE="([A-Za-z0-9._+-]{1,24})"', options)
                if match:
                    filesystem = match[1]
                break
    if not re.fullmatch(r"[a-zA-Z0-9._+-]{1,24}", filesystem):
        filesystem = "unknown"
    checks["filesystem"] = filesystem
    details.update(mountpoint=mount.target, filesystem_root=mount.root)
    if mount.target == "/" or mount.filesystem in _INTERNAL_FILESYSTEMS:
        checks["mount"] = "internal"
    else:
        checks["mount"] = "read_only" if mount.read_only else "mounted"

    if mount.target != "/":
        matching_targets = set()
        for line in _command("uci", "-q", "show", "fstab").splitlines():
            key, _, value = line.partition("=")
            if key.startswith("fstab.") and key.endswith(".target"):
                try:
                    targets = shlex.split(value)
                except ValueError:
                    continue
                matching_targets.update(targets)
        if mount.target in matching_targets:
            checks["mount_setup"] = "fstab_configured"
        elif mount.root != "/":
            checks["mount_setup"] = "subtree"
        else:
            checks["mount_setup"] = "not_in_fstab"
    return checks, details
