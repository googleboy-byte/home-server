"""Find the git projects in the workspace, and run their git and compose commands."""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .docker_tools import compose_up, parse_ports, with_port_urls
from .storage import HOST_WORKSPACE, WORKSPACE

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


def provider():
    """Which git service has a token: github, gitlab, or empty."""
    if GITHUB_TOKEN:
        return "github"
    if GITLAB_TOKEN:
        return "gitlab"
    return ""


class WorkspaceError(Exception):
    """The project is not there, or the command cannot run."""


def _host_path(rel):
    """The same folder as the host sees it. Docker Compose needs that path."""
    return Path(HOST_WORKSPACE) / rel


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


def find_repos():
    """Every git repository in the workspace, as paths inside the container."""
    found = []
    if not WORKSPACE.is_dir():
        return found
    base = len(WORKSPACE.parts)
    for current, dirs, files in os.walk(WORKSPACE):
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


def _project_name(rel):
    """The name Docker Compose gives a project in this folder."""
    name = Path(rel).name.lower()
    return re.sub(r"[^a-z0-9_-]", "", name)


def describe_repo(path, containers=None, request_host=""):
    """What a card on the workspace page shows for one repository."""
    rel = path.relative_to(WORKSPACE).as_posix()
    host = _host_path(rel)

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

    return {
        "rel": rel,
        "name": path.name,
        "path": str(path),
        "host_path": str(host),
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
    }


def _safe_path(rel):
    """Turn a relative path from a form into a real folder in the workspace."""
    text = (rel or "").strip().strip("/")
    if not text:
        raise WorkspaceError("Choose a project.")
    if ".." in Path(text).parts:
        raise WorkspaceError("The path must stay inside the workspace.")
    root = WORKSPACE.resolve()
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


def pull(rel):
    """Bring a project up to date with git. Returns (ok, text)."""
    path = _safe_path(rel)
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


def fetch(rel):
    """Get the new commits from the remote, without a merge. Returns (ok, text)."""
    path = _safe_path(rel)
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


def clone(url, name=""):
    """Clone a repository into the workspace. Returns the folder name."""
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
    target = _folder_name(url, name)
    folder = WORKSPACE / target
    if folder.exists():
        raise WorkspaceError(
            f"The folder '{target}' is already there. Type another folder name."
        )

    code, text = _git(
        WORKSPACE,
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


def run_project(rel):
    """Start a project with docker compose. Returns (ok, text)."""
    path = _safe_path(rel)
    compose_file = ""
    for name in COMPOSE_FILES:
        if (path / name).is_file():
            compose_file = name
            break
    if not compose_file:
        raise WorkspaceError("This project has no compose file.")

    # Run in the host path when the container can see it, so relative paths in
    # the compose file point at the same folders on the host.
    folder = _host_path(path.relative_to(WORKSPACE).as_posix())
    if not folder.is_dir():
        folder = path
    ok, text = compose_up(str(folder), compose_file)
    lines = [line for line in text.splitlines() if line.strip()]
    return ok, "\n".join(lines[-10:])[:600]
