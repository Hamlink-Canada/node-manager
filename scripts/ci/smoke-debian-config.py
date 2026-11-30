#!/usr/bin/env python3
"""Smoke-check runtime configuration with Debian's installed dependencies."""

from pathlib import Path

from asterisk_node_manager.config import load_settings


settings = load_settings()
assert settings.port == 8765
assert settings.database == Path("/var/lib/asterisk-node-manager/manager.sqlite3")
print("Runtime configuration smoke test passed with Debian Dynaconf")
