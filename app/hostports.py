"""List the listening ports of this machine, and end the program that owns one.

The web app runs in its own network namespace, so it cannot see the sockets of
the host with /proc. The app starts this module again in a short lived helper
container that has the host network and pid namespaces:

    docker run --rm --privileged --pid=host --net=host \
        --entrypoint python <image> -m app.hostports scan

`kill <pid>` ends one program that holds a port. Only the Python standard
library is used, so the module runs with no packages.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import time

# Programs this tool never ends. The machine would stop working without them.
PROTECTED_NAMES = {
    "systemd",
    "init",
    "sshd",
    "dockerd",
    "containerd",
    "docker-proxy",
    "systemd-resolve",
    "systemd-journald",
    "systemd-logind",
    "dbus-daemon",
    "NetworkManager",
    "avahi-daemon",
}
PROTECTED_PIDS = {1}
PROTECTED_PORTS = {22}


def _read(path, limit=400):
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _ipv4(text):
    """Turn '0100007F' into '127.0.0.1'."""
    try:
        return ".".join(str(int(text[index : index + 2], 16)) for index in (6, 4, 2, 0))
    except ValueError:
        return text


def _ipv6(text):
    """Turn the 32 hex characters of /proc into a readable address."""
    try:
        words = [text[index : index + 8] for index in range(0, 32, 8)]
        raw = b"".join(bytes.fromhex(word)[::-1] for word in words)
        shown = socket.inet_ntop(socket.AF_INET6, raw)
    except (ValueError, OSError):
        return text
    if shown.startswith("::ffff:") and "." in shown[7:]:
        return shown[7:]
    return shown


def _sockets():
    """Every listening socket of this network namespace."""
    found = []
    for name in ("tcp", "tcp6", "udp", "udp6"):
        try:
            with open(f"/proc/net/{name}") as handle:
                lines = handle.read().splitlines()[1:]
        except OSError:
            continue
        is_udp = name.startswith("udp")
        is_v6 = name.endswith("6")
        proto = "udp" if is_udp else "tcp"
        for line in lines:
            parts = line.split()
            if len(parts) < 10:
                continue
            state, local, inode = parts[3], parts[1], parts[9]
            # 0A is LISTEN. A bound but unconnected UDP socket is 07.
            if state not in (("07", "0A") if is_udp else ("0A",)):
                continue
            address, _sep, port_hex = local.rpartition(":")
            try:
                port = int(port_hex, 16)
            except ValueError:
                continue
            if port == 0:
                continue
            found.append(
                {
                    "proto": proto,
                    "ip": _ipv6(address) if is_v6 else _ipv4(address),
                    "port": port,
                    "inode": inode,
                }
            )
    return found


def _owners(inodes):
    """Map a socket inode to the pid that holds it."""
    owners = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return owners
    for name in names:
        if not name.isdigit():
            continue
        folder = f"/proc/{name}/fd"
        try:
            handles = os.listdir(folder)
        except OSError:
            continue
        for handle in handles:
            try:
                link = os.readlink(f"{folder}/{handle}")
            except OSError:
                continue
            if not link.startswith("socket:["):
                continue
            inode = link[8:-1]
            if inode in inodes:
                owners.setdefault(inode, int(name))
    return owners


def _process(pid):
    """The name, command line and user of a program."""
    if pid <= 0:
        return {"name": "", "cmdline": "", "user": ""}
    status = _read(f"/proc/{pid}/status", 2000)
    user = ""
    for line in status.splitlines():
        if line.startswith("Uid:"):
            user = line.split()[1] if len(line.split()) > 1 else ""
            break
    return {
        "name": _read(f"/proc/{pid}/comm", 64).strip(),
        "cmdline": " ".join(_read(f"/proc/{pid}/cmdline", 600).split("\0")).strip()[:200],
        "user": user,
    }


def scan():
    """Every listening port with its program."""
    sockets = _sockets()
    owners = _owners({item["inode"] for item in sockets})
    seen = {}
    for item in sockets:
        item["pid"] = owners.get(item["inode"], 0)
        seen.setdefault(item["pid"], _process(item["pid"]))
        item.update(seen[item["pid"]])
    return {"host": socket.gethostname(), "sockets": sockets}


def _alive(pid):
    return os.path.isdir(f"/proc/{pid}")


def kill(target):
    """End one program. SIGTERM first, then SIGKILL after 5 seconds."""
    try:
        pid = int(target)
    except (TypeError, ValueError):
        return {"ok": False, "error": "The process id is not a number."}
    info = _process(pid)
    if pid in PROTECTED_PIDS or pid == os.getpid() or info["name"] in PROTECTED_NAMES:
        return {
            "ok": False,
            "error": f"The program '{info['name'] or pid}' is protected, so it was not stopped.",
        }
    if not _alive(pid):
        return {"ok": False, "error": "That program is not running now."}
    try:
        os.kill(pid, signal.SIGTERM)
    except PermissionError:
        return {"ok": False, "error": "The helper has no right to stop this program."}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    for _step in range(50):
        if not _alive(pid):
            return {"ok": True, "pid": pid, "name": info["name"], "signal": "SIGTERM"}
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    time.sleep(0.3)
    return {"ok": True, "pid": pid, "name": info["name"], "signal": "SIGKILL"}


def main(argv):
    command = argv[1] if len(argv) > 1 else "scan"
    if command == "scan":
        result = scan()
    elif command == "kill" and len(argv) > 2:
        result = kill(argv[2])
    else:
        result = {"ok": False, "error": "Use 'scan' or 'kill <pid>'."}
    print(json.dumps(result))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
