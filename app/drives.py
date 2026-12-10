"""Shared drive folders: config file, folders, quota checks and file helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import time
from datetime import datetime
from pathlib import Path

import yaml

from .storage import HOST_WORKSPACE, format_bytes, get_mounts, host_to_container

CONFIG_PATH = Path(
    os.environ.get("DRIVE_CONFIG", str(Path(__file__).resolve().parent.parent / "config.yaml"))
)

UNITS = {"MB": 1024**2, "GB": 1024**3, "TB": 1024**4}

# A drive must sit on a separate disk, not on the workspace or the root disk.
PRIMARY_LOCATIONS = {"/", str(Path(HOST_WORKSPACE))}

INDEX_NAME = ".dedup.json"
INDEX_LOCK = threading.Lock()
CONFIG_LOCK = threading.Lock()


class DriveError(Exception):
    """A problem with the drive settings. The message is for the user."""


def slugify(text):
    """Make a short id from the drive name."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def load_config():
    """Read the full YAML config dictionary from config.yaml."""
    try:
        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except yaml.YAMLError as exc:
        raise DriveError(f"config.yaml is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise DriveError("config.yaml must contain a YAML mapping.")
    return raw


def save_config(data):
    """Write config.yaml in place.

    The file is a bind mounted single file, so it is written in place.
    A rename would replace the mount point and lose the host copy.
    """
    with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, sort_keys=False, default_flow_style=False)


def load_drives():
    """Read the drive list from config.yaml."""
    raw = load_config()
    drives = raw.get("drives") or []
    if not isinstance(drives, list):
        raise DriveError("config.yaml has no list of drives.")
    return [
        drive
        for drive in drives
        if isinstance(drive, dict) and drive.get("id") and drive.get("path")
    ]


def save_drives(drives):
    """Write the drive list to config.yaml while keeping other sections intact."""
    with CONFIG_LOCK:
        data = load_config()
        data["drives"] = drives
        save_config(data)


def get_drive(drive_id):
    """Find one drive by its id."""
    for drive in load_drives():
        if drive.get("id") == drive_id:
            return drive
    raise DriveError("Drive not found.")


def locations():
    """Where a drive can live: every mounted disk except the primary storage."""
    items = []
    for mount in get_mounts():
        host_path = mount["host_path"]
        if host_path in PRIMARY_LOCATIONS:
            continue
        items.append({"value": host_path, "label": f"{host_path} ({mount['filesystem']})"})
    return items


def list_folders(location):
    """The folders at the top of a storage, for the folder picker."""
    if location not in {item["value"] for item in locations()}:
        raise DriveError("Choose a storage from the list.")
    base = host_to_container(location)
    try:
        with os.scandir(base) as scan:
            names = [
                entry.name
                for entry in scan
                if entry.is_dir(follow_symlinks=False) and not entry.name.startswith(".")
            ]
    except OSError as exc:
        raise DriveError(f"Cannot read the storage: {exc}") from exc
    return sorted(names, key=str.lower)


def folder_usage(path):
    """Add up the size of every file in a folder. Symlinks are not followed."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def hash_file(path, chunk=1024 * 1024):
    """The SHA-256 hash of a file, read in small pieces."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            data = handle.read(chunk)
            if not data:
                break
            digest.update(data)
    return digest.hexdigest()


def _index_path(drive):
    return host_to_container(drive["path"]).resolve() / INDEX_NAME


def load_index(drive):
    """The hash list of a drive: relative path -> size and SHA-256."""
    try:
        raw = json.loads(_index_path(drive).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"files": {}}
    files = raw.get("files") if isinstance(raw, dict) else None
    return {"files": files if isinstance(files, dict) else {}}


def save_index(drive, index):
    path = _index_path(drive)
    temp = path.with_name(INDEX_NAME + ".tmp")
    temp.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def note_file(drive, rel, size, sha256, mtime=None):
    """Add one file to the hash list."""
    with INDEX_LOCK:
        index = load_index(drive)
        index["files"][rel] = {"size": int(size), "mtime": mtime, "sha256": sha256}
        try:
            save_index(drive, index)
        except OSError:
            return


def find_copy(drive, size, sha256):
    """A relative path of a file in the drive with this size and hash, or ''.

    First the names and sizes of the files in the drive are read. Only a file
    with the same size is hashed, so the cost stays low. A hash that is already
    in the list is used again when the size and modification time still match.
    """
    root = host_to_container(drive["path"]).resolve()
    found = ""
    changed = False
    with INDEX_LOCK:
        index = load_index(drive)
        for current, folders, names in os.walk(root):
            folders[:] = [name for name in folders if not name.startswith(".")]
            for name in names:
                if name.startswith("."):
                    continue
                full = os.path.join(current, name)
                try:
                    info = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                known = index["files"].get(rel) or {}
                if (
                    known.get("size") == size
                    and known.get("mtime") == info.st_mtime_ns
                    and known.get("sha256") == sha256
                ):
                    found = rel
                    break
                try:
                    digest = hash_file(full)
                except OSError:
                    continue
                index["files"][rel] = {
                    "size": size,
                    "mtime": info.st_mtime_ns,
                    "sha256": digest,
                }
                changed = True
                if digest == sha256:
                    found = rel
                    break
            if found:
                break
        if changed:
            try:
                save_index(drive, index)
            except OSError:
                pass
    return found


def link_copy(drive, source_rel, dest_rel):
    """Make a second name for a file that is already in the drive.

    A hard link shares the disk blocks, so the data is stored one time. If the
    disk cannot link, the file is copied instead.
    """
    source = drive_path(drive, source_rel)
    target = drive_path(drive, dest_rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target = unique_path(target.parent, target.name)
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)
    return target


def dedupe(drive, dest_rel, size, sha256):
    """Use a file already in the drive instead of the uploaded data.

    Returns the relative path of the new name, or '' when there is no copy.
    """
    source = find_copy(drive, size, sha256)
    if not source:
        return ""
    target = link_copy(drive, source, dest_rel)
    root = host_to_container(drive["path"]).resolve()
    rel = target.relative_to(root).as_posix()
    note_file(drive, rel, size, sha256, target.stat().st_mtime_ns)
    return rel


def clean_stale(drive, max_age_seconds=3600):
    """Remove staging folders left behind by an upload that was stopped."""
    root = host_to_container(drive["path"]).resolve()
    try:
        with os.scandir(root) as scan:
            for entry in scan:
                if not entry.name.startswith(".upload-"):
                    continue
                try:
                    old = time.time() - entry.stat().st_mtime > max_age_seconds
                    if old and entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path, ignore_errors=True)
                except OSError:
                    continue
    except OSError:
        return


def parse_quota(amount, unit):
    """Turn the form value into bytes."""
    unit = (unit or "").upper()
    if unit not in UNITS:
        raise DriveError("Choose MB, GB or TB for the limit.")
    try:
        value = float(amount)
    except (TypeError, ValueError):
        raise DriveError("The limit must be a number.") from None
    if value <= 0:
        raise DriveError("The limit must be more than zero.")
    return int(value * UNITS[unit])


def create_drive(name, location, folder, quota_bytes):
    """Make the folder if needed, check the limit, and save the drive."""
    name = name.strip()
    if not name:
        raise DriveError("Give the drive a name.")
    if quota_bytes <= 0:
        raise DriveError("The limit must be more than zero.")

    if location in PRIMARY_LOCATIONS:
        raise DriveError("The workspace and the root disk cannot hold a drive. Choose another disk.")
    if location not in {item["value"] for item in locations()}:
        raise DriveError("Choose a storage from the list.")

    folder = folder.strip().strip("/")
    if not folder or folder in (".", ".."):
        raise DriveError("Choose a folder inside the storage, or make a new one.")
    if ".." in Path(folder).parts:
        raise DriveError("The folder must stay inside the storage. Do not use '..'.")

    host_path = Path(location) / folder
    path = host_to_container(host_path)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DriveError(f"Cannot make the folder: {exc}") from exc
    if not path.is_dir():
        raise DriveError("The chosen path is not a folder.")

    used = folder_usage(path)
    if used > quota_bytes:
        raise DriveError(
            f"The folder already uses {format_bytes(used)}, more than the limit "
            f"{format_bytes(quota_bytes)}."
        )

    drives = load_drives()
    drive_id = slugify(name)
    if not drive_id:
        raise DriveError("The name must contain letters or numbers.")
    if any(drive.get("id") == drive_id for drive in drives):
        raise DriveError(f"A drive with the id '{drive_id}' already exists.")

    drive = {
        "id": drive_id,
        "name": name,
        "path": str(host_path),
        "quota_bytes": int(quota_bytes),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    drives.append(drive)
    try:
        save_drives(drives)
    except OSError as exc:
        raise DriveError(f"Cannot write the config file: {exc}") from exc
    return drive


def remove_drive(drive_id):
    """Delete a drive: its folder with every file in it, and its config entry.

    Returns the drive and the number of bytes that were removed.
    """
    drives = load_drives()
    drive = next((item for item in drives if item.get("id") == drive_id), None)
    if drive is None:
        raise DriveError("Drive not found.")

    host_path = Path(drive["path"]).resolve()
    if str(host_path) in PRIMARY_LOCATIONS or host_path == Path("/"):
        raise DriveError("The workspace and the root disk cannot hold a drive.")
    for mount in get_mounts():
        if Path(mount["host_path"]).resolve() == host_path:
            raise DriveError(
                "This folder is a mounted disk itself, not a folder on a disk. "
                "Remove the files by hand."
            )

    path = host_to_container(drive["path"])
    freed = 0
    try:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            freed = folder_usage(path)
            shutil.rmtree(path)
        elif path.exists():
            freed = path.stat().st_size
            path.unlink()
    except OSError as exc:
        raise DriveError(f"Cannot remove the folder: {exc}") from exc

    remaining = [item for item in drives if item.get("id") != drive_id]
    try:
        save_drives(remaining)
    except OSError as exc:
        raise DriveError(f"Cannot write the config file: {exc}") from exc
    return drive, freed


def describe(drive):
    """Add usage numbers to a drive from the config file."""
    path = host_to_container(drive["path"])
    quota = int(drive.get("quota_bytes") or 0)
    exists = path.is_dir()
    used = folder_usage(path) if exists else 0
    percent = min(100, round(used * 100 / quota)) if quota else 0
    return {
        "id": drive["id"],
        "name": drive.get("name") or drive["id"],
        "path": drive["path"],
        "exists": exists,
        "quota_bytes": quota,
        "quota_h": format_bytes(quota) if quota else "no limit",
        "usage_h": format_bytes(used),
        "free_h": format_bytes(max(quota - used, 0)) if quota else "no limit",
        "free_bytes": max(quota - used, 0) if quota else -1,
        "percent": percent,
    }


def clean_rel(rel):
    """Make a relative path safe, or refuse it."""
    rel = (rel or "").strip().strip("/")
    if not rel:
        return ""
    parts = Path(rel).parts
    if ".." in parts:
        raise DriveError("The path must stay inside the drive.")
    return "/".join(parts)


def drive_path(drive, rel=""):
    """Turn a relative path into a real path inside the drive."""
    root = host_to_container(drive["path"]).resolve()
    rel = clean_rel(rel)
    target = (root / rel).resolve() if rel else root
    if target != root and root not in target.parents:
        raise DriveError("The path must stay inside the drive.")
    return target


def browse(drive, rel=""):
    """List one folder of a drive."""
    rel = clean_rel(rel)
    path = drive_path(drive, rel)
    if not path.exists():
        raise DriveError("This folder does not exist.")
    if not path.is_dir():
        raise DriveError("This is a file, not a folder.")

    entries = []
    try:
        with os.scandir(path) as scan:
            for entry in scan:
                # Hidden files: the dedup index and a staging folder from a
                # stopped upload.
                if entry.name.startswith("."):
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                try:
                    info = entry.stat(follow_symlinks=False)
                    size = info.st_size
                    modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M")
                except OSError:
                    size = 0
                    modified = ""
                entries.append(
                    {
                        "name": entry.name,
                        "rel": f"{rel}/{entry.name}".lstrip("/"),
                        "is_dir": is_dir,
                        "is_link": entry.is_symlink(),
                        "size_h": "" if is_dir else format_bytes(size),
                        "modified": modified,
                    }
                )
    except PermissionError:
        raise DriveError("Permission denied. The app cannot read this folder.") from None
    except OSError as exc:
        raise DriveError(f"Cannot read the folder: {exc}") from exc

    entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return rel, entries


def unique_path(folder, name):
    """A path in the folder that is not taken yet."""
    target = folder / name
    if not target.exists():
        return target
    stem, suffix = os.path.splitext(name)
    for number in range(2, 1000):
        candidate = folder / f"{stem} ({number}){suffix}"
        if not candidate.exists():
            return candidate
    raise DriveError("There are too many files with that name.")


def make_folder(drive, rel, name):
    """Make a new folder in a folder of a drive. Returns its relative path."""
    rel = clean_rel(rel)
    folder = drive_path(drive, rel)
    if not folder.is_dir():
        raise DriveError("This folder does not exist.")
    name = (name or "").strip()
    if not name:
        raise DriveError("Type a folder name.")
    if len(name) > 120 or "/" in name or "\\" in name or name in (".", ".."):
        raise DriveError("A folder name cannot hold a slash or do nothing.")
    if name.startswith("."):
        raise DriveError("A folder name cannot start with a dot. Such names are hidden.")
    target = folder / name
    if target.exists() or target.is_symlink():
        raise DriveError(f"'{name}' is already in this folder.")
    try:
        target.mkdir()
    except OSError as exc:
        raise DriveError(f"Cannot make the folder: {exc}") from exc
    return f"{rel}/{name}".lstrip("/")


def check_room(drive, extra_bytes):
    """Refuse a write that would go past the limit."""
    quota = int(drive.get("quota_bytes") or 0)
    if quota <= 0:
        return
    used = folder_usage(host_to_container(drive["path"]))
    free = max(quota - used, 0)
    if extra_bytes > free:
        raise DriveError(
            f"No room on '{drive.get('name') or drive['id']}': "
            f"{format_bytes(free)} free of {format_bytes(quota)}."
        )


def delete_entry(drive, rel):
    """Delete a file or a folder inside a drive. The drive root is safe."""
    rel = clean_rel(rel)
    if not rel:
        raise DriveError("Choose a file or folder to delete.")
    target = drive_path(drive, rel)
    if not target.exists() and not target.is_symlink():
        raise DriveError("That file or folder does not exist.")
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink()
