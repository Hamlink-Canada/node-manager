!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Diagnostics and backups

## Check the system

Open **Diagnostics** to review the checks available for this installation.
Some checks need a running Asterisk service. In demo mode, the page shows
sample results rather than checking the host system.

## Back up the app data

Use **Backup & Restore** to download a copy of the Node Manager database. Only
accounts on the writer allowlist can create or restore a backup.

The backup contains encrypted settings but does not contain the encryption
key. Keep a protected copy of `/etc/asterisk-node-manager/config.toml` with the
backup, because it contains the key needed to read those settings. Restoring a
backup without its original key will leave encrypted values unreadable.

Restore replaces the current database. Confirm that you selected the correct
backup before continuing. The app regenerates its managed Asterisk files after
the restore.
