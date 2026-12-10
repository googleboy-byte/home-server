# home-server

A small web app for this home server. It is a Python FastAPI app that runs in
Docker. `./run-server` installs what is missing and starts it with `make`.

## Run

```bash
./run-server
```

Then open:

- http://127.0.0.1 — empty dashboard
- http://127.0.0.1/storage — workspace and mounted disks
- http://127.0.0.1/drive — browse a drive, upload, download and delete
- http://127.0.0.1/status — live resource use and health checks, no login
- http://127.0.0.1/config — drives, workspaces, ports and the login, in tabs
- http://127.0.0.1/chat — a message board, no login
- http://127.0.0.1/containers — containers, logs, CPU and memory

The script installs `make`, `git`, Docker, the Docker Compose plugin and `curl`
when they are absent. It uses apt-get, dnf, yum, zypper, pacman or apk, and falls
back to the official `get.docker.com` script. The first run asks for your sudo
password. If it adds you to the `docker` group, log out and in again to run
Docker without sudo.

## Files

| Path | What it does |
| --- | --- |
| `run-server` | Entry point. Installs packages, creates the workspace, calls `make up`. |
| `Makefile` | `make up`, `build`, `down`, `restart`, `logs`, `ps`, `shell`. Writes `.env`. |
| `docker-compose.yml` | Container, ports, host mounts. |
| `Dockerfile` | Python image with FastAPI and Uvicorn. |
| `app/main.py` | Routes: `/`, `/status`, `/config`, `/drive`, `/containers`, `/chat`, `/health`. |
| `app/status.py` | Host CPU, memory, disks and the health checks. |
| `app/storage.py` | Reads the host mount table and lists storage. |
| `app/drives.py` | Drive settings, `config.yaml`, folder usage and quota checks. |
| `app/workspace.py` | Finds git projects, clones, fetches, pulls and runs `docker compose up`. |
| `app/docker_tools.py` | Lists containers, logs, stats, restart and stop. |
| `config.yaml` | The drives. Made by `make prepare`, written by the app. |
| `app/templates/` | HTML pages. |
| `app/static/style.css` | Styles. |

## Storage page

The container gets the host file system at `/host` and the workspace at
`/workspace`. `/host` is writable, so a drive folder can live on any disk that
the host user owns. The page shows:

- `/home/$USER/srv/workspace` (made if absent), with disk use and contents.
- Every real disk that the host has mounted (ext4, xfs, btrfs, vfat, ntfs,
  cifs, nfs and similar), with file system type, space, read/write state and
  contents. System areas such as `/proc`, `/sys`, `/run`, `/snap` and `/boot`
  are skipped. Folders that the container user cannot read show
  "Permission denied".

Inside a container, `/proc/mounts` lists the mounts of the container, not the
host. The app reads `/host/proc/1/mountinfo` instead, which is the mount table
of the host service manager.

## Config page: drives tab

`/config?tab=drives` makes a shared folder on a mounted disk. It shows the folders
that are already on the disk, and you can also type a new folder name. The
workspace and the root disk `/` are not offered and are refused, so a drive
always sits on another disk. It records the drive in `config.yaml`:

```yaml
drives:
  - id: family-photos
    name: Family photos
    path: /srv/data/family-photos
    quota_bytes: 10737418240
    created_at: 2026-12-10T17:40:00
```

The app stores the host path. It makes the folder if it is absent and checks
that the folder holds no more than the limit. Uploads that go through this app
can not pass the limit (`app/drives.py`, `check_room`). A limit can not stop
writes that come from other tools, such as `ssh` or a file manager, because the
folder is a normal folder on the disk. For that you need file system quotas.

Each drive in the list on this page has a Delete link. It opens a page that
shows the folder and its size, and asks you to type the drive name. Then the
app deletes the folder with every file in it and removes the entry from
`config.yaml`. A mounted disk itself is refused, and so are the workspace and
the root disk. The files are gone after this; there is no undo.

`config.yaml` is a bind mounted single file. Use `make up` (or
`./run-server`), because `make prepare` makes the file before Docker starts.
Docker makes a folder instead if the file is absent.

## Config page: workspace tab

`/config?tab=workspace` looks for git repositories in the workspace, up to four folders
deep. Hidden folders, `node_modules`, virtual environments and build folders
are skipped. It does not look inside a repository. Each project shows its
branch, its last commit, its remote, and whether it has local changes.

### Clone a repository

The page has a Clone form. Paste an https link to an open repository, or an
ssh link such as `git@github.com:user/project.git`, and press Clone. The
folder name comes from the link, and you can type your own name. The folder
must not exist yet.

- **Public repositories over https** need nothing more. The app has git and
  the certificate store in its image.
- **Private repositories and your own account** need a token. Put
  `GITHUB_TOKEN=...` (scope `repo`) or `GITLAB_TOKEN=...` (scopes `api` and
  `read_repository`) in `.env`, then run `./run-server` or `make restart`.
  With a token set, the page lists your repositories from the git service and
  you can pick one from a list, private ones included. The token is sent to
github.com or gitlab.com only, and the saved `origin` link has no token in it.
- **ssh links** need a key in `~/.ssh` of the server user. The folder is
  mounted read only into the app. Make a key with
  `ssh-keygen -t ed25519` and add the public key to your git account. The app
  accepts a host key the first time it sees it. Public repositories need no
  token and no key.

If git is missing, the page shows the install steps. `./run-server` installs
git when it is not on the server.

### Buttons on a project

- **Fetch from git** runs `git fetch --all --prune` and says how many new
  commits the remote has. It does not change your files.
- **Pull from git** runs `git pull --ff-only`. If the branch has no upstream
  yet, it pulls the branch of the same name from `origin`. A pull that cannot
  fast forward stops with the message from git; local changes are not thrown
  away.
- **Start with Docker Compose** runs `docker compose up -d --build`. It shows
  when the project has a `compose.yaml`, `compose.yml`, `docker-compose.yml`
  or `docker-compose.yaml`. A project with only a `Dockerfile` shows a note:
  add a compose file to start it from this page.

The compose command runs in the workspace path of the host, because the
workspace is mounted a second time at that same path. Relative paths in the
compose file then point at the same folders on the host and in the container.

## Containers page

`/containers` lists every container on the host, running or not, with its
state, image, ports and compose project. It shows CPU and memory from
`docker stats`. **Logs** opens the last 200 lines with times. **Restart** and
**Stop** control the container; Stop sends SIGTERM, then SIGKILL after ten
seconds.

The app runs as your user, with the group of the Docker socket added, so the
socket is reachable. The Docker command line program and the compose plugin
are installed in the image; the daemon stays on the host. The dashboard's own
container shows "this app" and has no restart or stop button, because the page
stops answering while it restarts. Use `make restart` for that.

Docker access is wide: anything that reaches these pages can stop any
container. Use the app only on a network that you trust.

## Status page

`/status` shows the live state of the server and needs no login. It reads the
host numbers from `/host/proc`, so it sees the machine, not the container:

- CPU use, measured over a short sample, with the load average and the core
  count.
- Memory use of the host, and memory use of the app itself against its 256 MB
  cap.
- Host uptime and how many containers run.
- Every real disk with its free space.
- Health checks: CPU load against the core count, memory, free space on each
disk, Docker reach, and the login in `config.yaml`. A check is `ok`, `warn` or
  `fail`.

The page asks `/status/data` for the numbers every 3 seconds and updates
itself, and stops asking while the browser tab is hidden. Without JavaScript
the first numbers are still shown, but they do not change.

## Dashboard

`/` shows three summary cards: the drives with their use, the git projects
with their state, and how many containers run.

## Drive page

`/drive` shows the drives from `config.yaml` as tabs. Inside a drive you can:

- open folders and go back with the breadcrumbs,
- make a new folder with the New folder field; the page opens the new folder,
  and then you can upload files or a whole folder into it,
- download a file with a click on its name,
- delete a file or a folder with its Delete button (a folder is removed with
  everything in it),
- upload one or more files into the folder you are in,
- upload a whole folder, with its subfolders.

The page shows a progress bar for each file and one bar for the whole upload.
Before the upload starts, the page adds up the sizes and says no when the batch
is bigger than the free space. The server checks again: it writes the whole
batch to a hidden staging folder first and moves the files into the drive only
when all of them fit. A full drive leaves no files behind. Without JavaScript
the forms still work, but without progress bars.

One upload request may carry at most `MAX_UPLOAD_MB` (default 4096 MB). A bigger
file is refused before it starts.

## A file that is already on the drive

A big file goes to a temp file on disk while it is read, so the memory of the
app does not grow with the size of the upload.

Before a file is uploaded, the page reads it and makes a SHA-256 hash. The app
looks for a file with the same size and hash in the drive. When it finds one,
it makes a hard link with the new name, so the data is stored one time and is
not uploaded again. The page shows the file in green and says how much data
was saved.

The app keeps the hashes in `.dedup.json` in the drive folder. It is hidden
from the page. For each check the app reads the names and sizes of the files
in the drive, and hashes only the files with the same size. A hash that is
already in the list is used again while the file keeps its size and change
time. Files that were in the drive before this feature are found this way too.

Two notes about hard links:

- A linked file shares its data with the file it came from. If you change one
  of them outside the app, for example over ssh, the other changes too.
- The quota counts every name with its full size, so a linked copy uses quota
  space even when the disk holds the data one time.

The drive page is open, so any user who can reach it can read, upload and
delete files on a drive. The chat and the status page are open too. The config,
containers and other pages need the login.

## Resource use

The container has a memory ceiling of 256 MB (`mem_limit` in
`docker-compose.yml`). This is a cap, not a reservation: the container uses
only what it needs, about 36 MB when it runs, and gives the rest back to the
host. Docker takes memory away from the container under pressure anyway. The
cap was raised from 64 MB because the kernel killed the app during a folder
upload at that size.

An upload request may carry at most 4096 MB (`MAX_UPLOAD_MB`). A bigger file
stops at once with a message. The page sends one file per request, so a single
file may be up to that size.

## Common commands

```bash
make up        # build and start
make logs      # follow the logs
make restart   # restart the container
make down      # stop and remove the container
```

## Login

Every page except the dashboard, the drive, the chat and the status page needs
a login. Put the credentials in `config.yaml`:

```yaml
auth:
  username: admin
  password: your-password
```

The file is read on every request, so a change applies at once without a
restart. The Auth tab of the Config page changes the password in the same file:
type the old password, then the new one twice. Every session ends after the
change. A session lasts 7 days in one browser; the top bar has a log out link.
The password is stored in plain text in `config.yaml`, so keep that file out of
git and readable by your user only. If the `auth` section is missing or
incomplete, the other pages stay closed and the login page says what to add.

## Config page: networks tab

The networks tab lists every listening port of the host, with its program and
its Docker container. The app cannot see the host sockets from its own
container, so a scan starts a short lived helper container with the host network
and pid namespaces, from the image named in `APP_IMAGE`.

A port held by a container is freed with `docker stop`, so the container can be
started again. Any other port is freed by stopping its program (SIGTERM, then
SIGKILL after 5 seconds). SSH, Docker, the DNS service, pid 1 and the dashboard
itself are protected and cannot be freed from the page.

## Reach it from other machines

The port is published on `0.0.0.0` on port 80 by default, so other machines on
your network can reach it at `http://<server-ip>`. With avahi installed, the
name `http://<hostname>.local` also works, for example `http://home-server.local`.
To limit it to this machine only, change the port line in `docker-compose.yml`
to `"127.0.0.1:80:8000"` and run `make up`.
