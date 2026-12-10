"""Talk to the Docker engine, so the pages can list and control containers.

The Docker socket of the host is mounted into this container, and the docker
program is installed in the image. Every call uses the command line program
with JSON output, so there is no second protocol to keep in step.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

DOCKER_BIN = os.environ.get("DOCKER_BIN", "docker")
DOCKER_CONFIG = Path(os.environ.get("DOCKER_CONFIG", "/tmp/.docker-cli"))

# Docker sets HOSTNAME to the short ID of this container.
OWN_ID = os.environ.get("HOSTNAME", "")

ACTIONS = {"restart": "Restart", "stop": "Stop"}


class DockerError(Exception):
    """Docker is not there, or it refused the command."""


def _env():
    try:
        DOCKER_CONFIG.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return {
        **os.environ,
        "DOCKER_CONFIG": str(DOCKER_CONFIG),
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
    }


def _run(args, timeout=20, merge=False, cwd=None, check=True):
    """Run one docker command. Returns (exit code, text)."""
    command = [DOCKER_BIN, *args]
    try:
        if merge:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
                env=_env(),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
            )
        else:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_env(),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
            )
    except FileNotFoundError as exc:
        raise DockerError("The docker program is not in this container.") from exc
    except PermissionError as exc:
        raise DockerError("The app may not run docker. Check the socket rights.") from exc
    except subprocess.TimeoutExpired as exc:
        raise DockerError(f"Docker did not answer within {timeout} seconds.") from exc

    text = result.stdout or ""
    if not merge:
        text = (text + (result.stderr or "")).strip()
    if check and result.returncode != 0:
        raise DockerError(text[:600] or "Docker refused the command.")
    return result.returncode, text


def is_self(container_id):
    """True for the container that runs this app."""
    if not OWN_ID or not container_id:
        return False
    short = container_id[:12]
    mine = OWN_ID[:12]
    return short == mine or short.startswith(mine) or mine.startswith(short)


def _labels(text):
    labels = {}
    for part in (text or "").split(","):
        if "=" in part:
            key, value = part.split("=", 1)
            labels[key.strip()] = value.strip()
    return labels


_PORT_RE = re.compile(
    r"^(?P<host_ip>.+):(?P<host_port>\d+(?:-\d+)?)->"
    r"(?P<container_port>\d+(?:-\d+)?)(?:/(?P<proto>[a-zA-Z0-9]+))?$"
)
_WILDCARD_IPS = {"0.0.0.0", "::", "*"}
_LOOPBACK_IPS = {"127.0.0.1", "::1"}


def _format_url_host(host):
    text = (host or "").strip().strip("[]")
    if not text:
        return "127.0.0.1"
    if ":" in text:
        return f"[{text}]"
    return text


def parse_ports(ports_text):
    """Parse Docker's Ports string into deduplicated published port mappings."""
    grouped = {}
    for raw in (ports_text or "").split(","):
        part = raw.strip()
        if "->" not in part:
            continue
        match = _PORT_RE.match(part)
        if not match:
            continue
        host_ip = match.group("host_ip").strip().strip("[]")
        host_port = match.group("host_port")
        container_port = match.group("container_port")
        proto = (match.group("proto") or "tcp").lower()

        key = (host_port, container_port, proto)
        entry = grouped.setdefault(
            key,
            {
                "host_ips": [],
                "host_port": host_port,
                "container_port": container_port,
                "proto": proto,
                "is_range": "-" in host_port,
                "_sort": (int(host_port.split("-", 1)[0]), int(container_port.split("-", 1)[0]), proto),
            },
        )
        if host_ip and host_ip not in entry["host_ips"]:
            entry["host_ips"].append(host_ip)

    result = []
    for entry in sorted(grouped.values(), key=lambda item: item["_sort"]):
        ips = entry["host_ips"]
        has_wildcard = any(ip in _WILDCARD_IPS for ip in ips)
        local_only = bool(ips) and all(ip in _LOOPBACK_IPS for ip in ips)
        specific_ips = [ip for ip in ips if ip not in _WILDCARD_IPS and ip not in _LOOPBACK_IPS]
        bind_ip = "" if has_wildcard else (specific_ips[0] if specific_ips else "127.0.0.1")
        result.append(
            {
                "host_ips": ips,
                "host_port": entry["host_port"],
                "container_port": entry["container_port"],
                "proto": entry["proto"],
                "is_range": entry["is_range"],
                "local_only": local_only,
                "bind_ip": bind_ip,
            }
        )
    return result


def port_url(binding, request_host=""):
    """Build an HTTP URL for a published TCP single-port binding, or empty string."""
    if binding.get("proto") != "tcp" or binding.get("is_range"):
        return ""
    host = binding.get("bind_ip") or request_host or "127.0.0.1"
    return f"http://{_format_url_host(host)}:{binding['host_port']}"


def with_port_urls(bindings, request_host="", service=""):
    """Return copies of parsed port bindings annotated with host URL and service."""
    enriched = []
    for binding in bindings:
        item = {**binding, "url": port_url(binding, request_host)}
        if service and not item.get("service"):
            item["service"] = service
        enriched.append(item)
    return enriched


def list_containers():
    """Every container on the host, running or not."""
    _code, out = _run(["ps", "-a", "--format", "{{json .}}"])
    items = []
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        labels = _labels(data.get("Labels"))
        container_id = data.get("ID") or ""
        raw_ports = data.get("Ports") or ""
        items.append(
            {
                "id": container_id,
                "short": container_id[:12],
                "name": data.get("Names") or container_id[:12],
                "image": data.get("Image") or "",
                "state": (data.get("State") or "").lower(),
                "status": data.get("Status") or "",
                "ports": raw_ports,
                "port_bindings": parse_ports(raw_ports),
                "project": labels.get("com.docker.compose.project", ""),
                "service": labels.get("com.docker.compose.service", ""),
                "self": is_self(container_id),
            }
        )
    items.sort(key=lambda item: (item["state"] != "running", item["name"].lower()))
    return items


def container_stats():
    """CPU, memory and network counters, by container name."""
    _code, out = _run(["stats", "--no-stream", "--format", "{{json .}}"], timeout=40)
    result = {}
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        name = data.get("Name") or data.get("ID") or ""
        result[name] = {
            "cpu": data.get("CPUPerc") or "",
            "mem": data.get("MemUsage") or "",
            "mem_percent": data.get("MemPerc") or "",
            "net": data.get("NetIO") or "",
            "block": data.get("BlockIO") or "",
        }
    return result


def read_logs(container_id, tail=200):
    """The last lines of a container log, with times."""
    _code, text = _run(
        ["logs", "--tail", str(int(tail)), "--timestamps", container_id],
        timeout=30,
        merge=True,
    )
    return text[-200000:]


def find_container(container_id):
    """A container by full ID, short ID or name."""
    wanted = (container_id or "").strip()
    if not wanted:
        return None
    for item in list_containers():
        if (
            item["id"] == wanted
            or item["short"] == wanted[:12]
            or item["name"] == wanted
        ):
            return item
    return None


def do_action(container_id, what):
    """Restart or stop one container. The app's own container is refused."""
    if what not in ACTIONS:
        raise DockerError("Unknown action.")
    if not container_id:
        raise DockerError("Choose a container.")
    if is_self(container_id):
        raise DockerError(
            "This is the dashboard container itself. Restart it from the terminal, "
            "because this page stops answering while it restarts."
        )
    _run([what, container_id], timeout=90 if what == "restart" else 60)
    return ACTIONS[what]


def compose_up(cwd, filename):
    """Start a project with its compose file. Returns (ok, text)."""
    code, text = _run(
        ["compose", "-f", filename, "up", "-d", "--build"],
        timeout=900,
        cwd=cwd,
        check=False,
    )
    return code == 0, text[-1500:]


def compose_rebuild(cwd, filename):
    """Remove every trace of a compose project, then build and start it again.

    The steps are: down with its volumes, images and orphan containers, a
    build with no cache, and up. Returns (ok, text).
    """
    steps = (
        (
            ["compose", "-f", filename, "down", "--volumes", "--rmi", "all", "--remove-orphans"],
            180,
        ),
        (["compose", "-f", filename, "build", "--no-cache"], 1800),
        (["compose", "-f", filename, "up", "-d"], 900),
    )
    output = []
    for args, seconds in steps:
        code, text = _run(args, timeout=seconds, cwd=cwd, check=False)
        if text:
            output.append(text)
        if code != 0:
            return False, "\n".join(output)[-1500:]
    return True, "\n".join(output)[-1500:]
