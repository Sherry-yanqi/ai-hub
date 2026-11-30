#!/usr/bin/env bash
set -euo pipefail

deploy_env=${1:?usage: rollback.sh staging|production}
case "$deploy_env" in staging|production) ;; *) echo "invalid environment" >&2; exit 1 ;; esac
if [[ $deploy_env == production && ${APPROVE_PRODUCTION:-no} != yes ]]; then
  echo "production rollback requires APPROVE_PRODUCTION=yes" >&2
  exit 1
fi

deploy_root=${DEPLOY_ROOT:-/opt/investment-system}
previous="$deploy_root/state/$deploy_env/previous.env"
[[ -f "$previous" ]] || { echo "no previous release manifest" >&2; exit 1; }

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
"$script_dir/deploy.sh" "$deploy_env" "$previous"
printf 'application image rolled back; persistent data was not restored or changed\n'
