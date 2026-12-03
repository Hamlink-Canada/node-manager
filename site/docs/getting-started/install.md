!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Install and sign in

Install Asterisk Node Manager on the Debian computer that runs your `apt_rpt`
system. The application supports Debian 12 and 13.

Before you begin, make sure you can sign in to that computer with an account
that has administrator access. You will also need the Debian package supplied
for your release.

## 1. Protect existing Asterisk settings

If this computer already runs Asterisk, back up `/etc/asterisk` before
installing Node Manager. The app builds managed Asterisk files from its saved
data. If the writer starts while the app's database is still empty, it can
replace existing files.

Install the package. It creates the app's settings file and database, but does
not enable or start the services. This gives you time to import your Asterisk
settings first. The settings file is
`/etc/asterisk-node-manager/config.toml`; most installations can use its
defaults.

Before importing, make a backup of the new Node Manager database too. This lets
you restore the database and Asterisk files to their matching pre-import state
if the import needs to be undone. Save a backup using Node Manager's backup
command:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml backup /root/node-manager-before-import.sqlite3
```

Preview the import of your current `.conf` files:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml import /etc/asterisk
```

Review the preview. If it lists the files you expect, import them into Node
Manager's database:

The `--commit` option writes to the database and immediately regenerates
managed files in `/etc/asterisk`, replacing their current contents. Confirm
your backup is complete before running it.

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml import /etc/asterisk --commit
```

The import reads `.conf` files; it does not import AstDB. Keep your backup in
case you need to restore the original files. The app saves the imported settings
to its database before it regenerates the Asterisk files. If the command reports
an error, keep both Node Manager services stopped and do not repeat `--commit`.
The app attempts to restore the previous files if regeneration fails. If you
need to abandon the import, restore the app database and `/etc/asterisk` from
matching backups in this order. First restore the database:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml restore /root/node-manager-before-import.sqlite3
```

The restore command regenerates managed Asterisk files. After it finishes,
restore `/etc/asterisk` from your backup so the original files replace the
generated ones. Keep Node Manager's services stopped until you have imported
the restored Asterisk settings; otherwise its writer can replace those files
with settings from the database.

## 2. Allow your account to make changes

Use your Linux account name in place of `YOUR_USERNAME`:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml writers add YOUR_USERNAME
```

The app uses your Linux account and password to sign you in. Accounts that are
not on the writer allowlist can view configuration but cannot change it. To
remove change access later, run
`sudo astnode --config /etc/asterisk-node-manager/config.toml writers remove YOUR_USERNAME`.

## 3. Start the app

Start the web app and its file-writing service:

```sh
sudo systemctl enable --now asterisk-node-manager.service asterisk-node-manager-writer.socket
```

The web app provides the interface. The separate writer service applies
approved changes to the Asterisk configuration files.

## 4. Open the app

On the Debian computer, open <http://127.0.0.1:8765>. Sign in with your Linux
username and password. The default address accepts connections from the
Asterisk computer only.

If the page does not open, check that the app is running:

```sh
sudo systemctl status asterisk-node-manager.service
```

If you get a sign-in page but cannot make changes, check that you added the
correct Linux account to the writer allowlist. If you need to open the app
from another computer, follow [the web access settings guide](../reference/settings.md#opening-the-app-from-another-computer).

## Next steps

- [Set up your first node](first-node.md)
- [Review all available settings](../reference/settings.md)
- [Read the user guides](../index.md)

For local development, Docker setup, and package-building instructions, see
the [development guide](https://github.com/Hamlink-Canada/node-manager/blob/main/development.md).
