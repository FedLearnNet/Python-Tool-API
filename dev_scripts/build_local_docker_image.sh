#!/bin/sh
# Small helper script to build the base-python-dep image with the Tool API of this checkout,
# e.g. to test Tool API changes with a Tool in the testing bundle (see the FL-Net-Sandbox README).
set -eu
cd "$(dirname "$0")/.."

# The testing bundle always pulls new images on startup but ignores this tag,
# so keep the tag if you wanna use it in the testing bundle
TAG="${1:-testingtag}"

# Only the wheel is sent to docker as build context
CONTEXT="$(mktemp -d)"
trap 'rm -rf "$CONTEXT" build ./*.egg-info' EXIT
# pyproject.toml requires Python >= 3.11, which the system python3 often isn't: take $PYTHON if set,
# else the checkout's venv, else the first python3.x on the PATH that is new enough
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in venv/bin/python python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1 \
      && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      PY="$candidate"
      break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "No Python >= 3.11 found; set PYTHON to one" >&2
  exit 1
fi
"$PY" -m pip wheel --no-deps -w "$CONTEXT" .
docker build -t "base-python-dep:$TAG" -f docker/Dockerfile.local "$CONTEXT"
