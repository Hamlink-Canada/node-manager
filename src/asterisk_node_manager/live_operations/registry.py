"""Explicit registry for supported live operations."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from .simpleusb import SimpleUSBOperations
from .usbradio import USBRadioOperations
from .base import AsteriskSocket, OperationContext, OperationError, validate_node_number
from .queries import execute_query


logger = logging.getLogger(__name__)
DRIVERS = {"simpleusb": SimpleUSBOperations, "usbradio": USBRadioOperations}
OPERATIONS = {"list_devices", "discover_device", "discover_inventory", "read_settings", "read_signal", "set_value", "reload_driver"}
ASTERISK_CONTROL_COMMANDS = {
    "reload_config": "core reload",
    "reload_manager": "manager reload",
    "restart": "core restart gracefully",
    "force_restart": "core restart now",
}


def operation_names() -> dict[str, tuple[str, ...]]:
    return {name: tuple(driver.tuning_fields) for name, driver in DRIVERS.items()}


def execute_operation(asterisk_socket: Path, driver: str, operation: str,
                      node_number: int | None = None, device: str | None = None,
                      setting: str | None = None, value: object = None) -> dict:
    if driver not in DRIVERS:
        raise OperationError("driver must be 'simpleusb' or 'usbradio'.")
    if operation not in OPERATIONS:
        raise OperationError(
            "operation must be list_devices, discover_device, discover_inventory, read_settings, read_signal, set_value, or reload_driver."
        )
    cli = AsteriskSocket(asterisk_socket)
    implementation = DRIVERS[driver](cli)
    if operation == "list_devices":
        return {"output": implementation.list_devices()}
    if operation == "discover_inventory":
        listing = implementation.list_devices()
        devices = []
        complete = True
        for match in re.finditer(r"^Device\s*\[(\d+)\]\s+is assigned to device=([^\s]+)",
                                 listing, re.MULTILINE):
            if match.group(2) == "unassigned":
                continue
            assigned_node = int(match.group(1))
            try:
                output = implementation.read_settings(
                    OperationContext(assigned_node, str(assigned_node)))
            except OperationError as exc:
                # A device can disappear after listing; keep other readable devices available.
                logger.debug("Skipping unavailable %s device on Node %s: %s",
                             driver, assigned_node, exc)
                complete = False
                continue
            devstr = re.search(r"^Device String is (.+)$", output, re.MULTILINE | re.IGNORECASE)
            serial = re.search(r"^Device Serial is (.+)$", output, re.MULTILINE | re.IGNORECASE)
            devices.append({"node": assigned_node,
                            "devstr": devstr.group(1).strip() if devstr else match.group(2),
                            "serial": serial.group(1).strip() if serial else ""})
        return {"devices": devices, "complete": complete}
    if operation == "reload_driver":
        return {"output": implementation.reload_driver()}
    validated_node = validate_node_number(node_number)
    if operation == "discover_device":
        listing = implementation.list_devices()
        assignment = re.search(rf"^Device\s*\[{validated_node}\]\s+is assigned to device=([^\s]+)",
                               listing, re.MULTILINE)
        if assignment is None or assignment.group(1) == "unassigned":
            raise OperationError(f"Node {validated_node} has no assigned {driver} device.")
        output = implementation.read_settings(OperationContext(validated_node, str(validated_node)))
        identity_lines = [line for line in output.splitlines()
                          if re.match(r"^(?:Active radio interface|Device String|Device Serial|Card)\b", line, re.IGNORECASE)]
        return {"output": "\n".join(identity_lines)}
    if not isinstance(device, str) or not device:
        raise OperationError("The configured interface device could not be resolved for this Node Number.")
    context = OperationContext(validated_node, device)
    if operation == "read_settings":
        return {"output": implementation.read_settings(context)}
    if operation == "read_signal":
        if driver != "usbradio":
            raise OperationError("read_signal is only supported by the USBRadio driver.")
        return {"output": implementation.read_signal(context)}
    if not isinstance(setting, str):
        raise OperationError("setting is required for set_value.")
    return {"output": implementation.set_value(context, setting, value)}


def execute_asterisk_query(asterisk_socket: Path, query: str) -> dict[str, str]:
    """Run a named read-only Asterisk query through the shared socket transport."""
    return execute_query(asterisk_socket, query)


def execute_asterisk_control(asterisk_socket: Path, operation: str) -> dict[str, str]:
    """Run one explicitly registered state-changing Asterisk command."""
    command = ASTERISK_CONTROL_COMMANDS.get(operation)
    if command is None:
        raise OperationError("Choose a supported Asterisk control operation.")
    return {"output": AsteriskSocket(asterisk_socket).run(
        command, allow_empty_response=operation in {"reload_config", "reload_manager"})}
