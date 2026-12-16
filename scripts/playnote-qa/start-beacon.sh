#!/bin/sh
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
: "${PLAYNOTE_BEACON_IP:?Set PLAYNOTE_BEACON_IP to the Mac LAN IPv4 address}"
: "${PLAYNOTE_ANDROID_IP:?Set PLAYNOTE_ANDROID_IP to the Android Wi-Fi IPv4 address}"
PLAYNOTE_MITMDUMP=${PLAYNOTE_MITMDUMP:-$(command -v mitmdump)}
PLAYNOTE_CONNECT_ADDON="$repo/scripts/playnote-qa/connect_tunnel.py"
export PLAYNOTE_MITMDUMP PLAYNOTE_CONNECT_ADDON

# Beacon's CLI owns both the editor and the mitmdump child.
cd "$repo"
PATH="$repo/scripts/playnote-qa/bin:$PATH" exec "$repo/.venv/bin/beacon-proxy" \
  start --with-api --port 8080 --api-port 8766 --api-host 127.0.0.1 --rules rules
