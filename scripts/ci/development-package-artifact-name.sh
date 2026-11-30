#!/usr/bin/env bash
set -euo pipefail

branch_name=${1:?usage: development-package-artifact-name.sh BRANCH_NAME}
branch_slug=$(printf '%s' "$branch_name" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9._-]+/-/g; s/^[.-]+//; s/[.-]+$//' | cut -c1-48)
branch_slug=${branch_slug:-branch}
branch_hash=$(printf '%s' "$branch_name" | sha256sum | cut -c1-12)

printf 'node-manager-deb-dev-%s-%s\n' "$branch_slug" "$branch_hash"
