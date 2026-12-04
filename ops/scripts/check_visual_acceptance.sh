#!/usr/bin/env bash
# 可视化验收门禁入口。
#
#   跑完整验收（改了 dashboard.html 等页面后必须跑，失败非零退出）：
#     python3 ops/scripts/visual_accept.py
#     或 python3 scripts/visual_acceptance.py
#
#   只核对已有记录（CI / 本地，不启动浏览器）：
#     bash ops/scripts/check_visual_acceptance.sh
#     bash ops/scripts/check_visual_acceptance.sh --record docs/visual-acceptance/latest/record.json
#
# 前端或夹具有改动时，记录必须对应当前文件哈希且机器检查通过，否则退出码 1。
# 没有人看过的截图不能单独当作已验收。
set -euo pipefail
CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
exec python3 scripts/guards/visual_acceptance_guard.py "$@"
