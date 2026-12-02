"""Bounded single-worker task queue and TTL/LRU polling state."""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .base import OperationError
from .registry import (DRIVERS, execute_asterisk_control, execute_asterisk_query,
                       execute_operation)
from .queries import QUERY_COMMANDS, query_demo_asterisk


logger = logging.getLogger(__name__)
TASK_TTL_SECONDS = 60 * 60
TASK_CAPACITY = 500
QUEUE_CAPACITY = 100


@dataclass(frozen=True)
class TaskRequest:
    task_id: str
    actor: str
    driver: str
    operation: str
    node_number: int | None
    device: str | None
    setting: str | None
    value: object
    confirm_transmit: bool = False
    expected_devstr: str | None = None
    expected_serial: str | None = None
    apply_generation: int | None = None
    ami_apply_generation: int | None = None


class LiveTaskQueue:
    def __init__(self, asterisk_socket: Path, demo_mode: bool = False,
                 clock: Callable[[], float] = time.monotonic,
                 binding_validator: Callable[[TaskRequest], None] | None = None,
                 demo_saved_values: Callable[[str, str], dict[str, int] | None] | None = None,
                 demo_configured_devices: Callable[[str], list[str]] | None = None):
        self.asterisk_socket = asterisk_socket
        self.demo_mode = demo_mode
        self.clock = clock
        self.binding_validator = binding_validator
        self.demo_saved_values = demo_saved_values
        self.demo_configured_devices = demo_configured_devices
        self.completion_callback: Callable[[TaskRequest, str], None] | None = None
        self._queue: queue.Queue[TaskRequest] = queue.Queue(maxsize=QUEUE_CAPACITY)
        self._tasks: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.RLock()
        self._demo_defaults = {
            ("simpleusb", "1000"): {"rx": 500, "txa": 500, "txb": 500},
            ("simpleusb", "1001"): {"rx": 500, "txa": 500, "txb": 500},
            ("usbradio", "1002"): {
                "rxlevel": 500, "rxsquelch": 500, "txvoice": 500, "txtone": 200,
                "auxvoice": 500, "txslimsp": 9000,
            },
        }
        self._demo_driver_defaults = {
            "simpleusb": {"rx": 500, "txa": 500, "txb": 500},
            "usbradio": {
                "rxlevel": 500, "rxsquelch": 500, "txvoice": 500, "txtone": 200,
                "auxvoice": 500, "txslimsp": 9000,
            },
        }
        self._demo_values = {key: value.copy() for key, value in self._demo_defaults.items()}
        self._thread = threading.Thread(target=self._work, name="asterisk-live-operations", daemon=True)
        self._thread.start()

    def submit(self, actor: str, driver: str, operation: str, node_number: int | None,
               device: str | None, setting: str | None, value: object,
               confirm_transmit: bool = False, expected_devstr: str | None = None,
               expected_serial: str | None = None,
               apply_generation: int | None = None,
               ami_apply_generation: int | None = None) -> dict:
        if driver == "usbradio" and operation == "set_value" \
                and setting in {"txvoice", "txtone"} and not confirm_transmit:
            raise OperationError("confirm_transmit is required because this setting keys the transmitter.")
        self._expire()
        task_id = uuid.uuid4().hex
        now = self.clock()
        record = {
            "task_id": task_id,
            "actor": actor,
            "driver": driver,
            "operation": operation,
            "node_number": node_number,
            "apply_generation": apply_generation,
            "ami_apply_generation": ami_apply_generation,
            "baseline_uptime": value if driver == "asterisk" and operation in {"restart", "force_restart"} else None,
            "status": "queued",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "_updated_monotonic": now,
        }
        task = TaskRequest(task_id, actor, driver, operation, node_number, device, setting, value,
                           confirm_transmit, expected_devstr, expected_serial, apply_generation,
                           ami_apply_generation)
        with self._lock:
            try:
                self._queue.put_nowait(task)
            except queue.Full as exc:
                raise queue.Full("Live operation queue is full; retry shortly.") from exc
            self._tasks[task_id] = record
            self._trim()
            public_record = self._public(record)
        self._audit("queued", record)
        return public_record

    def submit_query(self, actor: str, query: str, *, node_number: int | None = None,
                     device: str | None = None) -> dict:
        """Queue a named Asterisk query or registered USBRadio signal read."""
        if not isinstance(query, str):
            raise OperationError("Choose a supported read-only Asterisk query.")
        if query == "usbradio_signal":
            if node_number is None:
                raise OperationError("Choose a configured USBRadio Node.")
            selected_device = device or str(node_number)
            return self.submit(actor, "usbradio", "read_signal", node_number,
                               selected_device, None, None)
        if query not in QUERY_COMMANDS:
            raise OperationError("Choose a supported read-only Asterisk query.")
        return self.submit(actor, "asterisk", "query", None, None, query, None)

    def submit_control(self, actor: str, operation: str, apply_generation: int | None,
                       baseline_uptime: int | None = None, *,
                       ami_apply_generation: int | None = None) -> dict:
        """Queue one registered Asterisk reload or restart action."""
        if operation not in {"reload_config", "reload_manager", "restart", "force_restart"}:
            raise OperationError("Choose a supported Asterisk control operation.")
        return self.submit(actor, "asterisk", operation, None, None, None, baseline_uptime,
                           apply_generation=apply_generation,
                           ami_apply_generation=ami_apply_generation)

    def get(self, task_id: str, actor: str) -> dict | None:
        self._expire()
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None or record["actor"] != actor:
                return None
            self._tasks.move_to_end(task_id)
            return self._public(record)

    def completion_time(self, task_id: str, actor: str) -> float | None:
        """Return the monotonic completion time for an actor-owned terminal task."""
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None or record["actor"] != actor:
                return None
            return record.get("_completed_monotonic")

    def _work(self) -> None:
        while True:
            task = self._queue.get()
            with self._lock:
                record = self._tasks.get(task.task_id)
                if record is None:
                    self._queue.task_done()
                    continue
                record["status"] = "running"
                record["updated_at"] = datetime.now(timezone.utc).isoformat()
                record["_updated_monotonic"] = self.clock()
            self._audit("started", record)
            try:
                if self.demo_mode:
                    if task.driver == "asterisk" and task.operation in {
                            "reload_config", "reload_manager", "restart", "force_restart"}:
                        result = {"output": "Simulated Asterisk control operation completed.",
                                  "simulated": True}
                    elif task.operation == "set_value" and task.expected_devstr is not None:
                        identity = self._mock(replace(task, operation="read_settings"))
                        self._verify_identity(task, identity.get("output", ""))
                        result = self._mock(task)
                        result["simulated"] = True
                    else:
                        result = self._mock(task)
                        result["simulated"] = True
                else:
                    if task.operation in {"read_settings", "read_signal", "set_value"} \
                            and self.binding_validator is not None:
                        self.binding_validator(task)
                    if task.operation == "set_value" and task.expected_devstr is not None:
                        identity = execute_operation(self.asterisk_socket, task.driver,
                                                     "read_settings", task.node_number, task.device)
                        self._verify_identity(task, identity.get("output", ""))
                    if task.driver == "asterisk" and task.operation == "query":
                        result = execute_asterisk_query(self.asterisk_socket, task.setting or "")
                    elif task.driver == "asterisk" and task.operation in {
                            "reload_config", "reload_manager", "restart", "force_restart"}:
                        result = execute_asterisk_control(self.asterisk_socket, task.operation)
                    else:
                        result = execute_operation(self.asterisk_socket, task.driver, task.operation,
                                                   task.node_number, task.device, task.setting, task.value)
                with self._lock:
                    completed = self.clock()
                    record.update(status="succeeded", result=result,
                                  updated_at=datetime.now(timezone.utc).isoformat(),
                                  _updated_monotonic=completed,
                                  _completed_monotonic=completed)
                    self._tasks.move_to_end(task.task_id)
                    if task.operation == "set_value":
                        record.update(persisted=False,
                                      warning=self._temporary_warning(task.driver, task.setting))
                        if task.driver == "usbradio" and task.setting in {"txvoice", "txtone"}:
                            record["transmission_warning"] = (
                                "This operation keys the transmitter and sends a 1 kHz test tone "
                                "for about five seconds."
                            )
                    elif task.operation == "reload_driver":
                        record["warning"] = (
                            "Reloading the driver reapplies saved configuration (or the demo "
                            "baseline) and can discard unsaved live tuning changes."
                        )
                    elif task.driver == "asterisk" and task.operation == "restart":
                        record["warning"] = "A graceful restart waits for active calls to finish."
                    elif task.driver == "asterisk" and task.operation == "force_restart":
                        record["warning"] = "An immediate restart ends active calls."
                    self._trim()
                self._audit("succeeded", record)
                if self.completion_callback is not None:
                    try:
                        self.completion_callback(task, "succeeded")
                    except Exception:
                        logger.exception("Live operation completion callback failed")
            except Exception as exc:
                outcome_unknown = isinstance(exc, OperationError) and exc.outcome_unknown
                with self._lock:
                    completed = self.clock()
                    record.update(status="outcome_unknown" if outcome_unknown else "failed", error=str(exc),
                                  updated_at=datetime.now(timezone.utc).isoformat(),
                                  _updated_monotonic=completed,
                                  _completed_monotonic=completed)
                    if outcome_unknown:
                        record["warning"] = (
                            "The command may have changed live Asterisk state. Read the current settings "
                            "before deciding whether to retry."
                        )
                    self._tasks.move_to_end(task.task_id)
                    self._trim()
                self._audit("outcome_unknown" if outcome_unknown else "failed", record, error=str(exc))
                if self.completion_callback is not None:
                    try:
                        self.completion_callback(task, "outcome_unknown" if outcome_unknown else "failed")
                    except Exception:
                        logger.exception("Live operation completion callback failed")
            finally:
                self._queue.task_done()

    def _mock(self, task: TaskRequest) -> dict:
        if task.driver == "asterisk" and task.operation == "query":
            return {"output": query_demo_asterisk(task.setting or "")}
        if task.operation == "list_devices":
            if task.driver == "simpleusb":
                return {"output": (
                    "Device [1000] is assigned to device=hw:2,0 card=2\n"
                    "Device [1001] is assigned to device=unassigned card=-1"
                )}
            return {"output": "Device [1002] is assigned to device=hw:3,0 card=3"}
        if task.operation == "discover_inventory":
            listing = self._mock(replace(task, operation="list_devices"))["output"]
            devices = []
            for match in re.finditer(r"^Device\s*\[(\d+)\]\s+is assigned to device=([^\s]+)",
                                     listing, re.MULTILINE):
                if match.group(2) == "unassigned":
                    continue
                number = int(match.group(1))
                detail = self._mock(replace(task, operation="read_settings", node_number=number,
                                            device=str(number)))["output"]
                devstr = re.search(r"^Device String is (.+)$", detail, re.MULTILINE | re.IGNORECASE)
                serial = re.search(r"^Device Serial is (.+)$", detail, re.MULTILINE | re.IGNORECASE)
                devices.append({"node": number,
                                "devstr": devstr.group(1).strip() if devstr else match.group(2),
                                "serial": serial.group(1).strip() if serial else ""})
            return {"devices": devices, "complete": True}
        if task.operation == "discover_device":
            listing = self._mock(replace(task, operation="list_devices"))
            match = re.search(rf"^Device\s*\[{task.node_number}\]\s+is assigned to device=([^\s]+)",
                              listing["output"], re.MULTILINE)
            if match is None or match.group(1) == "unassigned":
                raise OperationError(f"Node {task.node_number} has no assigned {task.driver} device.")
            return self._mock(replace(task, operation="read_settings", device=str(task.node_number)))
        if task.operation == "reload_driver":
            devices = {key[1] for key in self._demo_values if key[0] == task.driver}
            if self.demo_configured_devices is not None:
                devices.update(self.demo_configured_devices(task.driver))
            for device in devices:
                key = (task.driver, device)
                restored = self._initial_demo_values(task.driver, device)
                if self.demo_saved_values is not None:
                    restored.update(self.demo_saved_values(task.driver, device) or {})
                self._demo_values[key] = restored
            module = "chan_simpleusb.so" if task.driver == "simpleusb" else "chan_usbradio.so"
            return {"output": f"Module '{module}' reloaded successfully."}
        device_key = task.device or str(task.node_number or "1000")
        state_key = (task.driver, device_key)
        if state_key not in self._demo_values:
            self._demo_values[state_key] = self._initial_demo_values(task.driver, device_key)
        values = self._demo_values[state_key]
        if task.operation == "read_settings":
            if task.driver == "simpleusb":
                return {"output": (
                    f"Active radio interface is [{task.device}]\n"
                    "Device String is hw:2,0\n"
                    f"Device Serial is DEMO-SIMPLEUSB-{task.device}\n"
                    "Card is 2\n"
                    f"Rx Level currently set to {values['rx']}\n"
                    f"Tx A Level currently set to {values['txa']}\n"
                    f"Tx B Level currently set to {values['txb']}"
                )}
            return {"output": (
                f"Active radio interface is [{task.device}]\n"
                "Device String is hw:3,0\n"
                f"Device Serial is DEMO-USBRADIO-{task.device}\n"
                "Card is 3\n"
                "Output A is currently set to voice.\n"
                "Output B is currently set to auxvoice.\n"
                f"Rx Level currently set to {values['rxlevel']}\n"
                f"Rx Squelch currently set to {values['rxsquelch']}\n"
                f"Tx Voice Level currently set to {values['txvoice']}\n"
                f"Aux Voice Level currently set to {values['auxvoice']}\n"
                f"Tx Tone Level currently set to {values['txtone']}\n"
                f"Current tx limiter setpoint: {values['txslimsp']}"
            )}
        if task.operation == "read_signal":
            if task.driver != "usbradio":
                raise OperationError("read_signal is only supported by the USBRadio driver.")
            return {"output": (
                f"Current Signal Strength is {values['rxlevel']}\n"
                f"Current Squelch setting is {values['rxsquelch']}"
            )}
        setting = task.setting or ""
        fields = DRIVERS[task.driver].tuning_fields
        if setting not in fields:
            raise OperationError(f"Unsupported {task.driver} tuning setting: {setting}.")
        minimum, maximum = fields[setting]
        if isinstance(task.value, bool) or not isinstance(task.value, int) \
                or not minimum <= task.value <= maximum:
            raise OperationError(f"{setting} must be an integer from {minimum} to {maximum}.")
        if task.driver == "simpleusb":
            values[setting] = task.value
            labels = {"rx": "RX Channel", "txa": "TX Channel A", "txb": "TX Channel B"}
            return {"output": f"Changed setting on {labels[setting]} to {task.value}"}
        values[setting] = task.value
        outputs = {
            "rxsquelch": f"Changed Squelch setting to {task.value}",
            "txvoice": (
                f"Changed txvoice setting on Channel A to {task.value}\n"
                f"Changed Tx Voice Output setting to {task.value}\n"
                f"Tone output starting on channel {task.device}...\n"
                f"Tone output ending on channel {task.device}..."
            ),
            "txtone": f"Changed Tx CTCSS modulation setting to {task.value}",
            "auxvoice": f"Changed auxvoice setting on Channel B to {task.value}",
            "txslimsp": f"Current tx limiter setpoint: {task.value}",
        }
        return {"output": outputs[setting]}

    @staticmethod
    def _verify_identity(task: TaskRequest, output: str) -> None:
        devstr = re.search(r"^Device String is (.+)$", output, re.MULTILINE | re.IGNORECASE)
        serial = re.search(r"^Device Serial is (.+)$", output, re.MULTILINE | re.IGNORECASE)
        current_devstr = devstr.group(1).strip() if devstr else ""
        current_serial = serial.group(1).strip() if serial else ""
        if (current_devstr != task.expected_devstr or
                current_serial != (task.expected_serial or "")):
            raise OperationError(
                "The radio identity changed after it was read. Read current settings again before tuning."
            )

    def _initial_demo_values(self, driver: str, device: str) -> dict[str, int]:
        """Return a complete per-device baseline for a demo driver."""
        values = self._demo_defaults.get((driver, device))
        if values is None:
            values = self._demo_driver_defaults.get(driver)
        if values is None:
            raise OperationError(f"No demo operations are available for driver {driver}.")
        return values.copy()

    @staticmethod
    def _temporary_warning(driver: str, setting: str | None) -> str:
        persistent_keys = {
            ("simpleusb", "rx"): "rxmixerset",
            ("simpleusb", "txa"): "txmixaset",
            ("simpleusb", "txb"): "txmixbset",
            ("usbradio", "rxsquelch"): "rxsquelchadj",
            ("usbradio", "txvoice"): "txmixaset or txmixbset, based on the configured output",
            ("usbradio", "txtone"): "txctcssadj",
            ("usbradio", "auxvoice"): "txmixaset or txmixbset, based on the configured output",
        }
        saved_key = persistent_keys.get((driver, setting))
        if saved_key is not None:
            persistence = f" Save the corresponding {saved_key} field in the node's web configuration to persist it."
        else:
            persistence = " This setting has no matching persistent field in the current web app."
        return ("This live change is temporary and is not saved." + persistence +
                " It remains live until an Asterisk reload is requested, which will revert the unsaved change.")

    def _expire(self) -> None:
        cutoff = self.clock() - TASK_TTL_SECONDS
        with self._lock:
            for task_id, record in list(self._tasks.items()):
                if record["status"] in {"succeeded", "failed", "outcome_unknown"} \
                        and record["_updated_monotonic"] < cutoff:
                    del self._tasks[task_id]

    def _trim(self) -> None:
        excess = len(self._tasks) - TASK_CAPACITY
        if excess <= 0:
            return
        for task_id, record in list(self._tasks.items()):
            if excess <= 0:
                break
            if record["status"] in {"succeeded", "failed", "outcome_unknown"}:
                del self._tasks[task_id]
                excess -= 1

    @staticmethod
    def _public(record: dict) -> dict:
        return {key: value for key, value in record.items()
                if key not in {"actor", "_updated_monotonic"}} | {
                    "created_at": record["created_at"], "updated_at": record["updated_at"]}

    @staticmethod
    def _audit(event: str, record: dict, **extra) -> None:
        payload = {
            "event": "asterisk_live_operation",
            "task_id": record["task_id"],
            "actor": record["actor"],
            "node_number": record["node_number"],
            "driver": record["driver"],
            "operation": record["operation"],
            "status": event,
            **extra,
        }
        logger.info("%s", json.dumps(payload, separators=(",", ":"), sort_keys=True))
