"""Bounded, read-only host diagnostics for the authenticated web application."""

from __future__ import annotations

import json
import os
import platform
import re
import socket
import subprocess
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


LOG_WINDOWS = {
    "100-lines": ("lines", 100),
    "1000-lines": ("lines", 1000),
    "2000-lines": ("lines", 2000),
    "1-minute": ("minutes", 1),
    "5-minutes": ("minutes", 5),
    "10-minutes": ("minutes", 10),
    "15-minutes": ("minutes", 15),
}
LOG_UNITS = {
    "asterisk": "asterisk.service",
    "node-manager": "asterisk-node-manager.service",
}


def system_overview(asterisk_version: str = "Unavailable") -> dict:
    """Collect fixed host facts from procfs, package metadata, and `ip` output."""
    os_release = _os_release()
    packages = _package_versions()
    addresses = _fixed_command(("ip", "-j", "address", "show"))
    routes = _fixed_command(("ip", "-j", "route", "show"))
    return {
        "node_manager_version": _node_manager_version(),
        "asterisk_version": asterisk_version,
        "python_version": platform.python_version(),
        "operating_system": os_release.get("PRETTY_NAME", platform.platform()),
        "packages": packages,
        "interfaces": _interface_details(addresses),
        "routes": _route_details(routes),
        "dns": _dns_configuration(),
        "uptime": _proc_value("/proc/uptime", lambda value: f"{int(float(value.split()[0]))} seconds"),
        "load": _proc_value("/proc/loadavg", lambda value: " ".join(value.split()[:3])),
        "memory": _memory_summary(),
        "disk": _disk_summary("/"),
    }


def read_service_log(source: str, window: str) -> str:
    """Read one fixed systemd unit over an allowlisted bounded interval."""
    unit = LOG_UNITS.get(source)
    selection = LOG_WINDOWS.get(window)
    if unit is None or selection is None:
        raise ValueError("Choose a supported log source and time window.")
    mode, amount = selection
    command = ["journalctl", "--unit", unit, "--no-pager", "--output=short-iso"]
    if mode == "lines":
        command.extend(("--lines", str(amount)))
    else:
        command.extend(("--since", f"{amount} minutes ago"))
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True,
                                timeout=8, shell=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OSError("Service logs could not be read. Check read-only journal access.") from error
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise OSError(detail[-1] if detail else "Service logs could not be read.")
    return result.stdout


def connectivity_checks(networks: list) -> list[dict[str, str]]:
    """Resolve configured DNS and registration targets without accepting user hosts."""
    checks: list[dict[str, str]] = []
    seen: set[tuple[str, str, int | None]] = set()
    for network in networks:
        name = getattr(network, "name", "Network")
        dns_domain = (getattr(network, "dns_node_domain", None) or "").strip()
        if dns_domain:
            _check_target(checks, seen, name, "DNS domain", dns_domain, None)
        iax_host = (getattr(network, "iax_registration_server", None) or "").strip()
        if iax_host:
            _check_target(checks, seen, name, "IAX registration", iax_host,
                          getattr(network, "iax_registration_port", None))
        http_server = (getattr(network, "http_registration_server", None) or "").strip()
        if http_server:
            host, port = _http_target(http_server)
            if host:
                _check_target(checks, seen, name, "HTTP registration", host, port)
    return checks


def _check_target(checks, seen, network_name, kind, host, port):
    key = (kind, host.lower(), port)
    if key in seen:
        return
    seen.add(key)
    try:
        results = socket.getaddrinfo(host, port or 0, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(item[4][0] for item in results))
        status = "Resolved: " + ", ".join(addresses)
        if kind == "HTTP registration" and port:
            try:
                with socket.create_connection((host, port), timeout=2):
                    status += "; TCP connection succeeded"
            except OSError as error:
                status += f"; TCP connection failed ({error.__class__.__name__})"
    except OSError as error:
        status = f"Lookup failed ({error.__class__.__name__})"
    checks.append({"network": network_name, "kind": kind, "target": host, "result": status})


def _http_target(value: str) -> tuple[str | None, int | None]:
    from urllib.parse import urlsplit

    try:
        has_scheme = "://" in value
        parsed = urlsplit(value if has_scheme else "//" + value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None, None
    if not hostname:
        return None, None
    secure_scheme = value[:8].lower() == "https://"
    return hostname, port or (443 if secure_scheme else 80)


def _node_manager_version() -> str:
    try:
        return version("asterisk-node-manager")
    except PackageNotFoundError:
        return "development checkout"


def _os_release() -> dict[str, str]:
    result = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            match = re.fullmatch(r'([A-Z0-9_]+)=(?:"(.*)"|(.*))', line)
            if match:
                result[match.group(1)] = (match.group(2) or match.group(3)).strip()
    except OSError:
        pass
    return result


def _package_versions() -> dict[str, str]:
    result = {}
    try:
        status = Path("/var/lib/dpkg/status").read_text(errors="replace")
    except OSError:
        return result
    for paragraph in status.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in paragraph.splitlines()
                      if ": " in line)
        package = fields.get("Package")
        if package in {"asterisk", "asterisk-node-manager"} and fields.get("Status", "").endswith("installed"):
            result[package] = fields.get("Version", "unknown")
    return result


def _fixed_command(command: tuple[str, ...]) -> str:
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True,
                                timeout=3, shell=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _interface_details(raw: str) -> list[dict[str, str]]:
    try:
        records = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return [{"name": name, "addresses": "Unavailable"} for _index, name in socket.if_nameindex()]
    result = []
    for record in records:
        addresses = [item.get("local", "") for item in record.get("addr_info", [])
                     if item.get("local")]
        result.append({"name": record.get("ifname", "unknown"),
                       "addresses": ", ".join(addresses) or "No address"})
    return result


def _route_details(raw: str) -> list[str]:
    try:
        routes = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return ["Unavailable"]
    return [" ".join(str(route.get(key, "")) for key in ("dst", "gateway", "dev")).strip()
            for route in routes] or ["No routes reported"]


def _dns_configuration() -> str:
    try:
        values = [line.split()[1] for line in Path("/etc/resolv.conf").read_text().splitlines()
                  if line.strip().startswith("nameserver ")]
    except OSError:
        values = []
    return ", ".join(values) if values else "No nameservers configured"


def _proc_value(path: str, transform) -> str:
    try:
        return transform(Path(path).read_text())
    except (OSError, ValueError, IndexError):
        return "Unavailable"


def _memory_summary() -> str:
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, raw = line.split(":", 1)
            values[key] = int(raw.strip().split()[0])
    except (OSError, ValueError, IndexError):
        return "Unavailable"
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    if not total or available is None:
        return "Unavailable"
    used = total - available
    return f"{used // 1024} MiB used of {total // 1024} MiB"


def _disk_summary(path: str) -> str:
    try:
        stats = os.statvfs(path)
    except OSError:
        return "Unavailable"
    total = stats.f_blocks * stats.f_frsize
    free = stats.f_bavail * stats.f_frsize
    return f"{(total - free) // (1024 * 1024)} MiB used of {total // (1024 * 1024)} MiB"
