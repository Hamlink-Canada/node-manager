# Asterisk Node Manager

A standalone Python application for managing Asterisk node configuration. The
repository provides a shared library, the astnode command, and a Flask web
manager. SQLAlchemy models and Alembic migrations manage the SQLite store;
bundled Jinja2 templates generate files consumed by Asterisk and apt-rpt.

The project targets Python 3.11+ and Debian 12 and 13. The application code is
licensed under GPL-3.0-or-later. The bundled Asterisk configuration baselines
are derived from AllStarLink/app_rpt and are licensed under GPL-2.0-only; see
`src/asterisk_node_manager/conf/base/README.md`. See GLOSSARY.md for project
terminology.

## Development installation

    python3 -m venv .venv
    . .venv/bin/activate
    python -m pip install -e .
    astnode --help

Install the test extra and run the full test suite with:

    python -m pip install -e '.[test]'
    python -m pytest

The database and host settings are configured in
/etc/asterisk-node-manager/config.toml after Debian package installation. A
source checkout defaults to ./node-manager.toml. The default database location
is /var/lib/asterisk-node-manager/manager.sqlite3 in a system installation.
Dynaconf reads built-in defaults, then that TOML file, then ASTNODE-prefixed
environment variables. Nested variables use double underscores, for example
ASTNODE_PATHS__DATABASE and ASTNODE_WEB__PORT. Set ASTNODE_CONFIG to
select an explicit TOML file; if that file does not exist, startup fails.

Normal mode requires an authenticated-encryption key in Dynaconf. Generate a
Fernet key with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`,
then set it as `security.encryption_key` in a protected TOML file or provide
`ASTNODE_SECURITY__ENCRYPTION_KEY`. Do not commit the key or place it in an
unprotected configuration file. Demo mode uses an ephemeral key with its
in-memory database. Debian installation creates a key in
`/etc/asterisk-node-manager/config.toml` on first install and restricts that
file to root and the application group.

The web service binds to 127.0.0.1:8765 by default. Web access uses the host
PAM service. PAM users can read configuration; write access is controlled by
the root-managed writer allowlist. Manage that allowlist with the root-only
commands astnode writers add USERNAME and astnode writers remove USERNAME.
The application packages full base configurations for every managed Asterisk
file. Database settings override matching baseline values, then the writer
replaces the managed files with the rendered configuration. It does not rely
on the host's `custom/` include directory. This includes `echolink.conf`.

Network profiles use schema version 2 with explicit registration method and
servers, status reporting URL and interval, node lookup method, DNS domain,
maximum DNS node ID length, and external node file fields. These values are
stored in separate SQLite columns; profiles do not accept an opaque config
object. The upload format is documented in docs/network-profile.schema.json.
Network profiles are disabled by default. Enable them in Dynaconf with
`networks.profiles_enabled = true` (or
`ASTNODE_NETWORKS__PROFILES_ENABLED=true`) and restart both services. In
single-network mode, choose the network in Dynaconf with
`networks.default_network` (or `ASTNODE_NETWORKS__DEFAULT_NETWORK`). When
multi-network mode is enabled from the Network profiles page, the web app can
set the default network there. On startup, the web and writer services scan
`paths.network_profiles_directory` (default
`/etc/asterisk-node-manager/networks`) for `*.json` profiles and insert or
update records by profile key. In Docker Compose, place profiles in the local
`network-profiles/` directory. The AllStarLink profile remains the only
network seeded by the database migration.

Peer mappings are managed separately from network profiles. Use the web
interface or `astnode peers add NODE_ID HOST [--port PORT]`,
`astnode peers set EXISTING_NODE_ID NODE_ID HOST [--port PORT]`,
`astnode peers delete NODE_ID`, and `astnode peers list` to manage registration
Node ID endpoints. DNS-backed
mappings are refreshed by the web service every five minutes by default;
configure `peers.dns_refresh_interval` to change the installation-wide polling
interval. A failed refresh keeps the last successful address in generated
configuration. A DNS mapping with no successful lookup is saved but omitted
from `rpt.conf` until it resolves.

Module load directives and dialplan extension rules use dedicated database
tables. The generated module list infers radio channel driver loading from
configured node interfaces. Built-in extension rules remain stored alongside
their custom overrides so a future rule editor can restore the packaged rule.

See docs/architecture.md for the local writer, PAM, migration, backup, and
import workflows.
See docs/live-operations.md for the live SimpleUSB and USBRadio operations API.
The node setup and configuration pages also provide constrained radio-device
discovery, assignment moves and swaps, live tuning, and explicit channel-driver
reload. These additions use the existing `devstr` and `serial` columns and
require no database migration; demo mode uses isolated simulated devices and
never connects to Asterisk.

The project is still net new and has no supported prior database version. Its
Alembic history is intentionally a single initial migration that creates the
current schema from scratch. Earlier development migrations were consolidated
and removed; the initial migration is not intended to upgrade databases made
with those interim schemas. Application-managed values in `config_values`,
`custom_values`, and `custom_lines` are stored as authenticated ciphertext and
decrypted by the application when needed. Existing plaintext development
databases are not migrated; initialize a fresh database after upgrading.

## Packaging

Build a wheel with `python -m build`. Debian packaging metadata and systemd
units are under `debian/` and `packaging/systemd/`.

GitHub Actions builds an `Architecture: all` Debian package on Debian 12
(Bookworm). Branch pushes publish the latest package as an Actions artifact;
deleting the branch removes its package artifacts. Publishing a GitHub Release
attaches the versioned `.deb` and a `SHA256SUMS` file to that release. Before
preparing a release, follow the checklist in `AGENTS.md`, including confirming
runtime dependency availability on Debian 12 and 13. Use
`scripts/ci/build-deb-in-bookworm.sh` to run the same Debian package build
locally.

## Docker Compose

The standard Compose file starts the web service and the privileged writer
helper as separate containers. It binds the web port to localhost and writes
generated files to `./asterisk-config` by default. Set `ASTERISK_GID` in the
environment to the numeric group ID used for Asterisk live-control access. It
defaults to `1000` for image builds and should match the host group ID; the
writer uses it for new configuration files when the directory's group ID
matches. Build the images without runtime secrets with:

    docker compose build

Before starting the services, configure the encryption key:

    export ENCRYPTION_KEY="$(python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
    docker compose up

Both services receive the same key. Keep it outside the repository and
available for future restarts and database restores.

The Compose writer does not mount the host password database. PAM can
authenticate only accounts available inside the writer container; host
operating-system accounts are supported by the native systemd deployment.
Grant web write access by adding authorized usernames to `docker/writers` or
running `docker compose exec web astnode writers add USERNAME`.

To preview the web interface without a helper, run the isolated demo Compose
file instead:

    docker compose -f compose.demo.yaml up --build

Open http://127.0.0.1:8765. The demo login is fixed to `demo` and its username
field is read-only. Demo data lives in an in-memory SQLite database and is
discarded when the service stops; generated examples are kept in a separate
volume. Diagnostics display sample output. The demo service does not start or
connect to the privileged writer helper.
Reset generated files with `docker compose -f compose.demo.yaml down -v`.
