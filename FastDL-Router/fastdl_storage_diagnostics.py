"""Describe USB volumes and Move eligibility without changing mounts."""

import collections
import os
import re
import shlex
import stat

from fastdl_mounts import _command, mount_for
from fastdl_usb import TARGET_PATTERN, UUID_PATTERN


_FORMAT = re.compile(r"[A-Za-z0-9._+-]{1,24}")
_HUB_PORT = re.compile(r"[0-9]+-[0-9]+(?:\.[0-9]+)+")


def block_metadata(text):
    devices = {}
    for line in text.splitlines():
        device, separator, advertised = line.partition(":")
        if not separator or not re.fullmatch(r"/dev/[A-Za-z0-9._/-]+", device):
            continue
        try:
            attributes = dict(field.split("=", 1) for field in shlex.split(advertised) if "=" in field)
        except ValueError:
            continue
        devices[device] = attributes
    return devices


def fstab_metadata(text):
    sections = {}
    for line in text.splitlines():
        key, separator, raw = line.partition("=")
        if not separator or not key.startswith("fstab."):
            continue
        section, _, option = key[6:].partition(".")
        try:
            words = shlex.split(raw)
        except ValueError:
            continue
        if len(words) == 1:
            sections.setdefault(section, {})[option] = words[0]
    return [entry for entry in sections.values() if entry.get("") == "mount" and entry.get("target", "").startswith("/")]


def identity(device, kernel_id=""):
    """Return a volume key, physical USB disk, and whether it uses a hub port."""
    try:
        info = os.stat(device) if device.startswith("/dev/") else None
        if info and stat.S_ISBLK(info.st_mode):
            kernel_id = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    except OSError:
        pass
    if not re.fullmatch(r"[0-9]+:[0-9]+", kernel_id):
        return "", "", False
    node = os.path.realpath("/sys/dev/block/" + kernel_id)
    parts = node.split("/")
    if not any(re.fullmatch(r"usb[0-9]+", part) for part in parts):
        return kernel_id, "", False
    disk = os.path.dirname(node) if os.path.isfile(os.path.join(node, "partition")) else node
    return kernel_id, disk, any(_HUB_PORT.fullmatch(part) for part in parts)


def _format(value):
    return value.lower() if _FORMAT.fullmatch(value) else "unknown"


def _format_matches(expected, actual):
    groups = ({"ntfs", "ntfs3", "ntfs-3g"}, {"fat", "fat32", "vfat", "msdos"})
    return not expected or expected == "auto" or expected == actual or any(
        expected in group and actual in group for group in groups
    )


def _identity_is_known(entries, volume):
    return any(
        (entry.get("uuid") and volume["uuid"]) or entry.get("device") or (entry.get("label") and volume["label"])
        for entry in entries
    )


def _matches_device(entry, volume):
    if entry.get("uuid"):
        return entry["uuid"].casefold() == volume["uuid"].casefold()
    if entry.get("device"):
        return os.path.realpath(entry["device"]) == os.path.realpath(volume["device"])
    if entry.get("label"):
        return entry["label"] == volume["label"]
    return False


def storage_inventory(mounts, primary_path, download_path, archive, primary_ready, free_bytes, smb_paths,
                      *, devices=None, fstab=None, identify=identity, resolve=os.path.realpath):
    devices = block_metadata(_command("block", "info")) if devices is None else devices
    fstab = fstab_metadata(_command("uci", "-q", "show", "fstab")) if fstab is None else fstab
    probes = {}

    def device_identity(source, kernel_id=""):
        lookup = (source, kernel_id)
        if lookup not in probes:
            probes[lookup] = identify(source, kernel_id)
        return probes[lookup]

    info_by_key = {}
    for device, attributes in devices.items():
        key, disk, hub = device_identity(device)
        if key:
            info_by_key[key] = (device, disk, hub, attributes)

    primary = mount_for(resolve(primary_path), mounts) if primary_path else None
    download = mount_for(resolve(download_path), mounts) if download_path else None
    primary_key = device_identity(primary.source, primary.device_id)[0] if primary and primary.target != "/" else ""
    download_key = device_identity(download.source, download.device_id)[0] if download else ""
    archive_path, archive_uuid = archive.get("secondary_mount", ""), archive.get("secondary_uuid", "")
    volume_map = {}

    def add_volume(key, source, disk, hub, attributes):
        return volume_map.setdefault(key, {
            "device": source, "disk": disk, "hub": hub, "uuid": attributes.get("UUID", ""),
            "label": attributes.get("LABEL", ""), "format": _format(attributes.get("TYPE", "")),
            "mounts": [],
        })

    for key, (device, disk, hub, attributes) in info_by_key.items():
        if disk or key == primary_key or (archive_uuid and attributes.get("UUID") == archive_uuid):
            add_volume(key, device, disk, hub, attributes)

    # Include read-only, manually mounted, and bind-mounted volumes even if block info is unavailable.
    for mount in mounts:
        if mount.target == "/":
            continue
        key, disk, hub = device_identity(mount.source, mount.device_id)
        if not key or not (disk or key in volume_map or mount.target == archive_path):
            continue
        source, disk, hub, attributes = info_by_key.get(key, (mount.source, disk, hub, {}))
        volume = add_volume(key, source, disk, hub, attributes)
        volume["mounts"].append(mount)
        if volume["format"] == "unknown":
            volume["format"] = _format(mount.filesystem)

    uuids = collections.Counter(v["uuid"].casefold() for v in volume_map.values() if v["uuid"])
    fstab_targets = collections.Counter(entry["target"] for entry in fstab if entry.get("enabled", "1") != "0")
    fstab_uuids = collections.Counter(entry["uuid"].casefold() for entry in fstab
                                     if entry.get("uuid") and entry.get("enabled", "1") != "0")
    volume_rows, local_rows = [], []
    matched_entries = set()
    move_candidates = 0
    eligible_targets = set()
    for key, volume in sorted(volume_map.items(), key=lambda item: (item[0] != primary_key, item[1]["device"])):
        mounted = volume["mounts"]
        rows = []
        targets = {mount.target for mount in mounted}
        entries = [(index, entry) for index, entry in enumerate(fstab)
                   if _matches_device(entry, volume) or entry["target"] in targets]
        for index, entry in entries:
            if _matches_device(entry, volume) or not any(entry.get(key) for key in ("uuid", "device", "label")):
                matched_entries.add(index)
        is_primary = key == primary_key
        is_move_target = bool(archive_uuid and volume["uuid"] == archive_uuid)
        eligible = False
        for mount in mounted:
            at_target = [entry for _, entry in entries if entry["target"] == mount.target]
            config = next((entry for entry in at_target if _matches_device(entry, volume)), None)
            mode = "subtree" if mount.root != "/" else "root_alias" if len(mounted) > 1 else "filesystem_root"
            mount_state = "not_in_fstab"
            eligible_here = False
            if at_target:
                options = config.get("options", "").split(",") if config else []
                if fstab_targets[mount.target] > 1:
                    mount_state = "conflicting_targets"
                elif not config:
                    mount_state = "wrong_device" if _identity_is_known(at_target, volume) else "identity_unknown"
                elif config.get("enabled", "1") == "0":
                    mount_state = "disabled_entry"
                elif config.get("fstype", "").lower() not in ("", "auto") and volume["format"] in ("unknown", "fuseblk"):
                    mount_state = "format_unknown"
                elif not _format_matches(config.get("fstype", "").lower(), volume["format"]):
                    mount_state = "format_mismatch"
                elif ("ro" in options and not mount.read_only) or ("rw" in options and mount.read_only):
                    mount_state = "options_mismatch"
                else:
                    mount_state = "matches_fstab"
                    uuid = config.get("uuid", "")
                    eligible_here = (not is_primary and config.get("enabled") == "1"
                                     and bool(UUID_PATTERN.fullmatch(uuid)) and uuids[uuid.casefold()] == 1
                                     and fstab_uuids[uuid.casefold()] == 1 and not mount.read_only
                                     and bool(TARGET_PATTERN.fullmatch(mount.target)))
                    if eligible_here:
                        eligible_targets.add(mount.target)
            elif any(_matches_device(entry, volume) for _, entry in entries):
                mount_state = "different_mountpoint"
            rows.append({"kind": mode, "state": mount_state, "read_only": mount.read_only,
                         "smb": bool(smb_paths(mount.target)), "move_eligible": eligible_here,
                         "archive_smb": bool(smb_paths(mount.target.rstrip("/") + "/FastDL-Archive"))
                         if mount.target == archive_path else None})
            eligible = eligible or eligible_here
        move_candidates += eligible
        volume_rows.append({
            "role": "primary" if is_primary else "move_destination" if is_move_target else "other",
            "filesystem": volume["format"], "mounted": bool(mounted), "usb": bool(volume["disk"]),
            "via_hub": volume["hub"], "duplicate_uuid": bool(volume["uuid"] and uuids[volume["uuid"].casefold()] > 1),
            "mounts": rows,
        })
        local_rows.append({"device": volume["device"], "mountpoints": [mount.target for mount in mounted],
                           "expected": list(dict.fromkeys(entry["target"] for _, entry in entries))})

    alignment = "primary_unavailable"
    if primary_ready and primary_key and download:
        alignment = "exact" if download.target == primary.target else "same_volume_alias" if download_key == primary_key else "other_volume"
    move = "not_configured"
    same_physical_drive = False
    if archive_uuid:
        target = next((mount for mount in reversed(mounts) if mount.target == archive_path), None)
        target_key = device_identity(target.source, target.device_id)[0] if target else ""
        destination = volume_map.get(target_key, {})
        primary_disk = volume_map.get(primary_key, {}).get("disk")
        same_physical_drive = bool(primary_disk and destination.get("disk") == primary_disk and target_key != primary_key)
        if not primary_ready or alignment != "exact":
            move = "primary_not_ready"
        elif uuids[archive_uuid.casefold()] > 1 or fstab_uuids[archive_uuid.casefold()] > 1:
            move = "duplicate_uuid"
        elif not target:
            move = "secondary_not_mounted"
        elif target_key == primary_key:
            move = "same_volume"
        elif not destination.get("uuid"):
            move = "secondary_identity_unknown"
        elif destination["uuid"] != archive_uuid:
            move = "secondary_wrong_device"
        elif target.read_only:
            move = "secondary_read_only"
        elif not any(entry.get("uuid") == archive_uuid and entry["target"] == archive_path and
                     entry.get("enabled") == "1" and TARGET_PATTERN.fullmatch(archive_path) for entry in fstab):
            move = "secondary_not_managed"
        elif archive_path not in eligible_targets:
            move = "secondary_config_mismatch"
        elif archive.get("paused"):
            move = "paused"
        elif isinstance(free_bytes, int) and isinstance(archive.get("threshold_gib"), int) and free_bytes >= archive["threshold_gib"] * 1024**3:
            move = "free_space_target_met"
        else:
            move = "mounts_ready"
    unmatched = [entry["target"] for index, entry in enumerate(fstab) if index not in matched_entries]
    return {
        "physical_usb_drives": len({volume["disk"] for volume in volume_map.values() if volume["disk"]}),
        "usb_volumes": sum(bool(volume["disk"]) for volume in volume_map.values()),
        "move_candidates": move_candidates, "alignment": alignment, "move": move,
        "unmatched_fstab": len(unmatched), "same_physical_drive": same_physical_drive,
        "volumes": volume_rows,
    }, {"volumes": local_rows, "move_target": archive_path, "unmatched_targets": unmatched}


_OUTCOMES = {
    "primary_unavailable": "Primary volume unavailable",
    "exact": "Download folder is on the expected primary mount",
    "same_volume_alias": "Download folder uses another mount of the primary volume; Move expects the primary mount path",
    "other_volume": "Download folder resolves to a different volume",
    "not_configured": "No Move destination configured",
    "primary_not_ready": "Primary mount or download folder does not meet the Move requirements",
    "duplicate_uuid": "More than one volume or configuration uses the expected UUID",
    "secondary_not_mounted": "Expected secondary mount is not active",
    "same_volume": "Destination is another mount of the primary volume",
    "secondary_identity_unknown": "Could not verify the secondary volume UUID",
    "secondary_wrong_device": "A different volume occupies the secondary mount point",
    "secondary_read_only": "Secondary mount is read-only",
    "secondary_not_managed": "Secondary path is outside the configured FastDL Move targets",
    "secondary_config_mismatch": "Secondary filesystem or mount configuration does not match",
    "paused": "Move is paused",
    "free_space_target_met": "Primary free-space target is already met",
    "mounts_ready": "Primary and destination mounts pass the Move checks",
    "subtree": "filesystem subtree or bind mount", "root_alias": "filesystem root with multiple mount paths",
    "filesystem_root": "filesystem root", "not_in_fstab": "no matching fstab target",
    "matches_fstab": "matches fstab", "conflicting_targets": "duplicate enabled fstab target",
    "wrong_device": "different device than fstab expects", "identity_unknown": "could not verify fstab device",
    "disabled_entry": "fstab entry disabled", "format_mismatch": "filesystem differs from fstab",
    "format_unknown": "could not confirm the requested filesystem", "options_mismatch": "read/write mode differs from fstab",
    "different_mountpoint": "mounted at a different path than fstab expects",
}


def inventory_lines(inventory):
    count = inventory["physical_usb_drives"]
    lines = [
        f"Detected USB hardware: {count} physical drive(s), {inventory['usb_volumes']} USB volume(s)",
        f"Primary: {_OUTCOMES[inventory['alignment']]}",
        f"Move: {_OUTCOMES[inventory['move']]} ({inventory['move_candidates']} eligible secondary volume(s))",
    ]
    if inventory["same_physical_drive"]:
        lines.append("Move destination is a different volume on the same physical drive.")
    if inventory["unmatched_fstab"]:
        lines.append(f"Configured mount entries without a matching detected volume: {inventory['unmatched_fstab']}")
    roles = {"primary": "active primary", "move_destination": "configured Move volume", "other": "additional volume"}
    for index, volume in enumerate(inventory["volumes"], start=1):
        labels = [roles[volume["role"]], volume["filesystem"]]
        if volume["via_hub"]:
            labels.append("USB hub port")
        if volume["duplicate_uuid"]:
            labels.append("duplicate filesystem UUID")
        if not volume["mounted"]:
            labels.append("not mounted")
        lines.append(f"Volume {index}: " + ", ".join(labels))
        for row in volume["mounts"]:
            details = [_OUTCOMES[row["kind"]], _OUTCOMES[row["state"]],
                       "read-only" if row["read_only"] else "read/write mount",
                       "SMB share covers mount" if row["smb"] else "no SMB mapping at mount root"]
            if row["move_eligible"]:
                details.append("eligible for Move")
            if row["archive_smb"] is not None:
                details.append("SMB covers Move archive folder" if row["archive_smb"] else "no SMB mapping for Move archive folder")
            lines.append("  " + "; ".join(details))
    return lines
