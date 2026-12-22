#!/bin/sh
# Poller launcher (ECS). Proxy credentials live OUTSIDE the repo in a
# chmod 600 env file; injected into this single process (and its codex
# exec child) only -- no global routing changes.
set -eu
cd "$(dirname "$0")/.."
: "${JARVIS_PROXY_ENV_FILE:=$HOME/vault/jarvis_bus_ack/proxy.env}"
: "${CODEX_PROXY_ENV_FILE:=$JARVIS_PROXY_ENV_FILE}"
export JARVIS_PROXY_ENV_FILE CODEX_PROXY_ENV_FILE
exec python3 scripts/jarvis_bus_ack.py --live --codex
