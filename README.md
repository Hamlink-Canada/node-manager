# Asterisk Node Manager

Asterisk Node Manager is a web app for managing repeater nodes that run
`apt_rpt` on Asterisk. It keeps node settings together and creates the
Asterisk configuration files used by `apt_rpt`.

Use the app to set up nodes, manage radio settings and network connections,
review changes, check system status, and back up its saved data.

## Install and open the app

> **Already using Asterisk?** Before installing Node Manager, back up
> `/etc/asterisk`. The first time its writer starts, it creates managed
> Asterisk files from the app's saved data and can replace existing files. Import your current
> Asterisk configuration before starting the writer. The [installation
> guide](https://hamlink-canada.github.io/node-manager/getting-started/install/)
> walks through the backup and import steps.

On the Debian 12 or 13 computer that runs your Asterisk system, install the
`asterisk-node-manager` package.

Allow your Linux account to make changes before starting the app. Replace the
`YOUR_USERNAME` placeholder with your account name:

```sh
sudo astnode --config /etc/asterisk-node-manager/config.toml writers add YOUR_USERNAME
```

Then start the app and its configuration-writing service:

```sh
sudo systemctl enable --now asterisk-node-manager.service asterisk-node-manager-writer.socket
```

Open <http://127.0.0.1:8765> in a browser on the Asterisk computer and sign in
with your Linux username and password. The app accepts connections from that
computer only by default.

## Get started

- [Install, sign in, and troubleshoot access](https://hamlink-canada.github.io/node-manager/getting-started/install/)
- [Set up your first repeater node](https://hamlink-canada.github.io/node-manager/getting-started/first-node/)
- [Read the user guides](https://hamlink-canada.github.io/node-manager/)
- [See every setting, its default, and what it controls](https://hamlink-canada.github.io/node-manager/reference/settings/)

The installed package's settings file is
`/etc/asterisk-node-manager/config.toml`. The settings guide explains how to
change it and describes every available option. Changes can affect how your
repeater system works, so review them before saving or applying them.

The documentation site is in active development. Screenshots and details may
change as Asterisk Node Manager develops.

## Development

For local setup, development, and packaging instructions, see
[development.md](development.md).

This project is open source under the GNU General Public License, version 3
or later. See [LICENSE](LICENSE) for details.
