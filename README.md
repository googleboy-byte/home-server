# home-server

A small web app for this home server. It is a Python FastAPI app that runs in
Docker. `./run-server` installs what is missing and starts it with `make`.

## Run

```bash
./run-server
```

Then open:

- http://127.0.0.1:8000 — empty dashboard
- http://127.0.0.1:8000/storage — workspace and mounted disks
- http://127.0.0.1:8000/create-drive — make a shared drive folder
- http://127.0.0.1:8000/drive — browse a drive, upload, download and delete

The script installs `make`, Docker, the Docker Compose plugin and `curl` when
they are absent. It uses apt-get, dnf, yum, zypper, pacman or apk, and falls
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
| `app/main.py` | Routes: `/`, `/storage`, `/create-drive`, `/drive`, `/health`. |
| `app/storage.py` | Reads the host mount table and lists storage. |
| `app/drives.py` | Drive settings, `config.yaml`, folder usage and quota checks. |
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

## Create drive page

`/create-drive` makes a shared folder on a mounted disk. It shows the folders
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

The app has no login. Any user who can reach the page can read, upload and
delete files on a drive.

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

## Reach it from other machines

The port is published on `127.0.0.1` only. To open it to your local network,
change the port line in `docker-compose.yml` to `"8000:8000"` and run
`make up`. Only do this on a network you trust.
