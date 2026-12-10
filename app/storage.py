"""Read the host mount table and describe the storage on this server."""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path

# /host is the host file system, bind mounted read-only by docker compose.
HOST_ROOT = Path(os.environ.get("HOST_ROOT", "/host"))
WORKSPACE = Path(os.environ.get("WORKSPACE_DIR", "/workspace"))
HOST_WORKSPACE = os.environ.get("HOST_WORKSPACE", str(WORKSPACE))

# Inside a container, /proc/mounts shows the mounts of the container, not the
# host. The mount table of the host PID 1 shows the host mounts.
HOST_MOUNTINFO = HOST_ROOT / "proc" / "1" / "mountinfo"
HOST_MOUNTS = HOST_ROOT / "proc" / "1" / "mounts"

# Real disk file systems. Pseudo file systems are not storage.
FILESYSTEMS = {
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "f2fs",
    "zfs",
    "vfat",
    "exfat",
    "ntfs",
    "ntfs3",
    "fuseblk",
    "cifs",
    "smb3",
    "nfs",
    "nfs4",
}

# System areas that are not useful on a storage page.
SKIP_PREFIXES = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/snap",
    "/boot",
    "/var/lib/docker",
    "/var/lib/containerd",
    "/var/lib/snapd",
)

MAX_ENTRIES = 200


def format_bytes(size):
    """Turn a byte count into a short string like '12.4 GB'."""
    if size is None:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024 or unit == "PB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return ""


def _unescape(value):
    """Undo the octal escapes that the kernel uses in /proc/mounts."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def host_to_container(host_path):
    """Map a host path to the same path inside the container."""
    text = str(host_path)
    if text == "/":
        return HOST_ROOT
    return HOST_ROOT / text.lstrip("/")


def _usage(path):
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    percent = round(usage.used / usage.total * 100) if usage.total else 0
    return {
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "total_h": format_bytes(usage.total),
        "used_h": format_bytes(usage.used),
        "free_h": format_bytes(usage.free),
        "percent": percent,
    }


def _list(path, limit=MAX_ENTRIES):
    entries = []
    error = ""
    try:
        with os.scandir(path) as scan:
            for entry in scan:
                is_dir = entry.is_dir(follow_symlinks=False)
                try:
                    info = entry.stat(follow_symlinks=False)
                    size = info.st_size
                    modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M")
                except OSError:
                    size = None
                    modified = ""
                entries.append(
                    {
                        "name": entry.name,
                        "is_dir": is_dir,
                        "is_link": entry.is_symlink(),
                        "size_h": "" if is_dir else format_bytes(size),
                        "modified": modified,
                    }
                )
    except PermissionError:
        error = "Permission denied"
    except FileNotFoundError:
        error = "Folder not found"
    except OSError as exc:
        error = str(exc)
    entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return entries[:limit], len(entries), error


def _describe(name, host_path, path, kind="mount", options=""):
    entries, count, error = _list(path)
    return {
        "name": name,
        "host_path": str(host_path),
        "kind": kind,
        "writable": "ro" not in options.split(","),
        "exists": path.exists(),
        "usage": _usage(path),
        "entries": entries,
        "entry_count": count,
        "truncated": count > len(entries),
        "error": error,
        "options": options,
    }


def get_workspace():
    """Describe the workspace folder, and make it if the host allows it."""
    try:
        WORKSPACE.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return _describe("Workspace", HOST_WORKSPACE, WORKSPACE, kind="workspace")


def _read_mountinfo():
    """Read the host mounts in the format of /proc/PID/mountinfo."""
    try:
        lines = HOST_MOUNTINFO.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    mounts = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 7 or "-" not in fields:
            continue
        separator = fields.index("-")
        if separator + 1 >= len(fields):
            continue
        # id parent major:minor root mountpoint options ... - fstype source superoptions
        mountpoint = _unescape(fields[4])
        options = fields[5]
        fstype = fields[separator + 1]
        mounts.setdefault(mountpoint, (fstype, options))
    return mounts


def _read_mounts():
    """Read the host mounts in the format of /proc/mounts."""
    try:
        lines = HOST_MOUNTS.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    mounts = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 4:
            continue
        mounts.setdefault(_unescape(fields[1]), (fields[2], fields[3]))
    return mounts


def get_mounts():
    """Return every mounted disk that can be seen on this server."""
    mounts = _read_mountinfo() or _read_mounts()

    result = []
    for mountpoint in sorted(mounts):
        fstype, options = mounts[mountpoint]
        if fstype not in FILESYSTEMS:
            continue
        if any(mountpoint == prefix or mountpoint.startswith(prefix + "/") for prefix in SKIP_PREFIXES):
            continue
        info = _describe(mountpoint, mountpoint, host_to_container(mountpoint), options=options)
        info["filesystem"] = fstype
        result.append(info)
    return result
