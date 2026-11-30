#!/usr/bin/env bash
set -euo pipefail

base_url=${1:?usage: health-check.sh BASE_URL [HEALTH_PATH]}
health_path=${2:-/health}
case "$base_url" in
  http://127.0.0.1:*|http://localhost:*|https://*) ;;
  *) echo "refusing unsupported URL" >&2; exit 1 ;;
esac

curl_args=(--fail --silent --show-error --connect-timeout 5 --max-time 15 --output /dev/null)
if [[ -n ${HEALTH_BEARER_TOKEN:-} ]]; then
  curl_args+=(--header "Authorization: Bearer ${HEALTH_BEARER_TOKEN}")
fi

status=$(curl "${curl_args[@]}" --write-out '%{http_code}' "${base_url}${health_path}")
printf 'health status=%s url=%s%s\n' "$status" "$base_url" "$health_path"
