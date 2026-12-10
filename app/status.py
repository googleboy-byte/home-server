"""Live resource use and health checks of the server.

The app runs in a container, so the numbers of the machine come from
/host/proc, which is the host file system bind mounted by docker compose.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .auth import credentials
from .docker_tools import DockerError, list_containers
from .storage import HOST_ROOT, format_bytes, get_mounts

HOST_PROC = HOST_ROOT / "proc"

# A docker call takes a moment. The page asks often, so keep the answer for a
# short time instead of starting a new command for every refresh.
_CONTAINER_TTL = 5.0
_container_cache = {"at": 0.0, "data": None, "error": ""}
_container_lock = threading.Lock()


def _read(path, default=""):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default


def _seconds(seconds):
    seconds = int(max(seconds, 0))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {rest % 60}s"


def _cpu_times():
    """The busy and total jiffies of the host CPUs."""
    line = _read(HOST_PROC / "stat").splitlines()[:1]
    if not line:
        return None
    parts = line[0].split()
    if len(parts) < 5 or parts[0] != "cpu":
        return None
    try:
        values = [int(value) for value in parts[1:]]
    except ValueError:
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values)
    return total - idle, total


def cpu_percent(sample_seconds=0.2):
    """How busy the host CPUs are, measured over a short sample."""
    first = _cpu_times()
    if first is None:
        return None
    time.sleep(sample_seconds)
    second = _cpu_times()
    if second is None:
        return None
    busy = second[0] - first[0]
    total = second[1] - first[1]
    if total <= 0:
        return None
    return round(max(0.0, min(100.0, busy / total * 100)), 1)


def memory():
    """Memory use of the host, from /proc/meminfo."""
    info = {}
    for line in _read(HOST_PROC / "meminfo").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            try:
                info[name.strip()] = int(parts[0]) * 1024  # kB to bytes
            except ValueError:
                continue
    total = info.get("MemTotal") or 0
    if not total:
        return None
    available = info.get("MemAvailable")
    if available is None:
        available = (
            info.get("MemFree", 0)
            + info.get("Buffers", 0)
            + info.get("Cached", 0)
        )
    used = max(total - available, 0)
    swap_total = info.get("SwapTotal") or 0
    swap_free = info.get("SwapFree") or 0
    return {
        "total": total,
        "used": used,
        "free": available,
        "total_h": format_bytes(total),
        "used_h": format_bytes(used),
        "free_h": format_bytes(available),
        "percent": round(used / total * 100),
        "swap_total_h": format_bytes(swap_total) if swap_total else "",
        "swap_used_h": format_bytes(swap_total - swap_free) if swap_total else "",
        "swap_percent": round((swap_total - swap_free) / swap_total * 100)
        if swap_total
        else 0,
    }


def load():
    parts = _read(HOST_PROC / "loadavg").split()
    try:
        return [float(parts[0]), float(parts[1]), float(parts[2])]
    except (IndexError, ValueError):
        return None


def uptime():
    parts = _read(HOST_PROC / "uptime").split()
    try:
        return float(parts[0])
    except (IndexError, ValueError):
        return None


def cpus():
    count = os.cpu_count() or 0
    for line in _read(HOST_PROC / "cpuinfo").splitlines():
        if line.startswith("processor"):
            count = max(count, 0)
    return count


def _self_memory():
    """Memory this app uses, from its own /proc/self/status."""
    for line in _read("/proc/self/status").splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            try:
                used = int(parts[1]) * 1024
            except (IndexError, ValueError):
                break
            limit = 0
            try:
                limit = int(os.environ.get("MEM_LIMIT_BYTES", "0"))
            except ValueError:
                limit = 0
            return {
                "used_h": format_bytes(used),
                "percent": round(used / limit * 100) if limit else None,
                "limit_h": format_bytes(limit) if limit else "",
            }
    return {"used_h": "", "percent": None, "limit_h": ""}


def disks():
    """Space on every real disk of the host, the busiest first."""
    result = []
    for mount in get_mounts():
        usage = mount.get("usage")
        if not usage:
            continue
        result.append(
            {
                "path": mount["host_path"],
                "filesystem": mount.get("filesystem") or "",
                "writable": bool(mount.get("writable")),
                "used_h": usage["used_h"],
                "total_h": usage["total_h"],
                "free_h": usage["free_h"],
                "percent": usage["percent"],
            }
        )
    result.sort(key=lambda item: item["percent"], reverse=True)
    return result


def containers():
    """How many containers run, kept for a few seconds to save commands."""
    now = time.time()
    with _container_lock:
        if _container_cache["data"] is not None and now - _container_cache["at"] < _CONTAINER_TTL:
            return _container_cache["data"]
    try:
        items = list_containers()
        data = {
            "total": len(items),
            "running": len([item for item in items if item["state"] == "running"]),
            "error": "",
        }
    except DockerError as exc:
        data = {"total": 0, "running": 0, "error": str(exc)}
    with _container_lock:
        _container_cache.update({"at": now, "data": data})
    return data


def _check(name, level, detail):
    return {"name": name, "level": level, "detail": detail}


def _load_check(loads, count):
    if loads is None or not count:
        return _check("CPU load", "warn", "The load is not readable.")
    one = loads[0]
    detail = f"load {loads[0]:.2f} / {loads[1]:.2f} / {loads[2]:.2f} on {count} CPUs"
    if one > count * 2:
        return _check("CPU load", "fail", detail)
    if one > count:
        return _check("CPU load", "warn", detail)
    return _check("CPU load", "ok", detail)


def _memory_check(mem):
    if not mem:
        return _check("Memory", "warn", "Memory use is not readable.")
    detail = f"{mem['used_h']} of {mem['total_h']} used ({mem['percent']}%)"
    if mem["percent"] >= 95:
        return _check("Memory", "fail", detail)
    if mem["percent"] >= 85:
        return _check("Memory", "warn", detail)
    return _check("Memory", "ok", detail)


def _disk_check(disk):
    detail = (
        f"{disk['free_h']} free of {disk['total_h']} ({disk['percent']}% used)"
    )
    if disk["percent"] >= 95:
        level = "fail"
    elif disk["percent"] >= 85:
        level = "warn"
    else:
        level = "ok"
    return _check(f"Disk {disk['path']}", level, detail)


def snapshot():
    """Everything on the status page, as plain data for the page and for JSON."""
    count = cpus()
    loads = load()
    mem = memory()
    apps = containers()
    disk_list = disks()

    checks = [_load_check(loads, count), _memory_check(mem)]
    if disk_list:
        checks.extend(_disk_check(disk) for disk in disk_list)
    else:
        checks.append(_check("Disks", "warn", "No mounted disk was found."))

    if apps["error"]:
        checks.append(_check("Docker", "fail", apps["error"]))
    else:
        checks.append(
            _check(
                "Docker",
                "ok",
                f"{apps['running']} of {apps['total']} containers running",
            )
        )

    _user, _secret, problem = credentials()
    checks.append(
        _check(
            "Login",
            "fail" if problem else "ok",
            problem or "The login in config.yaml is set.",
        )
    )

    seconds = uptime()
    return {
        "time": time.strftime("%H:%M:%S"),
        "host": {
            "cpu_percent": cpu_percent(),
            "cpus": count,
            "load1": round(loads[0], 2) if loads else None,
            "load5": round(loads[1], 2) if loads else None,
            "load15": round(loads[2], 2) if loads else None,
            "uptime": _seconds(seconds) if seconds is not None else "",
            "memory": mem,
        },
        "app": _self_memory(),
        "disks": disk_list,
        "containers": apps,
        "checks": checks,
    }
