#!/usr/bin/env bash
# Download the MediaMTX binary used by the WebRTC path.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
VERSION="${MEDIAMTX_VERSION:-v1.21.4}"
TARGET="$ROOT/server/vendor/mediamtx"
if [[ -x "$TARGET" ]]; then
    echo "already present: $TARGET"
    exit 0
fi
mkdir -p "$ROOT/server/vendor"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
curl -fL --retry 3 -o "$TMP/mediamtx.tar.gz" \
    "https://github.com/bluenviron/mediamtx/releases/download/${VERSION}/mediamtx_${VERSION}_linux_amd64.tar.gz"
tar -xzf "$TMP/mediamtx.tar.gz" -C "$TMP"
install -m 755 "$TMP/mediamtx" "$TARGET"
echo "installed $TARGET"
