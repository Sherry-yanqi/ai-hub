#!/usr/bin/env bash
set -euo pipefail
CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."

find ops/scripts -type f -name '*.sh' -print0 | xargs -0 -n1 bash -n
./ops/scripts/validate-manifest.sh ops/templates/deploy/manifest.example.env >/dev/null

# 完成声明门禁：docs/system-upgrade-plan.md 里标为「已完成」的条目必须同时有 PR+CI、线上验活、文档同步证据。
bash ./ops/scripts/check_completion_gate.sh

# 升级计划唯一真值：禁止「实施路线」待实施概览与「已纳入更新计划」明细重复计数。
python3 ./scripts/guards/upgrade_plan_inventory.py

# 系统操作地图：文档中标注的仓库路径必须真实存在。
python3 ./scripts/guards/ops_map_paths.py

python3 ./scripts/guards/split_host_paths.py

for forbidden in '.env' '*.pem' '*.key' '*.p12' '*.pfx' '*.sqlite' '*.sqlite3' '*.db' '*.parquet' '*.log' '*.backup' '*.dump'; do
  if git ls-files --cached --others --exclude-standard -- "$forbidden" "**/$forbidden" | grep -q .; then
    echo "forbidden tracked or candidate file: $forbidden" >&2
    exit 1
  fi
done

scan_files=$(git ls-files --cached --others --exclude-standard | grep -v '^ops/scripts/validate-repository\.sh$' || true)
if [[ -n $scan_files ]]; then
  if printf '%s\n' "$scan_files" | xargs grep -IEn \
    '(-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9_]{30,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{32,}|LITELLM_MASTER_KEY=[^[:space:]]+|API_KEY=[^[:space:]]+)' \
    -- 2>/dev/null; then
    echo "possible secret detected" >&2
    exit 1
  fi
fi

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  DEPLOY_ENV=staging \
  APP_IMAGE='ghcr.io/example/investment-app@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef' \
  APP_PORT=18080 APP_ENV_FILE=./app.env.example APP_DATA_DIR=/tmp/investment-data \
    docker compose -f ops/templates/deploy/docker-compose.yml config --quiet
fi


# P1 机器硬锁持续下沉：默认只读告警（退出码 0，不拦住合并）。
# 仅当 HARD_LOCK_ENFORCE=1 或 HARD_LOCK_MODE=enforce 时才阻断。观察记录见 docs/hard-lock-alert-week.md。
HARD_LOCK_MODE="${HARD_LOCK_MODE:-alert}"
if [[ "${HARD_LOCK_ENFORCE:-}" =~ ^(1|true|yes|on)$ ]]; then
  HARD_LOCK_MODE=enforce
fi
python3 ./scripts/guards/hard_lock_gate.py --mode "${HARD_LOCK_MODE}"

# 可视化验收门禁：页面或夹具改动后必须有对应当前哈希的真实截图记录。
# 不在 CI 中启动浏览器；记录由本地/box 跑 ops/scripts/visual_accept.py 后提交。
python3 ./scripts/guards/visual_acceptance_guard.py

echo "repository validation passed"
