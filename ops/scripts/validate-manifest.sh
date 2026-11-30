#!/usr/bin/env bash
set -euo pipefail

manifest=${1:?usage: validate-manifest.sh MANIFEST}
[[ -f "$manifest" ]] || { echo "manifest not found" >&2; exit 1; }

read_value() {
  local key=$1
  sed -n "s/^${key}=//p" "$manifest" | tail -n 1
}

deploy_sha=$(read_value DEPLOY_SHA)
app_image=$(read_value APP_IMAGE)
app_port=$(read_value APP_PORT)
health_path=$(read_value HEALTH_PATH)

[[ $deploy_sha =~ ^[0-9a-f]{40}$ ]] || { echo "DEPLOY_SHA must be a full 40-character SHA" >&2; exit 1; }
[[ $app_image =~ ^[a-zA-Z0-9._/-]+(:[a-zA-Z0-9._-]+)?@sha256:[0-9a-f]{64}$ ]] || {
  echo "APP_IMAGE must include an immutable sha256 digest" >&2
  exit 1
}
[[ $app_port =~ ^[0-9]{2,5}$ ]] && ((app_port >= 1024 && app_port <= 65535)) || {
  echo "APP_PORT must be between 1024 and 65535" >&2
  exit 1
}
[[ $health_path =~ ^/[a-zA-Z0-9._~/-]+$ ]] || { echo "invalid HEALTH_PATH" >&2; exit 1; }

printf 'manifest valid: sha=%s image=%s\n' "$deploy_sha" "${app_image%@*}@sha256:[redacted]"
