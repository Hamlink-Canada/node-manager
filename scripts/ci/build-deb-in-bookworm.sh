#!/usr/bin/env bash
set -euo pipefail

mode=${1:?usage: build-deb-in-bookworm.sh development BRANCH SHA OUTPUT_DIR | release TAG OUTPUT_DIR}
case "$mode" in
  development)
    branch_name=${2:?missing branch name}
    commit_sha=${3:?missing commit SHA}
    output_dir=${4:?missing output directory}
    ;;
  release)
    release_tag=${2:?missing release tag}
    output_dir=${3:?missing output directory}
    ;;
  *)
    echo "Unsupported package build mode: $mode" >&2
    exit 2
    ;;
esac

repo_root=$(git rev-parse --show-toplevel)
mkdir -p "$output_dir"
output_dir=$(cd "$output_dir" && pwd)

docker run --rm \
  --mount "type=bind,src=$repo_root,dst=/workspace" \
  --mount "type=bind,src=$output_dir,dst=/output" \
  --workdir /workspace \
  -e DEBIAN_FRONTEND=noninteractive \
  -e BUILD_MODE="$mode" \
  -e BRANCH_NAME="${branch_name:-}" \
  -e COMMIT_SHA="${commit_sha:-}" \
  -e RELEASE_TAG="${release_tag:-}" \
  debian:bookworm-slim \
  bash -euc '
    apt-get update
    apt-get install -y --no-install-recommends build-essential devscripts
    mk-build-deps --install --remove --tool "apt-get -y --no-install-recommends" debian/control

    PYTHONPATH=/workspace/src python3 -c "from asterisk_node_manager.config import load_settings; settings = load_settings(); assert settings.port == 8765 and settings.database == '/var/lib/asterisk-node-manager/manager.sqlite3'; print('Runtime configuration smoke test passed with Debian Dynaconf')"

    case "$BUILD_MODE" in
      development)
        python3 scripts/ci/build-deb.py development \
          --branch "$BRANCH_NAME" --sha "$COMMIT_SHA" --output /output
        ;;
      release)
        python3 scripts/ci/build-deb.py release --tag "$RELEASE_TAG" --output /output
        ;;
    esac
  '
