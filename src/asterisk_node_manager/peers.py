"""Validation and DNS refresh for administrator-managed peer mappings."""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from .database import database_write_lock, session_factory
from .models import PeerMapping

logger = logging.getLogger(__name__)


def normalize_peer_mapping(node_id: str, host: str, port: str | int | None = None):
    """Validate and normalize a Node ID, IP literal or hostname, and optional port."""
    node_id = str(node_id).strip()
    if not re.fullmatch(r"[0-9]{4,}", node_id):
        raise ValueError("Node ID must contain at least four digits")
    host = str(host).strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or any(character in host for character in "@/\\?#\r\n\t "):
        raise ValueError("Enter an IPv4 address, IPv6 address, or DNS hostname")
    try:
        address = ipaddress.ip_address(host)
        host = address.compressed
        resolved_address = host
    except ValueError:
        if ":" in host:
            raise ValueError("IPv6 addresses must be valid; do not include a port in the address field")
        try:
            hostname = host.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError as error:
            raise ValueError("DNS hostname is invalid") from error
        labels = hostname.split(".")
        if (not hostname or len(hostname) > 253 or any(
                not label or len(label) > 63
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in labels)):
            raise ValueError("DNS hostname is invalid")
        host, resolved_address = hostname, None

    normalized_port = None
    if port not in (None, ""):
        try:
            normalized_port = int(port)
        except (TypeError, ValueError) as error:
            raise ValueError("IAX port must be a number from 1 to 65535") from error
        if not 1 <= normalized_port <= 65535:
            raise ValueError("IAX port must be a number from 1 to 65535")
    return node_id, host, normalized_port, resolved_address


def resolve_hostname(hostname: str) -> str:
    """Return the first IPv4 or IPv6 address from the system resolver."""
    results = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    for _family, _socktype, _protocol, _canonical, sockaddr in results:
        try:
            return ipaddress.ip_address(sockaddr[0]).compressed
        except ValueError:
            continue
    raise OSError("DNS lookup returned no usable IPv4 or IPv6 address")


def format_peer_endpoint(host: str, port: int | None = None) -> str:
    """Format a peer endpoint, omitting the default IAX port when supplied."""
    if port in (None, 4569):
        return host
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return f"{host}:{port}"
    formatted_host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"{formatted_host}:{port}"


def refresh_dns_mappings_unlocked(database: str | Path) -> set[str]:
    """Refresh DNS mappings when the caller already holds the database write lock."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    changed: set[str] = set()
    with session_factory(database).begin() as session:
        mappings = session.scalars(select(PeerMapping).order_by(PeerMapping.node_id)).all()
        for mapping in mappings:
            if not mapping.is_dns:
                continue
            mapping.refresh_version += 1
            mapping.last_checked_at = now
            try:
                address = resolve_hostname(mapping.host)
            except (OSError, socket.gaierror) as error:
                message = str(error)[:1000] or error.__class__.__name__
                if mapping.last_error != message:
                    logger.warning("DNS refresh failed for peer Node ID %s (%s): %s",
                                   mapping.node_id, mapping.host, message)
                mapping.last_error = message
                continue
            mapping.last_error = None
            mapping.last_success_at = now
            if mapping.resolved_address != address:
                mapping.resolved_address = address
                changed.add(mapping.node_id)
    return changed


def refresh_dns_mappings(database: str | Path) -> set[str]:
    """Resolve DNS without the write lock, then apply results for unchanged hosts."""
    with session_factory(database)() as session:
        snapshot = [(mapping.node_id, mapping.host, mapping.refresh_version)
                    for mapping in session.scalars(select(PeerMapping).order_by(
                        PeerMapping.node_id)).all() if mapping.is_dns]

    results = []
    for node_id, host, refresh_version in snapshot:
        try:
            results.append((node_id, host, refresh_version, resolve_hostname(host), None))
        except (OSError, socket.gaierror) as error:
            message = str(error)[:1000] or error.__class__.__name__
            results.append((node_id, host, refresh_version, None, message))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    changed: set[str] = set()
    with database_write_lock(database):
        with session_factory(database).begin() as session:
            for node_id, host, refresh_version, address, error in results:
                mapping = session.get(PeerMapping, node_id)
                if (mapping is None or mapping.host != host or not mapping.is_dns
                        or mapping.refresh_version != refresh_version):
                    continue
                mapping.refresh_version += 1
                mapping.last_checked_at = now
                if error is not None:
                    if mapping.last_error != error:
                        logger.warning("DNS refresh failed for peer Node ID %s (%s): %s",
                                       node_id, host, error)
                    mapping.last_error = error
                    continue
                mapping.last_error = None
                mapping.last_success_at = now
                if mapping.resolved_address != address:
                    mapping.resolved_address = address
                    changed.add(node_id)
    return changed


def render_peer_entry(mapping: PeerMapping) -> str | None:
    """Render one [nodes] stanza entry, omitting unresolved DNS mappings."""
    address = mapping.resolved_address
    if not address:
        return None
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return None
    host = f"[{parsed.compressed}]" if parsed.version == 6 else parsed.compressed
    port = f":{mapping.port}" if mapping.port not in (None, 4569) else ""
    return f"{mapping.node_id} = radio@{host}{port}/{mapping.node_id},NONE"
