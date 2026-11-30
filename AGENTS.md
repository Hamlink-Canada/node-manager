# Agent workflow guidance

## Debian package publishing

The GitHub Actions workflow in `.github/workflows/checks.yml` publishes the
latest Debian package as a GitHub Actions artifact for each branch, including
`main`. When a branch is deleted, `.github/workflows/delete-development-package.yml`
removes that branch's package artifacts. A published GitHub Release receives a
versioned `.deb` and `SHA256SUMS` asset after the test job succeeds.

Before creating a release tag or publishing a GitHub Release:

1. Confirm the requested release version and tag format. Supported tags are
   SemVer `X.Y.Z` or `vX.Y.Z`, optionally followed by a hyphen prerelease suffix.
2. Update `pyproject.toml` to the upstream release version.
3. Add a top entry to `debian/changelog` whose package version is exactly the
   upstream version plus Debian revision `-1` (for example, `1.2.3-1` for tag
   `v1.2.3`). For prerelease tags, replace the first hyphen with Debian's `~`
   ordering marker (for example, tag `v1.2.3-rc.1` uses changelog version
   `1.2.3~rc.1-1`). This lets the final `1.2.3-1` package upgrade the prerelease.
4. Replace the placeholder maintainer name and email in `debian/control` and
   in the top `debian/changelog` entry with the approved project-owned contact.
   The release preflight rejects `.invalid` addresses.
5. Run `python -m pytest`, `python -m build`, and
   `scripts/ci/build-deb-in-bookworm.sh release "$TAG" "./dist/$TAG"`. The package
   preflight checks the tag, project version, changelog version, maintainer,
   and Debian package build.
6. Confirm the package's generated runtime dependencies can be installed on
   Debian 12 and 13. The project supports Dynaconf 3.1.7+, matching the version
   provided by those Debian releases. The package build runs a settings-load
   smoke check against Debian's installed Dynaconf version; verify package
   installation on both releases before the first published package.
7. Confirm the working tree contains only the intended release changes. Do not
   create or publish a tag or release as part of unrelated work.
8. After the tag is pushed, wait for the `checks` workflow and its Debian
   release preflight to pass before publishing the GitHub Release. The Debian
   package is attached only when the GitHub Release is published.

For a branch build, the `.deb` version includes a sanitized branch slug, a
hash of the full branch name, and the commit SHA. Only the newest artifact for
that branch is retained, subject to the repository's Actions artifact
retention setting.
