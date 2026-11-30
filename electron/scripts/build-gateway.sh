#!/usr/bin/env bash
# Build the standalone KWARD gateway binary with PyInstaller.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON="${KWARD_PYTHON:-python3}"

cd "$ROOT/server"
rm -rf dist build-gateway
"$PYTHON" -m PyInstaller \
    --noconfirm \
    --clean \
    --onefile \
    --name kward-gateway \
    --distpath dist \
    --workpath build-gateway \
    --specpath build-gateway \
    --collect-all websockets \
    gateway.py

ls -lh dist/kward-gateway
