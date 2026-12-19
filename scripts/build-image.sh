#!/usr/bin/env bash
# The image, built with the Python and uv mise.toml pins. Extra arguments go to
# `docker buildx build`; without them it builds yourphr-sync:dev for this machine.
#
#   mise run image
#   VERSION=1.2.3 mise run image -- --platform linux/amd64,linux/arm64 --push -t ghcr.io/o/yourphr-sync:1.2.3
set -euo pipefail
cd "$(dirname "$0")/.."
python_version=$(mise current python)
uv_version=$(mise current uv)
if [[ "$#" -eq 0 ]]; then
  set -- --load -t yourphr-sync:dev
fi
exec docker buildx build \
  --build-arg "PYTHON_VERSION=${python_version}" \
  --build-arg "UV_VERSION=${uv_version}" \
  --build-arg "VERSION=${VERSION:-0.0.0.dev0}" \
  "$@" .
