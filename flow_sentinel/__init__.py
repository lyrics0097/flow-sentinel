# -*- coding: utf-8 -*-
"""松果心流副驾 · FlowSentinel 后端核心包（物理眼 × 数字脑双模态桌面心流闭环）。"""
from __future__ import annotations

__version__ = "1.0.1"

from .board_camera import BoardCameraClient, BoardCameraOfflineError
from .engine import FlowSentinelEngine
from .gate import LocalCloudGate
from .os_context import OSController, classify_app_category, get_os_context
from .store import FlowStore
from .vlm_client import FlowVLMClient, VLMConfig

__all__ = [
    "BoardCameraClient",
    "BoardCameraOfflineError",
    "FlowSentinelEngine",
    "FlowStore",
    "FlowVLMClient",
    "LocalCloudGate",
    "OSController",
    "VLMConfig",
    "__version__",
    "classify_app_category",
    "get_os_context",
]
