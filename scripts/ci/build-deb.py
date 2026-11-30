#!/usr/bin/env python3
"""Prepare and build Debian packages for CI development or release workflows."""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CHANGELOG = ROOT / "debian" / "changelog"
CONTROL = ROOT / "debian" / "control"
PYPROJECT = ROOT / "pyproject.toml"
RELEASE_TAG_PATTERN = re.compile(
    r"^v?[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$"
)
CHANGELOG_HEADER_PATTERN = re.compile(
    r"^(?P<source>[^\s]+) \((?P<version>[^)]+)\) (?P<distribution>[^;]+);"
)
MAINTAINER_PATTERN = re.compile(
    r"^Maintainer:\s*(?P<name>.*?)\s*<(?P<email>[^<>]+)>\s*$", re.MULTILINE
)


def fail(message: str) -> None:
    raise SystemExit(message)


def changelog_header() -> tuple[str, str, str]:
    first_line = CHANGELOG.read_text(encoding="utf-8").splitlines()[0]
    match = CHANGELOG_HEADER_PATTERN.match(first_line)
    if not match:
        fail(f"Cannot parse the first debian/changelog line: {first_line}")
    return match.group("source"), match.group("version"), match.group("distribution")


def project_version() -> str:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def maintainer() -> tuple[str, str]:
    match = MAINTAINER_PATTERN.search(CONTROL.read_text(encoding="utf-8"))
    if not match:
        fail("debian/control must contain Maintainer: Name <email>")
    return match.group("name"), match.group("email")


def validate_maintainer() -> None:
    name, address = maintainer()
    parsed_name, parsed_address = email.utils.parseaddr(f"{name} <{address}>")
    if not parsed_name or not parsed_address or "@" not in parsed_address:
        fail("debian/control must contain a valid project maintainer name and email")
    if parsed_address.lower().endswith(".invalid"):
        fail("Replace the placeholder Debian Maintainer email before tagging a release")
    trailer = re.search(
        r"^ -- (.+?)\s{2,}[^\n]+$",
        CHANGELOG.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if not trailer:
        fail("The top debian/changelog entry must contain a maintainer trailer")
    changelog_name, changelog_address = email.utils.parseaddr(trailer.group(1))
    if (
        not changelog_name
        or not changelog_address
        or "@" not in changelog_address
        or changelog_address.lower().endswith(".invalid")
    ):
        fail("Replace the placeholder maintainer in the top debian/changelog entry")
    if changelog_name != parsed_name or changelog_address.lower() != parsed_address.lower():
        fail("The top debian/changelog maintainer must match debian/control")


def validate_release(tag: str) -> str:
    if not RELEASE_TAG_PATTERN.fullmatch(tag):
        fail(f"Release tag {tag!r} is not a supported optional-v SemVer tag")

    version = tag.removeprefix("v")
    _, changelog_version, _ = changelog_header()
    debian_upstream_version = version.replace("-", "~", 1)
    expected_changelog_version = f"{debian_upstream_version}-1"
    if changelog_version != expected_changelog_version:
        fail(
            "debian/changelog version must match the release tag as "
            f"{expected_changelog_version}; found {changelog_version}"
        )
    if project_version() != version:
        fail(
            f"pyproject.toml version must match the release tag as {version}; "
            f"found {project_version()}"
        )
    validate_maintainer()
    return expected_changelog_version


def debian_branch_slug(branch_name: str) -> str:
    slug = re.sub(r"[^a-z0-9.-]+", "-", branch_name.lower())
    slug = re.sub(r"[-.]+", "-", slug).strip("-.")[:32]
    return slug or "branch"


def prepare_development_changelog(branch_name: str, commit_sha: str) -> tuple[str, str]:
    source, base_version, _ = changelog_header()
    if "-" in base_version:
        upstream_version = base_version.rsplit("-", 1)[0]
    else:
        upstream_version = base_version

    branch_digest = hashlib.sha256(branch_name.encode("utf-8")).hexdigest()[:12]
    short_sha = commit_sha[:12]
    version = (
        f"{upstream_version}~dev.{debian_branch_slug(branch_name)}"
        f"+{branch_digest}.{short_sha}-1"
    )
    maintainer_name, maintainer_email = maintainer()
    date = email.utils.format_datetime(datetime.now(timezone.utc))
    entry = (
        f"{source} ({version}) unstable; urgency=medium\n\n"
        f"  * CI development build from branch {branch_name} at {short_sha}.\n\n"
        f" -- {maintainer_name} <{maintainer_email}>  {date}\n\n"
    )
    return version, entry + CHANGELOG.read_text(encoding="utf-8")


def build_package(
    version: str, output_directory: Path, changelog_content: str | None = None
) -> None:
    output_directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="node-manager-deb-build-") as temporary_directory:
        build_root = Path(temporary_directory) / "node-manager"
        shutil.copytree(
            ROOT,
            build_root,
            ignore=shutil.ignore_patterns(
                ".git", ".venv", "__pycache__", "*.pyc", "dist"
            ),
        )
        if changelog_content is not None:
            (build_root / "debian" / "changelog").write_text(
                changelog_content, encoding="utf-8"
            )
        subprocess.run(
            ["dpkg-buildpackage", "--build=binary", "--no-sign"],
            cwd=build_root,
            check=True,
        )
        built_packages = list(Path(temporary_directory).glob("*.deb"))
        if len(built_packages) != 1:
            fail(f"Expected one binary Debian package, found {len(built_packages)}")

        built_package = built_packages[0]
        built_version = subprocess.check_output(
            ["dpkg-deb", "--field", str(built_package), "Version"], text=True
        ).strip()
        architecture = subprocess.check_output(
            ["dpkg-deb", "--field", str(built_package), "Architecture"], text=True
        ).strip()
        if built_version != version:
            fail(f"Built package version {built_version} does not match {version}")
        if architecture != "all":
            fail(f"Expected Architecture: all, found {architecture}")
        destination = output_directory / built_package.name
        if destination.exists():
            fail(f"Output package already exists; use an empty output directory: {destination}")
        shutil.copy2(built_package, destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser(
        "validate-release", help="check release tag and Debian package metadata"
    )
    validate_parser.add_argument("--tag", required=True)

    development_parser = subparsers.add_parser(
        "development", help="prepare and build a branch package"
    )
    development_parser.add_argument("--branch", required=True)
    development_parser.add_argument("--sha", required=True)
    development_parser.add_argument("--output", required=True, type=Path)

    release_parser = subparsers.add_parser("release", help="build a release package")
    release_parser.add_argument("--tag", required=True)
    release_parser.add_argument("--output", required=True, type=Path)

    args = parser.parse_args()
    if args.command == "validate-release":
        debian_version = validate_release(args.tag)
        print(f"Release metadata is ready for Debian version {debian_version}")
        return

    if args.command == "development":
        version, changelog_content = prepare_development_changelog(args.branch, args.sha)
        build_package(version, args.output.resolve(), changelog_content)
    else:
        debian_version = validate_release(args.tag)
        build_package(debian_version, args.output.resolve())


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Debian package workflow failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
