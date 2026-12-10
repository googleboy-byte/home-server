"""The listening ports of the host, and how to free one.

A scan starts a short lived helper container with the host network and pid
namespaces. It is the only way a container can see the host sockets. Docker
containers that publish a port are named, and their stop button is used
instead of a signal.
"""

from __future__ import annotations

import json
import os

from .docker_tools import (
    DockerError,
    _run,
    do_action,
    find_container,
    is_self,
    list_containers,
)
from .hostports import PROTECTED_NAMES, PROTECTED_PIDS, PROTECTED_PORTS

IMAGE = os.environ.get("APP_IMAGE", "home-server-dashboard:latest")


class PortError(Exception):
    """A problem with a port. The message is for the user."""


def _helper(args, timeout=120):
    """Run the hostports module in a helper container and read its JSON."""
    code, text = _run(
        [
            "run",
            "--rm",
            "--privileged",
            "--pid=host",
            "--net=host",
            "--entrypoint",
            "python",
            IMAGE,
            "-m",
            "app.hostports",
            *args,
        ],
        timeout=timeout,
        check=False,
    )
    lines = [line for line in (text or "").splitlines() if line.strip().startswith("{")]
    if not lines:
        raise DockerError(text.strip()[:500] or "The port scan gave no answer.")
    try:
        data = json.loads(lines[-1])
    except ValueError as exc:
        raise DockerError("The port scan gave an answer that is not JSON.") from exc
    if code != 0 and not data.get("ok", True):
        return data, code
    return data, code


def scan():
    """Describe every listening port. Returns (groups, error text)."""
    try:
        containers = list_containers()
        docker_error = ""
    except DockerError as exc:
        containers, docker_error = [], str(exc)

    published = {}
    for item in containers:
        if item["state"] != "running":
            continue
        for binding in item["port_bindings"]:
            if binding.get("is_range"):
                continue
            try:
                port = int(binding["host_port"])
            except (TypeError, ValueError):
                continue
            published.setdefault((binding["proto"], port), []).append(item)

    try:
        data, _code = _helper(["scan"])
    except DockerError as exc:
        return [], docker_error or str(exc)

    groups = {}
    for item in data.get("sockets") or []:
        key = (item["proto"], item["port"], item.get("pid") or 0)
        group = groups.get(key)
        if group is None:
            group = {
                "proto": item["proto"],
                "port": item["port"],
                "pid": item.get("pid") or 0,
                "name": item.get("name") or "",
                "cmdline": item.get("cmdline") or "",
                "ips": [],
                "container": "",
                "container_id": "",
                "self": False,
                "protected": "",
            }
            groups[key] = group
        if item["ip"] not in group["ips"]:
            group["ips"].append(item["ip"])

    items = list(groups.values())
    for group in items:
        owners = published.get((group["proto"], group["port"])) or []
        if owners:
            owner = owners[0]
            group["container"] = owner["name"]
            group["container_id"] = owner["short"]
            group["self"] = bool(owner["self"])
            group["name"] = owner["name"]
        if group["port"] in PROTECTED_PORTS:
            group["protected"] = "needed by the server"
        elif group["self"]:
            group["protected"] = "this app"
        elif group["pid"] in PROTECTED_PIDS or group["name"] in PROTECTED_NAMES:
            group["protected"] = "system program"
        elif not group["container"] and not group["pid"]:
            group["protected"] = "owner not found"

    items.sort(key=lambda item: (item["port"], item["proto"], item["name"]))
    return items, docker_error


def free_port(port, proto="tcp", pid=0, container=""):
    """Stop whatever holds a port. Returns a message for the user."""
    try:
        number = int(port)
    except (TypeError, ValueError):
        raise PortError("The port is not a number.") from None
    if not 1 <= number <= 65535:
        raise PortError("The port must be between 1 and 65535.")
    if number in PROTECTED_PORTS:
        raise PortError(f"Port {number} runs a service the server needs. It was not touched.")

    if container:
        item = find_container(container)
        if item is None:
            raise PortError("That container is not on this server.")
        if item["self"] or is_self(item["id"]):
            raise PortError("That is the dashboard container. Stop it from a terminal.")
        ports = {
            (binding["proto"], int(binding["host_port"]))
            for binding in item["port_bindings"]
            if not binding.get("is_range")
        }
        if (proto, number) not in ports:
            raise PortError("That container does not publish this port.")
        do_action(item["id"], "stop")
        return f"Stopped {item['name']}. Port {number} is free."

    try:
        target = int(pid)
    except (TypeError, ValueError):
        target = 0
    if target <= 0:
        raise PortError("The owner of this port cannot be found, so nothing was stopped.")

    # Look at the port again, so a made up form value cannot stop another program.
    data, _code = _helper(["scan"])
    holders = [
        item
        for item in (data.get("sockets") or [])
        if item.get("pid") == target
        and item.get("port") == number
        and item.get("proto") == proto
    ]
    if not holders:
        raise PortError("That program no longer holds this port.")
    result, code = _helper(["kill", str(target)], timeout=60)
    if code != 0 or not result.get("ok"):
        raise PortError(result.get("error") or "The program could not be stopped.")
    name = result.get("name") or holders[0].get("name") or str(target)
    return f"Stopped {name} (pid {target}). Port {number} is free."
