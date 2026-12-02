Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
# Development

This document covers local development and deployment of Asterisk Node Manager.
For a plain-language overview, see [README.md](README.md).

## Requirements

- Python 3.11 or later
- Debian 12 or 13 for the supported system installation
- A running Asterisk installation for live management

The application code is licensed under GPL-3.0-or-later. The bundled Asterisk
configuration baselines are derived from AllStarLink/app_rpt and use
GPL-2.0-only; see `src/asterisk_node_manager/conf/base/README.md`.

## Set up a development environment

From this directory, create and activate a virtual environment, then install
the project in editable mode:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

The `astnode` command is then available. Install the test dependencies and run
the test suite with:

```sh
python -m pip install -e '.[test]'
python -m pytest
```

## Configuration

After Debian package installation, the main settings file is
`/etc/asterisk-node-manager/config.toml`. A source checkout looks for
`./node-manager.toml` by default. An explicit file can be selected with the
`ASTNODE_CONFIG` environment variable; startup fails if that file does not
exist. The example settings file is [`node-manager.example.toml`](node-manager.example.toml).

Settings are read in this order: built-in defaults, the TOML settings file,
then environment variables prefixed with `ASTNODE_`. Use double underscores
for nested settings. For example, `ASTNODE_WEB__PORT` sets the web port and
`ASTNODE_PATHS__DATABASE` sets the database path.

Normal operation requires an authenticated-encryption key. Generate one with
`python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`:

```sh
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Set it as `security.encryption_key` in a protected TOML file or as
`ASTNODE_SECURITY__ENCRYPTION_KEY`. Do not commit the key or store it in an
unprotected file. Debian installation creates a key in
`/etc/asterisk-node-manager/config.toml` on first install and restricts access
to root and the application group. Demo mode uses a temporary key and an
in-memory database.

The default database path for a system installation is
`/var/lib/asterisk-node-manager/manager.sqlite3`. The web service listens on
`127.0.0.1:8765` by default.

## Access and configuration changes

Web access uses the host PAM service. PAM users can view configuration. Only
usernames in the root-managed writer allowlist can make changes or download
and restore database backups. For an installed package, manage the allowlist
with:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml writers add USERNAME
sudo astnode --config /etc/asterisk-node-manager/config.toml writers remove USERNAME
```

The application generates complete configurations from its bundled baselines
and saved settings. It manages a fixed set of Asterisk configuration files,
including `echolink.conf`; it does not depend on the host's `custom/` include
directory. A configuration change is not automatically applied by reloading
Asterisk.

The node setup and configuration pages include radio-device discovery,
assignment moves and swaps, temporary live tuning, and an explicit
channel-driver reload. Live tuning changes are temporary; save the desired
values in the web application to keep them in configuration. Demo mode uses
simulated devices and does not connect to Asterisk. The radio-device features
use the existing `devstr` and `serial` fields and require no database
migration.

Module load directives and dialplan extension rules have dedicated database
tables. The generated module list infers radio channel driver loading from the
configured node interfaces. Built-in extension rules are stored alongside
custom overrides so a future rule editor can restore the packaged rule.

See [docs/architecture.md](docs/architecture.md) for details about the writer,
PAM access, migrations, backups, and configuration imports. See
[docs/live-operations.md](docs/live-operations.md) for the live SimpleUSB and
USBRadio operations API.

## Network profiles and peers

Network profiles are disabled by default. To enable them, set
`networks.profiles_enabled = true` in the TOML file or set
`ASTNODE_NETWORKS__PROFILES_ENABLED=true`, then restart both services. In
single-network mode, select the installation's network with
`networks.default_network` or `ASTNODE_NETWORKS__DEFAULT_NETWORK`. With
per-node network selection enabled, the web application can set the default.

At startup, the web and writer services read `*.json` profiles from
`paths.network_profiles_directory`, which defaults to
`/etc/asterisk-node-manager/networks`. In Docker Compose, put profile files in
the local `network-profiles/` directory. Profile schema version 2 stores the
registration method and servers, status reporting URL and interval, node
lookup method, DNS domain, maximum DNS Node ID length, and external node file
fields explicitly. The AllStarLink profile is the only profile seeded by the
database migration. The upload format is described in
[`docs/network-profile.schema.json`](docs/network-profile.schema.json).

Peer mappings are separate from network profiles. They can be managed in the
web interface or with the CLI. For a package installation, use `sudo` and pass
the installed settings file before the command:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml peers add NODE_ID HOST [--port PORT]
sudo astnode --config /etc/asterisk-node-manager/config.toml peers set EXISTING_NODE_ID NODE_ID HOST [--port PORT]
sudo astnode --config /etc/asterisk-node-manager/config.toml peers delete NODE_ID
sudo astnode --config /etc/asterisk-node-manager/config.toml peers list
```

For local development, run the virtual environment's executable with the local
settings file:

```sh
sudo .venv/bin/astnode --config node-manager.toml peers add NODE_ID HOST [--port PORT]
sudo .venv/bin/astnode --config node-manager.toml peers set EXISTING_NODE_ID NODE_ID HOST [--port PORT]
sudo .venv/bin/astnode --config node-manager.toml peers delete NODE_ID
sudo .venv/bin/astnode --config node-manager.toml peers list
```

If the encryption key is supplied through `ASTNODE_SECURITY__ENCRYPTION_KEY`,
`sudo` may remove it from the environment. Store the key in a protected TOML
settings file, or use an environment policy approved for your system to pass
that variable to `sudo`. Do not put the key directly in a command or an
unprotected file.

DNS-backed mappings refresh every five minutes by default. Set
`peers.dns_refresh_interval` to change the interval. If a refresh fails, the
last successful address remains in generated configuration. A mapping that
has never resolved is saved but left out of `rpt.conf` until it resolves.

## Docker Compose

The standard Compose setup runs the web service and privileged writer helper
in separate containers. The web port is bound to localhost; generated files
are written to `./asterisk-config` by default. Set `ASTERISK_GID` to the host
Asterisk group's numeric ID when it differs from `1000`.

Build the images:

```sh
docker compose build
```

Before starting the services, create an encryption key and keep it outside the
repository. Keep it available for future restarts and database restores:

```sh
export ENCRYPTION_KEY="$(python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
docker compose up
```

Both services use the same key. The Compose writer does not mount the host
password database, so PAM can authenticate only accounts available inside
the writer container. Host operating-system accounts are supported by the
native systemd deployment. Grant web write access by adding usernames to
`docker/writers` or by running `docker compose exec web astnode writers add USERNAME`.

To preview the interface with sample data, run the isolated demo setup:

```sh
docker compose -f compose.demo.yaml up --build
```

Then open http://127.0.0.1:8765. The demo login is `demo`, and its username
field is read-only. Its data is held in memory and discarded when the service
stops; generated examples are kept in a separate volume. Diagnostics show
sample output. The demo does not start or connect to the privileged writer
helper. Remove the demo output volume with
`docker compose -f compose.demo.yaml down -v`.

## Data and migrations

This project has no supported prior database version. Its Alembic history is
one initial migration that creates the current schema from scratch; it cannot
upgrade databases created by earlier interim development schemas.

Application-managed values in `config_values`, `custom_values`, and
`custom_lines` are stored as authenticated ciphertext. Existing plaintext
development databases are not migrated; create a fresh database after
upgrading. Backups contain encrypted values but not the encryption key. Keep
the key needed to access each backup. Key rotation and conversion of existing
plaintext development databases are not supported in this release.

Useful recovery commands:

```sh
sudo astnode init
sudo astnode generate
astnode backup PATH
sudo astnode restore PATH
```

The web interface also provides backup and restore. Restore validates the
database before replacing it and regenerates files afterward.

## Packaging and releases

Build a Python wheel with `python -m build`:

```sh
python -m build
```

Debian packaging files are under `debian/`, and systemd units are under
`packaging/systemd/`. Use `scripts/ci/build-deb-in-bookworm.sh` to run the
Debian package build locally.

GitHub Actions builds an `Architecture: all` Debian package on Debian 12.
Branch pushes publish the latest package as a workflow artifact, and deleting
a branch removes its development artifacts. Publishing a GitHub Release
attaches a versioned `.deb` package and `SHA256SUMS` file. Before preparing a
release, follow the checklist in [`AGENTS.md`](AGENTS.md), including checks for
runtime dependency availability on Debian 12 and 13.
