Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
# Node Manager documentation site

This folder contains the source for the Asterisk Node Manager documentation
site. It is kept in this repository with the app it describes.

The site is in active development. Screenshots and details may change as the
app changes.

## Preview locally

From the repository root, install the site tools and start the preview:

```sh
python3 -m venv .venv-docs
. .venv-docs/bin/activate
python -m pip install --require-hashes --only-binary :all: -r site/requirements.txt
zensical serve --config-file site/zensical.toml
```

The checked-in requirements file pins and verifies every package used to build
the site. To update the Zensical version, change `site/requirements.in` and
regenerate the lock file with the command in its header.

Open the local address printed by Zensical. To build the static site, run
`zensical build --config-file site/zensical.toml`. The generated site is written
to `site/public/` and is not committed.

The documentation workflow in `.github/workflows/docs.yml` checks the site on
pull requests and publishes it to GitHub Pages when changes are merged to
`main`. GitHub Pages must use **GitHub Actions** as its publishing source in
the repository's Settings under **Pages**. Once enabled and deployed, the site
is available at <https://hamlink-canada.github.io/node-manager/>.
