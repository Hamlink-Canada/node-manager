# Runtime architecture

The SQLite database is the configuration source of truth. SQLAlchemy defines
the persistent model and Alembic upgrades the schema. The first migration
creates the schema and seeds the initial network profile.

Network profile files are discovered from the configured profile directory on
web and writer service startup. Each valid `*.json` file is upserted by its
stable profile key; invalid files are skipped and logged. Dynaconf's
`networks.profiles_enabled` option controls whether profile management and
per-node profile assignment are available. When per-node multi-network mode is
disabled, Dynaconf's `networks.default_network` selects the network used for
all nodes. When per-node multi-network mode is enabled, the default can be
selected in the web application and is stored in SQLite.

Network profiles store their registration method and server addresses, status
reporting options, and node lookup settings in explicit SQL columns. Profile
JSON uses schema version 2 and lists these fields directly; arbitrary config
objects are not stored. Status reporting and node lookup values are emitted as
per-node `rpt.conf` settings. Registration server fields describe the service
endpoint; registration directives still require credentials for each node.

Peer mappings are a separate global lookup source. Each registration Node ID
has at most one mapping to an IPv4 or IPv6 literal or DNS hostname, independent
of network profile selection. Generated `[nodes]` entries override profile DNS
or external-file lookup results for the same Node ID. DNS mappings retain the
configured hostname and last successful resolved address. The web service
checks DNS-backed rows at `peers.dns_refresh_interval` (300 seconds by
default), selecting the first address returned by the system resolver. A new
unresolved mapping is omitted from generated `rpt.conf`; after a successful
lookup, failures retain the last good address and appear in the web interface.
Address changes publish new generated files without reloading Asterisk.

The astnode CLI and Flask application use the same library and database
models. Flask templates and static assets live under the package's `web/`
directory; Asterisk configuration templates live under `conf/`.
Configuration-file edits and network profile uploads are validated and
previewed before commit. A committed change is rendered into a fixed allowlist
of Asterisk configuration filenames. Each file starts from its packaged base
configuration; database values replace matching defaults and typed node and
network values replace their corresponding base values. The generated output
contains the complete configuration and does not depend on Asterisk's
`custom/` include directory. This includes `echolink.conf`.

The web service runs as the asterisk-node-manager system user. It cannot
write Asterisk configuration files. The root helper handles PAM authentication
and publishes the fixed generated files, preserving existing ownership and
mode and rolling back replacements if a write fails. Asterisk reload is not
requested automatically.

The web service runs fixed read-only diagnostics and allowlisted
SimpleUSB/USBRadio live tuning operations against the configured Asterisk
instance. It resolves device names from a configured Node Number and serializes
operations through one bounded worker queue because driver commands use shared
active-device selection. The root helper does not execute Asterisk CLI commands.

Live tuning task results are held in a bounded in-memory LRU with a one-hour
TTL and are polled by task ID by the submitting writer. A service restart
clears these results. Audit events include the actor, Node Number, operation,
driver and outcome in service logs; deployment logging must retain and rotate
those logs. Demo mode returns mock operation results and never connects to
Asterisk. Live tuning changes are temporary; save the desired values
through the web app to persist them. An explicit API request can reload the
selected USB channel driver after configuration publication; configuration
generation does not request a reload automatically. A driver reload reapplies
saved configuration and can replace unsaved live changes.
USBRadio `txslimsp` has no matching web configuration field, so its live value
cannot be persisted through the web app.
The writer reconciles the database to the generated files when it starts, and
the web service requests a fresh generation before it begins listening. This
repairs an interrupted file publication or a process restart from the current
database.

The Docker Compose writer does not mount the host password database. Its PAM
service can authenticate only accounts available inside its own container.
Host operating-system accounts are supported by the native systemd deployment.

PAM users can view managed configuration. Only usernames in the root-owned
writer allowlist can change it or download and restore database backups. Use
sudo astnode writers add USERNAME and sudo astnode writers remove USERNAME
to manage that allowlist.

## Database and file recovery

Use sudo astnode init to apply Alembic migrations and sudo astnode generate
to render the database again. astnode backup PATH copies the SQLite database
to the supplied path. sudo astnode restore PATH restores it and regenerates
files. The web interface provides the same backup and restore operations.

The normal application requires `security.encryption_key` from Dynaconf (or
`ASTNODE_SECURITY__ENCRYPTION_KEY`). It must be a URL-safe base64 Fernet key.
The ORM encrypts application-managed configuration text before storing it in
SQLite and decrypts it after reading. Missing or incorrect keys stop access to
those values. The isolated demo uses an ephemeral key and in-memory database.

Restore validates the SQLite database before replacing the active database.
Generated files are rendered after restore; if rendering fails, the database
copy is rolled back. A database transaction and multiple filesystem updates
cannot be one atomic transaction. The web request restores the previous
database when generation fails, and service startup reconciles files from the
database. Run sudo astnode generate to request reconciliation manually.

Database backups contain encrypted values but do not contain the encryption
key. Administrators must protect the database, backups, host, and Dynaconf key,
and retain the key needed by each backup. Key rotation and conversion of
existing plaintext development databases are not supported in this release.

## Configuration import

sudo astnode import CONFIG_DIRECTORY previews the files and reports how many
settings and unparsed lines it found. Add --commit to import the recognized
settings and preserve unparsed lines, then regenerate the managed files.
External edits are not automatically merged into the database.
