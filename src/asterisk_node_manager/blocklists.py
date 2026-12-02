"""Persistent blocklist state and reconciliation helpers."""

from __future__ import annotations

import json

from sqlalchemy import select

from .models import Setting


def blocklist_state(db) -> tuple[dict[int, set[str]], set[tuple[int, str]]]:
    """Return desired blocklist entries and entries awaiting live reconciliation."""
    desired: dict[int, set[str]] = {}
    pending: set[tuple[int, str]] = set()
    for row in db.scalars(select(Setting).where(Setting.key.like("denylist:%"))):
        prefix, _, node_text = row.key.partition(":")
        if prefix != "denylist" or not node_text.isdecimal():
            continue
        try:
            entries = json.loads(row.value)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(entries, dict):
            desired[int(node_text)] = {
                remote_id for remote_id in entries
                if isinstance(remote_id, str) and remote_id.isdecimal()
            }
    for row in db.scalars(select(Setting).where(Setting.key.like("denylist_pending:%"))):
        _, _, key_rest = row.key.partition(":")
        node_text, separator, remote_id = key_rest.partition(":")
        if separator and node_text.isdecimal() and remote_id.isdecimal():
            pending.add((int(node_text), remote_id))
    return desired, pending


def queue_blocklist_reconciliation(db, previous_desired: dict[int, set[str]],
                                   previous_pending: set[tuple[int, str]]) -> list[tuple[int, str, str]]:
    """Queue live blocklist writes needed to make Asterisk match the restored database."""
    desired, pending = blocklist_state(db)
    all_nodes = set(previous_desired) | set(desired)
    entries = set(previous_pending) | pending
    for node_number in all_nodes:
        entries.update((node_number, remote_id)
                       for remote_id in previous_desired.get(node_number, set())
                       | desired.get(node_number, set()))

    queued = []
    for node_number, remote_id in sorted(entries):
        was_blocked = remote_id in previous_desired.get(node_number, set())
        is_blocked = remote_id in desired.get(node_number, set())
        if was_blocked == is_blocked and (node_number, remote_id) not in previous_pending | pending:
            continue
        action = "put" if is_blocked else "delete"
        key = f"denylist_pending:{node_number}:{remote_id}"
        row = db.get(Setting, key)
        value = json.dumps({"action": action}, sort_keys=True)
        if row is None:
            db.add(Setting(key=key, value=value))
        else:
            row.value = value
        queued.append((node_number, remote_id, action))
    return queued
