!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Install and sign in

Install Asterisk Node Manager on the Debian computer that runs your `apt_rpt`
system. The application supports Debian 12 and 13.

Before you begin, make sure you can sign in to that computer with an account
that has administrator access. You will also need the Debian package supplied
for your release.

## 1. Install and start the app

Install the `asterisk-node-manager` package. The package creates the app's
settings file and database. The settings file is
`/etc/asterisk-node-manager/config.toml`; most installations can use the
defaults in that file.

Start the web app and its file-writing service:

```sh
sudo systemctl enable --now asterisk-node-manager.service asterisk-node-manager-writer.socket
```

The web app provides the interface. The separate writer service applies
approved changes to the Asterisk configuration files.

## 2. Allow your account to make changes

Use your Linux account name in place of `YOUR_USERNAME`:

```sh
sudo astnode writers add YOUR_USERNAME
```

The app uses your Linux account and password to sign you in. Accounts that are
not on the writer allowlist can view configuration but cannot change it. To
remove change access later, run `sudo astnode writers remove YOUR_USERNAME`.

## 3. Open the app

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
