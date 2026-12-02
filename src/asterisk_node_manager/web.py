"""Flask management interface."""

from __future__ import annotations

import os
import re
import json
import difflib
import logging
import secrets
import socket
import tempfile
import threading
import time
import hashlib
import sqlite3
import signal
import queue
import io
import ipaddress
from collections import Counter
from urllib.parse import urlsplit
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, abort, flash, make_response, redirect, render_template, request, send_file, session, url_for
from flask import jsonify
from flask_bootstrap import Bootstrap5
from sqlalchemy import delete, func, select, update
from waitress import serve
from werkzeug.exceptions import HTTPException

from .blocklists import blocklist_state, queue_blocklist_reconciliation
from .config import Settings, load_settings
from .encryption import (configure_encryption_key, has_encryption_key,
                         require_encryption_key, validate_database_encryption)
from .database import (acquire_database_write_lock, database_exists, database_write_lock,
                       dispose_database_engine,
                       is_memory_database, release_database_write_lock, restore_sqlite_snapshot,
                       session_factory, sqlite_snapshot)
from .asterisk_config import SECRET_VALUE, is_asterisk_include, is_secret_key, parse_config
from .generate import (GENERATED_FILES, _expand_asterisk_templates, ami_apply_marker_section,
                       effective_iax_bind_port, http_registration_enabled, render_database)
from .models import (Change, ConfigValue, CustomLine, CustomValue, Network, Node, Setting,
                     ModuleDirective, PeerMapping, SimpleUSBSettings, USBRadioSettings)
from .structured_config import (parse_extension_rule, parse_module_directive,
                                save_structured_lines)
from .migrate import upgrade_database
from .demo import DEMO_USERNAME, initialize_demo
from .networks import (NETWORK_DEFAULTS, NETWORK_FIELD_DEFINITIONS, load_network_profiles,
                       network_fields, network_overrides, parse_network_profile)
from .peers import (normalize_peer_mapping, refresh_dns_mappings,
                    refresh_dns_mappings_unlocked)
from . import __version__
from .live_operations.base import AsteriskSocket, OperationError
from .live_operations.queries import QUERY_COMMANDS, query_demo_asterisk
from .live_operations.registry import operation_names
from .live_operations.tasks import LiveTaskQueue
from .configuration import (
    NODE_CONFIG_FIELDS,
    NODE_SETTING_DEFAULTS,
    apply_interface_config_values,
    apply_node_config_values,
    available_locales,
    interface_config_values,
    node_field_groups,
    node_config_values,
    node_fields_for_file,
    translate,
    validate_node_settings,
)
from .system_diagnostics import (LOG_UNITS, LOG_WINDOWS, connectivity_checks,
                                 read_service_log, system_overview)

logger = logging.getLogger(__name__)
PENDING_APPLY_KEY = "asterisk_apply_pending"
APPLY_GENERATION_KEY = "asterisk_apply_generation"
AMI_APPLY_PENDING_KEY = "ami_apply_pending"
AMI_APPLY_GENERATION_KEY = "ami_apply_generation"
APPLY_LEVEL_ORDER = {"reload": 1, "restart": 2}
AMI_PERMISSION_DETAILS = {
    "system": "System level actions and events, including general control and status.",
    "call": "Call state and call control actions.",
    "log": "Asterisk log messages.",
    "verbose": "Verbose console messages.",
    "command": "Allows the AMI Command action to run Asterisk CLI commands.",
    "agent": "Agent and queue member activity.",
    "user": "User defined events and related user class actions.",
    "config": "Configuration retrieval and updates.",
    "dtmf": "DTMF related actions and events.",
    "reporting": "Queries about current Asterisk system state.",
    "cdr": "Call detail record actions and events.",
    "dialplan": "Dialplan execution and related actions.",
    "originate": "Creating outbound channels and calls.",
    "agi": "AGI execution and related actions.",
    "cc": "Call completion actions and events.",
    "aoc": "Advice of Charge actions and events.",
    "test": "Test and diagnostic actions.",
    "message": "Out of call messaging actions and events.",
    "security": "Asterisk security events.",
    "all": "Grants every AMI authorization class.",
}
AMI_PERMISSIONS = tuple(AMI_PERMISSION_DETAILS)
PRIVATE_NETWORK_SETTING = "private_network_mode"
AMI_ACL_GENERATED_LINE = 10**6
AMI_ACL_GENERATED_MARKER = "; node-manager-managed-ami-source-acl"
AMI_DEFAULT_DENIES = ("deny = 0.0.0.0/0.0.0.0", "deny = ::/0")


def _ami_enabled(value: str) -> bool:
    return value.strip().casefold() in {"yes", "true", "1", "on"}


def _normalize_ami_permissions(value: str) -> set[str]:
    selected = {part.strip().casefold() for part in value.split(",") if part.strip()}
    if not selected or selected <= {"none", "<none>"}:
        return set()
    if "all" in selected:
        return set(AMI_PERMISSION_DETAILS) - {"all"}
    return selected


def _apply_usb_assignment_change(db, node: Node, values: dict[str, str], form,
                                inventory: dict | None) -> None:
    """Validate a selected physical radio and atomically move or swap it."""
    channel = values.get("rxchannel", "")
    driver = ("simpleusb" if channel.startswith("SimpleUSB/") else
              "usbradio" if channel.startswith("Radio/") else None)
    if driver is None:
        return
    prefix = "simpleusb_" if driver == "simpleusb" else "usbradio_"
    settings_attr = "simpleusb_settings" if driver == "simpleusb" else "usbradio_settings"
    desired_id = values.get(prefix + "devstr", "").strip()
    desired_serial = values.get(prefix + "serial", "").strip()
    if not desired_id and not desired_serial:
        return
    if (len(desired_id) > 200 or len(desired_serial) > 200 or
            any(char in desired_id + desired_serial for char in "\r\n\0")):
        abort(400, "The selected radio identity is invalid.")
    current_settings = getattr(node, settings_attr)
    current_prefix = "SimpleUSB/" if driver == "simpleusb" else "Radio/"
    same_assignment = bool(current_settings and
                           (current_settings.devstr or "").strip() == desired_id and
                           (current_settings.serial or "").strip() == desired_serial)
    if same_assignment and (node.rxchannel or "").startswith(current_prefix):
        return
    inventory_devices = inventory.get("devices", []) if inventory else []
    inventory_complete = bool(inventory and inventory.get("complete") is True)
    inventory_match = next((item for item in inventory_devices
                            if item.get("devstr") == desired_id and
                            (not item.get("serial") or item.get("serial") == desired_serial)), None)
    if inventory_match is None:
        abort(409, "The selected radio is not in a recent driver inventory. Refresh the device list and try again.")
    candidates = db.scalars(select(Node).where(Node.id != node.id)).all()
    active_candidates = []
    for other in candidates:
        other_settings = getattr(other, settings_attr)
        other_channel = other.rxchannel or ""
        if (other_settings and other_channel.startswith("SimpleUSB/" if driver == "simpleusb" else "Radio/")
                and (other_settings.serial or other_settings.devstr)):
            active_candidates.append((other, other_settings))
    inventory_serials = [item.get("serial", "") for item in inventory_devices
                         if isinstance(item.get("serial", ""), str)]
    use_serial = bool(inventory_complete and desired_serial and
                       inventory_serials.count(desired_serial) == 1)
    owners = [other for other, other_settings in active_candidates
              if ((desired_id and other_settings.devstr == desired_id) or
                  (use_serial and other_settings.serial == desired_serial))]
    if not owners:
        return
    if len(owners) > 1:
        abort(409, "This radio identity is already assigned more than once. Resolve the existing conflict first.")
    owner = owners[0]
    action = form.get("usb_assignment_action", "")
    try:
        confirmed_owner = int(form.get("usb_assignment_owner", ""))
    except (TypeError, ValueError):
        confirmed_owner = None
    if confirmed_owner != owner.node_number:
        abort(409, "The radio assignment changed while this form was open. Refresh the device list and confirm the new owner.")
    if action not in {"move", "swap"}:
        abort(409, f"This radio is assigned to Node {owner.node_number}. Choose Move or Swap to continue.")
    owner_settings = getattr(owner, settings_attr)
    old_id = current_settings.devstr if current_settings else ""
    old_serial = current_settings.serial if current_settings else ""
    has_active_same_driver_assignment = bool(
        current_settings and (node.rxchannel or "").startswith(current_prefix) and
        (old_id or old_serial)
    )
    if action == "swap" and not has_active_same_driver_assignment:
        abort(409, "Swap requires this node to have an active assignment for the same driver. Choose Move instead.")
    source_serial_is_unique = bool(
        inventory_complete and old_serial and inventory_serials.count(old_serial) == 1
    )
    if action == "swap" and (old_id or source_serial_is_unique) and any(
            other.id not in {node.id, owner.id} and
            (other.rxchannel or "").startswith(current_prefix) and
            getattr(other, settings_attr) and
            ((old_id and getattr(other, settings_attr).devstr == old_id) or
             (source_serial_is_unique and getattr(other, settings_attr).serial == old_serial))
            for other in candidates):
        abort(409, "This node's current device is already assigned elsewhere. Resolve that conflict before swapping.")
    if action == "move":
        owner_settings.devstr = ""
        owner_settings.serial = ""
    else:
        owner_settings.devstr = old_id or ""
        owner_settings.serial = old_serial or ""


def _usb_assignment_conflicts(db, node: Node, driver: str) -> list[int]:
    settings_attr = "simpleusb_settings" if driver == "simpleusb" else "usbradio_settings"
    prefix = "SimpleUSB/" if driver == "simpleusb" else "Radio/"
    own = getattr(node, settings_attr)
    if own is None or not (own.devstr or own.serial) or not (node.rxchannel or "").startswith(prefix):
        return []
    active = []
    for other in db.scalars(select(Node)).all():
        if (other.id == node.id or not (other.rxchannel or "").startswith(prefix)):
            continue
        settings = getattr(other, settings_attr)
        if settings and (settings.devstr or settings.serial):
            active.append((other, settings))
    return [other.node_number for other, settings in active
            if own.devstr and settings.devstr == own.devstr]


def _active_usb_assignments(db, driver: str) -> list[dict[str, str | int]]:
    settings_attr = "simpleusb_settings" if driver == "simpleusb" else "usbradio_settings"
    prefix = "SimpleUSB/" if driver == "simpleusb" else "Radio/"
    assignments = []
    for node in db.scalars(select(Node)).all():
        settings = getattr(node, settings_attr)
        if settings and (node.rxchannel or "").startswith(prefix) and (settings.devstr or settings.serial):
            assignments.append({"node_number": node.node_number, "devstr": settings.devstr or "",
                                "serial": settings.serial or ""})
    return assignments


def _module_lock_reason(db, module: str, settings: Settings) -> str | None:
    nodes = db.scalars(select(Node)).all()
    stored_settings = {row.key: row.value for row in db.scalars(select(Setting))}
    advanced_networks = (settings.network_profiles_enabled
                         and stored_settings.get("advanced_node_networks", "false").lower() == "true")
    default_key = (stored_settings.get("default_network_key") or settings.default_network
                   if advanced_networks else settings.default_network)
    default_network = db.scalar(select(Network).where(Network.stable_key == default_key))
    private_network_mode = stored_settings.get(PRIVATE_NETWORK_SETTING, "false").lower() == "true"
    effective_profiles = {}
    for node in nodes:
        network = node.network if advanced_networks and node.network else default_network
        if network is not None and not private_network_mode:
            effective_profiles[node.node_number] = network_fields(network)
    fallback_profiles = ([network_fields(default_network)]
                         if not nodes and default_network and not private_network_mode else [])
    preserved_registration_lines = [
        line.content for line in db.scalars(select(CustomLine).where(
            CustomLine.file_name.in_(("iax.conf", "rpt_http_registrations.conf")),
            CustomLine.is_deleted.is_(False),
        )) if re.match(r"^\s*register\s*(?:=>|=)", line.content, re.IGNORECASE)
    ]
    http_registration_required = (not private_network_mode and http_registration_enabled(
        effective_profiles, fallback_profiles=fallback_profiles,
        registration_lines=preserved_registration_lines,
    ))
    node_defaults = _stored_defaults(db, "rpt.conf")
    channels = [node_config_values(node, node_defaults)["rxchannel"] for node in nodes]
    peers_exist = db.scalar(select(PeerMapping.node_id).limit(1)) is not None
    requirements = {
        "app_rpt.so": (bool(nodes), "Configured Nodes use the app_rpt repeater service. Remove all Nodes to disable it."),
        "bridge_softmix.so": (bool(nodes), "The app_rpt repeater service uses the softmix bridge. Remove all Nodes to disable it."),
        "chan_bridge_media.so": (bool(nodes), "The app_rpt repeater service uses the bridge media channel. Remove all Nodes to disable it."),
        "chan_iax2.so": (bool(nodes or peers_exist), "Configured Nodes or Peer Mappings use IAX. Remove those configurations to disable it."),
        "res_curl.so": (http_registration_required, "An enabled HTTP registration uses this module. Disable HTTP registration or remove the preserved HTTP registration line to disable it."),
        "res_rpt_http_registrations.so": (http_registration_required, "An enabled HTTP registration uses this module. Disable HTTP registration or remove the preserved HTTP registration line to disable it."),
        "chan_simpleusb.so": (any(channel.startswith("SimpleUSB/") for channel in channels), "A configured Node uses the SimpleUSB interface. Change that Node's interface to disable it."),
        "chan_usbradio.so": (any(channel.startswith("Radio/") for channel in channels), "A configured Node uses the USBRadio interface. Change that Node's interface to disable it."),
        "chan_voter.so": (any(channel.startswith("Voter/") for channel in channels), "A configured Node uses the Voter interface. Change that Node's interface to disable it."),
        "chan_usrp.so": (any(channel.startswith("USRP/") for channel in channels), "A configured Node uses the USRP interface. Change that Node's interface to disable it."),
        "res_usbradio.so": (any(channel.startswith(("SimpleUSB/", "Radio/")) for channel in channels), "A configured Node uses a USB radio interface. Change those Nodes' interfaces to disable it."),
    }
    active, reason = requirements.get(module, (False, ""))
    return reason if active else None


def _pending_apply_state(database) -> dict | None:
    with session_factory(database)() as db:
        row = db.get(Setting, PENDING_APPLY_KEY)
        if row is None:
            return None
        try:
            state = json.loads(row.value)
        except (TypeError, json.JSONDecodeError):
            return None
    if state.get("level") not in APPLY_LEVEL_ORDER:
        return None
    return state


def _mark_pending_apply(database, level: str) -> dict:
    if level not in APPLY_LEVEL_ORDER:
        raise ValueError("Unknown configuration apply level")
    with session_factory(database).begin() as db:
        row = db.get(Setting, PENDING_APPLY_KEY)
        try:
            current = json.loads(row.value) if row else {}
        except (TypeError, json.JSONDecodeError):
            current = {}
        generation_row = db.get(Setting, APPLY_GENERATION_KEY)
        try:
            generation = max(int(generation_row.value) if generation_row else 0,
                            int(current.get("generation", 0))) + 1
        except (TypeError, ValueError):
            generation = int(current.get("generation", 0)) + 1
        if generation_row is None:
            db.add(Setting(key=APPLY_GENERATION_KEY, value=str(generation)))
        else:
            generation_row.value = str(generation)
        strongest = level
        if current.get("level") in APPLY_LEVEL_ORDER and APPLY_LEVEL_ORDER[current["level"]] > APPLY_LEVEL_ORDER[level]:
            strongest = current["level"]
        state = {"generation": generation, "level": strongest, "restart_waiting": False}
        if row is None:
            db.add(Setting(key=PENDING_APPLY_KEY, value=json.dumps(state)))
        else:
            row.value = json.dumps(state)
    return state


def _acknowledge_pending_apply(database, operation: str, generation: int | None) -> None:
    if generation is None:
        return
    with session_factory(database).begin() as db:
        row = db.get(Setting, PENDING_APPLY_KEY)
        if row is None:
            return
        try:
            state = json.loads(row.value)
        except (TypeError, json.JSONDecodeError):
            return
        if state.get("generation", 0) != generation:
            return
        if operation in {"reload_config", "reload_manager"} and state.get("level") == "restart":
            return
        db.execute(delete(Setting).where(Setting.key == PENDING_APPLY_KEY,
                                         Setting.value == row.value))


def _mark_ami_apply_pending(db) -> None:
    row = db.get(Setting, AMI_APPLY_PENDING_KEY)
    try:
        current = json.loads(row.value) if row else {}
        current_generation = int(current.get("generation", 0)) if isinstance(current, dict) else 1
    except (TypeError, ValueError, json.JSONDecodeError):
        current_generation = 0
    generation_row = db.get(Setting, AMI_APPLY_GENERATION_KEY)
    try:
        generation = max(int(generation_row.value) if generation_row else 0,
                         current_generation) + 1
    except (TypeError, ValueError):
        generation = current_generation + 1
    if generation_row is None:
        db.add(Setting(key=AMI_APPLY_GENERATION_KEY, value=str(generation)))
    else:
        generation_row.value = str(generation)
    state = json.dumps({"generation": generation})
    if row is None:
        db.add(Setting(key=AMI_APPLY_PENDING_KEY, value=state))
    else:
        row.value = state


def _acknowledge_ami_apply(database, generation: int | None) -> None:
    if generation is None:
        return
    with session_factory(database).begin() as db:
        row = db.get(Setting, AMI_APPLY_PENDING_KEY)
        if row is None:
            return
        try:
            state = json.loads(row.value)
            current_generation = int(state.get("generation", 0)) if isinstance(state, dict) else 1
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if current_generation == generation:
            db.execute(delete(Setting).where(Setting.key == AMI_APPLY_PENDING_KEY,
                                             Setting.value == row.value))


def _ami_runtime_matches(database, asterisk_socket: Path, generation: int | None) -> bool:
    """Confirm the captured AMI generation is reflected by Asterisk readback."""
    if generation is None:
        return False
    with session_factory(database)() as db:
        pending = db.get(Setting, AMI_APPLY_PENDING_KEY)
        try:
            current_generation = int(json.loads(pending.value).get("generation", 0)) if pending else 0
        except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
            return False
        if current_generation != generation:
            return False
        accounts = _ami_accounts(db)
        # _ami_accounts uses the same inheritance expansion as the generator,
        # so these are the concrete sections that manager.conf will contain.
        expected_users = {str(account["username"]).lower() for account in accounts}
        expected_users.add(ami_apply_marker_section(
            generation, _expanded_manager_sections(db)).lower())
        general = _manager_values(db).get("general", {})
        expected_enabled = _ami_enabled(general.get("enabled", "yes"))
        expected_address = general.get("bindaddr", "127.0.0.1").strip()
        expected_port = general.get("port", "5038").strip()

    try:
        cli = AsteriskSocket(asterisk_socket)
        settings_output = cli.run("manager show settings")
        users_output = cli.run("manager show users")
    except OperationError:
        return False

    setting_values = {}
    for line in settings_output.splitlines():
        name, separator, value = line.partition(":")
        if separator:
            setting_values[name.strip().casefold()] = value.strip()
    enabled_value = setting_values.get("manager (ami)", "").casefold()
    bind_address = setting_values.get("tcp bindaddress".casefold())
    if enabled_value not in {"yes", "no"} or bind_address is None:
        return False
    if (enabled_value == "yes") != expected_enabled:
        return False
    if expected_enabled:
        expected_bind = (f"[{expected_address}]:{expected_port}" if ":" in expected_address
                         else f"{expected_address}:{expected_port}")
        if bind_address != expected_bind:
            return False
        # Asterisk can retain the requested bind address in manager settings
        # after the TCP listener failed to start. Require a real local TCP
        # connection and AMI greeting before treating the listener as applied.
        listener_host = expected_address
        if listener_host in {"0.0.0.0", "*"}:
            listener_host = "127.0.0.1"
        elif listener_host in {"::", "::0"}:
            listener_host = "::1"
        try:
            family = socket.AF_INET6 if ":" in listener_host else socket.AF_INET
            with socket.socket(family, socket.SOCK_STREAM) as listener:
                listener.settimeout(1.0)
                listener.connect((listener_host, int(expected_port)))
                greeting = listener.recv(1024)
            if b"Asterisk Call Manager" not in greeting:
                return False
        except (OSError, ValueError):
            return False

    if "There are no manager users." in users_output:
        actual_users = set()
    else:
        user_lines = users_output.splitlines()
        header_index = next((index for index, line in enumerate(user_lines)
                             if line.strip().casefold() == "username"), None)
        footer_index = next((index for index, line in enumerate(user_lines)
                             if line.strip().casefold().endswith(" manager users configured.")), None)
        if (header_index is None or footer_index is None or header_index + 2 >= footer_index
                or not user_lines[header_index + 1].strip()
                or set(user_lines[header_index + 1].strip()) != {"-"}
                or not user_lines[footer_index - 1].strip()
                or set(user_lines[footer_index - 1].strip()) != {"-"}):
            return False
        footer_count, separator, footer_label = user_lines[footer_index].strip().partition(" ")
        if (not separator or not footer_count.isdecimal()
                or footer_label.casefold() != "manager users configured."):
            return False
        actual_users = {line.strip().lower() for line in user_lines[header_index + 2:footer_index - 1]
                        if line.strip()}
        if int(footer_count) != len(actual_users):
            return False
    if actual_users != expected_users:
        return False

    # The generated, deny-all marker carries this database generation into
    # manager.conf. Seeing it proves Asterisk read the saved revision even
    # when an account keeps the same username after a secret or ACL edit.
    for account in accounts:
        username = str(account["username"])
        try:
            user_output = cli.run(f"manager show user {username}")
        except OperationError:
            return False
        user_values = {}
        for line in user_output.splitlines():
            name, separator, value = line.partition(":")
            if separator:
                user_values[name.strip().casefold()] = value.strip()
        read_permissions = user_values.get("read perm")
        write_permissions = user_values.get("write perm")
        secret = user_values.get("secret")
        if read_permissions is None or write_permissions is None or secret is None:
            return False
        if _normalize_ami_permissions(read_permissions) != account["read_permissions"]:
            return False
        if _normalize_ami_permissions(write_permissions) != account["write_permissions"]:
            return False
        if bool(account["has_secret"]) != (secret.strip().lower() == "<set>"):
            return False
    return True


def _apply_blocklist_change(database, asterisk_socket: Path, demo_mode: bool,
                            node_number: int, remote_node_id: str, action: str) -> str | None:
    """Apply a persisted desired blocklist mutation and clear its outbox marker."""
    if action not in {"put", "delete"}:
        raise ValueError("Unknown blocklist action")
    try:
        if not demo_mode:
            command = (f"database put denylist {node_number}/{remote_node_id} blocked"
                       if action == "put" else
                       f"database del denylist {node_number}/{remote_node_id}")
            cli = AsteriskSocket(asterisk_socket)
            cli.run(command)
            readback = cli.run(f"database get denylist {node_number}/{remote_node_id}") or ""
            if action == "put":
                if re.search(r"^\s*Value:\s*blocked\s*$", readback,
                             re.MULTILINE | re.IGNORECASE) is None:
                    return "Asterisk did not confirm the blocklist value."
            elif re.search(r"database entry not found|no such entry", readback,
                           re.IGNORECASE) is None:
                return "Asterisk did not confirm that the blocklist entry was removed."
    except OperationError as exc:
        return str(exc)
    key = f"denylist_pending:{node_number}:{remote_node_id}"
    expected = json.dumps({"action": action}, sort_keys=True)
    with session_factory(database).begin() as db:
        row = db.get(Setting, key)
        if row is not None and row.value == expected:
            db.delete(row)
    return None


def _node_blocklist_ids(db, node_number: int) -> set[str]:
    ids: set[str] = set()
    desired = db.get(Setting, f"denylist:{node_number}")
    try:
        entries = json.loads(desired.value) if desired else {}
    except (TypeError, json.JSONDecodeError):
        entries = {}
    if isinstance(entries, dict):
        ids.update(key for key in entries if isinstance(key, str) and key.isdecimal())
    for row in db.scalars(select(Setting).where(
            Setting.key.like(f"denylist_pending:{node_number}:%"))):
        remote_node_id = row.key.rsplit(":", 1)[-1]
        if remote_node_id.isdecimal():
            ids.add(remote_node_id)
    return ids


def _queue_node_blocklist_cleanup(db, node_number: int) -> set[str]:
    """Remove desired blocklist entries and persist retries for each live deny."""
    remote_node_ids = _node_blocklist_ids(db, node_number)
    desired = db.get(Setting, f"denylist:{node_number}")
    if desired is not None:
        db.delete(desired)
    for remote_node_id in remote_node_ids:
        pending_key = f"denylist_pending:{node_number}:{remote_node_id}"
        pending = db.get(Setting, pending_key)
        pending_value = json.dumps({"action": "delete"}, sort_keys=True)
        if pending is None:
            db.add(Setting(key=pending_key, value=pending_value))
        else:
            pending.value = pending_value
    return remote_node_ids


def _apply_node_blocklist_cleanup(settings, node_number: int,
                                  remote_node_ids: set[str]) -> list[tuple[str, str]]:
    errors = []
    for remote_node_id in remote_node_ids:
        error = _apply_blocklist_change(
            settings.database, settings.asterisk_socket, settings.demo_mode,
            node_number, remote_node_id, "delete")
        if error:
            errors.append((remote_node_id, error))
    return errors


def _has_pending_blocklist_cleanup(db, node_number: int) -> bool:
    return db.scalar(select(Setting.key).where(
        Setting.key.like(f"denylist_pending:{node_number}:%"),
        Setting.value == json.dumps({"action": "delete"}, sort_keys=True)).limit(1)) is not None


def _set_restart_waiting(database, generation: int, waiting: bool) -> None:
    with session_factory(database).begin() as db:
        row = db.get(Setting, PENDING_APPLY_KEY)
        if row is None:
            return
        try:
            state = json.loads(row.value)
        except (TypeError, json.JSONDecodeError):
            return
        if state.get("generation") == generation:
            state["restart_waiting"] = waiting
            result = db.execute(update(Setting).where(
                Setting.key == PENDING_APPLY_KEY, Setting.value == row.value
            ).values(value=json.dumps(state)))
            if result.rowcount != 1:
                return


def _manager_values(db) -> dict[str, dict[str, str]]:
    """Return effective manager.conf values by section."""
    values: dict[str, dict[str, str]] = {}
    for row in db.scalars(select(ConfigValue).where(ConfigValue.file_name == "manager.conf")):
        values.setdefault(row.section, {})[row.key.lower()] = row.value
    for row in db.scalars(select(CustomValue).where(CustomValue.file_name == "manager.conf")):
        values.setdefault(row.section, {})[row.key.lower()] = row.value
    return values


def _manager_config_rows(db) -> tuple[list, list]:
    merged = {}
    for row in db.scalars(select(ConfigValue).where(ConfigValue.file_name == "manager.conf")):
        merged[(row.section, row.key)] = row
    for row in db.scalars(select(CustomValue).where(CustomValue.file_name == "manager.conf")):
        merged[(row.section, row.key)] = row
    values = [SimpleNamespace(file_name="manager.conf", section=section, key=key,
                              value=row.value, secret=getattr(row, "secret", False))
              for (section, key), row in merged.items()]
    custom_rows = list(db.scalars(select(CustomLine).where(
        CustomLine.file_name == "manager.conf", CustomLine.is_deleted.is_(False))))
    custom = [SimpleNamespace(section=row.section, content=row.content,
                              line_number=row.line_number) for row in custom_rows]
    return values, custom


def _expanded_manager_sections(db) -> set[str]:
    values, custom = _manager_config_rows(db)
    values, custom = _expand_asterisk_templates(values, custom)
    return {row.section for row in [*values, *custom] if row.section}


def _ami_account_source_sections(sections: set[str]) -> dict[str, set[str]]:
    templates = {section[:-3] for section in sections if section.endswith("(!)")}
    consumed_templates = {
        match.group(2) for section in sections
        if (match := re.fullmatch(r"(.+)\(([^()]*)\)", section))
        and match.group(2) in templates
    }
    sources: dict[str, set[str]] = {}
    for section in sections:
        if section.endswith("(!)") and section[:-3] in consumed_templates:
            continue
        concrete = re.sub(r"\([^()]*\)$", "", section)
        sources.setdefault(concrete, set()).add(section)
    return sources


def _ami_accounts(db) -> list[dict[str, object]]:
    values, custom = _manager_config_rows(db)
    raw_sections = {row.section for row in [*values, *custom] if row.section}
    source_sections = _ami_account_source_sections(raw_sections)
    values, custom = _expand_asterisk_templates(values, custom)
    permits_by_section: dict[str, list[str]] = {}
    for line in custom:
        content = line.content.strip()
        if content[:6].lower() == "permit":
            value = content[6:].lstrip()
            if value.startswith("=>") or value.startswith("="):
                permits_by_section.setdefault(line.section, []).append(
                    value[2:].strip() if value.startswith("=>") else value[1:].strip())
    accounts = []
    sections: dict[str, dict[str, str]] = {}
    for row in values:
        sections.setdefault(row.section, {})[row.key.lower()] = row.value
    for username, values in sorted(sections.items(), key=lambda item: item[0].lower()):
        if username.lower() == "general" or not any(
                key in values for key in ("secret", "read", "write", "permit")):
            continue
        permits = permits_by_section.get(username, [])
        if not permits and values.get("permit"):
            permits = [values["permit"]]
        account_sources = source_sections.get(username, {username})
        source_section = username if username in account_sources else sorted(account_sources)[0]
        accounts.append({
            "username": username,
            "source_section": source_section,
            "source_sections": account_sources,
            "read": values.get("read", ""),
            "write": values.get("write", ""),
            "permit": "\n".join(permits),
            "permits": permits,
            "has_secret": bool(values.get("secret")),
            "read_permissions": _normalize_ami_permissions(values.get("read", "")),
            "write_permissions": _normalize_ami_permissions(values.get("write", "")),
        })
    return accounts


def _valid_ami_username(username: str) -> bool:
    return (bool(re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", username))
            and username.lower() != "general"
            and not username.lower().startswith("__node_manager_apply_"))


def _valid_source_network(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    try:
        network = ipaddress.ip_network(value, strict=False)
        if network.prefixlen == 0:
            return None
        return str(network)
    except ValueError:
        return None


def _set_manager_value(db, section: str, key: str, value: str) -> None:
    row = db.scalar(select(CustomValue).where(
        CustomValue.file_name == "manager.conf", CustomValue.section == section,
        CustomValue.key == key))
    if row is None:
        db.add(CustomValue(file_name="manager.conf", section=section, key=key,
                           value=value, secret=is_secret_key(key)))
    else:
        row.value = value
        row.secret = is_secret_key(key)


def _replace_ami_source_acl(db, username: str, source_networks: list[str]) -> None:
    """Replace an account's editor-managed source ACL with default-deny rules."""
    db.execute(delete(CustomValue).where(
        CustomValue.file_name == "manager.conf", CustomValue.section == username,
        CustomValue.key == "permit"))
    db.execute(delete(ConfigValue).where(
        ConfigValue.file_name == "manager.conf", ConfigValue.section == username,
        ConfigValue.key == "permit"))
    lines = db.scalars(select(CustomLine).where(
        CustomLine.file_name == "manager.conf", CustomLine.section == username,
        CustomLine.is_default.is_(False))).all()
    ordered_lines = sorted(lines, key=lambda line: (line.line_number, line.id))
    legacy_generated_ids = set()
    for index in range(len(ordered_lines) - 2):
        pair = [line.content.split(";", 1)[0].strip().lower()
                for line in ordered_lines[index:index + 2]]
        if (pair == list(AMI_DEFAULT_DENIES)
                and any(re.match(r"^permit\s*(?:=>|=)", line.content.strip(), re.IGNORECASE)
                        for line in ordered_lines[index + 2:])):
            legacy_generated_ids.update(line.id for line in ordered_lines[index:index + 2])
    for line in lines:
        content = line.content.strip()
        if (content[:6].lower() == "permit"
                and content[6:].lstrip().startswith(("=>", "="))):
            db.delete(line)
        elif (line.line_number >= AMI_ACL_GENERATED_LINE
              and content.lower() in AMI_DEFAULT_DENIES) or AMI_ACL_GENERATED_MARKER in content \
                or line.id in legacy_generated_ids:
            db.delete(line)
    if source_networks:
        existing = db.scalars(select(CustomLine.line_number).where(
            CustomLine.file_name == "manager.conf", CustomLine.section == username)).all()
        line_number = max(AMI_ACL_GENERATED_LINE, max(existing, default=0) + 1)
        for index, content in enumerate((*(f"{deny} {AMI_ACL_GENERATED_MARKER}"
                                           for deny in AMI_DEFAULT_DENIES),
                                         *(f"permit = {network}" for network in source_networks))):
            db.add(CustomLine(file_name="manager.conf", section=username,
                              line_number=line_number + index, content=content,
                              is_default=False))


def _regenerate_ami_or_503(settings: Settings) -> None:
    try:
        _request_generation(settings)
    except OSError as exc:
        abort(503, f"AMI configuration change was rolled back because file generation failed: {exc}.")


def _remove_manager_account(db, source_sections: set[str]) -> None:
    if not source_sections:
        return
    db.execute(delete(CustomValue).where(
        CustomValue.file_name == "manager.conf", CustomValue.section.in_(source_sections)))
    db.execute(delete(ConfigValue).where(
        ConfigValue.file_name == "manager.conf", ConfigValue.section.in_(source_sections)))
    db.execute(delete(CustomLine).where(
        CustomLine.file_name == "manager.conf", CustomLine.section.in_(source_sections)))


def _asterisk_available(asterisk_socket: Path) -> bool:
    try:
        AsteriskSocket(asterisk_socket).run("core show uptime")
        return True
    except (OSError, OperationError):
        return False


def _asterisk_uptime_seconds(settings: Settings) -> int | None:
    if settings.demo_mode:
        return 1
    try:
        output = AsteriskSocket(settings.asterisk_socket).run("core show uptime")
    except (OSError, OperationError):
        return None
    match = re.search(r"System uptime:\s*([^\r\n]+)", output, re.IGNORECASE)
    if not match:
        return None
    units = {"year": 365 * 86400, "week": 7 * 86400, "day": 86400,
             "hour": 3600, "minute": 60, "second": 1}
    total = 0
    for part in match.group(1).split(","):
        fields = part.strip().split()
        if len(fields) != 2 or not fields[0].isdecimal():
            return None
        unit = fields[1].lower().rstrip("s")
        if unit not in units:
            return None
        total += int(fields[0]) * units[unit]
    return total


def _restart_observed(baseline: int | None, uptime: int | None) -> bool:
    """Require a measured uptime reset; disconnect or a missing baseline is inconclusive."""
    return (isinstance(baseline, int) and not isinstance(baseline, bool)
            and uptime is not None and uptime < baseline)


def _handle_shutdown(signum, _frame):
    logger.info("Received signal %s; stopping web service", signum)
    # Waitress catches SystemExit in its server loop and shuts down its worker
    # dispatcher before returning from serve().
    raise SystemExit(0)


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or load_settings()
    if settings.encryption_key:
        require_encryption_key(settings.encryption_key)
    elif settings.demo_mode and not has_encryption_key():
        from cryptography.fernet import Fernet
        configure_encryption_key(Fernet.generate_key())
    else:
        require_encryption_key()
    if settings.demo_mode:
        if not is_memory_database(settings.database):
            raise ValueError("Demo mode requires an in-memory database")
        initialize_demo(settings.database)
    if database_exists(settings.database):
        validate_database_encryption(settings.database)
        with database_write_lock(settings.database):
            loaded_profiles = load_network_profiles(
                settings.network_profiles_directory, settings.database)
        if loaded_profiles:
            logger.info("Loaded %d network profile files from %s", loaded_profiles,
                        settings.network_profiles_directory)
    if settings.demo_mode:
        _request_generation(settings)
    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
    app.config["BOOTSTRAP_SERVE_LOCAL"] = True
    Bootstrap5(app)
    app.secret_key = _read_secret(settings.secret_key_file, demo_mode=settings.demo_mode)
    app.config["MAX_CONTENT_LENGTH"] = 104_857_600
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    def request_locale() -> str:
        return request.accept_languages.best_match(available_locales()) or "en"

    app.jinja_env.globals["_"] = lambda key: translate(request_locale(), key)
    sessions = session_factory(settings.database)
    write_lock = threading.RLock()
    def validate_live_task_binding(task):
        if task.node_number is None:
            return
        with sessions() as db:
            node = db.scalar(select(Node).where(Node.node_number == task.node_number))
            if node is None:
                raise OperationError(
                    f"Node {task.node_number} was removed while the operation was queued; no CLI command was sent."
                )
            channel = node_config_values(node, _stored_defaults(db, "rpt.conf"))["rxchannel"]
        prefix = "SimpleUSB/" if task.driver == "simpleusb" else "Radio/"
        if channel != f"{prefix}{task.device}":
            raise OperationError(
                f"Node {task.node_number}'s configured {task.driver} device changed while the operation "
                "was queued; no CLI command was sent. Submit the operation again."
            )

    def demo_saved_tuning(driver: str, device: str) -> dict[str, int] | None:
        if not settings.demo_mode or not str(device).isdecimal():
            return None
        with sessions() as db:
            node = db.scalar(select(Node).where(Node.node_number == int(device)))
            if node is None:
                return None
            prefix = "SimpleUSB/" if driver == "simpleusb" else "Radio/"
            if not (node.rxchannel or "").startswith(prefix):
                return None
            interface = node.simpleusb_settings if driver == "simpleusb" else node.usbradio_settings
            if interface is None:
                return None
            filename = "simpleusb.conf" if driver == "simpleusb" else "usbradio.conf"
            effective = interface_config_values(interface, filename, _stored_defaults(db, filename))
            if driver == "simpleusb":
                fields = {"rxmixerset": "rx", "txmixaset": "txa", "txmixbset": "txb"}
            else:
                fields = {"rxmixerset": "rxlevel", "rxsquelchadj": "rxsquelch",
                          "txctcssadj": "txtone"}
            saved = {}
            for field, live_key in fields.items():
                value = effective.get(field)
                if value is not None:
                    try:
                        saved[live_key] = int(value)
                    except (TypeError, ValueError):
                        continue
            if driver == "usbradio":
                output_a, output_b = effective.get("txmixa", ""), effective.get("txmixb", "")
                for live_key, target in (("txvoice", "voice"), ("auxvoice", "auxvoice")):
                    match_a = output_a == target or (output_a == "composite" and target == "voice")
                    match_b = output_b == target or (output_b == "composite" and target == "voice")
                    if match_a == match_b:
                        continue
                    field = "txmixaset" if match_a else "txmixbset"
                    try:
                        saved[live_key] = int(effective[field])
                    except (KeyError, TypeError, ValueError):
                        pass
            return saved

    def demo_configured_devices(driver: str) -> list[str]:
        if not settings.demo_mode:
            return []
        prefix = "SimpleUSB/" if driver == "simpleusb" else "Radio/"
        with sessions() as db:
            return [str(number) for number in db.scalars(
                select(Node.node_number).where(Node.rxchannel.like(f"{prefix}%")))]

    live_tasks = LiveTaskQueue(
        settings.asterisk_socket, demo_mode=settings.demo_mode,
        binding_validator=validate_live_task_binding,
        demo_saved_values=demo_saved_tuning if settings.demo_mode else None,
        demo_configured_devices=demo_configured_devices if settings.demo_mode else None,
    )
    def complete_live_task(task, status: str) -> None:
        if task.driver == "asterisk" and task.operation in {"reload_config", "reload_manager"} and status == "succeeded":
            if task.operation == "reload_config":
                _acknowledge_pending_apply(settings.database, task.operation, task.apply_generation)
            if settings.demo_mode or _ami_runtime_matches(
                    settings.database, settings.asterisk_socket, task.ami_apply_generation):
                _acknowledge_ami_apply(settings.database, task.ami_apply_generation)

    live_tasks.completion_callback = complete_live_task
    inventory_snapshots: dict[str, dict] = {}
    inventory_task_tokens: dict[str, str | None] = {}
    inventory_lock = threading.Lock()
    restart_watchers: set[str] = set()
    restart_watchers_lock = threading.Lock()

    def watch_restart_task(task: dict, actor: str | None = None) -> None:
        task_id = task.get("task_id")
        generation = task.get("apply_generation")
        ami_generation = task.get("ami_apply_generation")
        if not task_id or (generation is None and ami_generation is None) or settings.demo_mode:
            if settings.demo_mode:
                _acknowledge_pending_apply(settings.database, task.get("operation", "restart"), generation)
                _acknowledge_ami_apply(settings.database, ami_generation)
            return
        with restart_watchers_lock:
            if task_id in restart_watchers:
                return
            restart_watchers.add(task_id)
        _set_restart_waiting(settings.database, generation, True)

        def monitor():
            baseline = task.get("baseline_uptime")
            try:
                for _attempt in range(3600):
                    current = live_tasks.get(task_id, actor or "")
                    if current is None:
                        return
                    if current.get("status") in {"queued", "running"}:
                        time.sleep(1)
                        continue
                    if current.get("status") not in {"succeeded", "outcome_unknown"}:
                        _set_restart_waiting(settings.database, generation, False)
                        return
                    uptime = _asterisk_uptime_seconds(settings)
                    if _restart_observed(baseline, uptime):
                        _acknowledge_pending_apply(settings.database, "restart", generation)
                        if _ami_runtime_matches(settings.database, settings.asterisk_socket,
                                                ami_generation):
                            _acknowledge_ami_apply(settings.database, ami_generation)
                        return
                    time.sleep(1)
                logger.warning("Asterisk restart did not reconnect within one hour; pending state remains.")
            finally:
                with restart_watchers_lock:
                    restart_watchers.discard(task_id)

        threading.Thread(target=monitor, name="asterisk-restart-monitor", daemon=True).start()

    def usb_inventory_snapshot(form, driver: str, actor: str):
        token = form.get("usb_inventory_token", "")
        with inventory_lock:
            snapshot = inventory_snapshots.get(token)
            if (not snapshot or snapshot["actor"] != actor or snapshot["driver"] != driver or
                    time.monotonic() - snapshot["created"] > 120):
                inventory_snapshots.pop(token, None)
                return None
            return {"devices": snapshot["devices"], "complete": snapshot["complete"]}

    def issue_usb_inventory_token(task: dict, actor: str, completed_at: float | None) -> str:
        with inventory_lock:
            cutoff = time.monotonic() - 120
            expired = [key for key, snapshot in inventory_snapshots.items()
                       if snapshot["created"] < cutoff]
            for key in expired:
                inventory_snapshots.pop(key, None)
                for task_id, token_value in inventory_task_tokens.items():
                    if token_value == key:
                        inventory_task_tokens[task_id] = None
            task_id = task["task_id"]
            if task_id in inventory_task_tokens:
                token_value = inventory_task_tokens[task_id]
                snapshot = inventory_snapshots.get(token_value or "")
                if snapshot and snapshot["actor"] == actor and snapshot["driver"] == task["driver"]:
                    return token_value or ""
                inventory_task_tokens[task_id] = None
                return ""
            if completed_at is None or time.monotonic() - completed_at > 120:
                inventory_task_tokens[task_id] = None
                while len(inventory_task_tokens) > 500:
                    inventory_task_tokens.pop(next(iter(inventory_task_tokens)))
                return ""
            token = secrets.token_urlsafe(24)
            inventory_task_tokens[task_id] = token
            inventory_snapshots[token] = {
                "actor": actor,
                "driver": task["driver"],
                "devices": task.get("result", {}).get("devices", []),
                "complete": task.get("result", {}).get("complete") is True,
                "created": completed_at,
            }
            while len(inventory_task_tokens) > 500:
                inventory_task_tokens.pop(next(iter(inventory_task_tokens)))
            return token

    @app.before_request
    def protect_mutations_and_serialize_writes():
        is_mutation = request.method in {"POST", "PUT", "PATCH", "DELETE"}
        is_live_task_request = request.path == "/api/live-operations"
        if is_mutation:
            origin = request.headers.get("Origin")
            referer = request.headers.get("Referer")
            source = origin or referer
            if not source and not app.testing:
                abort(400, "A same-origin request is required")
            if source:
                parsed = urlsplit(source)
                if parsed.netloc != request.host or parsed.scheme != request.scheme:
                    abort(400, "Cross-origin requests are not allowed")
        if (is_mutation and not is_live_task_request) or is_memory_database(settings.database):
            write_lock.acquire()
            request.environ["node_manager_write_lock"] = True
            if is_mutation and not is_live_task_request and current_user() in writers():
                request.environ["node_manager_database_lock"] = acquire_database_write_lock(
                    settings.database)
            if is_mutation and not is_live_task_request and current_user() in writers():
                existed = is_memory_database(settings.database) or Path(settings.database).is_file()
                request.environ["node_manager_prewrite_database"] = (
                    _sqlite_snapshot(settings.database) if existed else None, existed)

    @app.teardown_request
    def release_write_lock(_error=None):
        lock_fd = request.environ.pop("node_manager_database_lock", None)
        if lock_fd is not None:
            release_database_write_lock(lock_fd)
        if request.environ.pop("node_manager_write_lock", False):
            write_lock.release()

    @app.after_request
    def recover_failed_write(response):
        state = request.environ.pop("node_manager_prewrite_database", None)
        if state is None:
            return response
        snapshot, existed = state
        try:
            if response.status_code >= 500:
                dispose_database_engine(settings.database)
                if existed and snapshot is not None:
                    if not is_memory_database(settings.database):
                        current = Path(settings.database).stat() if Path(settings.database).exists() else None
                        if current is not None:
                            os.chmod(snapshot, current.st_mode & 0o777)
                            try:
                                os.chown(snapshot, current.st_uid, current.st_gid)
                            except PermissionError:
                                pass
                    restore_sqlite_snapshot(settings.database, snapshot)
                else:
                    if not is_memory_database(settings.database):
                        Path(settings.database).unlink(missing_ok=True)
                dispose_database_engine(settings.database)
                try:
                    _request_generation(settings)
                except Exception:
                    app.logger.exception("Failed to restore generated files after a rolled-back request")
        finally:
            if snapshot is not None:
                snapshot.unlink(missing_ok=True)
        return response

    def current_user() -> str | None:
        return session.get("username")

    def writers() -> set[str]:
        if settings.demo_mode:
            return {DEMO_USERNAME}
        try:
            return {line.strip() for line in settings.writer_allowlist.read_text().splitlines()
                    if line.strip() and not line.lstrip().startswith("#")}
        except OSError:
            return set()

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not current_user():
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)
        return wrapped

    def write_required(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user() not in writers():
                abort(403)
            return view(*args, **kwargs)
        return wrapped

    def require_network_profiles() -> None:
        if not settings.network_profiles_enabled:
            abort(404)

    app.jinja_env.globals["is_writer"] = lambda: current_user() in writers()

    @app.context_processor
    def add_network_context():
        return {"network_profiles_enabled": settings.network_profiles_enabled}

    @app.context_processor
    def add_demo_context():
        return {"demo_mode": settings.demo_mode, "demo_username": DEMO_USERNAME}

    @app.context_processor
    def add_pending_apply_context():
        return {"pending_apply_state": _pending_apply_state(settings.database),
                "asterisk_responsive": settings.demo_mode or
                _asterisk_available(settings.asterisk_socket)}

    @app.get("/login")
    def login():
        return render_template("login.html", error=None)

    @app.post("/login")
    def login_post():
        next_url = _safe_local_redirect(request.args.get("next"))
        if settings.demo_mode:
            session.clear()
            session["username"] = DEMO_USERNAME
            return redirect(next_url or url_for("index"))
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if not username or not password or not _request_authentication(settings, username, password):
            return render_template("login.html", error="Login failed"), 401
        session.clear()
        session["username"] = username
        return redirect(next_url or url_for("index"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    @login_required
    def index():
        with sessions() as db:
            node_count = db.query(func.count(Node.id)).scalar()
            networks = db.query(Network).order_by(Network.name).all()
            nodes = db.query(Node).order_by(Node.node_number).all()
            node_network_names = {node.id: (node.network.name if node.network else "Default network")
                                  for node in nodes}
            node_usb_devices = {}
            for node in nodes:
                if node.rxchannel and node.rxchannel.startswith("Radio/"):
                    usb_settings = node.usbradio_settings
                elif node.rxchannel and node.rxchannel.startswith("SimpleUSB/"):
                    usb_settings = node.simpleusb_settings
                else:
                    usb_settings = None
                node_usb_devices[node.id] = ({"devstr": usb_settings.devstr,
                                              "serial": usb_settings.serial}
                                             if usb_settings else None)
            values = {row.key: row.value for row in db.scalars(select(Setting))}
        return render_template("index.html", node_count=node_count, networks=networks,
                               nodes=nodes, username=current_user(),
                               node_usb_devices=node_usb_devices,
                               node_network_names=node_network_names,
                               default_network=(values.get("default_network_key") or settings.default_network
                                                if settings.network_profiles_enabled
                                                and values.get("advanced_node_networks") == "true"
                                                else settings.default_network),
                               advanced_networks=(settings.network_profiles_enabled
                                                  and values.get("advanced_node_networks") == "true"),
                               network_profiles_enabled=settings.network_profiles_enabled)

    @app.get("/changes")
    @login_required
    def changes_page():
        page_size = 20
        requested_page = request.args.get("page", 1, type=int) or 1
        with sessions() as db:
            total = db.scalar(select(func.count(Change.id))) or 0
            page_count = max(1, (total + page_size - 1) // page_size)
            page = min(max(requested_page, 1), page_count)
            changes = db.scalars(select(Change).order_by(Change.revision.desc())
                                 .offset((page - 1) * page_size).limit(page_size)).all()
        return render_template("changes.html", changes=changes, page=page,
                               page_count=page_count, total=total)

    @app.get("/peers")
    @login_required
    def peers_page():
        with sessions() as db:
            peer_mappings = db.scalars(select(PeerMapping).order_by(PeerMapping.node_id)).all()
        return render_template("peers.html", peer_mappings=peer_mappings,
                               dns_refresh_interval=settings.dns_refresh_interval,
                               peer_values={"node_id": "", "host": "", "port": ""},
                               peer_errors={}, editing_node_id=None,
                               peer_edit_values={})

    @app.post("/peers")
    @write_required
    def save_peer_mapping():
        action = request.form.get("action", "add")
        if action not in {"add", "update", "delete"}:
            abort(400, "Choose add, update, or delete")
        if action == "delete":
            node_id = request.form.get("existing_node_id", "")
            with sessions.begin() as db:
                mapping = db.get(PeerMapping, node_id)
                if mapping is None:
                    abort(404)
                db.delete(mapping)
                _record_change(db, current_user() or "", f"Removed peer mapping {node_id}",
                               {"record": "peer_mapping", "node_id": node_id,
                                "operation": "delete"})
            dispose_database_engine(settings.database)
            _regenerate_or_503(settings)
            return redirect(url_for("peers_page"))
        try:
            node_id, host, port, resolved_address = normalize_peer_mapping(
                request.form.get("node_id", ""), request.form.get("host", ""),
                request.form.get("port", ""))
        except ValueError as error:
            message = str(error)
            field = "node_id" if message.startswith("Node ID") else "port" if message.startswith("IAX port") else "host"
            editing_node_id = request.form.get("existing_node_id") if action == "update" else None
            with sessions() as db:
                peer_mappings = db.scalars(select(PeerMapping).order_by(PeerMapping.node_id)).all()
            return render_template("peers.html", peer_mappings=peer_mappings,
                                   dns_refresh_interval=settings.dns_refresh_interval,
                                   peer_values=({"node_id": "", "host": "", "port": ""}
                                                if editing_node_id else
                                                {key: request.form.get(key, "") for key in ("node_id", "host", "port")}),
                                   peer_errors={field: message}, editing_node_id=editing_node_id,
                                   peer_edit_values={key: request.form.get(key, "")
                                                     for key in ("node_id", "host", "port")}), 400

        old_node_id = request.form.get("existing_node_id", "") if action == "update" else None
        with sessions.begin() as db:
            mapping = db.get(PeerMapping, old_node_id) if old_node_id else None
            if old_node_id and mapping is None:
                abort(404)
            existing = db.get(PeerMapping, node_id)
            if existing is not None and existing is not mapping:
                conflict = "That Node ID already has a peer mapping"
                peer_mappings = db.scalars(select(PeerMapping).order_by(PeerMapping.node_id)).all()
                response = render_template("peers.html", peer_mappings=peer_mappings,
                    dns_refresh_interval=settings.dns_refresh_interval,
                    peer_values=({"node_id": "", "host": "", "port": ""} if old_node_id else
                                 {key: request.form.get(key, "") for key in ("node_id", "host", "port")}),
                    peer_errors={"node_id": conflict}, editing_node_id=old_node_id,
                    peer_edit_values={key: request.form.get(key, "")
                                      for key in ("node_id", "host", "port")})
                return response, 409
            operation = "update" if mapping else "create"
            if mapping is None:
                mapping = PeerMapping(node_id=node_id, host=host, port=port,
                                     resolved_address=resolved_address)
                db.add(mapping)
            else:
                host_changed = mapping.host != host
                mapping.node_id, mapping.host, mapping.port = node_id, host, port
                if host_changed:
                    mapping.resolved_address = resolved_address
                    mapping.last_checked_at = None
                    mapping.last_success_at = None
                    mapping.last_error = None
            _record_change(db, current_user() or "", f"{operation.title()} peer mapping {node_id}",
                           {"record": "peer_mapping", "node_id": node_id,
                            "host": host, "port": port, "operation": operation})
        dispose_database_engine(settings.database)
        if resolved_address is None:
            try:
                # This request already holds the database write lock.
                refresh_dns_mappings_unlocked(settings.database)
            except OSError:
                logger.exception("Could not perform initial peer DNS refresh")
        _regenerate_or_503(settings)
        return redirect(url_for("peers_page"))

    @app.get("/networks")
    @login_required
    def networks_page():
        require_network_profiles()
        with sessions() as db:
            networks = db.scalars(select(Network).order_by(Network.name)).all()
            values = {row.key: row.value for row in db.scalars(select(Setting))}
        return render_template("networks.html", networks=networks,
                               default_network=(values.get("default_network_key") or settings.default_network
                                                if values.get("advanced_node_networks") == "true"
                                                else settings.default_network),
                               advanced_networks=(values.get("advanced_node_networks") == "true"),
                               profile_error=request.args.get("error"))

    @app.get("/networks/add")
    @write_required
    def add_network_page():
        require_network_profiles()
        return render_template("network-form.html", source="manual",
                               fields=NETWORK_FIELD_DEFINITIONS,
                               values={**NETWORK_DEFAULTS, "key": "", "name": ""}, errors={},
                               form_error=None, network_id=None)

    @app.get("/networks/<int:network_id>/edit")
    @write_required
    def edit_network_page(network_id: int):
        require_network_profiles()
        with sessions() as db:
            network = db.get(Network, network_id)
            if network is None or network.source != "manual":
                abort(404)
            values = {**network_fields(network), "key": network.stable_key, "name": network.name}
        return render_template("network-form.html", source="manual",
                               fields=NETWORK_FIELD_DEFINITIONS, values=values,
                               errors={}, form_error=None, network_id=network_id)

    @app.get("/networks/import")
    @write_required
    def import_network_page():
        require_network_profiles()
        return render_template("network-import.html")

    @app.get("/backup-restore")
    @write_required
    def backup_restore_page():
        return render_template("backup-restore.html")

    @app.get("/settings")
    @login_required
    def settings_page():
        with sessions() as db:
            directives = db.scalars(select(ModuleDirective).order_by(
                ModuleDirective.section, ModuleDirective.line_number, ModuleDirective.id)).all()
            modules = [directive for directive in directives if not directive.is_deleted]
            module_rows = [{
                "directive": directive,
                "locked_reason": _module_lock_reason(db, directive.effective_module, settings),
            } for directive in modules]
            bind_port = effective_iax_bind_port(db)
            private_row = db.get(Setting, PRIVATE_NETWORK_SETTING)
            private_network_mode = private_row is not None and private_row.value.lower() == "true"
        return render_template("settings.html", module_rows=module_rows,
                               iax_bind_port=bind_port,
                               private_network_mode=private_network_mode)

    def render_ami_accounts(one_time_secret: tuple[str, str] | None = None):
        with sessions() as db:
            manager = _manager_values(db)
            general = manager.get("general", {})
            accounts = _ami_accounts(db)
            pending_row = db.get(Setting, AMI_APPLY_PENDING_KEY)
        bindaddr = general.get("bindaddr", "127.0.0.1")
        try:
            listener_enabled = _ami_enabled(general.get("enabled", "yes"))
            remote_listener = listener_enabled and not ipaddress.ip_address(bindaddr).is_loopback
        except ValueError:
            remote_listener = True
        unrestricted_accounts = [account["username"] for account in accounts
                                  if not account["permits"] or any(
                                      not _valid_source_network(value)
                                      for value in account["permits"])]
        page = render_template(
            "ami-accounts.html", accounts=accounts, bindaddr=bindaddr,
            port=general.get("port", "5038"), enabled=_ami_enabled(general.get("enabled", "yes")),
            permissions=AMI_PERMISSIONS, permission_details=AMI_PERMISSION_DETAILS,
            remote_listener=remote_listener, unrestricted_accounts=unrestricted_accounts,
            ami_pending=pending_row is not None,
            one_time_secret=one_time_secret,
        )
        response = make_response(page)
        if one_time_secret:
            response.headers["Cache-Control"] = "no-store, private"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.get("/ami")
    @login_required
    def ami_accounts_page():
        return render_ami_accounts()

    @app.post("/ami/listener")
    @write_required
    def save_ami_listener():
        enabled = request.form.get("enabled") == "yes"
        raw_port = request.form.get("port", "").strip()
        bindaddr = request.form.get("bindaddr", "").strip()
        try:
            address = ipaddress.ip_address(bindaddr)
        except ValueError:
            abort(400, "Enter an IPv4 or IPv6 bind address.")
        if not raw_port.isdecimal() or not 1 <= int(raw_port) <= 65535:
            abort(400, "AMI port must be an integer from 1 to 65535.")
        with sessions() as db:
            accounts = _ami_accounts(db)
            if enabled and not address.is_loopback:
                unbounded = [account["username"] for account in accounts
                             if not account["permits"] or any(
                                 not _valid_source_network(value) for value in account["permits"])]
                if unbounded:
                    abort(409, "Add a valid source network to every AMI account before enabling a remote listener.")
        with sessions.begin() as db:
            _set_manager_value(db, "general", "enabled", "yes" if enabled else "no")
            _set_manager_value(db, "general", "port", str(int(raw_port)))
            _set_manager_value(db, "general", "bindaddr", str(address))
            _mark_ami_apply_pending(db)
            _record_change(db, current_user() or "", "Updated AMI listener settings",
                           {"record": "ami_listener", "enabled": enabled,
                            "bindaddr": str(address), "port": int(raw_port)})
        dispose_database_engine(settings.database)
        _regenerate_ami_or_503(settings)
        return redirect(url_for("ami_accounts_page"))

    def save_ami_account(username: str, *, create: bool = False):
        if not _valid_ami_username(username):
            abort(400, "Use a valid AMI username (letters, numbers, dot, underscore, @, or hyphen).")
        with sessions() as db:
            current = {account["username"]: account for account in _ami_accounts(db)}
            existing = current.get(username)
            manager = _manager_values(db)
            general = manager.get("general", {})
            try:
                remote_listener = (_ami_enabled(general.get("enabled", "yes"))
                                   and not ipaddress.ip_address(
                                       general.get("bindaddr", "127.0.0.1")).is_loopback)
            except ValueError:
                remote_listener = True
        source_section = existing["source_section"] if existing is not None else username
        if create and any(existing_username.lower() == username.lower() for existing_username in current):
            abort(409, "An AMI account with this username already exists.")
        if not create and existing is None:
            abort(404)
        selected_read = request.form.getlist("read")
        selected_write = request.form.getlist("write")
        if any(value not in AMI_PERMISSIONS for value in [*selected_read, *selected_write]):
            abort(400, "Choose permissions from the available AMI classes.")
        permit_values = [value.strip() for value in request.form.get("permit", "").splitlines()
                         if value.strip()]
        normalized_permits = [_valid_source_network(value) for value in permit_values]
        if permit_values and any(value is None for value in normalized_permits):
            abort(400, "Enter valid source IP addresses or networks in CIDR notation, one per line.")
        normalized_permits = [value for value in normalized_permits if value]
        if remote_listener and not normalized_permits:
            abort(400, "A source IP address or network is required while the AMI listener is remote.")
        rotate = create or request.form.get("rotate_secret") == "yes"
        password = secrets.token_urlsafe(32) if rotate else None
        with sessions.begin() as db:
            if rotate and password:
                _set_manager_value(db, source_section, "secret", password)
            _set_manager_value(db, source_section, "read", ",".join(selected_read) or "none")
            _set_manager_value(db, source_section, "write", ",".join(selected_write) or "none")
            _replace_ami_source_acl(db, source_section, normalized_permits)
            _mark_ami_apply_pending(db)
            action = "Created" if create else "Updated"
            _record_change(db, current_user() or "", f"{action} AMI account {username}",
                           {"record": "ami_account", "username": username,
                            "operation": "create" if create else "update"})
        dispose_database_engine(settings.database)
        _regenerate_ami_or_503(settings)
        if password:
            return render_ami_accounts((username, password))
        return redirect(url_for("ami_accounts_page"))

    @app.post("/ami/accounts")
    @write_required
    def create_ami_account():
        return save_ami_account(request.form.get("username", "").strip(), create=True)

    @app.post("/ami/accounts/<username>")
    @write_required
    def update_ami_account(username: str):
        return save_ami_account(username, create=False)

    @app.post("/ami/accounts/<username>/delete")
    @write_required
    def delete_ami_account(username: str):
        if not _valid_ami_username(username):
            abort(400)
        with sessions.begin() as db:
            account = next((account for account in _ami_accounts(db)
                            if account["username"] == username), None)
            if account is None:
                abort(404)
            _remove_manager_account(db, account["source_sections"])
            _mark_ami_apply_pending(db)
            _record_change(db, current_user() or "", f"Deleted AMI account {username}",
                           {"record": "ami_account", "username": username,
                            "operation": "delete"})
        dispose_database_engine(settings.database)
        _regenerate_ami_or_503(settings)
        return redirect(url_for("ami_accounts_page"))

    @app.get("/blocklists")
    @login_required
    def blocklists_page():
        with sessions() as db:
            nodes = list(db.scalars(select(Node).order_by(Node.node_number)))
            pending_rows = db.scalars(select(Setting).where(
                Setting.key.like("denylist_pending:%"))).all()
            blocklists = {}
            pending_blocklists: dict[int, list[str]] = {}
            node_numbers = {node.node_number for node in nodes}
            for row in pending_rows:
                parts = row.key.split(":", 2)
                if len(parts) == 3 and parts[1].isdecimal():
                    pending_blocklists.setdefault(int(parts[1]), []).append(parts[2])
            for node in nodes:
                setting = db.get(Setting, f"denylist:{node.node_number}")
                try:
                    blocklists[node.node_number] = json.loads(setting.value) if setting else {}
                except (TypeError, json.JSONDecodeError):
                    blocklists[node.node_number] = {}
                if not isinstance(blocklists[node.node_number], dict):
                    blocklists[node.node_number] = {}
        orphaned_pending = {number: ids for number, ids in pending_blocklists.items()
                            if number not in node_numbers}
        return render_template("blocklists.html", nodes=nodes, blocklists=blocklists,
                               pending_blocklists=pending_blocklists,
                               orphaned_pending=orphaned_pending)

    def validate_blocklist_fields(node_number: int, remote_node_id: str, reason: str) -> tuple[Node, str]:
        if not remote_node_id.isdecimal() or len(remote_node_id) < 4 or len(remote_node_id) > 20:
            abort(400, "Remote Node ID must contain 4 to 20 digits.")
        if len(reason) > 240 or any(char in reason for char in "\r\n\0"):
            abort(400, "Reason must be 240 characters or fewer on one line.")
        with sessions() as db:
            node = db.scalar(select(Node).where(Node.node_number == node_number))
            if node is None:
                abort(404)
            return node, remote_node_id

    def apply_blocklist_change(node_number: int, remote_node_id: str,
                               state: str) -> str | None:
        """Apply one durable desired blocklist mutation to AstDB; return its error."""
        return _apply_blocklist_change(settings.database, settings.asterisk_socket,
                                       settings.demo_mode, node_number, remote_node_id, state)

    @app.post("/blocklists/<int:node_number>")
    @write_required
    def add_blocklist_entry(node_number: int):
        remote_node_id = request.form.get("remote_node_id", "").strip()
        reason = request.form.get("reason", "").strip()
        validate_blocklist_fields(node_number, remote_node_id, reason)
        with sessions.begin() as db:
            key = f"denylist:{node_number}"
            setting = db.get(Setting, key)
            try:
                entries = json.loads(setting.value) if setting else {}
            except (TypeError, json.JSONDecodeError):
                entries = {}
            if not isinstance(entries, dict):
                entries = {}
            entries[remote_node_id] = reason
            if setting is None:
                db.add(Setting(key=key, value=json.dumps(entries, sort_keys=True)))
            else:
                setting.value = json.dumps(entries, sort_keys=True)
            pending_key = f"denylist_pending:{node_number}:{remote_node_id}"
            pending = db.get(Setting, pending_key)
            pending_value = json.dumps({"action": "put"}, sort_keys=True)
            if pending is None:
                db.add(Setting(key=pending_key, value=pending_value))
            else:
                pending.value = pending_value
            _record_change(db, current_user() or "", f"Blocked Node ID {remote_node_id} for Node {node_number}",
                           {"record": "denylist", "node_number": node_number,
                            "remote_node_id": remote_node_id, "operation": "create"})
        error = apply_blocklist_change(node_number, remote_node_id, "put")
        if error:
            flash(f"Node ID {remote_node_id} is saved, but Asterisk has not applied it yet: {error}", "warning")
        else:
            flash(f"Node ID {remote_node_id} was added to Node {node_number}'s blocklist.", "success")
        return redirect(url_for("blocklists_page"))

    @app.post("/blocklists/<int:node_number>/<remote_node_id>/delete")
    @write_required
    def remove_blocklist_entry(node_number: int, remote_node_id: str):
        validate_blocklist_fields(node_number, remote_node_id, "")
        with sessions.begin() as db:
            key = f"denylist:{node_number}"
            setting = db.get(Setting, key)
            try:
                entries = json.loads(setting.value) if setting else {}
            except (TypeError, json.JSONDecodeError):
                entries = {}
            if not isinstance(entries, dict):
                entries = {}
            entries.pop(remote_node_id, None)
            if setting is not None:
                if entries:
                    setting.value = json.dumps(entries, sort_keys=True)
                else:
                    db.delete(setting)
            pending_key = f"denylist_pending:{node_number}:{remote_node_id}"
            pending = db.get(Setting, pending_key)
            pending_value = json.dumps({"action": "delete"}, sort_keys=True)
            if pending is None:
                db.add(Setting(key=pending_key, value=pending_value))
            else:
                pending.value = pending_value
            _record_change(db, current_user() or "", f"Unblocked Node ID {remote_node_id} for Node {node_number}",
                           {"record": "denylist", "node_number": node_number,
                            "remote_node_id": remote_node_id, "operation": "delete"})
        error = apply_blocklist_change(node_number, remote_node_id, "delete")
        if error:
            flash(f"Node ID {remote_node_id} removal is saved, but Asterisk has not applied it yet: {error}", "warning")
        else:
            flash(f"Node ID {remote_node_id} was removed from Node {node_number}'s blocklist.", "success")
        return redirect(url_for("blocklists_page"))

    @app.post("/blocklists/<int:node_number>/sync")
    @write_required
    def sync_blocklist(node_number: int):
        with sessions() as db:
            rows = db.scalars(select(Setting).where(
                Setting.key.like(f"denylist_pending:{node_number}:%"))).all()
            pending = []
            for row in rows:
                try:
                    state = json.loads(row.value).get("action")
                except (TypeError, json.JSONDecodeError):
                    state = None
                remote_node_id = row.key.rsplit(":", 1)[-1]
                if state in {"put", "delete"} and remote_node_id.isdecimal():
                    pending.append((remote_node_id, state))
        failures = []
        for remote_node_id, state in pending:
            error = apply_blocklist_change(node_number, remote_node_id, state)
            if error:
                failures.append(f"{remote_node_id}: {error}")
        if failures:
            flash("Some blocklist changes are still waiting for Asterisk: " + "; ".join(failures), "warning")
        elif pending:
            flash(f"Applied {len(pending)} pending blocklist change(s) to Asterisk.", "success")
        else:
            flash("No pending blocklist changes.", "info")
        return redirect(url_for("blocklists_page"))

    @app.post("/settings")
    @write_required
    def save_settings():
        action = request.form.get("action", "")
        if action == "save_private_network_mode":
            enabled = request.form.get("private_network_mode") == "true"
            with sessions.begin() as db:
                row = db.get(Setting, PRIVATE_NETWORK_SETTING)
                if row is None:
                    db.add(Setting(key=PRIVATE_NETWORK_SETTING, value="true" if enabled else "false"))
                else:
                    row.value = "true" if enabled else "false"
                _record_change(db, current_user() or "", "Updated private network mode",
                               {"record": "setting", "key": PRIVATE_NETWORK_SETTING,
                                "value": "true" if enabled else "false"})
            dispose_database_engine(settings.database)
            _regenerate_or_503(settings)
            return redirect(url_for("settings_page"))
        if action == "save_port":
            raw_port = request.form.get("iax_bind_port", "").strip()
            if not raw_port.isdecimal() or not 1 <= int(raw_port) <= 65535:
                abort(400, "IAX bind port must be an integer from 1 to 65535.")
            port = str(int(raw_port))
            with sessions.begin() as db:
                row = db.get(Setting, "iax_bind_port")
                if row is None:
                    db.add(Setting(key="iax_bind_port", value=port))
                else:
                    row.value = port
                _record_change(db, current_user() or "", "Changed global IAX bind port",
                               {"record": "setting", "key": "iax_bind_port", "value": port})
            dispose_database_engine(settings.database)
            _regenerate_or_503(settings, apply_level="restart")
            return redirect(url_for("settings_page"))
        if action == "add_module":
            module = request.form.get("module", "").strip()
            directive_action = request.form.get("directive_action", "")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,240}\.so", module):
                abort(400, "Enter a valid Asterisk module filename ending in .so.")
            if directive_action not in {"load", "noload", "require"}:
                abort(400, "Choose load, noload, or require.")
            with sessions.begin() as db:
                lock_reason = _module_lock_reason(db, module, settings)
                if directive_action == "noload" and lock_reason:
                    abort(409, lock_reason)
                existing = next((row for row in db.scalars(select(ModuleDirective)).all()
                                 if not row.is_deleted and row.effective_module == module), None)
                if existing is not None:
                    abort(409, "That module already has a directive.")
                db.add(ModuleDirective(section="modules", line_number=10**8,
                                       module=module, action=directive_action,
                                       is_default=False, is_custom=True, is_deleted=False))
                _record_change(db, current_user() or "", f"Added module directive for {module}",
                               {"record": "module_directive", "module": module,
                                "action": directive_action, "operation": "create"})
            dispose_database_engine(settings.database)
            _regenerate_or_503(settings, apply_level="restart")
            return redirect(url_for("settings_page"))
        try:
            directive_id = int(request.form.get("module_id", ""))
        except ValueError:
            abort(400, "Choose a valid module directive.")
        with sessions.begin() as db:
            directive = db.get(ModuleDirective, directive_id)
            if directive is None or directive.is_deleted:
                abort(404)
            lock_reason = _module_lock_reason(db, directive.effective_module, settings)
            if lock_reason:
                abort(409, lock_reason)
            if action == "restore_module":
                if not directive.is_default:
                    directive.is_deleted = True
                    operation = "delete"
                else:
                    duplicate = next((row for row in db.scalars(select(ModuleDirective)).all()
                                      if row.id != directive.id and not row.is_deleted
                                      and row.effective_module == directive.module), None)
                    if duplicate is not None:
                        abort(409, "Restoring this directive would duplicate an active module directive.")
                    directive.revert_to_default()
                    operation = "restore"
            elif action == "save_module":
                directive_action = request.form.get("directive_action", "")
                module = request.form.get("module", "").strip()
                if directive_action not in {"load", "noload", "require"}:
                    abort(400, "Choose load, noload, or require.")
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,240}\.so", module):
                    abort(400, "Enter a valid Asterisk module filename ending in .so.")
                lock_reason = _module_lock_reason(db, module, settings)
                if directive_action == "noload" and lock_reason:
                    abort(409, lock_reason)
                duplicate = next((row for row in db.scalars(select(ModuleDirective)).all()
                                  if row.id != directive.id and not row.is_deleted
                                  and row.effective_module == module), None)
                if duplicate is not None:
                    abort(409, "That module already has a directive.")
                directive.is_custom = True
                directive.updated_action = directive_action
                directive.updated_module = module if module != directive.module else None
                directive.is_deleted = False
                operation = "update"
            else:
                abort(400, "Choose an allowed module directive action.")
            _record_change(db, current_user() or "", f"{operation.title()} module directive",
                           {"record": "module_directive", "module": directive.effective_module,
                            "operation": operation})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings, apply_level="restart")
        return redirect(url_for("settings_page"))

    @app.get("/asterisk-control")
    @login_required
    def asterisk_control_page():
        responsive = settings.demo_mode or _asterisk_available(settings.asterisk_socket)
        return render_template("asterisk-control.html", asterisk_responsive=responsive)

    @app.route("/nodes/setup", methods=["GET", "POST"])
    @write_required
    def node_setup():
        with sessions() as db:
            current_usb_assignments = {
                "simpleusb": _active_usb_assignments(db, "simpleusb"),
                "usbradio": _active_usb_assignments(db, "usbradio"),
            }
        values = {
            "node_number": request.form.get("node_number", ""),
            "name": request.form.get("name", ""),
            "callsign": request.form.get("callsign", "").strip().upper(),
            "profile": request.form.get("profile", "simplex_hotspot"),
            "interface": request.form.get("interface", "SimpleUSB"),
            "usb_devstr": request.form.get("usb_devstr", "").strip(),
            "usb_serial": request.form.get("usb_serial", "").strip(),
            "usb_assignment_action": request.form.get("usb_assignment_action", ""),
            "usb_assignment_owner": request.form.get("usb_assignment_owner", ""),
            "usb_inventory_token": request.form.get("usb_inventory_token", ""),
        }
        errors = {}
        if request.method == "POST":
            try:
                node_number = int(values["node_number"])
                if not 1000 <= node_number <= 2**63 - 1:
                    raise ValueError
            except ValueError:
                errors["node_number"] = "Enter a Node ID with at least four digits."
                node_number = None
            name = values["name"].strip()
            if not name or len(name) > 200 or any(char in name for char in "\r\n"):
                errors["name"] = "Enter a name of at most 200 characters on one line."
            if not re.fullmatch(r"[A-Z0-9/-]{1,16}", values["callsign"]):
                errors["callsign"] = "Enter a call sign using up to 16 letters, numbers, / or -."
            profiles = {
                "simplex_no_telemetry": 0,
                "simplex_hotspot": 1,
                "full_duplex_repeater": 2,
                "hub_no_radio": 0,
            }
            if values["profile"] not in profiles:
                errors["profile"] = "Choose one of the listed node setups."
            if values["profile"] != "hub_no_radio" and values["interface"] not in {
                    "SimpleUSB", "Radio", "Voter"}:
                errors["interface"] = "Choose one of the listed radio interfaces."
            if not errors:
                with sessions() as db:
                    if db.scalar(select(Node.id).where(Node.node_number == node_number)) is not None:
                        errors["node_number"] = "That Node ID is already configured."
                    elif _has_pending_blocklist_cleanup(db, node_number):
                        errors["node_number"] = (
                            "Asterisk is still cleaning up this Node ID's previous blocklist. "
                            "Retry blocklist updates before reusing it.")
            if not errors:
                duplex = profiles[values["profile"]]
                channel = ("Local/pseudo" if values["profile"] == "hub_no_radio"
                           else f"{values['interface']}/{node_number}")
                with sessions.begin() as db:
                    node = Node(node_number=node_number, name=name)
                    apply_node_config_values(node, {
                        "rxchannel": channel,
                        "duplex": str(duplex),
                        "idrecording": f"|i{values['callsign']}",
                    }, _stored_defaults(db, "rpt.conf"))
                    db.add(node)
                    if values["profile"] != "hub_no_radio" and values["interface"] in {"SimpleUSB", "Radio"}:
                        selected_driver = "simpleusb" if values["interface"] == "SimpleUSB" else "usbradio"
                        _apply_usb_assignment_change(db, node, {
                            "rxchannel": channel,
                            f"{selected_driver}_devstr": values["usb_devstr"],
                            f"{selected_driver}_serial": values["usb_serial"],
                        }, request.form,
                            usb_inventory_snapshot(request.form, selected_driver, current_user() or ""))
                    if values["interface"] == "SimpleUSB" and values["profile"] != "hub_no_radio":
                        db.add(SimpleUSBSettings(node=node, devstr=values["usb_devstr"], serial=values["usb_serial"]))
                    if values["interface"] == "Radio" and values["profile"] != "hub_no_radio":
                        db.add(USBRadioSettings(node=node, devstr=values["usb_devstr"], serial=values["usb_serial"]))
                    _record_change(db, current_user() or "", f"Set up node {node_number}", {
                        "record": "node_setup",
                        "node_number": node_number,
                        "profile": values["profile"],
                        "interface": values["interface"] if values["profile"] != "hub_no_radio" else None,
                    })
                dispose_database_engine(settings.database)
                _regenerate_or_503(settings)
                return redirect(url_for("index"))
        return render_template("node-setup.html", values=values, errors=errors,
                               usb_assignments=current_usb_assignments,
                               initial_step=1 if set(errors) & {"profile", "interface"} else 0)

    @app.post("/nodes")
    @write_required
    def create_node():
        try:
            node_number = int(request.form.get("node_number", ""))
        except ValueError:
            abort(400, "Node Number must be an integer")
        name = request.form.get("name", "").strip()
        if not 1000 <= node_number <= 2**63 - 1 or not name or len(name) > 200:
            abort(400, "Provide a Node ID with at least four digits and a name")
        with sessions() as db:
            if db.scalar(select(Node.id).where(Node.node_number == node_number)) is not None:
                abort(409, "That Node Number is already configured")
            if _has_pending_blocklist_cleanup(db, node_number):
                abort(409, "Retry the previous blocklist cleanup before reusing this Node Number")
        with sessions.begin() as db:
            db.add(Node(node_number=node_number, name=name))
            _record_change(db, current_user() or "", f"Added node {node_number}",
                           {"record": "node", "node_number": node_number, "operation": "create"})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("index"))

    @app.route("/nodes/<int:node_id>/configuration", methods=["GET", "POST"])
    @login_required
    def node_configuration(node_id: int):
        with sessions() as db:
            node = db.get(Node, node_id)
            if node is None:
                abort(404)
            node_number, name = node.node_number, node.name
            rpt_defaults = _stored_defaults(db, "rpt.conf")
            simpleusb_defaults = _stored_defaults(db, "simpleusb.conf")
            usbradio_defaults = _stored_defaults(db, "usbradio.conf")
            field_defaults = dict(rpt_defaults)
            field_defaults.update({f"simpleusb_{key}": value for key, value in simpleusb_defaults.items()})
            field_defaults.update({f"usbradio_{key}": value for key, value in usbradio_defaults.items()})
            existing_secret_keys = set()
            for row in db.scalars(select(ConfigValue).where(ConfigValue.section == str(node_number))):
                if row.secret:
                    prefix = {"simpleusb.conf": "simpleusb_", "usbradio.conf": "usbradio_"}.get(row.file_name, "")
                    existing_secret_keys.add(prefix + row.key)
            for row in db.scalars(select(CustomValue).where(CustomValue.section == str(node_number))):
                if row.secret:
                    prefix = {"simpleusb.conf": "simpleusb_", "usbradio.conf": "usbradio_"}.get(row.file_name, "")
                    existing_secret_keys.add(prefix + row.key)
            existing = node_config_values(node, rpt_defaults)
            for value in db.scalars(select(ConfigValue).where(
                    ConfigValue.file_name == "rpt.conf",
                    ConfigValue.section == str(node_number))).all():
                if value.key not in NODE_CONFIG_FIELDS:
                    existing[value.key] = value.value
            for value in db.scalars(select(CustomValue).where(
                    CustomValue.file_name == "rpt.conf",
                    CustomValue.section == str(node_number))).all():
                if value.key not in NODE_CONFIG_FIELDS:
                    existing[value.key] = value.value
            if node.simpleusb_settings:
                existing.update({f"simpleusb_{key}": value for key, value in
                                 interface_config_values(node.simpleusb_settings, "simpleusb.conf",
                                                         simpleusb_defaults).items()})
            simpleusb_values = db.scalars(select(ConfigValue).where(
                ConfigValue.file_name == "simpleusb.conf",
                ConfigValue.section == str(node_number))).all()
            existing.update({f"simpleusb_{value.key}": value.value for value in simpleusb_values})
            custom_simpleusb_values = db.scalars(select(CustomValue).where(
                CustomValue.file_name == "simpleusb.conf",
                CustomValue.section == str(node_number))).all()
            existing.update({f"simpleusb_{value.key}": value.value for value in custom_simpleusb_values})
            if node.usbradio_settings:
                existing.update({f"usbradio_{key}": value for key, value in
                                 interface_config_values(node.usbradio_settings, "usbradio.conf",
                                                         usbradio_defaults).items()})
            usbradio_values = db.scalars(select(ConfigValue).where(
                ConfigValue.file_name == "usbradio.conf",
                ConfigValue.section == str(node_number))).all()
            existing.update({f"usbradio_{value.key}": value.value for value in usbradio_values})
            custom_usbradio_values = db.scalars(select(CustomValue).where(
                CustomValue.file_name == "usbradio.conf",
                CustomValue.section == str(node_number))).all()
            existing.update({f"usbradio_{value.key}": value.value for value in custom_usbradio_values})
            assignment_conflicts = {
                "simpleusb": _usb_assignment_conflicts(db, node, "simpleusb"),
                "usbradio": _usb_assignment_conflicts(db, node, "usbradio"),
            }
            active_assignments = {
                "simpleusb": _active_usb_assignments(db, "simpleusb"),
                "usbradio": _active_usb_assignments(db, "usbradio"),
            }
        if request.method == "GET":
            groups = node_field_groups(node_number, existing, request_locale(),
                                       include_other_interfaces=True, defaults=field_defaults)
            selected_usb_driver = ("simpleusb" if existing.get("rxchannel", "").startswith("SimpleUSB/") else
                                   "usbradio" if existing.get("rxchannel", "").startswith("Radio/") else "")
            return render_template("node-configuration.html", node_id=node_id,
                                   node_number=node_number, node_name=name,
                                   groups=[group for group in groups if not group["advanced"]],
                                   advanced_groups=[group for group in groups if group["advanced"]],
                                   advanced_view=False, can_write=current_user() in writers(), errors={},
                                   usb_driver=selected_usb_driver,
                                   usb_inventory_token="",
                                   usb_devstr=existing.get(f"{selected_usb_driver}_devstr", "") if selected_usb_driver else "",
                                   usb_serial=existing.get(f"{selected_usb_driver}_serial", "") if selected_usb_driver else "",
                                   usb_conflicts=assignment_conflicts.get(selected_usb_driver, []),
                                   usb_assignments=active_assignments.get(selected_usb_driver, []))
        if current_user() not in writers():
            abort(403)
        values, errors = validate_node_settings(request.form, node_number, existing)
        if errors:
            error_usb_driver = ("simpleusb" if request.form.get("rxchannel", "").startswith("SimpleUSB/") else
                                "usbradio" if request.form.get("rxchannel", "").startswith("Radio/") else "")
            error_usb_prefix = "simpleusb_" if error_usb_driver == "simpleusb" else "usbradio_"
            groups = node_field_groups(node_number, request.form, request_locale(),
                                       include_other_interfaces=True, defaults=field_defaults)
            return render_template("node-configuration.html", node_id=node_id,
                                   node_number=node_number, node_name=name,
                                   groups=[group for group in groups if not group["advanced"]],
                                   advanced_groups=[group for group in groups if group["advanced"]],
                                   advanced_view=request.form.get("advanced_view") == "yes",
                                   can_write=True, errors=errors,
                                   usb_driver=error_usb_driver,
                                   usb_inventory_token=request.form.get("usb_inventory_token", ""),
                                   usb_assignment_action=request.form.get("usb_assignment_action", ""),
                                   usb_assignment_owner=request.form.get("usb_assignment_owner", ""),
                                   usb_devstr=request.form.get(error_usb_prefix + "devstr", existing.get(error_usb_prefix + "devstr", "")),
                                   usb_serial=request.form.get(error_usb_prefix + "serial", existing.get(error_usb_prefix + "serial", "")),
                                   usb_conflicts=assignment_conflicts.get(error_usb_driver, []),
                                   usb_assignments=active_assignments.get(error_usb_driver, [])), 400
        changes = _configuration_changes({**NODE_SETTING_DEFAULTS, **field_defaults, **existing},
                                         values, existing_secret_keys)
        if not changes:
            return redirect(url_for("node_configuration", node_id=node_id))
        with sessions.begin() as db:
            node = db.get(Node, node_id)
            if node is None:
                abort(404)
            config_driver = ("simpleusb" if values["rxchannel"].startswith("SimpleUSB/") else
                             "usbradio" if values["rxchannel"].startswith("Radio/") else "")
            inventory = usb_inventory_snapshot(request.form, config_driver, current_user() or "") if config_driver else None
            _apply_usb_assignment_change(db, node, values, request.form, inventory)
            apply_node_config_values(node, {key: value for key, value in values.items()
                                            if key in NODE_CONFIG_FIELDS},
                                     _stored_defaults(db, "rpt.conf"))
            simpleusb_fields = node_fields_for_file("simpleusb.conf")
            usbradio_fields = node_fields_for_file("usbradio.conf")
            usb = node.simpleusb_settings
            if values["rxchannel"].startswith("SimpleUSB/") or usb is not None:
                if usb is None:
                    usb = SimpleUSBSettings(node=node)
                    db.add(usb)
                apply_interface_config_values(usb, "simpleusb.conf", {
                    key: values[f"simpleusb_{key}"] for key in simpleusb_fields},
                    _stored_defaults(db, "simpleusb.conf"))
            radio = node.usbradio_settings
            if values["rxchannel"].startswith("Radio/") or radio is not None:
                if radio is None:
                    radio = USBRadioSettings(node=node)
                    db.add(radio)
                apply_interface_config_values(radio, "usbradio.conf", {
                    key: values[f"usbradio_{key}"] for key in usbradio_fields},
                    _stored_defaults(db, "usbradio.conf"))
            for key, value in values.items():
                if key in NODE_CONFIG_FIELDS or key.startswith(("simpleusb_", "usbradio_")):
                    continue
                row = db.scalar(select(ConfigValue).where(
                    ConfigValue.file_name == "rpt.conf", ConfigValue.section == str(node.node_number),
                    ConfigValue.key == key))
                if row is None:
                    db.add(ConfigValue(file_name="rpt.conf", section=str(node.node_number),
                                       key=key, value=value, secret=False))
                else:
                    row.value = value
            _record_change(db, current_user() or "", f"Updated configuration for node {node.node_number}",
                           {"record": "node_configuration", "node_number": node.node_number,
                            "changes": changes})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("node_configuration", node_id=node_id))

    @app.post("/nodes/<int:node_id>/delete")
    @write_required
    def delete_node(node_id: int):
        with sessions.begin() as db:
            node = db.get(Node, node_id)
            if node is None:
                abort(404)
            node_number = node.node_number
            remote_node_ids = _queue_node_blocklist_cleanup(db, node_number)
            db.delete(node)
            for file_name in GENERATED_FILES:
                if file_name == "manager.conf":
                    continue
                db.query(ConfigValue).filter_by(file_name=file_name, section=str(node_number)).delete()
                db.query(CustomValue).filter_by(file_name=file_name, section=str(node_number)).delete()
                db.query(CustomLine).filter_by(file_name=file_name, section=str(node_number)).delete()
            _record_change(db, current_user() or "", f"Removed node {node_number}",
                           {"record": "node", "node_number": node_number, "operation": "delete"})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        for remote_node_id, apply_error in _apply_node_blocklist_cleanup(
                settings, node_number, remote_node_ids):
            flash(f"Node {node_number} was removed, but blocklist cleanup for Node ID "
                  f"{remote_node_id} is pending: {apply_error}", "warning")
        return redirect(url_for("index"))

    @app.post("/nodes/<int:node_id>/network")
    @write_required
    def assign_network(node_id: int):
        require_network_profiles()
        with sessions.begin() as db:
            multi_network = db.get(Setting, "advanced_node_networks")
            if multi_network is None or multi_network.value != "true":
                abort(404)
            node = db.get(Node, node_id)
            if node is None:
                abort(404)
            raw_id = request.form.get("network_id", "")
            if raw_id:
                try:
                    network_id = int(raw_id)
                except ValueError:
                    abort(400, "Choose a valid network profile")
                network = db.get(Network, network_id)
                if network is None:
                    abort(400, "Unknown network profile")
                node.network = network
            else:
                node.network = None
            _record_change(db, current_user() or "", f"Changed network for node {node.node_number}",
                           {"record": "node", "node_number": node.node_number,
                            "network_key": node.network.stable_key if node.network else None})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("index"))

    @app.post("/settings/network-selection")
    @write_required
    def network_selection():
        require_network_profiles()
        enabled = "true" if request.form.get("enabled") == "true" else "false"
        with sessions.begin() as db:
            row = db.get(Setting, "advanced_node_networks")
            if row is None:
                db.add(Setting(key="advanced_node_networks", value=enabled))
            else:
                row.value = enabled
            _record_change(db, current_user() or "", "Changed per-node network selection setting",
                           {"record": "setting", "key": "advanced_node_networks", "value": enabled})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("networks_page"))

    @app.post("/settings/default-network")
    @write_required
    def default_network():
        require_network_profiles()
        with sessions.begin() as db:
            multi_network = db.get(Setting, "advanced_node_networks")
            if multi_network is None or multi_network.value != "true":
                abort(404)
            network = db.get(Network, request.form.get("network_id", type=int))
            if network is None:
                abort(400, "Choose an existing network profile")
            row = db.get(Setting, "default_network_key")
            if row is None:
                db.add(Setting(key="default_network_key", value=network.stable_key))
            else:
                row.value = network.stable_key
            _record_change(db, current_user() or "", f"Selected {network.name} as the default network",
                           {"record": "setting", "key": "default_network_key",
                            "network_key": network.stable_key})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("networks_page"))

    @app.post("/networks/import")
    @write_required
    def import_network():
        require_network_profiles()
        if request.form.get("action") == "commit":
            try:
                profile = _network_profile_from_form(request.form)
            except HTTPException as exc:
                return render_template("network-import.html", form_error=exc.description), exc.code
        else:
            uploaded = request.files.get("network")
            if uploaded is None:
                return render_template("network-import.html", form_error="Choose a network JSON file."), 400
            try:
                profile = json.loads(uploaded.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return render_template("network-import.html",
                    form_error="The selected file must contain valid UTF-8 JSON."), 400
        try:
            profile = parse_network_profile(profile)
        except ValueError as exc:
            return render_template("network-import.html", form_error=str(exc)), 400
        stable_key, name = profile["key"], profile["name"]
        with sessions() as db:
            exists = db.scalar(select(Network.id).where(Network.stable_key == stable_key)) is not None
        if request.form.get("action") != "commit":
            return render_template("network-preview.html", profile=profile, exists=exists,
                                   source="upload", field_definitions=NETWORK_FIELD_DEFINITIONS)
        with sessions.begin() as db:
            network = db.scalar(select(Network).where(Network.stable_key == stable_key))
            if network is None:
                network = Network(stable_key=stable_key, name=name.strip(), schema_version=2,
                                  source="imported",
                                  **network_overrides(profile))
                db.add(network)
            else:
                network.name, network.schema_version = name.strip(), 2
                network.source = "imported"
                _store_network_overrides(network, profile)
            _record_change(db, current_user() or "", f"Imported network profile {name.strip()}",
                           {"record": "network", "stable_key": stable_key, "operation": "upsert"})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("networks_page"))

    @app.post("/networks/manual")
    @write_required
    def create_network():
        require_network_profiles()
        try:
            profile = _network_profile_from_form(request.form)
        except HTTPException as exc:
            return render_template("network-form.html", source="manual",
                fields=NETWORK_FIELD_DEFINITIONS, values=_network_form_values(request.form),
                errors=_network_form_errors(exc.description), form_error=exc.description,
                network_id=None), exc.code
        stable_key, name = profile["key"], profile["name"]
        with sessions() as db:
            exists = db.scalar(select(Network.id).where(Network.stable_key == stable_key)) is not None
        if exists:
            return render_template("network-form.html", source="manual",
                fields=NETWORK_FIELD_DEFINITIONS, values=_network_form_values(request.form),
                errors={"key": "That network key already exists; use profile upload to update it."},
                form_error="That network key already exists. Use Import network to update an existing profile.",
                network_id=None), 409
        if request.form.get("action") != "commit":
            return render_template("network-preview.html", profile=profile,
                                   exists=False, source="manual",
                                   field_definitions=NETWORK_FIELD_DEFINITIONS)
        with sessions.begin() as db:
            db.add(Network(stable_key=stable_key, name=name, schema_version=2, source="manual",
                           **network_overrides(profile)))
            _record_change(db, current_user() or "", f"Added network profile {name}",
                           {"record": "network", "stable_key": stable_key, "operation": "create"})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("networks_page"))

    @app.post("/networks/<int:network_id>/edit")
    @write_required
    def edit_network(network_id: int):
        require_network_profiles()
        with sessions() as db:
            network = db.get(Network, network_id)
            if network is None or network.source != "manual":
                abort(404)
            stable_key = network.stable_key
        form = request.form.copy()
        form["key"] = stable_key
        try:
            profile = _network_profile_from_form(form)
        except HTTPException as exc:
            values = _network_form_values(request.form)
            values["key"] = stable_key
            return render_template("network-form.html", source="manual",
                fields=NETWORK_FIELD_DEFINITIONS, values=values,
                errors=_network_form_errors(exc.description),
                form_error=exc.description, network_id=network_id), exc.code
        if request.form.get("action") != "commit":
            return render_template("network-preview.html", profile=profile,
                exists=True, source="manual", field_definitions=NETWORK_FIELD_DEFINITIONS,
                edit_url=url_for("edit_network", network_id=network_id))
        with sessions.begin() as db:
            network = db.get(Network, network_id)
            network.name = profile["name"]
            _store_network_overrides(network, profile)
            _record_change(db, current_user() or "", f"Updated network profile {profile['name']}",
                           {"record": "network", "stable_key": stable_key, "operation": "update"})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("networks_page"))

    @app.post("/networks/<int:network_id>/delete")
    @write_required
    def delete_network(network_id: int):
        require_network_profiles()
        with sessions.begin() as db:
            network = db.get(Network, network_id)
            if network is None or network.source != "manual":
                abort(404)
            stored_settings = {row.key: row.value for row in db.scalars(select(Setting))}
            default_keys = {settings.default_network, stored_settings.get("default_network_key")}
            if network.stable_key in default_keys:
                return redirect(url_for("networks_page", error="This profile is the default network. Select a different default before removing it."))
            if db.scalar(select(Node.id).where(Node.network_id == network.id).limit(1)) is not None:
                return redirect(url_for("networks_page", error="This profile is assigned to one or more nodes. Change those assignments before removing it."))
            stable_key, name = network.stable_key, network.name
            db.delete(network)
            _record_change(db, current_user() or "", f"Removed network profile {name}",
                           {"record": "network", "stable_key": stable_key, "operation": "delete"})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        return redirect(url_for("networks_page"))

    @app.get("/files")
    @login_required
    def files():
        return render_template("files.html", filenames=GENERATED_FILES)

    @app.get("/diagnostics")
    @login_required
    def diagnostics():
        source = request.args.get("log_source", "asterisk")
        window = request.args.get("log_window", "100-lines")
        try:
            if source not in LOG_UNITS or window not in LOG_WINDOWS:
                raise ValueError("Choose a supported log source and time window.")
            if settings.demo_mode:
                log_output = f"Sample {source} service log for the selected {window} window.\nNo host logs are read in demo mode.\n"
            else:
                log_output = read_service_log(source, window)
            log_error = None
        except (OSError, ValueError) as exc:
            log_output, log_error = "", str(exc)
        with sessions() as db:
            networks = db.scalars(select(Network).order_by(Network.name)).all()
            radio_nodes = [node for node in db.scalars(select(Node).order_by(Node.node_number)).all()
                           if (node.rxchannel or "").startswith("Radio/")]
        checks = connectivity_checks(networks)
        if settings.demo_mode:
            overview = {
                "node_manager_version": __version__, "asterisk_version": "Asterisk 20.7.0-demo",
                "python_version": "Sample environment", "operating_system": "Isolated demonstration environment",
                "packages": {"asterisk": "20.7.0-demo", "asterisk-node-manager": __version__},
                "interfaces": [{"name": "demo0", "addresses": "192.0.2.10"}],
                "routes": ["default via 192.0.2.1 demo0"], "dns": "192.0.2.53",
                "uptime": "2 hours, 14 minutes", "load": "0.12 0.08 0.04",
                "memory": "512 MiB used of 2 GiB", "disk": "4 GiB used of 32 GiB",
            }
        else:
            try:
                version_task = live_tasks.submit_query(current_user() or "", "version")
                version_task_id = version_task["task_id"]
                version_label = "Loading…"
            except queue.Full:
                version_task_id = None
                version_label = "Unavailable"
            overview = system_overview(version_label)
        if settings.demo_mode:
            version_task_id = None
        return render_template("diagnostics.html", query_choices=QUERY_COMMANDS,
                               radio_nodes=radio_nodes, system=overview,
                               connectivity=checks, log_sources=LOG_UNITS,
                               log_windows=LOG_WINDOWS, log_source=source,
                               log_window=window, log_output=log_output,
                               log_error=log_error, app_version=__version__,
                               version_task_id=version_task_id)

    @app.get("/diagnostics/logs.txt")
    @login_required
    def download_diagnostic_logs():
        source = request.args.get("log_source", "")
        window = request.args.get("log_window", "")
        try:
            if source not in LOG_UNITS or window not in LOG_WINDOWS:
                raise ValueError("Choose a supported log source and time window.")
            output = (f"Sample {source} service log for the selected {window} window.\n"
                      "No host logs are read in demo mode.\n" if settings.demo_mode
                      else read_service_log(source, window))
        except (OSError, ValueError) as exc:
            abort(503, str(exc))
        return send_file(io.BytesIO(output.encode("utf-8")), as_attachment=True,
                         download_name=f"{source}-recent-logs.txt", mimetype="text/plain")

    @app.route("/files/<filename>", methods=["GET", "POST"])
    @login_required
    def edit_file(filename: str):
        if filename not in GENERATED_FILES:
            abort(404)
        if request.method == "GET":
            current = render_database(
                settings.database, network_profiles_enabled=settings.network_profiles_enabled,
                default_network=settings.default_network).get(filename, b"").decode("utf-8")
            current = _mask_secrets(current)
            return render_template("editor.html", filename=filename, content=current,
                                   preview=None, error=None, can_write=current_user() in writers())
        if current_user() not in writers():
            abort(403)
        content = _safe_hash_comments(request.form.get("content", ""))
        values, preserved = parse_config(filename, content)
        if filename == "iax.conf":
            submitted_port = next((value for section, entries in values.items()
                                   if section.split("(", 1)[0].lower() == "general"
                                   for key, value in entries.items()
                                   if key.lower() == "bindport"), None)
            with sessions() as db:
                managed_port = effective_iax_bind_port(db)
            if submitted_port is None or str(submitted_port) != managed_port:
                abort(400, "IAX bind port is managed in Settings. Update it there instead.")
        summary = {
            "settings": sum(len(entries) for entries in values.values()),
            "preserved": sum(len(lines) for lines in preserved.values()),
        }
        if request.form.get("action") == "preview":
            current = render_database(
                settings.database, network_profiles_enabled=settings.network_profiles_enabled,
                default_network=settings.default_network).get(filename, b"").decode("utf-8")
            diff = "\n".join(difflib.unified_diff(
                _mask_secrets(current).splitlines(), _mask_secrets(content).splitlines(),
                fromfile=f"current/{filename}", tofile=f"candidate/{filename}", lineterm=""))
            preview_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            return render_template("editor.html", filename=filename, content=content,
                                   preview=summary, diff=diff, preview_hash=preview_hash,
                                   has_differences=_editor_has_differences(current, content),
                                   error=None, can_write=True)
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if (request.form.get("action") != "commit" or request.form.get("confirmed") != "yes"
                or request.form.get("preview_hash") != content_hash):
            abort(400, "Preview the changes and confirm the commit")
        retired_nodes = []
        with sessions.begin() as db:
            try:
                retired_nodes = _save_config_file(db, filename, values, preserved)
            except ValueError as exc:
                abort(400, str(exc))
            _record_change(db, current_user() or "", f"Updated {filename}",
                           {"record": "configuration_file", "filename": filename,
                            "settings_count": summary["settings"],
                            "preserved_lines_count": summary["preserved"]})
        dispose_database_engine(settings.database)
        _regenerate_or_503(settings)
        for node_number, remote_node_ids in retired_nodes:
            for remote_node_id, apply_error in _apply_node_blocklist_cleanup(
                    settings, node_number, remote_node_ids):
                flash(f"Node {node_number} was removed, but blocklist cleanup for Node ID "
                      f"{remote_node_id} is pending: {apply_error}", "warning")
        return redirect(url_for("edit_file", filename=filename))

    @app.get("/backup")
    @write_required
    def backup():
        if not database_exists(settings.database):
            abort(404)
        snapshot = _sqlite_snapshot(settings.database)
        response = send_file(snapshot, as_attachment=True,
                             download_name="asterisk-node-manager.sqlite3", mimetype="application/vnd.sqlite3")
        response.direct_passthrough = False
        response.call_on_close(lambda: snapshot.unlink(missing_ok=True))
        return response

    @app.post("/restore")
    @write_required
    def restore():
        uploaded = request.files.get("database")
        if uploaded is None or not uploaded.filename:
            abort(400, "Choose a SQLite backup file")
        memory_database = is_memory_database(settings.database)
        database_path = None if memory_database else Path(settings.database)
        if database_path is not None:
            database_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=(database_path.parent if database_path else None),
                                         delete=False) as temp:
            temp_path = Path(temp.name)
            uploaded.save(temp)
        previous = _sqlite_snapshot(settings.database) if database_exists(settings.database) else None
        previous_pending_state = _pending_apply_state(settings.database)
        with sessions() as db:
            previous_blocklists, previous_blocklist_pending = blocklist_state(db)
            current_generation_row = db.get(Setting, APPLY_GENERATION_KEY)
            current_bind_port = effective_iax_bind_port(db)
            current_generation = int(current_generation_row.value) if current_generation_row else 0
        blocklist_reconciliation = []
        try:
            try:
                with sqlite3.connect(f"file:{temp_path}?mode=ro", uri=True) as conn:
                    check = conn.execute("PRAGMA integrity_check").fetchone()
                    version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
                    if check is None or check[0] != "ok" or version is None:
                        abort(400, "Backup is missing migration metadata")
            except sqlite3.Error:
                abort(400, "Backup is not a valid Asterisk Node Manager database")
            if previous is not None and database_path is not None:
                current_stat = database_path.stat()
                try:
                    os.chown(temp_path, current_stat.st_uid, current_stat.st_gid)
                except PermissionError:
                    pass
                else:
                    os.chmod(temp_path, current_stat.st_mode & 0o777)
            restore_sqlite_snapshot(settings.database, temp_path)
            dispose_database_engine(settings.database)
            try:
                upgrade_database(settings.database)
                with sessions.begin() as db:
                    blocklist_reconciliation = queue_blocklist_reconciliation(
                        db, previous_blocklists, previous_blocklist_pending)
                    restored_bind_port = effective_iax_bind_port(db)
                    restored_generation = db.get(Setting, APPLY_GENERATION_KEY)
                    if restored_generation is None:
                        db.add(Setting(key=APPLY_GENERATION_KEY, value=str(current_generation)))
                    elif int(restored_generation.value or 0) < current_generation:
                        restored_generation.value = str(current_generation)
                restart_required = (restored_bind_port != current_bind_port or
                                    (previous_pending_state or {}).get("level") == "restart")
                apply_level = "restart" if restart_required else "reload"
                _request_generation(settings, mark_pending=True, apply_level=apply_level)
            except Exception:
                if previous is not None and previous.exists():
                    restore_sqlite_snapshot(settings.database, previous)
                elif database_path is not None:
                    database_path.unlink(missing_ok=True)
                dispose_database_engine(settings.database)
                raise
        finally:
            temp_path.unlink(missing_ok=True)
            if previous is not None:
                previous.unlink(missing_ok=True)
        blocklist_failures = []
        for node_number, remote_node_id, action in blocklist_reconciliation:
            apply_error = apply_blocklist_change(node_number, remote_node_id, action)
            if apply_error:
                blocklist_failures.append(f"{node_number}/{remote_node_id}: {apply_error}")
        if blocklist_failures:
            flash("The database was restored, but some blocklist changes are still waiting for Asterisk: "
                  + "; ".join(blocklist_failures), "warning")
        elif blocklist_reconciliation:
            flash(f"Restored {len(blocklist_reconciliation)} blocklist change(s) and applied them to Asterisk.",
                  "success")
        return redirect(url_for("index"))

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/configuration-apply")
    @login_required
    def configuration_apply_state():
        return jsonify(pending_apply_state=_pending_apply_state(settings.database))

    @app.get("/api/live-operations")
    @write_required
    def live_operation_catalog():
        return {"drivers": operation_names(),
                "operations": ["list_devices", "discover_device", "discover_inventory", "read_settings", "read_signal", "set_value", "reload_driver", "reload_manager"],
                "transmit_confirmation_required": {"usbradio": ["txvoice", "txtone"]}}

    @app.post("/api/live-operations")
    @login_required
    def submit_live_operation():
        if request.content_length is not None and request.content_length > 16_384:
            return jsonify(error="Request body exceeds the 16 KiB limit."), 413
        try:
            raw_payload = request.stream.read(16_385)
            if len(raw_payload) > 16_384:
                return jsonify(error="Request body exceeds the 16 KiB limit."), 413
            payload = json.loads(raw_payload)
        except (UnicodeDecodeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            return jsonify(error="A JSON object is required."), 400
        allowed = {"driver", "operation", "node_number", "setting", "value", "confirm_transmit",
                   "confirm_force_restart",
                   "expected_devstr", "expected_serial"}
        if set(payload) - allowed:
            return jsonify(error="Unknown request fields are not allowed."), 400
        driver = payload.get("driver")
        operation = payload.get("operation")
        if driver == "asterisk":
            if not isinstance(operation, str):
                return jsonify(error="operation must be a supported Asterisk operation."), 400
            if operation == "query":
                query = payload.get("setting")
                try:
                    if query == "usbradio_signal":
                        node_number = payload.get("node_number")
                        if (not isinstance(node_number, str) or not node_number.isdecimal()
                                or not 1000 <= int(node_number) <= 2**63 - 1):
                            raise OperationError("Choose a configured USBRadio Node.")
                        node_number = int(node_number)
                        with sessions() as db:
                            node = db.scalar(select(Node).where(Node.node_number == node_number))
                            channel = node_config_values(node, _stored_defaults(db, "rpt.conf"))["rxchannel"] \
                                if node is not None else ""
                            if not channel.startswith("Radio/"):
                                raise OperationError("Choose a configured USBRadio Node.")
                            device = channel.removeprefix("Radio/") or str(node_number)
                        task = live_tasks.submit_query(current_user() or "", query,
                                                       node_number=node_number, device=device)
                    else:
                        task = live_tasks.submit_query(current_user() or "", query)
                except OperationError as exc:
                    return jsonify(error=str(exc)), 400
                except queue.Full as exc:
                    return jsonify(error=str(exc)), 503, {"Retry-After": "2"}
                return jsonify(task), 202
            if operation not in {"reload_config", "reload_manager", "restart", "force_restart"}:
                return jsonify(error="Choose a supported Asterisk control operation."), 400
            if current_user() not in writers():
                abort(403)
            if operation == "force_restart":
                if payload.get("confirm_force_restart") is not True:
                    return jsonify(error="confirm_force_restart must be true for an immediate restart."), 400
                if set(payload) - {"driver", "operation", "confirm_force_restart"}:
                    return jsonify(error="Asterisk control requests do not accept parameters."), 400
            elif set(payload) - {"driver", "operation"}:
                return jsonify(error="Asterisk control requests do not accept parameters."), 400
            baseline = _asterisk_uptime_seconds(settings) if not settings.demo_mode else 0
            if baseline is None:
                return jsonify(error="Asterisk is not responding on its control socket."), 503
            with write_lock:
                pending_state = _pending_apply_state(settings.database)
                ami_generation = None
                if operation in {"reload_config", "reload_manager", "restart", "force_restart"}:
                    with sessions() as db:
                        ami_row = db.get(Setting, AMI_APPLY_PENDING_KEY)
                        if ami_row is not None:
                            try:
                                ami_state = json.loads(ami_row.value)
                                ami_generation = (int(ami_state.get("generation", 0))
                                                  if isinstance(ami_state, dict) else 1)
                            except (TypeError, ValueError, json.JSONDecodeError):
                                ami_generation = None
                generation = (pending_state.get("generation")
                              if pending_state and operation in {"reload_config", "restart", "force_restart"}
                              else None)
                try:
                    task = live_tasks.submit_control(current_user() or "", operation, generation, baseline,
                                                     ami_apply_generation=ami_generation)
                except queue.Full as exc:
                    return jsonify(error=str(exc)), 503, {"Retry-After": "2"}
            if operation in {"restart", "force_restart"}:
                watch_restart_task(task, current_user())
            return jsonify(task), 202
        if current_user() not in writers():
            abort(403)
        if not isinstance(driver, str) or driver not in {"simpleusb", "usbradio"}:
            return jsonify(error="driver must be 'simpleusb' or 'usbradio'."), 400
        if not isinstance(operation, str) or operation not in {
                "list_devices", "discover_device", "discover_inventory", "read_settings", "read_signal", "set_value", "reload_driver"}:
            return jsonify(error="operation must be list_devices, discover_device, discover_inventory, read_settings, read_signal, set_value, or reload_driver."), 400
        node_number = payload.get("node_number")
        device = None
        if node_number is not None and (isinstance(node_number, bool)
                                        or not isinstance(node_number, int)
                                        or not 1000 <= node_number <= 2**63 - 1):
            return jsonify(error="node_number must be an integer from 1000 to 2^63 - 1."), 400
        if operation == "discover_device":
            if node_number is None:
                return jsonify(error="node_number must be an integer from 1000 to 2^63 - 1."), 400
            device = str(node_number)
        elif operation not in {"list_devices", "discover_inventory", "reload_driver"}:
            if node_number is None:
                return jsonify(error="node_number must be an integer from 1000 to 2^63 - 1."), 400
            with sessions() as db:
                node = db.scalar(select(Node).where(Node.node_number == node_number))
                if node is None:
                    return jsonify(error="Node Number is not configured."), 404
                channel = node_config_values(node, _stored_defaults(db, "rpt.conf"))["rxchannel"]
            prefix = "SimpleUSB/" if driver == "simpleusb" else "Radio/"
            if not channel.startswith(prefix):
                return jsonify(error=f"Node {node_number} is not configured for {driver}."), 400
            device = channel[len(prefix):]
        if operation == "set_value":
            if not isinstance(payload.get("setting"), str) or "value" not in payload:
                return jsonify(error="set_value requires setting and value."), 400
            expected_devstr = payload.get("expected_devstr")
            expected_serial = payload.get("expected_serial")
            if (not isinstance(expected_devstr, str) or not expected_devstr or
                    not isinstance(expected_serial, str) or
                    len(expected_devstr) > 200 or len(expected_serial) > 200 or
                    any(char in expected_devstr + expected_serial for char in "\r\n\0")):
                return jsonify(error="set_value requires the device identity from a current settings read."), 400
            confirm_transmit = payload.get("confirm_transmit", False)
            if not isinstance(confirm_transmit, bool):
                return jsonify(error="confirm_transmit must be a boolean."), 400
            if driver == "usbradio" and payload["setting"] in {"txvoice", "txtone"} \
                    and confirm_transmit is not True:
                return jsonify(error=("confirm_transmit must be true because this USBRadio "
                                      "operation keys the transmitter.")), 400
        elif (payload.get("confirm_transmit", False) is not False or
              "expected_devstr" in payload or "expected_serial" in payload):
            return jsonify(error="confirm_transmit and expected identity are only accepted for set_value."), 400
        try:
            task = live_tasks.submit(current_user() or "", driver, operation, node_number,
                                     device, payload.get("setting"), payload.get("value"),
                                     payload.get("confirm_transmit", False),
                                     payload.get("expected_devstr"), payload.get("expected_serial"))
        except queue.Full as exc:
            return jsonify(error=str(exc)), 503, {"Retry-After": "2"}
        return jsonify(task), 202

    @app.get("/api/live-operations/<task_id>")
    @login_required
    def poll_live_operation(task_id: str):
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            return jsonify(error="Task was not found."), 404
        task = live_tasks.get(task_id, current_user() or "")
        if task is None:
            return jsonify(error="Task was not found."), 404
        if task.get("driver") == "asterisk" and task.get("operation") in {"restart", "force_restart"}:
            if task.get("status") in {"succeeded", "outcome_unknown"}:
                watch_restart_task(task, current_user())
        if task.get("status") == "succeeded" and task.get("operation") == "discover_inventory":
            task["inventory_token"] = issue_usb_inventory_token(
                task, current_user() or "", live_tasks.completion_time(task_id, current_user() or ""))
        return jsonify(task)

    @app.errorhandler(HTTPException)
    def render_form_error(error):
        """Keep common validation/conflict failures inside the styled form."""
        endpoint = request.endpoint
        if request.method != "POST" or error.code not in {400, 409}:
            return error
        if endpoint == "node_configuration":
            if current_user() is None:
                return error
            node_id = request.view_args.get("node_id") if request.view_args else None
            with sessions() as db:
                node = db.get(Node, node_id) if node_id is not None else None
                if node is None:
                    return error
                node_number, node_name = node.node_number, node.name
                conflicts = {driver: _usb_assignment_conflicts(db, node, driver)
                             for driver in ("simpleusb", "usbradio")}
                assignments = {driver: _active_usb_assignments(db, driver)
                               for driver in ("simpleusb", "usbradio")}
            driver = ("simpleusb" if request.form.get("rxchannel", "").startswith("SimpleUSB/") else
                      "usbradio" if request.form.get("rxchannel", "").startswith("Radio/") else "")
            prefix = "simpleusb_" if driver == "simpleusb" else "usbradio_"
            groups = node_field_groups(node_number, request.form, request_locale(),
                                       include_other_interfaces=True)
            return render_template("node-configuration.html", node_id=node_id,
                node_number=node_number, node_name=node_name,
                groups=[group for group in groups if not group["advanced"]],
                advanced_groups=[group for group in groups if group["advanced"]],
                advanced_view=request.form.get("advanced_view") == "yes",
                can_write=current_user() in writers(),
                errors={"form": error.description, "usb_assignment_action": error.description},
                usb_driver=driver, usb_inventory_token=request.form.get("usb_inventory_token", ""),
                usb_assignment_action=request.form.get("usb_assignment_action", ""),
                usb_assignment_owner=request.form.get("usb_assignment_owner", ""),
                usb_devstr=request.form.get(prefix + "devstr", "") if driver else "",
                usb_serial=request.form.get(prefix + "serial", "") if driver else "",
                usb_conflicts=conflicts.get(driver, []), usb_assignments=assignments.get(driver, [])), error.code
        if endpoint == "edit_file":
            if current_user() is None:
                return error
            filename = request.view_args.get("filename") if request.view_args else ""
            return render_template("editor.html", filename=filename,
                content=request.form.get("content", ""), preview=None, error=error.description,
                can_write=current_user() in writers()), error.code
        return error

    return app


def _request_generation(settings: Settings, *, mark_pending: bool = False,
                        apply_level: str = "reload") -> None:
    if settings.demo_mode:
        _write_demo_files(settings.demo_output_directory, render_database(
            settings.database, network_profiles_enabled=settings.network_profiles_enabled,
            default_network=settings.default_network))
        if mark_pending:
            _mark_pending_apply(settings.database, apply_level)
        return
    request_data = json.dumps({"operation": "generate"}).encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(30)
        client.connect(str(settings.writer_socket))
        client.sendall(request_data + b"\n")
        response = _read_writer_response(client)
    if not response.get("ok"):
        raise OSError(response.get("error", "configuration generation failed"))
    if mark_pending:
        _mark_pending_apply(settings.database, apply_level)


def _peer_dns_refresh_worker(settings: Settings, stopping: threading.Event) -> None:
    """Refresh DNS-backed peer mappings and publish generated changes."""
    pending: set[str] = set()
    while not stopping.is_set():
        try:
            pending.update(refresh_dns_mappings(settings.database))
            if pending:
                with database_write_lock(settings.database):
                    _request_generation(settings, mark_pending=True)
                # Do not reload Asterisk here. Revisit automatic reload and its
                # permission boundary when ADR 0016 is implemented.
                logger.info("Published peer DNS changes for Node IDs: %s",
                            ", ".join(sorted(pending)))
                pending.clear()
        except Exception:
            logger.exception("Peer DNS refresh failed")
        if stopping.wait(settings.dns_refresh_interval):
            break


def _request_authentication(settings: Settings, username: str, password: str) -> bool:
    if settings.demo_mode:
        return username == DEMO_USERNAME
    request_data = json.dumps({"operation": "authenticate", "username": username,
                               "password": password, "service": settings.pam_service}).encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(15)
        client.connect(str(settings.writer_socket))
        client.sendall(request_data + b"\n")
        response = _read_writer_response(client)
    return bool(response.get("authenticated"))


def _request_diagnostic(settings: Settings, command: str) -> str:
    query = next((name for name, registered in QUERY_COMMANDS.items() if registered == command), None)
    if query is None:
        raise OperationError("Diagnostic command is not allowed.")
    if settings.demo_mode:
        return query_demo_asterisk(query)
    return AsteriskSocket(settings.asterisk_socket).run(command)


def _demo_diagnostic(command: str) -> str:
    query = next((name for name, registered in QUERY_COMMANDS.items() if registered == command), None)
    if query is None:
        return "No demonstration output for this command.\n"
    return query_demo_asterisk(query)


def _write_demo_files(directory: Path, files: dict[str, bytes]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    originals: dict[str, bytes | None] = {}
    staged: dict[str, Path] = {}
    try:
        for name, content in files.items():
            if Path(name).name != name:
                raise ValueError("unsafe generated filename")
            target = directory / name
            originals[name] = target.read_bytes() if target.exists() else None
            with tempfile.NamedTemporaryFile(dir=directory, prefix=f".{name}.", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o644)
            staged[name] = temporary
        for name, temporary in staged.items():
            os.replace(temporary, directory / name)
    except Exception:
        for name, original in originals.items():
            target = directory / name
            if original is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(original)
        raise
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def _safe_local_redirect(target: str | None) -> str | None:
    if not target:
        return None
    parsed = urlsplit(target)
    if (parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//")
            or "\\" in target or any(ord(char) < 32 for char in target)):
        return None
    return target


def _network_profile_from_form(form) -> dict:
    profile = {"schema_version": 2, "key": form.get("key", "").strip(),
               "name": form.get("name", "").strip()}
    for definition in NETWORK_FIELD_DEFINITIONS:
        key = definition["key"]
        raw = form.get(key, "")
        if definition["type"] == "boolean":
            profile[key] = raw in {"true", "yes", "1", "on"}
        elif definition["type"] == "number":
            try:
                profile[key] = int(raw)
            except (TypeError, ValueError):
                profile[key] = raw
        else:
            profile[key] = raw.strip()
    try:
        return parse_network_profile(profile)
    except ValueError as exc:
        abort(400, str(exc))


def _network_form_values(form) -> dict:
    values = {"key": form.get("key", ""), "name": form.get("name", "")}
    for definition in NETWORK_FIELD_DEFINITIONS:
        key = definition["key"]
        raw = form.get(key, NETWORK_DEFAULTS[key])
        if definition["type"] == "boolean":
            values[key] = raw in {"true", "yes", "1", "on", True}
        else:
            values[key] = raw
    return values


def _network_form_errors(message: str) -> dict[str, str]:
    for definition in NETWORK_FIELD_DEFINITIONS:
        key = definition["key"]
        if message.startswith(f"{key} ") or message == key:
            return {key: message}
    if "key" in message.lower():
        return {"key": message}
    if "name" in message.lower():
        return {"name": message}
    return {}


def _store_network_overrides(network: Network, profile: dict) -> None:
    overrides = network_overrides(profile)
    for key in NETWORK_DEFAULTS:
        setattr(network, key, overrides.get(key))


def _read_writer_response(client: socket.socket) -> dict:
    chunks = bytearray()
    try:
        while True:
            chunk = client.recv(16384)
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > 1_048_576:
                raise OSError("writer response exceeds the 1 MiB limit")
        if not chunks:
            raise OSError("writer closed the connection without a response")
        response = json.loads(chunks.decode("utf-8"))
        if not isinstance(response, dict):
            raise OSError("writer returned a non-object response")
        return response
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if isinstance(exc, OSError):
            raise
        raise OSError("invalid or incomplete response from writer") from exc


def _sqlite_snapshot(database: str | Path) -> Path:
    return sqlite_snapshot(database)


def _record_change(db, actor: str, summary: str, details: dict | None = None) -> None:
    latest = db.scalar(select(func.max(Change.revision))) or 0
    db.add(Change(actor=actor, summary=summary, revision=latest + 1, details=details or {}))


def _configuration_changes(existing: dict, values: dict,
                           secret_keys: set[str] | None = None) -> list[dict]:
    """Describe only normalized settings that differ, without exposing secrets."""
    changes = []
    for key in sorted(values):
        old_value = "" if existing.get(key) is None else str(existing.get(key, ""))
        new_value = "" if values[key] is None else str(values[key])
        if old_value == new_value:
            continue
        definition = NODE_CONFIG_FIELDS.get(key, {})
        secret = bool(definition.get("secret") or is_secret_key(key) or
                      key in (secret_keys or set()))
        changes.append({
            "key": key,
            "old_value": "[redacted]" if secret else old_value,
            "new_value": "[redacted]" if secret else new_value,
            "redacted": secret,
        })
    return changes


def _stored_defaults(db, filename: str) -> dict[str, str]:
    primary_rows = db.scalars(select(ConfigValue).where(
        ConfigValue.file_name == filename,
        ConfigValue.section.in_(("node-main", "node-main(!)")))).all()
    custom_rows = db.scalars(select(CustomValue).where(
        CustomValue.file_name == filename,
        CustomValue.section.in_(("node-main", "node-main(!)")))).all()
    defaults = {row.key: row.value for row in primary_rows}
    defaults.update({row.key: row.value for row in custom_rows})
    return defaults


def _save_config_file(db, filename: str, values: dict, preserved: dict) -> list[tuple[int, set[str]]]:
    prior_values = {(row.section, row.key): row for row in
                    db.scalars(select(ConfigValue).where(ConfigValue.file_name == filename))}
    prior_values.update({(row.section, row.key): row for row in
                         db.scalars(select(CustomValue).where(CustomValue.file_name == filename))})
    submitted_defaults = {row.key: row.value for row in db.scalars(select(ConfigValue).where(
        ConfigValue.file_name == filename,
        ConfigValue.section.in_(("node-main", "node-main(!)")))).all()}
    submitted_defaults.update({key: value for section, entries in values.items()
                               if section in {"node-main", "node-main(!)"}
                               for key, value in entries.items()})
    prior_custom = {}
    for row in db.scalars(select(CustomLine).where(CustomLine.file_name == filename)
                          .order_by(CustomLine.section, CustomLine.line_number)):
        prior_custom.setdefault(row.section, []).append(row.content)
    default_lines = Counter(
        (row.section, row.content.strip())
        for row in db.scalars(select(CustomLine).where(
            CustomLine.file_name == filename, CustomLine.is_default.is_(True)))
        if row.content.strip())
    managed_peer_ids = ({node_id for node_id in db.scalars(select(PeerMapping.node_id)).all()}
                        if filename == "rpt.conf" else set())
    retired_nodes = []
    db.query(CustomValue).filter_by(file_name=filename).delete()
    db.query(CustomLine).filter_by(file_name=filename, is_default=False).delete()
    sections_with_codec_directives = {
        section for section, lines in preserved.items()
        if any(re.match(r"^\s*(?:allow|disallow)\s*(?:=>|=)", line, re.IGNORECASE)
               for line in lines)
    }
    for default_line in db.scalars(select(CustomLine).where(
            CustomLine.file_name == filename, CustomLine.is_default.is_(True))):
        if re.match(r"^\s*(?:allow|disallow)\s*(?:=>|=)",
                    default_line.content, re.IGNORECASE):
            default_line.is_deleted = default_line.section in sections_with_codec_directives
    if filename == "rpt.conf":
        existing_nodes = {str(node.node_number): node for node in db.scalars(select(Node))}
        retained: set[str] = set()
        for section, entries in values.items():
            if section.isdigit():
                retained.add(section)
                node = existing_nodes.get(section)
                if node is None:
                    if _has_pending_blocklist_cleanup(db, int(section)):
                        raise ValueError(
                            f"Node ID {section} still has pending blocklist cleanup; retry Asterisk updates before reuse")
                    node = Node(node_number=int(section), name=f"Node {section}")
                    db.add(node)
                apply_node_config_values(node, entries, submitted_defaults)
                for key, value in entries.items():
                    if key in NODE_CONFIG_FIELDS:
                        continue
                    previous = prior_values.get((section, key))
                    if value == SECRET_VALUE and previous is not None and previous.secret:
                        value = previous.value
                    _set_custom_value(db, filename, section, key, value)
                continue
            for key, value in entries.items():
                previous = prior_values.get((section, key))
                if section == "nodes" and key in managed_peer_ids:
                    # The rendered peer line is owned by PeerMapping. Keep any
                    # pre-existing manual fallback, but never persist the rendered
                    # managed value as an independent custom entry.
                    if isinstance(previous, CustomValue):
                        _set_custom_value(db, filename, section, key, previous.value)
                    continue
                if value == SECRET_VALUE and previous is not None and previous.secret:
                    value = previous.value
                _set_custom_value(db, filename, section, key, value)
        for section, node in existing_nodes.items():
            if section not in retained:
                retired_nodes.append((node.node_number,
                                      _queue_node_blocklist_cleanup(db, node.node_number)))
                db.delete(node)
    else:
        usb_fields = node_fields_for_file("simpleusb.conf")
        radio_fields = node_fields_for_file("usbradio.conf")
        for section, entries in values.items():
            if filename in {"simpleusb.conf", "usbradio.conf"} and section.isdigit():
                node = db.query(Node).filter_by(node_number=int(section)).one_or_none()
                if node is None:
                    if _has_pending_blocklist_cleanup(db, int(section)):
                        raise ValueError(
                            f"Node ID {section} still has pending blocklist cleanup; retry Asterisk updates before reuse")
                    node = Node(node_number=int(section), name=f"Node {section}")
                    db.add(node)
                is_radio = filename == "usbradio.conf"
                known_fields = radio_fields if is_radio else usb_fields
                relation_name = "usbradio_settings" if is_radio else "simpleusb_settings"
                settings_type = USBRadioSettings if is_radio else SimpleUSBSettings
                typed = getattr(node, relation_name)
                if typed is None:
                    typed = settings_type()
                    setattr(node, relation_name, typed)
                typed_values = {}
                for key, value in entries.items():
                    if key not in known_fields:
                        previous = prior_values.get((section, key))
                        if value == SECRET_VALUE and previous is not None and previous.secret:
                            value = previous.value
                        _set_custom_value(db, filename, section, key, value)
                    else:
                        typed_values[key] = value
                apply_interface_config_values(typed, filename, typed_values,
                                              submitted_defaults)
                continue
            for key, value in entries.items():
                previous = prior_values.get((section, key))
                if value == SECRET_VALUE and previous is not None and previous.secret:
                    value = previous.value
                _set_custom_value(db, filename, section, key, value)
    structured_lines = {}
    for section, lines in preserved.items():
        original_registrations = [line for line in prior_custom.get(section, [])
                                  if re.match(r"^\s*register\s*=>", line, re.IGNORECASE)]
        registration_index = 0
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(";") or (
                    stripped.startswith("#") and not is_asterisk_include(line)):
                baseline_key = (section, stripped)
                if default_lines[baseline_key]:
                    default_lines[baseline_key] -= 1
                    continue
                db.add(CustomLine(file_name=filename, section=section, line_number=index,
                                  content=line, is_default=False))
                continue
            is_structured = ((filename == "modules.conf" and parse_module_directive(line))
                             or (filename == "extensions.conf" and parse_extension_rule(line)))
            if is_structured:
                structured_lines.setdefault(section, []).append(line)
                continue
            if re.match(r"^\s*register\s*=>", line, re.IGNORECASE):
                if re.match(r"^\s*register\s*=>\s*\[hidden\]\s*$", line, re.IGNORECASE):
                    if registration_index >= len(original_registrations):
                        raise ValueError("A hidden registration could not be matched to its original value")
                    line = original_registrations[registration_index]
                registration_index += 1
            if (re.match(r"^\s*(?:allow|disallow)\s*(?:=>|=)", line, re.IGNORECASE)
                    and section in sections_with_codec_directives):
                db.add(CustomLine(file_name=filename, section=section, line_number=index,
                                  content=line, is_default=False))
                continue
            baseline_key = (section, line.strip())
            if default_lines[baseline_key]:
                default_lines[baseline_key] -= 1
                continue
            db.add(CustomLine(file_name=filename, section=section, line_number=index, content=line,
                              is_default=False))
    if filename in {"modules.conf", "extensions.conf"}:
        save_structured_lines(db, filename, structured_lines, replace_defaults=True)
    return retired_nodes


def _mask_secrets(text: str) -> str:
    masked = []
    for line in text.splitlines():
        assignment = _parse_assignment_line(line)
        if assignment is not None:
            indent, comment, key, separator, value, _value_start = assignment
            if is_secret_key(key) and value.strip():
                line = f"{indent}{comment}{key} {separator} {SECRET_VALUE}"
        masked.append(line)
    return "\n".join(masked) + ("\n" if text.endswith("\n") else "")


def _parse_assignment_line(line: str):
    """Split a config assignment in one linear scan, including commented assignments."""
    indent_length = len(line) - len(line.lstrip())
    indent = line[:indent_length]
    remainder = line[indent_length:]
    comment = ""
    if remainder.startswith((";", "#")):
        comment = remainder[0]
        remainder = remainder[1:]
        whitespace_length = len(remainder) - len(remainder.lstrip())
        comment += remainder[:whitespace_length]
        remainder = remainder[whitespace_length:]
    arrow_index = remainder.find("=>")
    equal_index = remainder.find("=")
    if arrow_index >= 0 and (equal_index < 0 or arrow_index <= equal_index):
        separator, separator_index = "=>", arrow_index
    elif equal_index >= 0:
        separator, separator_index = "=", equal_index
    else:
        return None
    key = remainder[:separator_index].rstrip()
    value_start = separator_index + len(separator)
    while value_start < len(remainder) and remainder[value_start].isspace():
        value_start += 1
    value = remainder[value_start:]
    full_value_start = len(indent) + len(comment) + value_start
    return indent, comment, key, separator, value, full_value_start


def _editor_has_differences(current: str, candidate: str) -> bool:
    """Compare editor text while treating the displayed secret marker as unchanged."""
    current_sections = {}
    section = ""
    normalized_current = []
    for line in current.splitlines():
        header = re.match(r"^\s*\[([^]]+)\]", line)
        if header:
            section = header.group(1)
            normalized_current.append(line)
            continue
        assignment = _parse_assignment_line(line)
        if assignment and is_secret_key(assignment[2]):
            indent, comment, key, separator, value, _value_start = assignment
            current_sections.setdefault((section, key, separator), []).append(value)
            line = f"{indent}{comment}{key} {separator} {value}"
        normalized_current.append(line)
    normalized = []
    secret_occurrences = {}
    section = ""
    for line in candidate.splitlines():
        header = re.match(r"^\s*\[([^]]+)\]", line)
        if header:
            section = header.group(1)
            normalized.append(line)
            continue
        assignment = _parse_assignment_line(line)
        if assignment and is_secret_key(assignment[2]):
            indent, comment, key, separator, value, value_start = assignment
            secret_key = (section, key, separator)
            occurrence = secret_occurrences.get(secret_key, 0)
            old_values = current_sections.get(secret_key, [])
            secret_occurrences[secret_key] = occurrence + 1
            if value.strip() == SECRET_VALUE:
                if occurrence < len(old_values):
                    line = line[:value_start] + old_values[occurrence]
                    assignment = _parse_assignment_line(line)
                    indent, comment, key, separator, value, _value_start = assignment
            line = f"{indent}{comment}{key} {separator} {value}"
        normalized.append(line)
    normalized_current_text = "\n".join(normalized_current) + ("\n" if current.endswith("\n") else "")
    normalized_text = "\n".join(normalized) + ("\n" if candidate.endswith("\n") else "")
    return normalized_current_text != normalized_text


def _safe_hash_comments(text: str) -> str:
    """Keep hash comments as comments; only Asterisk include directives stay active."""
    safe_lines = []
    for line in text.splitlines():
        indent_length = len(line) - len(line.lstrip())
        indent, content = line[:indent_length], line[indent_length:]
        if content.startswith("#") and not re.match(r"#(?:try)?include\b", content, re.IGNORECASE):
            line = f"{indent};{content}"
        safe_lines.append(line)
    return "\n".join(safe_lines) + ("\n" if text.endswith("\n") else "")


def _set_custom_value(db, filename: str, section: str, key: str, value: str) -> None:
    """Store only values that differ from the primary database setting."""
    primary = db.scalar(select(ConfigValue).where(
        ConfigValue.file_name == filename, ConfigValue.section == section,
        ConfigValue.key == key))
    if primary is not None and primary.value == value:
        return
    db.add(CustomValue(file_name=filename, section=section, key=key, value=value,
                       secret=is_secret_key(key)))


def _regenerate_or_503(settings: Settings, *, apply_level: str = "reload") -> None:
    try:
        _request_generation(settings, mark_pending=True, apply_level=apply_level)
    except OSError as exc:
        abort(503, f"Configuration change was rolled back because file generation failed: {exc}. Retry the change or run `astnode generate` as root after resolving the writer error.")


def _read_secret(path: Path, demo_mode: bool = False) -> str:
    try:
        value = path.read_text().strip()
        if value:
            return value
    except OSError:
        pass
    if demo_mode:
        return "demo-mode-only-session-key-change-me"
    if os.environ.get("ASTERISK_NODE_MANAGER_DEV") == "1":
        return "development-only-change-me"
    raise RuntimeError(f"Missing Flask secret key: {path}")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load_settings()
    mode = "demo" if settings.demo_mode else "normal"
    logger.info("Starting node-manager web service in %s mode", mode)
    app = create_app(settings)
    if not settings.demo_mode:
        _request_generation(settings)
    stopping = threading.Event()
    refresh_thread = None
    if not settings.demo_mode:
        refresh_thread = threading.Thread(target=_peer_dns_refresh_worker,
                                          args=(settings, stopping),
                                          name="peer-dns-refresh", daemon=True)
        refresh_thread.start()
    logger.info("Listening on http://%s:%d", settings.listen_address, settings.port)
    # Containers can run this process as PID 1, where default SIGTERM handling
    # is ignored by Linux. Handle both Docker's stop signal and terminal Ctrl+C.
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)
    try:
        serve(app, host=settings.listen_address, port=settings.port)
    finally:
        stopping.set()
        if refresh_thread is not None:
            refresh_thread.join(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
