!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Application settings

The Debian package reads its settings from
`/etc/asterisk-node-manager/config.toml`. Open this file as an administrator
when you need to change an option. Settings you leave out use the defaults
listed below.

The file uses TOML sections. A setting named `web.port`, for example, is the
`port` line inside the `[web]` section. Text values go in quotation marks;
`true` and `false` values do not. Change only the options you need.

```toml
[web]
port = 8765
```

After changing settings, restart the app services:

```sh
sudo systemctl restart asterisk-node-manager.service asterisk-node-manager-writer.service
```

## File and folder locations

| Setting | Default | What it controls |
| --- | --- | --- |
| `paths.database` | `/var/lib/asterisk-node-manager/manager.sqlite3` | The database where the app saves nodes and other information. Keep this file with your backups. |
| `paths.asterisk_directory` | `/etc/asterisk` | The folder where the app writes the Asterisk configuration files it manages. |
| `paths.writer_socket` | `/run/asterisk-node-manager/writer.sock` | The private connection used by the app to send file changes to its writing service. Leave this as-is for a normal package installation. |
| `paths.writer_allowlist` | `/etc/asterisk-node-manager/writers` | The list of Linux accounts allowed to make changes. Manage the list with `sudo astnode --config /etc/asterisk-node-manager/config.toml writers add USERNAME` and `sudo astnode --config /etc/asterisk-node-manager/config.toml writers remove USERNAME`. |
| `paths.network_profiles_directory` | `/etc/asterisk-node-manager/networks` | The folder where additional network profile files are stored. |
| `paths.asterisk_socket` | `/var/run/asterisk/asterisk.ctl` | The local Asterisk control socket the app uses to check status and request live actions. |
| `paths.demo_output_directory` | `/tmp/asterisk-node-manager-demo` | The folder where generated sample files are placed when demo mode is enabled. |

## Web access

| Setting | Default | What it controls |
| --- | --- | --- |
| `web.listen_address` | `127.0.0.1` | The network address where the app accepts browser connections. This default allows access from the Asterisk computer only. |
| `web.port` | `8765` | The port number in the app's web address. With the default address and port, open <http://127.0.0.1:8765>. |
| `web.pam_service` | `asterisk-node-manager` | The Linux sign-in service used to check account names and passwords. Leave this unchanged for a normal installation. |
| `web.secret_key_file` | `/etc/asterisk-node-manager/secret-key` | The private key file used to protect browser sign-in sessions. Keep it in place and limit access to it. |
| `web.demo_mode` | `false` | Starts an isolated sample version of the app. Demo mode uses sample data and does not manage the live Asterisk system. |

### Opening the app from another computer

The default `web.listen_address` keeps the app available only on the Asterisk
computer. The app serves pages over unencrypted HTTP, so a direct remote
connection can expose your Linux sign-in name and password. Do not expose this
listener directly to another computer. HTTPS reverse-proxy sign-in is not yet
supported. For remote access, use an SSH tunnel and keep the app bound to its
default address. From your workstation, run:

```sh
ssh -L 8765:127.0.0.1:8765 YOUR_USERNAME@ASTERISK_HOST
```

If you changed `web.port`, replace the last `8765` in the command with that
port number. Keep the connection open and visit <http://127.0.0.1:8765> on your
workstation. Replace the placeholders with your Linux username and the Asterisk
computer's host name or address. SSH encrypts the connection between the two
computers. Anyone who can reach the app through that tunnel still needs a valid
Linux account to sign in.

## Networks and peer connections

| Setting | Default | What it controls |
| --- | --- | --- |
| `networks.profiles_enabled` | `false` | Enables network profile management in the app. Turn this on only if you need to configure network registration or network-specific node details. |
| `networks.default_network` | `allstarlink` | The network profile used for nodes that do not have their own network selected. |
| `peers.dns_refresh_interval` | `300` seconds | How often the app checks for a new address for peer connections saved with a host name. |

Network profiles and per-node network selection are separate features. See
[Networks and peer connections](../guides/networks-and-peers.md) for details.

## Saved data protection

| Setting | Default | What it controls |
| --- | --- | --- |
| `security.encryption_key` | Created during package installation | Protects sensitive settings saved by the app. Keep it private and include a protected copy with your backups. Without the same key, encrypted settings in a backup cannot be read. |

The package creates the key during installation and stores it in
`/etc/asterisk-node-manager/config.toml`. Do not delete or replace it. Keep a
protected copy of that settings file with each backup; the backup does not
contain the key.

## Settings at a glance

The package creates the file with secure defaults for a local installation.
Most people can use Node Manager without changing it. Change the web settings
only when you understand the access and security effects. To connect from
another computer, use the SSH tunnel described above. Network profile options
are explained in the [network guide](../guides/networks-and-peers.md).
