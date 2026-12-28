#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MaixCAM2 首页入口：拉起「松果小瑞桌宠」（实体屏超萌小瑞 + `:8776` 协同网关 + 脱机独立自习）。"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pet_cam_daemon import main as daemon_main  # noqa: E402


if __name__ == "__main__":
    extra = [a for a in sys.argv[1:] if a != ""]
    raise SystemExit(
        daemon_main(
            [
                "--with-screen",
                "--handoff-port",
                "--respawn-headless-on-exit",
                *extra,
            ]
        )
    )
