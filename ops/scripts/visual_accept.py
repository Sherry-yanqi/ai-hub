#!/usr/bin/env python3
"""可视化验收入口：改了驾驶舱或相关页面后，声明已验收前必须跑。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import visual_acceptance  # noqa: E402

if __name__ == "__main__":
    sys.exit(visual_acceptance.main())
