#!/bin/sh
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
: "${PLAYNOTE_BEACON_IP:?Set PLAYNOTE_BEACON_IP to the Mac LAN IPv4 address}"
: "${PLAYNOTE_ANDROID_IP:?Set PLAYNOTE_ANDROID_IP to the Android Wi-Fi IPv4 address}"
export LLM_PROXY_RULES="$repo/rules"

exec "$repo/.venv/bin/mitmdump" \
  --mode "reverse:https://127.0.0.1:18741" \
  --listen-host "$PLAYNOTE_BEACON_IP" --listen-port 18742 \
  --set block_global=false --set connection_strategy=lazy \
  --set upstream_cert=false --set keep_host_header=true \
  --quiet -s "$repo/scripts/playnote-qa/android_lan.py"
