#!/usr/bin/env bash
# 完成声明门禁入口。助手或人在声明「已完成」之前、以及 CI 合并之前必须通过。
#
#   全仓模式（CI，无参数）：
#     bash ops/scripts/check_completion_gate.sh
#   单任务验收：
#     bash ops/scripts/check_completion_gate.sh --task <关键词> --pr <PR号> \
#         --verify-record <验活记录路径或说明> [--ci-status pass|fail] [--doc <路径>]
#
# 退出码：0 通过；1 阻断；2 用法错误。核心逻辑在 scripts/guards/doc_completion_guard.py。
set -euo pipefail
CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
exec python3 scripts/guards/doc_completion_guard.py "$@"
