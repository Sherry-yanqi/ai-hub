#!/usr/bin/env bash
set -euo pipefail

deploy_env=${1:?usage: deploy.sh staging|production MANIFEST}
manifest=${2:?usage: deploy.sh staging|production MANIFEST}
case "$deploy_env" in staging|production) ;; *) echo "invalid environment" >&2; exit 1 ;; esac
if [[ $deploy_env == production && ${APPROVE_PRODUCTION:-no} != yes ]]; then
  echo "production requires APPROVE_PRODUCTION=yes" >&2
  exit 1
fi

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd "$script_dir/.." && pwd)
"$script_dir/validate-manifest.sh" "$manifest"

read_value() { sed -n "s/^$1=//p" "$manifest" | tail -n 1; }
deploy_sha=$(read_value DEPLOY_SHA)
app_image=$(read_value APP_IMAGE)
app_port=$(read_value APP_PORT)
health_path=$(read_value HEALTH_PATH)

deploy_root=${DEPLOY_ROOT:-/opt/investment-system}
env_file=${APP_ENV_FILE:?Set APP_ENV_FILE to a protected server-side file}
data_dir=${APP_DATA_DIR:?Set APP_DATA_DIR to the protected persistent directory}
state_dir="$deploy_root/state/$deploy_env"
release_dir="$deploy_root/releases/$deploy_env/$deploy_sha"
compose_file="$repo_dir/deploy/docker-compose.yml"

install -d -m 700 "$state_dir" "$release_dir"
install -m 600 "$manifest" "$release_dir/manifest.env"
if [[ -f "$state_dir/current.env" ]]; then
  cp -p "$state_dir/current.env" "$state_dir/previous.env"
fi

export DEPLOY_ENV="$deploy_env" APP_IMAGE="$app_image" APP_PORT="$app_port"
export APP_BIND_ADDRESS=127.0.0.1 APP_ENV_FILE="$env_file" APP_DATA_DIR="$data_dir"
docker compose -f "$compose_file" config --quiet
docker compose -f "$compose_file" pull app
docker compose -f "$compose_file" up -d app
"$script_dir/health-check.sh" "http://127.0.0.1:${app_port}" "$health_path"
install -m 600 "$manifest" "$state_dir/current.env"
printf 'deployed environment=%s sha=%s\n' "$deploy_env" "$deploy_sha"
