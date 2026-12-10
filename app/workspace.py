"""Find the git projects in the workspace, and run their git and compose commands."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .docker_tools import compose_rebuild, compose_up, list_containers, parse_ports, with_port_urls
from .drives import (
    CONFIG_LOCK,
    CONFIG_PATH,
    DriveError,
    folder_usage,
    list_folders,
    load_config,
    load_drives,
    locations,
    save_config,
    slugify,
)
from .storage import HOST_WORKSPACE, WORKSPACE, host_to_container

COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")

# Folders that never hold a project of their own.
SKIP = {
    "node_modules",
    "venv",
    ".venv",
    "env",
    "__pycache__",
    "target",
    "dist",
    "build",
    "site-packages",
    "vendor",
}

MAX_DEPTH = 4

# Access to the user's own repositories. One token is enough. GitHub is used
# when both are set. The token is read from the environment, never from a file.
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITLAB_TOKEN = os.environ.get("GITLAB_TOKEN", "").strip()

# The host ~/.ssh folder, mounted read only. SSH clones use the keys in it.
SSH_DIR = Path(os.environ.get("SSH_DIR", "/tmp/ssh-keys"))

PROVIDER_NAMES = {"github": "GitHub", "gitlab": "GitLab"}
DEFAULT_WORKSPACE_ID = "default"
_FORBIDDEN_PREFIXES = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/boot",
    "/snap",
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/var/lib/docker",
    "/var/lib/containerd",
    "/var/lib/snapd",
)


def provider():
    """Which git service has a token: github, gitlab, or empty."""
    if GITHUB_TOKEN:
        return "github"
    if GITLAB_TOKEN:
        return "gitlab"
    return ""


class WorkspaceError(Exception):
    """The project is not there, or the command cannot run."""


def _default_host_path():
    return posixpath.normpath(str(HOST_WORKSPACE))


def _normalize_host_path(raw_path):
    text = (raw_path or "").strip()
    if not text:
        raise WorkspaceError("Type a workspace folder path on this server.")
    if not text.startswith("/"):
        raise WorkspaceError("Workspace path must be an absolute path starting with '/'.")
    parts = [part for part in text.split("/") if part]
    if ".." in parts:
        raise WorkspaceError("Workspace path cannot contain '..'.")
    return posixpath.normpath(text)


def _paths_overlap(path_a, path_b):
    a = Path(posixpath.normpath(str(path_a)))
    b = Path(posixpath.normpath(str(path_b)))
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _workspace_container_path(host_path):
    norm = posixpath.normpath(str(host_path))
    if norm == _default_host_path():
        return WORKSPACE
    return host_to_container(norm)


def _drive_paths():
    try:
        return [posixpath.normpath(d["path"]) for d in load_drives() if d.get("path")]
    except DriveError:
        return []


def _mounted_drive_roots():
    try:
        return [posixpath.normpath(item["value"]) for item in locations()]
    except OSError:
        return []


def _is_on_mounted_drive(norm_path, mounted_roots):
    target = Path(norm_path)
    return any(
        target != Path(root) and target.is_relative_to(Path(root))
        for root in mounted_roots
    )


def _check_path_suitability(
    norm_path, *, existing_paths=(), drive_paths=(), require_mounted_drive=False, mounted_roots=None
):
    """Check static path rules before creating or verifying a workspace directory."""
    if norm_path == "/":
        return False, "The root folder '/' cannot be a workspace."
    for prefix in _FORBIDDEN_PREFIXES:
        if norm_path == prefix or norm_path.startswith(prefix + "/"):
            return False, f"System folder '{prefix}' cannot be used as a workspace."
    if require_mounted_drive:
        roots = _mounted_drive_roots() if mounted_roots is None else mounted_roots
        if not _is_on_mounted_drive(norm_path, roots):
            return False, f"Folder '{norm_path}' must be inside a mounted drive."
    for d_path in drive_paths:
        if _paths_overlap(norm_path, d_path):
            return False, f"Folder '{norm_path}' overlaps with configured drive '{d_path}'."
    for w_path in existing_paths:
        if _paths_overlap(norm_path, w_path):
            return False, f"Folder '{norm_path}' overlaps with workspace '{w_path}'."
    return True, ""


def verify_workspace_path(
    host_path, *, existing_paths=(), drive_paths=(), require_mounted_drive=False, mounted_roots=None
):
    """Verify a workspace folder exists and is suitable for hosting projects.

    Returns (ok, error_message, container_path).
    """
    try:
        norm_path = _normalize_host_path(host_path)
    except WorkspaceError as exc:
        return False, str(exc), Path()

    ok, reason = _check_path_suitability(
        norm_path,
        existing_paths=existing_paths,
        drive_paths=drive_paths,
        require_mounted_drive=require_mounted_drive,
        mounted_roots=mounted_roots,
    )
    if not ok:
        return False, reason, Path()

    container_path = _workspace_container_path(norm_path)
    if not container_path.exists():
        return False, f"Folder '{norm_path}' does not exist.", container_path
    if not container_path.is_dir():
        return False, f"'{norm_path}' is not a folder.", container_path
    if (container_path / ".git").exists():
        return False, f"'{norm_path}' is already a git repository, not a workspace folder.", container_path

    if not os.access(container_path, os.R_OK | os.W_OK | os.X_OK):
        return False, f"Folder '{norm_path}' is not readable and writable by the server user.", container_path
    try:
        st = os.statvfs(container_path)
        if st.f_flag & getattr(os, "ST_RDONLY", 1):
            return False, f"Folder '{norm_path}' is on a read-only filesystem.", container_path
        with os.scandir(container_path) as scan:
            next(scan, None)
    except OSError as exc:
        return False, f"Cannot read folder '{norm_path}': {exc}", container_path

    return True, "", container_path


def _load_workspace_entries():
    """Read workspace entries from config.yaml and ensure default is present."""
    default_path = _default_host_path()
    with CONFIG_LOCK:
        try:
            data = load_config()
        except DriveError as exc:
            raise WorkspaceError(str(exc)) from exc
        raw_list = data.get("workspaces")
        if raw_list is None:
            raw_list = []
        elif not isinstance(raw_list, list):
            raise WorkspaceError("config.yaml has an invalid 'workspaces' list.")

        entries = [dict(item) for item in raw_list if isinstance(item, dict) and item.get("path")]
        has_default = any(
            posixpath.normpath(str(item.get("path", ""))) == default_path
            or item.get("id") == DEFAULT_WORKSPACE_ID
            for item in entries
        )
        if not has_default:
            default_entry = {
                "id": DEFAULT_WORKSPACE_ID,
                "name": "Default workspace",
                "path": default_path,
                "default": True,
            }
            entries.insert(0, default_entry)
            data["workspaces"] = entries
            if CONFIG_PATH.parent.is_dir():
                try:
                    save_config(data)
                except OSError:
                    pass
    return entries


def inspect_workspaces():
    """Return (verified_workspaces, skipped_issues) after validating config.yaml."""
    default_path = _default_host_path()
    entries = _load_workspace_entries()
    drives = _drive_paths()
    mounted_roots = _mounted_drive_roots()

    verified = []
    issues = []
    seen_paths = []
    seen_ids = set()

    for entry in entries:
        raw_path = str(entry.get("path") or "").strip()
        ws_id = str(entry.get("id") or "").strip()
        is_default = bool(entry.get("default")) or (
            ws_id == DEFAULT_WORKSPACE_ID
            or (raw_path.startswith("/") and posixpath.normpath(raw_path) == default_path)
        )
        name = str(entry.get("name") or "").strip() or (
            "Default workspace" if is_default else Path(raw_path).name or "Workspace"
        )
        if not ws_id:
            ws_id = DEFAULT_WORKSPACE_ID if is_default else slugify(name or Path(raw_path).name)

        ok, reason, container_path = verify_workspace_path(
            raw_path,
            existing_paths=seen_paths,
            drive_paths=drives,
            require_mounted_drive=not is_default,
            mounted_roots=mounted_roots,
        )
        if not ok:
            issues.append({"id": ws_id, "name": name, "path": raw_path, "reason": reason})
            continue

        if not ws_id or ws_id in seen_ids:
            issues.append(
                {
                    "id": ws_id or "?",
                    "name": name,
                    "path": raw_path,
                    "reason": f"Duplicate or invalid workspace id '{ws_id}'.",
                }
            )
            continue

        norm_path = _normalize_host_path(raw_path)
        seen_paths.append(norm_path)
        seen_ids.add(ws_id)
        verified.append(
            {
                "id": ws_id,
                "name": name,
                "host_path": norm_path,
                "container_path": container_path,
                "default": is_default,
            }
        )

    return verified, issues


def list_workspaces():
    """Every verified, suitable workspace folder."""
    verified, _issues = inspect_workspaces()
    return verified


def get_workspace_entry(workspace_id=""):
    """Look up a verified workspace by id, defaulting to the default workspace."""
    workspaces = list_workspaces()
    if not workspaces:
        raise WorkspaceError("No valid workspace folder is available.")
    wanted = (workspace_id or "").strip()
    if not wanted:
        for ws in workspaces:
            if ws["default"]:
                return ws
        return workspaces[0]
    for ws in workspaces:
        if ws["id"] == wanted:
            return ws
    raise WorkspaceError("Workspace not found or no longer valid.")


def workspace_folders(location):
    """Suitable folders on a mounted drive for the workspace folder picker."""
    try:
        candidates = list_folders(location)
    except DriveError as exc:
        raise WorkspaceError(str(exc)) from exc

    entries = _load_workspace_entries()
    existing_paths = [posixpath.normpath(str(item["path"])) for item in entries if item.get("path")]
    drives = _drive_paths()
    mounted_roots = _mounted_drive_roots()
    base = posixpath.normpath(location)

    suitable = []
    for name in candidates:
        if name == "lost+found":
            continue
        candidate = posixpath.normpath(f"{base}/{name}")
        ok, _reason, _path = verify_workspace_path(
            candidate,
            existing_paths=existing_paths,
            drive_paths=drives,
            require_mounted_drive=True,
            mounted_roots=mounted_roots,
        )
        if ok:
            suitable.append(name)
    return suitable


def add_workspace(location, folder="", new_folder="", name=""):
    """Validate and register an additional workspace folder on a mounted drive."""
    mounted_roots = _mounted_drive_roots()
    norm_loc = posixpath.normpath((location or "").strip())
    if norm_loc not in mounted_roots:
        raise WorkspaceError("Choose a mounted drive from the list.")

    raw_folder = (new_folder or "").strip() or (folder or "").strip()
    rel_folder = raw_folder.strip("/")
    if not rel_folder or rel_folder in (".", "..") or ".." in Path(rel_folder).parts:
        raise WorkspaceError("Choose a folder on the mounted drive, or type a new folder name.")
    if Path(rel_folder).name.startswith(".") or rel_folder == "lost+found":
        raise WorkspaceError("That folder name cannot be used as a workspace.")

    norm_path = posixpath.normpath(f"{norm_loc}/{rel_folder}")
    entries = _load_workspace_entries()
    existing_paths = [posixpath.normpath(str(item["path"])) for item in entries if item.get("path")]
    drives = _drive_paths()

    ok, reason = _check_path_suitability(
        norm_path,
        existing_paths=existing_paths,
        drive_paths=drives,
        require_mounted_drive=True,
        mounted_roots=mounted_roots,
    )
    if not ok:
        raise WorkspaceError(reason)

    container_path = _workspace_container_path(norm_path)
    if (new_folder or "").strip() and not container_path.exists():
        try:
            container_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorkspaceError(f"Cannot create folder '{norm_path}': {exc}") from exc

    ok, reason, _ = verify_workspace_path(
        norm_path,
        existing_paths=existing_paths,
        drive_paths=drives,
        require_mounted_drive=True,
        mounted_roots=mounted_roots,
    )
    if not ok:
        raise WorkspaceError(reason)

    label = (name or "").strip() or Path(norm_path).name or "Workspace"
    base_id = slugify(label) or slugify(Path(norm_path).name) or "workspace"
    if base_id == DEFAULT_WORKSPACE_ID:
        base_id = "workspace"
    existing_ids = {str(item.get("id") or "") for item in entries}
    ws_id = base_id
    suffix = 2
    while ws_id in existing_ids:
        ws_id = f"{base_id[:36]}-{suffix}"
        suffix += 1

    new_entry = {
        "id": ws_id,
        "name": label[:60],
        "path": norm_path,
        "default": False,
    }
    with CONFIG_LOCK:
        try:
            data = load_config()
        except DriveError as exc:
            raise WorkspaceError(str(exc)) from exc
        current = data.get("workspaces") or entries
        if not any(posixpath.normpath(str(item.get("path", ""))) == _default_host_path() for item in current):
            current = [
                {
                    "id": DEFAULT_WORKSPACE_ID,
                    "name": "Default workspace",
                    "path": _default_host_path(),
                    "default": True,
                },
                *current,
            ]
        current.append(new_entry)
        data["workspaces"] = current
        try:
            save_config(data)
        except OSError as exc:
            raise WorkspaceError(f"Cannot write config.yaml: {exc}") from exc
    return new_entry


def remove_workspace(workspace_id):
    """Unassign an additional workspace folder from config.yaml (files stay on disk)."""
    wanted = (workspace_id or "").strip()
    if not wanted or wanted == DEFAULT_WORKSPACE_ID:
        raise WorkspaceError("The default workspace cannot be removed.")

    with CONFIG_LOCK:
        try:
            data = load_config()
        except DriveError as exc:
            raise WorkspaceError(str(exc)) from exc
        raw_list = data.get("workspaces") or []
        target = next((item for item in raw_list if isinstance(item, dict) and item.get("id") == wanted), None)
        if target is None:
            raise WorkspaceError("Workspace not found.")
        if target.get("default") or posixpath.normpath(str(target.get("path", ""))) == _default_host_path():
            raise WorkspaceError("The default workspace cannot be removed.")
        data["workspaces"] = [item for item in raw_list if not (isinstance(item, dict) and item.get("id") == wanted)]
        try:
            save_config(data)
        except OSError as exc:
            raise WorkspaceError(f"Cannot write config.yaml: {exc}") from exc
    return target


def _host_path(rel, workspace=None):
    """The same folder as the host sees it. Docker Compose needs that path."""
    base = workspace["host_path"] if workspace else HOST_WORKSPACE
    return Path(base) / rel


def git_version():
    """The git version, or an empty string when git is not in the app."""
    try:
        result = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, timeout=10
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return (result.stdout or "").strip()


def _credentials(url):
    """The token for a git service, when the link points at that service."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    if host in ("github.com", "www.github.com") and GITHUB_TOKEN:
        return GITHUB_TOKEN
    if host == "gitlab.com" and GITLAB_TOKEN:
        return GITLAB_TOKEN
    return ""


def _ssh_command():
    """The ssh command for git, with the keys in the mounted folder."""
    parts = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "UserKnownHostsFile=/tmp/git_known_hosts",
        "-o",
        "BatchMode=yes",
    ]
    if SSH_DIR.is_dir():
        for name in ("id_ed25519", "id_rsa", "id_ecdsa"):
            key = SSH_DIR / name
            if key.is_file():
                parts += ["-i", str(key)]
    return " ".join(parts)


def _git(path, args, timeout=30, token=""):
    """Run one git command in a folder. Returns (exit code, text)."""
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "GIT_SSH_COMMAND": _ssh_command(),
        "HOME": "/tmp",
        "LC_ALL": "C",
    }
    if token:
        # Give git the token as a password for the https link. The link that is
        # saved as origin stays clean, without the token in it.
        env["GIT_TOKEN"] = token
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "credential.helper"
        env["GIT_CONFIG_VALUE_0"] = (
            '!f() { echo "username=x-access-token"; echo "password=$GIT_TOKEN"; }; f'
        )
    command = ["git", "-c", "safe.directory=*", "-C", str(path), *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return 1, "git is not in this container."
    except subprocess.TimeoutExpired:
        return 1, f"git did not answer within {timeout} seconds."
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    return result.returncode, text


def find_repos(root=None):
    """Every git repository in a workspace folder, as paths inside the container."""
    root_path = Path(root) if root is not None else WORKSPACE
    found = []
    if not root_path.is_dir():
        return found
    base = len(root_path.parts)
    for current, dirs, files in os.walk(root_path):
        here = Path(current)
        if ".git" in dirs or ".git" in files:
            found.append(here)
            dirs[:] = []
            continue
        if len(here.parts) - base >= MAX_DEPTH:
            dirs[:] = []
            continue
        dirs[:] = sorted(name for name in dirs if not name.startswith(".") and name not in SKIP)
    return sorted(found, key=lambda path: str(path).lower())


def find_all_repos(workspaces=None):
    """Return (workspace, repo_path) pairs across all verified workspaces."""
    if workspaces is None:
        workspaces = list_workspaces()
    pairs = []
    for ws in workspaces:
        for repo_path in find_repos(ws["container_path"]):
            pairs.append((ws, repo_path))
    return pairs


def _project_name(rel):
    """The name Docker Compose gives a project in this folder."""
    name = Path(rel).name.lower()
    return re.sub(r"[^a-z0-9_-]", "", name)


def describe_repo(path, containers=None, request_host="", workspace=None):
    """What a card on the workspace page shows for one repository."""
    ws_root = workspace["container_path"] if workspace else WORKSPACE
    rel = path.relative_to(ws_root).as_posix()
    host = _host_path(rel, workspace=workspace)

    _code, branch = _git(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    _code, head = _git(path, ["log", "-1", "--format=%h|%cs|%s"])
    commit, commit_date, subject = "", "", ""
    if head:
        parts = head.split("|", 2)
        commit = parts[0]
        commit_date = parts[1] if len(parts) > 1 else ""
        subject = parts[2] if len(parts) > 2 else ""

    _code, remote = _git(path, ["remote", "get-url", "origin"])
    _code, changes = _git(path, ["status", "--porcelain", "--untracked-files=normal"])
    dirty = len([line for line in changes.splitlines() if line.strip()])

    compose_file = ""
    for name in COMPOSE_FILES:
        if (path / name).is_file():
            compose_file = name
            break

    project = _project_name(rel)
    running = 0
    port_bindings = []
    for item in containers or []:
        if item.get("project") == project and item.get("state") == "running":
            running += 1
            bindings = item.get("port_bindings")
            if bindings is None:
                bindings = parse_ports(item.get("ports") or "")
            service = item.get("service") or item.get("name") or ""
            port_bindings.extend(
                with_port_urls(bindings, request_host=request_host, service=service)
            )
    port_bindings.sort(
        key=lambda entry: (
            int(entry["host_port"].split("-", 1)[0]),
            int(entry["container_port"].split("-", 1)[0]),
            entry["proto"],
            entry.get("service", ""),
        )
    )
    published_ports = list(dict.fromkeys(entry["host_port"] for entry in port_bindings))

    ws_id = workspace["id"] if workspace else DEFAULT_WORKSPACE_ID
    job = move_jobs().get(_move_key(ws_id, rel))
    moving = bool(job and job.get("status") in ("queued", "running"))

    return {
        "rel": rel,
        "name": path.name,
        "path": str(path),
        "host_path": str(host),
        "workspace_id": workspace["id"] if workspace else DEFAULT_WORKSPACE_ID,
        "workspace_name": workspace["name"] if workspace else "Default workspace",
        "workspace_path": workspace["host_path"] if workspace else _default_host_path(),
        "branch": "" if branch in ("HEAD",) else branch,
        "commit": commit,
        "commit_date": commit_date,
        "subject": subject,
        "remote": remote if remote and " " not in remote else "",
        "dirty": dirty,
        "compose_file": compose_file,
        "has_dockerfile": (path / "Dockerfile").is_file(),
        "project": project,
        "running": running,
        "ports": published_ports,
        "port_bindings": port_bindings,
        "moving": moving,
        "move_status": job.get("status") if job else "",
        "move_error": job.get("error") if job else "",
    }


def _safe_path(rel, workspace_id=""):
    """Turn a relative path from a form into a real folder in the workspace."""
    text = (rel or "").strip().strip("/")
    if not text:
        raise WorkspaceError("Choose a project.")
    if ".." in Path(text).parts:
        raise WorkspaceError("The path must stay inside the workspace.")
    ws = get_workspace_entry(workspace_id)
    root = ws["container_path"].resolve()
    path = (root / text).resolve()
    if path != root and root not in path.parents:
        raise WorkspaceError("The path must stay inside the workspace.")
    if not path.is_dir():
        raise WorkspaceError("That project folder is not there.")
    if not (path / ".git").exists():
        raise WorkspaceError("That folder is not a git project.")
    return path


def _origin_token(path):
    """The token to use for the origin link of a project."""
    _code, remote = _git(path, ["remote", "get-url", "origin"])
    return _credentials(remote) if remote else ""


def pull(rel, workspace_id=""):
    """Bring a project up to date with git. Returns (ok, text)."""
    path = _safe_path(rel, workspace_id=workspace_id)
    token = _origin_token(path)
    code, text = _git(path, ["pull", "--ff-only"], timeout=180, token=token)
    if code != 0 and "no tracking information" in text.lower():
        # The branch has no upstream yet. Pull the same name from origin.
        _code, branch = _git(path, ["rev-parse", "--abbrev-ref", "HEAD"])
        if branch and branch != "HEAD":
            code, text = _git(
                path, ["pull", "--ff-only", "origin", branch], timeout=180, token=token
            )
    lines = [line for line in text.splitlines() if line.strip()]
    return code == 0, "\n".join(lines[-8:])[:600]


def fetch(rel, workspace_id=""):
    """Get the new commits from the remote, without a merge. Returns (ok, text)."""
    path = _safe_path(rel, workspace_id=workspace_id)
    token = _origin_token(path)
    code, text = _git(path, ["fetch", "--all", "--prune"], timeout=180, token=token)
    if code != 0:
        lines = [line for line in text.splitlines() if line.strip()]
        return False, "\n".join(lines[-8:])[:600]
    _code, behind = _git(path, ["rev-list", "--count", "HEAD..@{u}"])
    count = behind.strip()
    if count.isdigit():
        if count == "0":
            return True, "Already up to date with the remote."
        return True, f"{count} new commit{'' if count == '1' else 's'} to pull."
    return True, "The remote is fetched."


def _looks_like_url(url):
    """True for an https or ssh link to a repository."""
    if any(url.startswith(f"{scheme}://") for scheme in ("https", "http", "ssh", "git")):
        return True
    # An scp style link: git@github.com:user/project.git
    return bool(re.match(r"^[\w.+-]+@[\w.-]+:[^\s]+", url))


def _folder_name(url, name=""):
    """The folder to clone into: the given name, or the name in the link."""
    text = (name or "").strip()
    if not text:
        path = url.rstrip("/").rsplit("/", 1)[-1]
        text = path.rsplit(":", 1)[-1]
        if text.endswith(".git"):
            text = text[:-4]
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip(".-")
    if not text or text in (".", ".."):
        raise WorkspaceError("Type a folder name for the project.")
    return text


def clone(url, name="", workspace_id=""):
    """Clone a repository into the chosen workspace. Returns the folder name."""
    url = (url or "").strip()
    if not url:
        raise WorkspaceError("Paste a git link, or pick one of your repositories.")
    if not _looks_like_url(url):
        raise WorkspaceError(
            "That is not a git link. Use a link that starts with https:// or ssh."
        )
    if not git_version():
        raise WorkspaceError(
            "git is not installed in the app. Run ./run-server to rebuild it."
        )
    ws = get_workspace_entry(workspace_id)
    root = ws["container_path"]
    target = _folder_name(url, name)
    folder = root / target
    if folder.exists():
        raise WorkspaceError(
            f"The folder '{target}' is already in '{ws['name']}'. Type another folder name."
        )

    code, text = _git(
        root,
        ["clone", "--", url, target],
        timeout=600,
        token=_credentials(url),
    )
    if code != 0:
        lines = [line for line in text.splitlines() if line.strip()]
        detail = "\n".join(lines[-8:])[:600]
        low = detail.lower()
        if "authentication" in low or "could not read username" in low or "permission denied" in low:
            raise WorkspaceError(
                "The repository is private, or the link is wrong. "
                "Add a token for your git account, or use an ssh key.\n" + detail
            )
        raise WorkspaceError(f"git could not clone {url}: {detail or 'no output'}")
    return target


def own_repos():
    """The repositories of the token owner, for the picker on the page."""
    service = provider()
    if not service:
        return {"provider": "", "login": "", "repos": [], "error": ""}
    try:
        if service == "github":
            login, repos = _github_repos(GITHUB_TOKEN)
        else:
            login, repos = _gitlab_repos(GITLAB_TOKEN)
    except WorkspaceError as exc:
        return {
            "provider": PROVIDER_NAMES[service],
            "login": "",
            "repos": [],
            "error": str(exc),
        }
    return {
        "provider": PROVIDER_NAMES[service],
        "login": login,
        "repos": repos,
        "error": "",
    }


def _api_json(url, headers):
    """Read one JSON answer from a git service."""
    request = urllib.request.Request(
        url, headers={**headers, "User-Agent": "home-server"}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise WorkspaceError(
                "The git token was refused. Check the token and its permissions."
            ) from exc
        raise WorkspaceError(f"The git service answered with error {exc.code}.") from exc
    except (urllib.error.URLError, ValueError, OSError) as exc:
        raise WorkspaceError(f"Cannot reach the git service: {exc}") from exc


def _github_repos(token):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    user = _api_json("https://api.github.com/user", headers)
    items = _api_json(
        "https://api.github.com/user/repos"
        "?per_page=100&sort=updated&affiliation=owner,collaborator,organization_member",
        headers,
    )
    repos = [
        {
            "name": item.get("full_name") or "",
            "url": item.get("clone_url") or "",
            "ssh": item.get("ssh_url") or "",
            "private": bool(item.get("private")),
        }
        for item in items
        if item.get("clone_url")
    ]
    repos.sort(key=lambda item: item["name"].lower())
    return user.get("login") or "", repos


def _gitlab_repos(token):
    headers = {"PRIVATE-TOKEN": token}
    user = _api_json("https://gitlab.com/api/v4/user", headers)
    items = _api_json(
        "https://gitlab.com/api/v4/projects"
        "?membership=true&per_page=100&order_by=last_activity_at",
        headers,
    )
    repos = [
        {
            "name": item.get("path_with_namespace") or "",
            "url": item.get("http_url_to_repo") or "",
            "ssh": item.get("ssh_url_to_repo") or "",
            "private": (item.get("visibility") or "") != "public",
        }
        for item in items
        if item.get("http_url_to_repo")
    ]
    repos.sort(key=lambda item: item["name"].lower())
    return user.get("username") or "", repos


def _rmtree_force(path):
    """Delete a directory tree in its entirety, clearing read-only bits if needed."""
    def _on_error(func, target, exc):
        if isinstance(exc, PermissionError):
            try:
                os.chmod(target, stat.S_IRWXU)
                func(target)
                return
            except OSError:
                pass
        raise exc

    shutil.rmtree(path, onexc=_on_error)


_MOVE_JOBS = {}
_MOVE_JOBS_LOCK = threading.Lock()


def _move_key(workspace_id, rel):
    return (str(workspace_id), (rel or "").strip().strip("/"))


def is_project_moving(workspace_id, rel):
    """True while a move job for this project is queued or running."""
    key = _move_key(workspace_id, rel)
    with _MOVE_JOBS_LOCK:
        job = _MOVE_JOBS.get(key)
        return bool(job and job.get("status") in ("queued", "running"))


def move_jobs():
    """Return a copy of recent move jobs, dropping finished ones older than 60s."""
    now = time.time()
    with _MOVE_JOBS_LOCK:
        to_delete = []
        for key, job in _MOVE_JOBS.items():
            if job.get("status") in ("done", "failed"):
                finished = job.get("finished_at") or 0
                if now - finished > 60:
                    to_delete.append(key)
        for key in to_delete:
            del _MOVE_JOBS[key]
        return {key: dict(job) for key, job in _MOVE_JOBS.items()}


def _tree_manifest(root):
    """A map of every path under root to its type, size and content hash."""
    root = Path(root)
    manifest = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            manifest[rel] = ("symlink", os.readlink(path))
        elif path.is_dir():
            manifest[rel] = ("dir",)
        elif path.is_file():
            manifest[rel] = ("file", path.stat().st_size, _sha256_file(path))
        else:
            manifest[rel] = ("other",)
    return manifest


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_move(rel, src_workspace_id, dst_workspace_id):
    src_ws = get_workspace_entry(src_workspace_id)
    dst_ws = get_workspace_entry(dst_workspace_id)
    if src_ws["id"] == dst_ws["id"]:
        raise WorkspaceError("Choose a different destination workspace.")

    src_dir = _safe_path(rel, workspace_id=src_ws["id"])
    project_name = _project_name(rel)
    try:
        running = [
            item
            for item in list_containers()
            if item.get("project") == project_name and item.get("state") == "running"
        ]
    except Exception:
        running = []
    if running:
        raise WorkspaceError(
            f"Stop the running container(s) for '{src_dir.name}' before moving it."
        )

    dst_root = dst_ws["container_path"].resolve()
    dst_dir = dst_root / src_dir.name
    if dst_dir.exists() or dst_dir.is_symlink():
        raise WorkspaceError(
            f"A folder named '{src_dir.name}' already exists in '{dst_ws['name']}'."
        )

    needed = folder_usage(src_dir)
    free = shutil.disk_usage(dst_root).free
    if needed > free:
        raise WorkspaceError(
            f"Not enough free space in '{dst_ws['name']}' to copy '{src_dir.name}'."
        )
    return src_ws, dst_ws, src_dir, dst_root, dst_dir, project_name


def _perform_move(src_ws, dst_ws, rel, src_dir, dst_root, dst_dir, project_name):
    """Copy with hash verification, then delete the original."""
    staging = Path(tempfile.mkdtemp(prefix=".move-", dir=str(dst_root)))
    staged_project = staging / src_dir.name
    try:
        shutil.copytree(
            src_dir,
            staged_project,
            symlinks=True,
            ignore_dangling_symlinks=True,
        )
        if not (staged_project / ".git").exists():
            raise WorkspaceError("Copy verification failed: .git is missing in the destination.")
        src_manifest = _tree_manifest(src_dir)
        staged_manifest = _tree_manifest(staged_project)
        if src_manifest != staged_manifest:
            raise WorkspaceError(
                "Copy verification failed: the copied content does not match the original."
            )
        os.replace(staged_project, dst_dir)
        final_manifest = _tree_manifest(dst_dir)
        if final_manifest != src_manifest:
            try:
                _rmtree_force(dst_dir)
            except OSError:
                pass
            raise WorkspaceError(
                "Move verification failed: the destination does not match the original."
            )
    except WorkspaceError:
        raise
    except OSError as exc:
        raise WorkspaceError(f"Could not copy '{src_dir.name}': {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    try:
        _rmtree_force(src_dir)
    except OSError as exc:
        raise WorkspaceError(
            f"Copied '{src_dir.name}' to '{dst_ws['name']}', but failed to delete the original folder: {exc}"
        ) from exc

    return src_dir.name, src_ws, dst_ws


def move_project(rel, src_workspace_id, dst_workspace_id):
    """Move a project synchronously (kept for compatibility)."""
    src_ws, dst_ws, src_dir, dst_root, dst_dir, project_name = _validate_move(
        rel, src_workspace_id, dst_workspace_id
    )
    return _perform_move(src_ws, dst_ws, rel, src_dir, dst_root, dst_dir, project_name)


def start_move_project(rel, src_workspace_id, dst_workspace_id):
    """Validate a move and run it in a background thread."""
    src_ws, dst_ws, src_dir, dst_root, dst_dir, project_name = _validate_move(
        rel, src_workspace_id, dst_workspace_id
    )
    key = _move_key(src_ws["id"], rel)
    with _MOVE_JOBS_LOCK:
        existing = _MOVE_JOBS.get(key)
        if existing and existing.get("status") in ("queued", "running"):
            raise WorkspaceError("This project is already being moved.")
        _MOVE_JOBS[key] = {
            "id": uuid.uuid4().hex,
            "key": key,
            "name": src_dir.name,
            "src_workspace_id": src_ws["id"],
            "src_workspace_name": src_ws["name"],
            "dst_workspace_id": dst_ws["id"],
            "dst_workspace_name": dst_ws["name"],
            "rel": (rel or "").strip().strip("/"),
            "status": "queued",
            "error": "",
            "message": "",
            "started_at": time.time(),
            "finished_at": None,
        }

    def _runner():
        job = _MOVE_JOBS[key]
        with _MOVE_JOBS_LOCK:
            job["status"] = "running"
            job["started_at"] = time.time()
        try:
            _perform_move(src_ws, dst_ws, rel, src_dir, dst_root, dst_dir, project_name)
            with _MOVE_JOBS_LOCK:
                job["status"] = "done"
                job["finished_at"] = time.time()
                job["message"] = (
                    f"Moved '{src_dir.name}' from {src_ws['name']} to {dst_ws['name']}."
                )
        except Exception as exc:
            with _MOVE_JOBS_LOCK:
                job["status"] = "failed"
                job["finished_at"] = time.time()
                job["error"] = str(exc)

    thread = threading.Thread(target=_runner, daemon=True, name=f"move-{src_dir.name}")
    thread.start()
    return key[1] or src_dir.name, src_ws, dst_ws


def _compose_target(rel, workspace_id=""):
    """The host folder and compose file name of a project."""
    ws = get_workspace_entry(workspace_id)
    path = _safe_path(rel, workspace_id=ws["id"])
    compose_file = ""
    for name in COMPOSE_FILES:
        if (path / name).is_file():
            compose_file = name
            break
    if not compose_file:
        raise WorkspaceError("This project has no compose file.")

    # Use the host path when the container can see it, so relative paths in the
    # compose file point at the same folders on the host.
    folder = _host_path(path.relative_to(ws["container_path"]).as_posix(), workspace=ws)
    if not folder.is_dir():
        folder = path
    return folder, compose_file


def run_project(rel, workspace_id=""):
    """Start a project with docker compose. Returns (ok, text)."""
    folder, compose_file = _compose_target(rel, workspace_id)
    ok, text = compose_up(str(folder), compose_file)
    lines = [line for line in text.splitlines() if line.strip()]
    return ok, "\n".join(lines[-10:])[:600]


def rebuild_project(rel, workspace_id=""):
    """Remove a project's Docker data, then build and start it again."""
    folder, compose_file = _compose_target(rel, workspace_id)
    ok, text = compose_rebuild(str(folder), compose_file)
    lines = [line for line in text.splitlines() if line.strip()]
    return ok, "\n".join(lines[-10:])[:600]
