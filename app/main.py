"""Home server web app."""

import hashlib
import os
import shutil
import socket
import struct
import tempfile
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .drives import (
    CONFIG_LOCK,
    CONFIG_PATH,
    UNITS,
    DriveError,
    browse,
    clean_rel,
    clean_stale,
    create_drive,
    dedupe,
    delete_entry,
    describe,
    drive_path,
    folder_usage,
    get_drive,
    list_folders,
    load_config,
    load_drives,
    locations,
    make_folder,
    note_file,
    parse_quota,
    remove_drive,
    save_config,
    unique_path,
)
from .docker_tools import (
    DockerError,
    container_stats,
    do_action,
    find_container,
    list_containers,
    read_logs,
    with_port_urls,
)
from .storage import (
    HOST_WORKSPACE,
    format_bytes,
    get_mounts,
    get_workspace,
    host_to_container,
)
from .chat import clear_messages, list_messages, post_message
from .auth import (
    COOKIE,
    SESSION_SECONDS,
    check_login,
    credentials,
    is_open,
    make_token,
    read_token,
    safe_next,
)
from .networks import PortError, free_port, scan as scan_ports
from .status import snapshot as status_snapshot
from .workspace import (
    WorkspaceError,
    add_workspace,
    clone,
    describe_repo,
    fetch,
    find_all_repos,
    git_version,
    inspect_workspaces,
    list_workspaces,
    is_project_moving,
    move_project,
    move_jobs,
    start_move_project,
    own_repos,
    pull,
    rebuild_project,
    remove_workspace,
    run_project,
    workspace_folders,
)

BASE_DIR = Path(__file__).resolve().parent


def _default_gateway():
    """The IP the host uses when it reaches this container through localhost."""
    try:
        with open("/proc/net/route") as route_file:
            for line in route_file.readlines()[1:]:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "00000000":
                    return socket.inet_ntoa(struct.pack("<I", int(parts[2], 16)))
    except (OSError, ValueError):
        return ""
    return ""


# Only the machine running this server may clear the chat. In Docker, a request
# from the host's 127.0.0.1 arrives as the container's default gateway.
_LOCAL_CLIENTS = {"127.0.0.1", _default_gateway()} - {""}


def _is_local_client(host):
    return (host or "") in _LOCAL_CLIENTS
STATIC_DIR = BASE_DIR / "static"


def _static_versions():
    versions = {}
    if STATIC_DIR.is_dir():
        for path in STATIC_DIR.iterdir():
            if path.is_file():
                versions[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
    return versions


_STATIC_VERSIONS = _static_versions()


def static_url(name: str) -> str:
    version = _STATIC_VERSIONS.get(name)
    return f"/static/{name}?v={version}" if version else f"/static/{name}"


app = FastAPI(title="Home Server")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["static_url"] = static_url


def bar_level(percent):
    """The colour class of a use bar: green, then amber, then red."""
    try:
        value = float(percent or 0)
    except (TypeError, ValueError):
        return ""
    if value >= 90:
        return "bad"
    if value >= 70:
        return "warn"
    return "ok"


templates.env.globals["bar_level"] = bar_level

# The most data one upload request may carry. A big file is written to a temp
# file on disk while it is read, so this cap is about a sane limit, not memory.
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "4096")) * 1024 * 1024


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Every page except the dashboard, the drive and the login needs a session."""
    path = request.url.path
    user, password, problem = credentials()
    authed = bool(user and password and read_token(request.cookies.get(COOKIE), user, password))
    request.state.authed = authed
    request.state.auth_problem = problem
    if authed or is_open(path):
        return await call_next(request)
    return RedirectResponse(
        "/login?" + urlencode({"next": path}), status_code=303
    )


@app.middleware("http")
async def cap_upload_size(request: Request, call_next):
    if request.method == "POST" and request.url.path in ("/drive/upload", "/drive/link"):
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_UPLOAD_BYTES:
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "One upload may carry at most "
                        f"{format_bytes(MAX_UPLOAD_BYTES)}. Pick fewer files."
                    ),
                },
                status_code=413,
            )
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    drives, config_error = _drive_list()
    try:
        containers = list_containers()
        docker_error = ""
    except DockerError as exc:
        containers, docker_error = [], str(exc)
    request_host = request.url.hostname or ""
    try:
        workspaces = list_workspaces()
    except WorkspaceError as exc:
        workspaces = []
        config_error = config_error or str(exc)
    repos = [
        describe_repo(path, containers, request_host=request_host, workspace=ws)
        for ws, path in find_all_repos(workspaces)
    ][:8]
    running = len([item for item in containers if item["state"] == "running"])
    workspace = get_workspace()
    mounts = get_mounts()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "page": "dashboard",
            "drives": drives,
            "workspaces": workspaces,
            "repos": repos,
            "containers": containers,
            "running": running,
            "error": config_error,
            "docker_error": docker_error,
            "workspace": workspace,
            "mounts": mounts,
        },
    )


def _workspace_tab(request, err=""):
    """The data of the workspace tab of the Config page."""
    try:
        containers = list_containers()
        docker_error = ""
    except DockerError as exc:
        containers, docker_error = [], str(exc)
    request_host = request.url.hostname or ""
    try:
        workspaces, workspace_issues = inspect_workspaces()
    except WorkspaceError as exc:
        workspaces, workspace_issues = [], []
        err = err or str(exc)
    pairs = find_all_repos(workspaces)
    counts = {}
    for ws, _path in pairs:
        counts[ws["id"]] = counts.get(ws["id"], 0) + 1
    for ws in workspaces:
        ws["repo_count"] = counts.get(ws["id"], 0)
    repos = [
        describe_repo(path, containers, request_host=request_host, workspace=ws)
        for ws, path in pairs
    ]
    places = locations()
    chosen_location = places[0]["value"] if places else ""
    try:
        folders = workspace_folders(chosen_location) if chosen_location else []
    except WorkspaceError:
        folders = []
    recent_moves = sorted(
        move_jobs().values(), key=lambda job: job.get("started_at") or 0, reverse=True
    )
    return {
        "repos": repos,
        "move_jobs": recent_moves,
        "workspaces": workspaces,
        "workspace_issues": workspace_issues,
        "workspace": str(HOST_WORKSPACE),
        "locations": places,
        "folders": folders,
        "docker_error": docker_error,
        "git_version": git_version(),
        "account": own_repos(),
        "err": err,
    }


CONFIG_TABS = ("drives", "workspace", "networks", "auth")


def _drives_tab(created="", removed="", freed=0, error=""):
    """The data of the drives tab of the Config page."""
    drives, config_error = _drive_list()
    places = locations()
    chosen = places[0]["value"] if places else ""
    try:
        folders = list_folders(chosen) if chosen else []
    except DriveError:
        folders = []
    return {
        "locations": places,
        "units": list(UNITS),
        "folders": folders,
        "drives": drives,
        "error": error or config_error,
        "created": created,
        "removed": removed,
        "freed_h": format_bytes(freed) if freed else "",
        "form": {},
    }


@app.get("/config", response_class=HTMLResponse)
def config_page(
    request: Request,
    tab: str = "drives",
    msg: str = "",
    err: str = "",
    created: str = "",
    removed: str = "",
    freed: int = 0,
):
    """Drives, workspace, networks and login in one page with tabs."""
    if tab not in CONFIG_TABS:
        tab = "drives"
    data = {
        "page": "config",
        "tab": tab,
        "msg": msg,
        "err": err,
        "config_path": str(CONFIG_PATH),
        "docker_error": "",
    }
    if tab == "drives":
        data.update(_drives_tab(created=created, removed=removed, freed=freed, error=err))
        data["err"] = err
    elif tab == "workspace":
        data.update(_workspace_tab(request, err=err))
    elif tab == "networks":
        data["groups"], data["docker_error"] = scan_ports()
    else:
        user, _secret, problem = credentials()
        data["username"] = user
        data["auth_problem"] = problem
    return templates.TemplateResponse(request, "config.html", data)


@app.post("/config/password")
def config_password(
    current: str = Form(""), password: str = Form(""), confirm: str = Form("")
):
    """Change the login password. The old password must be given."""
    user, secret, problem = credentials()

    def back(message):
        return RedirectResponse(
            "/config?tab=auth&" + urlencode({"err": message[:600]}), status_code=303
        )

    if problem:
        return back(problem)
    if not check_login(user, secret, user, current):
        return back("The old password is not correct.")
    if not password:
        return back("The new password is empty.")
    if password != confirm:
        return back("The two new passwords are different.")
    try:
        with CONFIG_LOCK:
            data = load_config()
            section = data.get("auth")
            if not isinstance(section, dict):
                section = {}
            section["username"] = user
            section["password"] = password
            data["auth"] = section
            save_config(data)
    except (DriveError, OSError) as exc:
        return back(f"The password was not saved: {exc}")
    response = RedirectResponse(
        "/login?" + urlencode({"msg": "Password changed. Log in with the new password."}),
        status_code=303,
    )
    response.delete_cookie(COOKIE, path="/")
    return response


@app.get("/workspace")
def workspace_page(request: Request):
    """The workspace settings now live in the Config page."""
    query = request.url.query
    return RedirectResponse(
        "/config?tab=workspace" + (f"&{query}" if query else ""), status_code=303
    )


@app.get("/workspace/folders")
def workspace_folder_list(location: str = ""):
    """Suitable folders on a mounted drive for the workspace folder picker."""
    try:
        return {"folders": workspace_folders(location)}
    except WorkspaceError as exc:
        return JSONResponse({"folders": [], "error": str(exc)}, status_code=400)


@app.post("/workspace/add")
def workspace_add(
    location: str = Form(""),
    folder: str = Form(""),
    new_folder: str = Form(""),
    name: str = Form(""),
):
    try:
        entry = add_workspace(location, folder=folder, new_folder=new_folder, name=name)
    except WorkspaceError as exc:
        return RedirectResponse(
            "/workspace?" + urlencode({"err": str(exc)[:800]}), status_code=303
        )
    return RedirectResponse(
        "/workspace?" + urlencode({"msg": f"Assigned workspace '{entry['name']}' ({entry['path']})."}),
        status_code=303,
    )


@app.post("/workspace/remove")
def workspace_remove(workspace_id: str = Form("")):
    try:
        removed = remove_workspace(workspace_id)
    except WorkspaceError as exc:
        return RedirectResponse(
            "/workspace?" + urlencode({"err": str(exc)[:800]}), status_code=303
        )
    return RedirectResponse(
        "/workspace?" + urlencode({"msg": f"Removed workspace '{removed.get('name') or workspace_id}' from config.yaml (files kept on disk)."}),
        status_code=303,
    )


@app.post("/workspace/clone")
def workspace_clone(url: str = Form(""), name: str = Form(""), workspace_id: str = Form("")):
    try:
        folder = clone(url, name, workspace_id=workspace_id)
    except WorkspaceError as exc:
        return RedirectResponse(
            "/workspace?" + urlencode({"err": str(exc)[:800]}), status_code=303
        )
    return RedirectResponse(
        "/workspace?" + urlencode({"msg": f"Cloned {folder}."}), status_code=303
    )


@app.post("/workspace/fetch")
def workspace_fetch(rel: str = Form(""), workspace_id: str = Form("")):
    name = rel.strip().strip("/").rsplit("/", 1)[-1] or "The project"
    if is_project_moving(workspace_id, rel):
        return RedirectResponse("/workspace?" + urlencode({"err": f"'{name}' is being moved. Try again after it finishes."}), status_code=303)
    try:
        ok, text = fetch(rel, workspace_id=workspace_id)
    except WorkspaceError as exc:
        return RedirectResponse("/workspace?" + urlencode({"err": str(exc)}), status_code=303)
    if not ok:
        message = f"Fetch failed for {name}: {text or 'git refused the command.'}"
        return RedirectResponse("/workspace?" + urlencode({"err": message}), status_code=303)
    return RedirectResponse(
        "/workspace?" + urlencode({"msg": f"Fetched {name}. {text}"[:600]}), status_code=303
    )


@app.post("/workspace/pull")
def workspace_pull(rel: str = Form(""), workspace_id: str = Form("")):
    name = rel.strip().strip("/").rsplit("/", 1)[-1] or "The project"
    if is_project_moving(workspace_id, rel):
        return RedirectResponse("/workspace?" + urlencode({"err": f"'{name}' is being moved. Try again after it finishes."}), status_code=303)
    try:
        ok, text = pull(rel, workspace_id=workspace_id)
    except WorkspaceError as exc:
        return RedirectResponse("/workspace?" + urlencode({"err": str(exc)}), status_code=303)
    if not ok:
        message = f"Pull failed for {name}: {text or 'git refused the command.'}"
        return RedirectResponse("/workspace?" + urlencode({"err": message}), status_code=303)
    message = f"Pulled {name}. {text}" if text else f"Pulled {name}. Already up to date."
    return RedirectResponse("/workspace?" + urlencode({"msg": message[:600]}), status_code=303)


@app.post("/workspace/move")
def workspace_move(
    rel: str = Form(""),
    src_workspace: str = Form(""),
    dst_workspace: str = Form(""),
):
    try:
        project_name, src_ws, dst_ws = start_move_project(rel, src_workspace, dst_workspace)
    except WorkspaceError as exc:
        return RedirectResponse(
            "/workspace?" + urlencode({"err": str(exc)[:800]}), status_code=303
        )
    return RedirectResponse(
        "/workspace?"
        + urlencode(
            {
                "msg": f"Moving '{project_name}' from {src_ws['name']} to {dst_ws['name']}. Reload to see progress."
            }
        ),
        status_code=303,
    )


@app.post("/workspace/up")
def workspace_up(rel: str = Form(""), workspace_id: str = Form("")):
    name = rel.strip().strip("/").rsplit("/", 1)[-1] or "The project"
    if is_project_moving(workspace_id, rel):
        return RedirectResponse("/workspace?" + urlencode({"err": f"'{name}' is being moved. Try again after it finishes."}), status_code=303)
    try:
        ok, text = run_project(rel, workspace_id=workspace_id)
    except WorkspaceError as exc:
        return RedirectResponse("/workspace?" + urlencode({"err": str(exc)}), status_code=303)
    if not ok:
        message = f"Docker Compose failed for {name}: {text or 'no output'}"
        return RedirectResponse("/workspace?" + urlencode({"err": message[:900]}), status_code=303)
    message = f"{name} is started. {text}" if text else f"{name} is started."
    return RedirectResponse("/workspace?" + urlencode({"msg": message[:900]}), status_code=303)


@app.post("/workspace/rebuild")
def workspace_rebuild(rel: str = Form(""), workspace_id: str = Form("")):
    name = rel.strip().strip("/").rsplit("/", 1)[-1] or "The project"
    if is_project_moving(workspace_id, rel):
        return RedirectResponse("/workspace?" + urlencode({"err": f"'{name}' is being moved. Try again after it finishes."}), status_code=303)
    try:
        ok, text = rebuild_project(rel, workspace_id=workspace_id)
    except WorkspaceError as exc:
        return RedirectResponse("/workspace?" + urlencode({"err": str(exc)}), status_code=303)
    if not ok:
        message = f"Docker rebuild failed for {name}: {text or 'no output'}"
        return RedirectResponse("/workspace?" + urlencode({"err": message[:900]}), status_code=303)
    message = f"{name} is rebuilt from scratch. {text}" if text else f"{name} is rebuilt from scratch."
    return RedirectResponse("/workspace?" + urlencode({"msg": message[:900]}), status_code=303)


@app.get("/containers", response_class=HTMLResponse)
def containers_page(request: Request, msg: str = "", err: str = ""):
    try:
        items = list_containers()
        docker_error = ""
    except DockerError as exc:
        items, docker_error = [], str(exc)
    stats = {}
    if items:
        try:
            stats = container_stats()
        except DockerError as exc:
            docker_error = docker_error or str(exc)
    request_host = request.url.hostname or ""
    for item in items:
        item["stats"] = stats.get(item["name"], {})
        item["port_bindings"] = with_port_urls(
            item.get("port_bindings") or [], request_host=request_host
        )
    running = len([item for item in items if item["state"] == "running"])
    return templates.TemplateResponse(
        request,
        "containers.html",
        {
            "page": "containers",
            "containers": items,
            "running": running,
            "docker_error": docker_error,
            "msg": msg,
            "err": err,
        },
    )


@app.get("/containers/logs", response_class=HTMLResponse)
def container_logs_page(request: Request, id: str = ""):
    item = None
    text = ""
    err = ""
    try:
        item = find_container(id)
        if item is None:
            err = "Container not found."
        else:
            text = read_logs(item["id"]) or "(no log lines yet)"
    except DockerError as exc:
        err = str(exc)
    return templates.TemplateResponse(
        request,
        "container_logs.html",
        {"page": "containers", "container": item, "logs": text, "err": err},
    )


@app.post("/containers/action")
def containers_action(id: str = Form(""), what: str = Form("")):
    try:
        done = do_action(id, what)
    except DockerError as exc:
        return RedirectResponse("/containers?" + urlencode({"err": str(exc)}), status_code=303)
    return RedirectResponse("/containers?" + urlencode({"msg": f"{done} done."}), status_code=303)


@app.get("/storage", response_class=HTMLResponse)
def storage(request: Request):
    # The storage page is now part of the dashboard.
    return RedirectResponse("/", status_code=303)


def _drive_list():
    """Describe every drive, and keep a broken config from hiding the page."""
    try:
        return [describe(drive) for drive in load_drives()], ""
    except DriveError as exc:
        return [], str(exc)


def _create_drive_page(
    request, error="", form=None, created="", removed="", freed=0, status_code=200
):
    drives, config_error = _drive_list()
    form = form or {}
    places = locations()
    chosen = form.get("location")
    if chosen not in {item["value"] for item in places}:
        chosen = places[0]["value"] if places else ""
    try:
        folders = list_folders(chosen) if chosen else []
    except DriveError:
        folders = []
    return templates.TemplateResponse(
        request,
        "config.html",
        {
            "page": "config",
            "tab": "drives",
            "locations": places,
            "units": list(UNITS),
            "folders": folders,
            "drives": drives,
            "config_path": str(CONFIG_PATH),
            "error": error or config_error,
            "created": created,
            "removed": removed,
            "freed_h": format_bytes(freed) if freed else "",
            "form": form,
        },
        status_code=status_code,
    )


@app.get("/create-drive")
def create_drive_page(request: Request):
    """The drive settings now live in the Config page."""
    query = request.url.query
    return RedirectResponse(
        "/config?tab=drives" + (f"&{query}" if query else ""), status_code=303
    )


@app.get("/create-drive/delete", response_class=HTMLResponse)
def delete_drive_page(request: Request, id: str = ""):
    drives, _config_error = _drive_list()
    drive = next((item for item in drives if item["id"] == id), None)
    if drive is None:
        return RedirectResponse("/create-drive", status_code=303)
    return templates.TemplateResponse(
        request, "delete_drive.html", {"page": "create-drive", "drive": drive, "error": ""}
    )


@app.post("/create-drive/delete")
def delete_drive_action(
    request: Request, drive_id: str = Form(""), confirm: str = Form("")
):
    drives, _config_error = _drive_list()
    drive = next((item for item in drives if item["id"] == drive_id), None)
    if drive is None:
        return RedirectResponse("/create-drive", status_code=303)
    if confirm.strip() != drive["name"]:
        return templates.TemplateResponse(
            request,
            "delete_drive.html",
            {
                "page": "create-drive",
                "drive": drive,
                "error": "Type the drive name exactly to confirm.",
            },
            status_code=400,
        )
    try:
        removed, freed = remove_drive(drive_id)
    except DriveError as exc:
        return templates.TemplateResponse(
            request,
            "delete_drive.html",
            {"page": "create-drive", "drive": drive, "error": str(exc)},
            status_code=400,
        )
    query = urlencode({"removed": removed.get("name") or drive_id, "freed": freed})
    return RedirectResponse(f"/create-drive?{query}", status_code=303)


@app.get("/create-drive/folders")
def create_drive_folders(location: str = ""):
    """The folder list for the picker on the create page."""
    try:
        return {"folders": list_folders(location)}
    except DriveError as exc:
        return JSONResponse({"folders": [], "error": str(exc)}, status_code=400)


@app.post("/create-drive")
def create_drive_action(
    request: Request,
    name: str = Form(""),
    location: str = Form(""),
    folder: str = Form(""),
    new_folder: str = Form(""),
    quota: str = Form("10"),
    unit: str = Form("GB"),
):
    form = {
        "name": name,
        "location": location,
        "folder": folder,
        "new_folder": new_folder,
        "quota": quota,
        "unit": unit,
    }
    try:
        quota_bytes = parse_quota(quota, unit)
        folder = new_folder.strip() or folder
        drive = create_drive(name, location, folder, quota_bytes)
    except DriveError as exc:
        return _create_drive_page(request, error=str(exc), form=form, status_code=400)
    return RedirectResponse(f"/create-drive?created={drive['id']}", status_code=303)


def _drive_url(drive_id, rel="", msg="", err=""):
    query = {"id": drive_id}
    if rel:
        query["path"] = rel
    if msg:
        query["msg"] = msg
    if err:
        query["err"] = err
    return "/drive?" + urlencode(query)


def _drive_page(request, drive_id="", rel="", msg="", err="", status_code=200):
    drives, config_error = _drive_list()
    selected = None
    entries = []
    crumbs = []

    if not config_error and drives:
        wanted = drive_id or drives[0]["id"]
        for item in drives:
            if item["id"] == wanted:
                selected = item
                break
        if selected is None:
            err = "Drive not found."

    if selected is not None and not err:
        try:
            rel, entries = browse({"id": selected["id"], "path": selected["path"]}, rel)
            crumbs = [
                {"name": part, "rel": "/".join(rel.split("/")[: index + 1])}
                for index, part in enumerate(rel.split("/"))
                if part
            ]
        except DriveError as exc:
            err = str(exc)
            rel = ""
            crumbs = []

    return templates.TemplateResponse(
        request,
        "drive.html",
        {
            "page": "drive",
            "drives": drives,
            "selected": selected,
            "rel": rel,
            "crumbs": crumbs,
            "entries": entries,
            "msg": msg,
            "err": err or config_error,
            "max_upload_bytes": MAX_UPLOAD_BYTES,
            "max_upload_h": format_bytes(MAX_UPLOAD_BYTES),
        },
        status_code=status_code,
    )


@app.get("/drive", response_class=HTMLResponse)
def drive_page(request: Request, id: str = "", path: str = "", msg: str = "", err: str = ""):
    return _drive_page(request, drive_id=id, rel=path, msg=msg, err=err)


@app.get("/drive/download")
def drive_download(id: str = "", path: str = ""):
    try:
        drive = get_drive(id)
        rel = path.strip().strip("/")
        if not rel:
            raise DriveError("Choose a file to download.")
        target = drive_path(drive, rel)
    except DriveError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if not target.is_file():
        return JSONResponse({"error": "File not found."}, status_code=404)
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


def _upload_name(raw):
    """Keep only safe path parts of a file name from the browser.

    A folder upload sends names like "Photos/2024/a.jpg". Plain files send
    only the base name. Empty parts, "." and ".." are dropped.
    """
    text = (raw or "").replace("\\", "/")
    parts = [part for part in text.split("/") if part not in ("", ".", "..")]
    return "/".join(parts)


@app.post("/drive/upload")
def drive_upload(
    request: Request,
    drive_id: str = Form(""),
    path: str = Form(""),
    files: list[UploadFile] = File(...),
):
    wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest"

    def fail(message):
        if wants_json:
            return JSONResponse({"ok": False, "error": message}, status_code=400)
        return RedirectResponse(_drive_url(drive_id, path, err=message), status_code=303)

    staging = None
    saved = 0
    try:
        drive = get_drive(drive_id)
        folder = drive_path(drive, path)
        if not folder.is_dir():
            raise DriveError("This folder does not exist.")
        root = drive_path(drive, "")
        quota = int(drive.get("quota_bytes") or 0)
        free = None
        if quota > 0:
            free = max(quota - folder_usage(root), 0)

        # Write the whole batch to a staging folder first. Nothing appears in
        # the drive until the last byte fits, so a full drive leaves no files.
        clean_stale(drive)
        staging = tempfile.mkdtemp(prefix=".upload-", dir=str(root))
        planned = []
        for index, upload in enumerate(files):
            name = _upload_name(upload.filename)
            if not name:
                continue
            part = os.path.join(staging, str(index))
            size = 0
            part_hash = hashlib.sha256()
            with open(part, "wb") as out:
                while True:
                    chunk = upload.file.read(256 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if free is not None and saved + size > free:
                        raise DriveError(
                            f"The upload needs {format_bytes(saved + size)}, but only "
                            f"{format_bytes(free)} is free. Remove some files first."
                        )
                    part_hash.update(chunk)
                    out.write(chunk)
            planned.append((index, name, size, part_hash.hexdigest()))
            saved += size

        if not planned:
            raise DriveError("Choose a file or a folder first.")

        for index, name, size, digest in planned:
            rel_target = f"{path.strip().strip('/')}/{name}".lstrip("/")
            target = drive_path(drive, rel_target)
            target.parent.mkdir(parents=True, exist_ok=True)
            target = unique_path(target.parent, target.name)
            os.replace(os.path.join(staging, str(index)), target)
            # Keep the hash, so the next upload of this file needs no data.
            note_file(
                drive,
                target.relative_to(root).as_posix(),
                size,
                digest,
                target.stat().st_mtime_ns,
            )
    except DriveError as exc:
        return fail(str(exc))
    except OSError as exc:
        return fail(f"Cannot save the file: {exc}")
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)

    message = f"Upload done: {format_bytes(saved)}."
    if wants_json:
        return JSONResponse({"ok": True, "msg": message, "saved": saved})
    return RedirectResponse(_drive_url(drive_id, path, msg=message), status_code=303)


@app.post("/drive/link")
def drive_link(
    drive_id: str = Form(""),
    path: str = Form(""),
    name: str = Form(""),
    size: int = Form(0),
    sha256: str = Form(""),
):
    """Copy a file that is already in the drive, instead of uploading it again."""
    try:
        drive = get_drive(drive_id)
        folder = drive_path(drive, path)
        if not folder.is_dir():
            raise DriveError("This folder does not exist.")
        name = _upload_name(name)
        if not name:
            raise DriveError("The file name is not valid.")
        sha256 = sha256.strip().lower()
        if size <= 0 or len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise DriveError("The file details are not valid.")

        root = drive_path(drive, "")
        quota = int(drive.get("quota_bytes") or 0)
        if quota > 0:
            free = max(quota - folder_usage(root), 0)
            if size > free:
                raise DriveError(
                    f"No room on the drive: {format_bytes(size)} needed, "
                    f"{format_bytes(free)} free. Remove some files first."
                )

        made = dedupe(drive, f"{clean_rel(path)}/{name}".lstrip("/"), size, sha256)
    except DriveError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if not made:
        return {"ok": True, "linked": False}
    return {"ok": True, "linked": True, "name": made.rsplit("/", 1)[-1]}


@app.post("/drive/mkdir")
def drive_mkdir(drive_id: str = Form(""), path: str = Form(""), name: str = Form("")):
    """Make a folder in the current folder of a drive, and open it."""
    try:
        drive = get_drive(drive_id)
        rel = make_folder(drive, path, name)
    except DriveError as exc:
        return RedirectResponse(_drive_url(drive_id, path, err=str(exc)), status_code=303)
    except OSError as exc:
        return RedirectResponse(_drive_url(drive_id, path, err=str(exc)), status_code=303)
    message = f"Folder '{name.strip()}' is ready."
    return RedirectResponse(_drive_url(drive_id, rel, msg=message), status_code=303)


@app.post("/drive/delete")
def drive_delete(drive_id: str = Form(""), path: str = Form("")):
    try:
        drive = get_drive(drive_id)
        delete_entry(drive, path)
    except DriveError as exc:
        return RedirectResponse(_drive_url(drive_id, path, err=str(exc)), status_code=303)
    except OSError as exc:
        return RedirectResponse(_drive_url(drive_id, path, err=str(exc)), status_code=303)

    parent = path.strip().strip("/").rsplit("/", 1)[0] if "/" in path.strip().strip("/") else ""
    return RedirectResponse(_drive_url(drive_id, parent, msg="Deleted."), status_code=303)


@app.get("/chat", response_class=HTMLResponse)
@app.get("/message-board", response_class=HTMLResponse)
@app.get("/messages", response_class=HTMLResponse)
@app.get("/board", response_class=HTMLResponse)
def chat_page(request: Request, msg: str = "", err: str = ""):
    client_host = request.client.host if request.client else ""
    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "page": "chat",
            "messages": list_messages(),
            "msg": msg,
            "err": err,
            "can_clear": _is_local_client(client_host),
        },
    )


@app.post("/chat")
@app.post("/message-board")
@app.post("/messages")
@app.post("/board")
async def chat_post(request: Request):
    form = await request.form()
    name = (
        form.get("name")
        or form.get("author")
        or form.get("user")
        or form.get("username")
        or ""
    )
    text = (
        form.get("message")
        or form.get("text")
        or form.get("body")
        or form.get("msg")
        or ""
    )
    try:
        post_message(str(name), str(text))
    except ValueError as exc:
        return RedirectResponse("/chat?" + urlencode({"err": str(exc)}), status_code=303)
    except Exception as exc:  # noqa: BLE001
        return RedirectResponse(
            "/chat?" + urlencode({"err": str(exc)[:200]}), status_code=303
        )
    return RedirectResponse("/chat?" + urlencode({"msg": "Message posted."}), status_code=303)


@app.post("/chat/clear")
def chat_clear(request: Request):
    """Clear the chat. Only the machine itself may do this."""
    client_host = request.client.host if request.client else ""
    if not _is_local_client(client_host):
        return JSONResponse(
            {"ok": False, "error": "Clearing the chat is only allowed from 127.0.0.1."},
            status_code=403,
        )
    clear_messages()
    return RedirectResponse("/chat?" + urlencode({"msg": "Chat cleared."}), status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "", err: str = "", msg: str = ""):
    if getattr(request.state, "authed", False):
        return RedirectResponse("/", status_code=303)
    _user, _password, problem = credentials()
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "page": "login",
            "next": safe_next(next),
            "err": err,
            "msg": msg,
            "problem": problem,
        },
    )


@app.post("/login")
def login_submit(
    username: str = Form(""), password: str = Form(""), next: str = Form("")
):
    user, secret, problem = credentials()
    if problem:
        return RedirectResponse(
            "/login?" + urlencode({"err": problem[:400]}), status_code=303
        )
    if not check_login(user, secret, username, password):
        return RedirectResponse(
            "/login?" + urlencode({"err": "Wrong username or password.", "next": next}),
            status_code=303,
        )
    response = RedirectResponse(safe_next(next), status_code=303)
    response.set_cookie(
        COOKIE,
        make_token(user, secret),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response


@app.get("/networks")
def networks_page(request: Request):
    """The port list now lives in the Config page."""
    query = request.url.query
    return RedirectResponse(
        "/config?tab=networks" + (f"&{query}" if query else ""), status_code=303
    )


@app.post("/networks/free")
def networks_free(
    port: str = Form("0"),
    proto: str = Form("tcp"),
    pid: int = Form(0),
    container: str = Form(""),
):
    try:
        message = free_port(port, proto=proto, pid=pid, container=container)
    except PortError as exc:
        return RedirectResponse(
            "/networks?" + urlencode({"err": str(exc)[:600]}), status_code=303
        )
    return RedirectResponse(
        "/networks?" + urlencode({"msg": message[:600]}), status_code=303
    )


@app.get("/status", response_class=HTMLResponse)
def status_page(request: Request):
    """Live resource use and health checks. This page needs no login."""
    return templates.TemplateResponse(
        request, "status.html", {"page": "status", "data": status_snapshot()}
    )


@app.get("/status/data")
def status_data():
    """The same numbers as JSON, so the page can update itself."""
    return JSONResponse(status_snapshot())


@app.get("/health")
def health():
    return {"status": "ok"}
