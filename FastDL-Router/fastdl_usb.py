import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import threading
import tempfile
import time


USB_ROOT = "/USB-Drive"
UUID_PATTERN = re.compile(r"[A-Za-z0-9-]{4,80}")
TARGET_PATTERN = re.compile(r"/USB-Drive/[A-Za-z0-9][A-Za-z0-9._-]*")
PRIMARY_SERVICES = ("aria2", "transmission", "minidlna", "samba4", "filebrowser", "tv-bridge")


class USBError(RuntimeError):
    pass


def command(*args, check=True):
    result = subprocess.run(args, capture_output=True, text=True, timeout=20)
    if check and result.returncode:
        raise USBError(result.stderr.strip()[:240] or f"{os.path.basename(args[0])} failed.")
    return result


def configured_mounts():
    config = {}
    for line in command("uci", "-q", "show", "fstab", check=False).stdout.splitlines():
        name, sep, value = line.partition("=")
        if not sep or not name.startswith("fstab."):
            continue
        section, _, key = name[6:].partition(".")
        try:
            config.setdefault(section, {})[key] = shlex.split(value)[0]
        except (IndexError, ValueError):
            continue
    result = {}
    for entry in config.values():
        uuid, target = entry.get("uuid", ""), entry.get("target", "")
        if (entry.get("") == "mount" and entry.get("enabled") == "1"
                and UUID_PATTERN.fullmatch(uuid) and TARGET_PATTERN.fullmatch(target)):
            result[uuid] = entry
    return result


def connected_devices():
    devices = {}
    for line in command("block", "info").stdout.splitlines():
        device, sep, attributes = line.partition(":")
        if not sep or not re.fullmatch(r"/dev/sd[a-z]+[0-9]+", device):
            continue
        fields = dict(token.split("=", 1) for token in shlex.split(attributes) if "=" in token)
        if fields.get("UUID"):
            if fields["UUID"] in devices:
                # Never choose between two partitions with the same filesystem UUID.
                devices[fields["UUID"]] = None
            else:
                devices[fields["UUID"]] = (device, fields)
    return devices


def mount_table():
    with open("/proc/mounts", encoding="utf-8") as file:
        return {parts[1]: parts[0] for line in file if len(parts := line.split()) >= 2}


def active_swaps(target):
    with open("/proc/swaps", encoding="utf-8") as file:
        return [
            {"path": parts[0], "used": int(parts[3]), "priority": int(parts[4])}
            for line in list(file)[1:]
            if len(parts := line.split()) >= 5 and parts[0].startswith(target + "/")
        ]


def service_running(service):
    path = "/etc/init.d/" + service
    return os.path.isfile(path) and command(path, "status", check=False).returncode == 0


def wait_for_service(service, running):
    deadline = time.monotonic() + 10
    while service_running(service) != running:
        if time.monotonic() >= deadline:
            action = "start" if running else "stop"
            raise USBError(f"{service} did not {action} in time.")
        time.sleep(0.25)


class USBMounts:
    def __init__(self, state_path="/var/run/fastdl-usb/mounts.json"):
        self.lock = threading.Lock()
        self.state_path = state_path
        directory = os.path.dirname(state_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise USBError("USB mount state directory is not private.")
        self.records = {}
        try:
            with open(state_path, encoding="utf-8") as file:
                self.records = json.load(file)
        except FileNotFoundError:
            pass

    def save(self):
        with tempfile.NamedTemporaryFile("w", dir=os.path.dirname(self.state_path), encoding="utf-8", delete=False) as file:
            temp = file.name
            try:
                json.dump(self.records, file)
                file.close()
                os.replace(temp, self.state_path)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)

    def held_mount(self):
        return next((record["target"] for record in self.records.values() if record["primary"]), "")

    def protected_mounts(self):
        return tuple(record["target"] for record in self.records.copy().values())

    def list(self):
        if not self.lock.acquire(blocking=False):
            raise USBError("Another USB operation is in progress.")
        try:
            return self._list()
        finally:
            self.lock.release()

    def _list(self):
        config, devices, mounts = configured_mounts(), connected_devices(), mount_table()
        items = []
        for uuid, entry in sorted(config.items(), key=lambda item: item[1]["target"]):
            target = entry["target"]
            connected = devices.get(uuid)
            device, fields = connected or ("", {})
            mounted = bool(device and mounts.get(target) == device)
            total = self.records.get(uuid, {}).get("total", 0)
            try:
                if mounted:
                    total = shutil.disk_usage(target).total
                elif device and not total:
                    with open(f"/sys/class/block/{os.path.basename(device)}/size", encoding="ascii") as file:
                        total = int(file.read()) * 512
            except OSError:
                pass
            items.append({
                "uuid": uuid, "target": target, "label": fields.get("LABEL") or os.path.basename(target),
                "connected": bool(device), "mounted": mounted, "total": total,
                "restore_pending": uuid in self.records,
            })
        return items

    def change(self, uuid, should_mount, manager):
        if not isinstance(uuid, str) or not UUID_PATTERN.fullmatch(uuid) or type(should_mount) is not bool:
            raise USBError("Invalid USB request.")
        if not self.lock.acquire(blocking=False):
            raise USBError("Another USB operation is in progress.")
        try:
            config = configured_mounts()
            entry = config.get(uuid)
            connected = connected_devices().get(uuid)
            if not entry or not connected:
                raise USBError("Connect the configured USB drive first.")
            device, fields = connected
            target = entry["target"]
            if sum(item["target"] == target for item in config.values()) != 1:
                raise USBError("More than one USB drive uses this mount path.")
            mounted = mount_table()
            if (not stat.S_ISBLK(os.stat(device).st_mode) or os.path.realpath(target) != target
                    or (target in mounted and mounted[target] != device)
                    or any(source == device and path != target for path, source in mounted.items())):
                raise USBError("USB mount or device identity changed. Refresh and retry.")
            if should_mount:
                if target not in mounted:
                    os.makedirs(target, exist_ok=True)
                    previous = self.records.get(uuid)
                    restoring_same_mount = previous is not None and previous["target"] == target
                    if not restoring_same_mount and os.listdir(target):
                        raise USBError("The mount folder contains files. Move them before mounting.")
                    filesystem = fields.get("TYPE", "")
                    options = entry.get("options", "defaults")
                    if not re.fullmatch(r"[a-z0-9_]+", filesystem):
                        raise USBError("Unsupported USB filesystem.")
                    command("mount", "-t", filesystem, "-o", options, device, target)
                    if mount_table().get(target) != device:
                        raise USBError("The configured USB mount could not be verified.")
                self.restore(uuid, manager)
            elif target in mounted:
                self.eject(uuid, device, target, manager)
            return self._list()
        finally:
            self.lock.release()

    def eject(self, uuid, device, target, manager):
        if uuid in self.records:
            raise USBError("Complete the previous USB restore before unmounting.")
        with manager.lock:
            primary = manager._active_mountpoint == target
        # These OpenWrt services are configured to use DATA on this router.
        services = [service for service in PRIMARY_SERVICES if target == USB_ROOT + "/data" and service_running(service)]
        swaps = active_swaps(target)
        record = {
            "target": target, "primary": primary, "services": services, "swaps": swaps, "tasks": [],
            "total": shutil.disk_usage(target).total,
        }
        self.records[uuid] = record
        try:
            self.save()
            if primary:
                manager.hold_usb(target, record["tasks"])
                self.save()
            for service in services:
                record["stopping"] = service
                self.save()
                command("/etc/init.d/" + service, "stop")
                wait_for_service(service, False)
                del record["stopping"]
                self.save()
            if swaps:
                with open("/proc/meminfo", encoding="ascii") as file:
                    available = next(int(line.split()[1]) for line in file if line.startswith("MemAvailable:"))
                live_swaps = active_swaps(target)
                if {swap["path"] for swap in live_swaps} != {swap["path"] for swap in swaps}:
                    raise USBError("USB swap changed. Try again.")
                if available < sum(swap["used"] for swap in live_swaps) + 16384:
                    raise USBError("Not enough available RAM to stop swap safely.")
                for swap in swaps:
                    command("swapoff", swap["path"])
            live = connected_devices().get(uuid)
            if not live or live[0] != device or mount_table().get(target) != device:
                raise USBError("USB drive changed before unmounting.")
            command("umount", target)
            if target in mount_table():
                raise USBError("USB drive is still mounted.")
            if primary:
                manager.finish_usb_hold()
        except Exception:
            live = connected_devices().get(uuid)
            if live and live[0] == device and mount_table().get(target) == device:
                self.restore(uuid, manager)
            raise

    def restore(self, uuid, manager):
        record = self.records.get(uuid)
        if not record:
            return
        if service := record.get("stopping"):
            wait_for_service(service, False)
            del record["stopping"]
            self.save()
        active = {swap["path"] for swap in active_swaps(record["target"])}
        for swap in record["swaps"]:
            if swap["path"] not in active:
                options = ("-p", str(swap["priority"])) if swap["priority"] >= 0 else ()
                command("swapon", *options, swap["path"])
        for service in reversed(record["services"]):
            if not service_running(service):
                command("/etc/init.d/" + service, "start")
                wait_for_service(service, True)
        if record["primary"]:
            manager.release_usb(record["target"], record["tasks"])
        del self.records[uuid]
        self.save()
