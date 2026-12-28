# -*- coding: utf-8 -*-
"""Windows 纯 Win32 ctypes 上下文遥测 + 安全媒体控制 + 高清原屏截取（FlowSentinel）。

红线约束：
1. 纯 ctypes 只读采集（GetForegroundWindow / QueryFullProcessImageNameW / GetLastInputInfo），0 弹窗 0 黑框；
2. 媒体键控制使用 `keybd_event`（VK_MEDIA_PLAY_PAUSE=0xB3 / VK_VOLUME_MUTE=0xAD），带 >=4s 冷却防抖，
   且支持 `dry_run=True` 供单测/离线演示绝不静音宿主；
3. **严禁调用任何强制锁屏系统 API**（隐私护屏完全由前端全屏磨砂幕布软控，回座自动秒解）。
"""
from __future__ import annotations

import ctypes
import io
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from PIL import Image

log = logging.getLogger("flow_sentinel.os_context")
BJT = timezone(timedelta(hours=8))

VK_VOLUME_MUTE = 0xAD
VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DEFAULT_MEDIA_COOLDOWN_S = 4.0

CODING_PROCESSES = (
    "code.exe",
    "cursor.exe",
    "windsurf.exe",
    "pycharm",
    "idea64.exe",
    "clion64.exe",
    "webstorm",
    "devenv.exe",
    "sublime_text.exe",
    "windowsterminal.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "wt.exe",
    "nvim.exe",
    "gvim.exe",
)
CODING_TITLE_HINTS = (
    "visual studio code",
    "vscode",
    "pycharm",
    "intellij",
    "github",
    "gitlab",
    "stackoverflow",
    "jupyter",
    "colab",
    "powershell",
    "terminal",
    ".py",
    ".ts",
    ".js",
    ".cpp",
    ".rs",
    ".go",
)

STUDY_PROCESSES = (
    "winword.exe",
    "wps.exe",
    "excel.exe",
    "powerpnt.exe",
    "obsidian.exe",
    "typora.exe",
    "notion.exe",
    "anki.exe",
    "zotero.exe",
    "onenote.exe",
    "acrobat.exe",
    "acrord32.exe",
    "foxitpdfreader.exe",
    "sumatrapdf.exe",
    "cajviewer",
    "matlab.exe",
    "texstudio.exe",
)
STUDY_TITLE_HINTS = (
    "overleaf",
    "arxiv",
    "ieee",
    "scholar",
    "cnki",
    "知网",
    "论文",
    "实验",
    "讲义",
    "作业",
    "笔记",
    "复习",
    "习题",
    "教材",
    "慕课",
    "mooc",
    "coursera",
    "学堂在线",
    "高数",
    "线代",
    "概率论",
    "电路",
    "物理",
    "网课",
    "公开课",
    "教程",
    "课程",
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".md",
)

VIDEO_PROCESSES = (
    "potplayer",
    "vlc.exe",
    "mpv.exe",
    "bilibili.exe",
    "qqlive.exe",
    "iqiyi",
    "youku",
)
VIDEO_TITLE_HINTS = (
    "bilibili",
    "哔哩哔哩",
    "b站",
    "youtube",
    "腾讯视频",
    "爱奇艺",
    "优酷",
    "斗鱼",
    "虎牙",
    "抖音",
    "netflix",
    "twitch",
)

CHAT_PROCESSES = (
    "wechat.exe",
    "weixin.exe",
    "qq.exe",
    "tim.exe",
    "feishu.exe",
    "lark.exe",
    "dingtalk.exe",
    "telegram.exe",
    "discord.exe",
    "slack.exe",
)
CHAT_TITLE_HINTS = (
    "微信",
    "wechat",
    "飞书",
    "钉钉",
    "telegram",
    "discord",
    "slack",
)

BROWSER_PROCESSES = (
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "arc.exe",
    "360chrome.exe",
)


def _now_iso() -> str:
    return datetime.now(tz=BJT).isoformat(timespec="seconds")


def classify_app_category(window_title: str, process_name: str) -> str:
    """将前台窗口与进程确定性归类为 `coding|study|browser|video|chat|other`。"""
    proc = (process_name or "").strip().lower()
    title = (window_title or "").strip().lower()

    if any(k in proc for k in CODING_PROCESSES):
        return "coding"
    if any(k in proc for k in STUDY_PROCESSES):
        return "study"
    if any(k in proc for k in CHAT_PROCESSES):
        return "chat"
    if any(k in proc for k in VIDEO_PROCESSES):
        return "video"

    is_browser = any(k in proc for k in BROWSER_PROCESSES)
    # 浏览器页签进一步按标题内容识别真实任务场景（网课/论文/代码/视频/聊天）
    if any(k in title for k in CODING_TITLE_HINTS):
        return "coding"
    if any(k in title for k in VIDEO_TITLE_HINTS):
        # 明确是 B 站 / YouTube 播放页归为 video（双模态护栏会对带“网课/教程/高数”等标题自动识别为学习放行）
        return "video"
    if any(k in title for k in STUDY_TITLE_HINTS):
        return "study"
    if any(k in title for k in CHAT_TITLE_HINTS):
        return "chat"
    if is_browser:
        return "browser"
    return "other"


def is_study_video_title(window_title: str) -> bool:
    """判断视频窗口是否属于学习/网课类视频（如 B 站高数网课、电路实验讲解、编程教程）。"""
    t = (window_title or "").strip().lower()
    return any(
        kw in t
        for kw in (
            "网课",
            "课程",
            "教程",
            "公开课",
            "高数",
            "微积分",
            "线代",
            "概率",
            "物理",
            "电路",
            "实验",
            "算法",
            "编程",
            "python",
            "c++",
            "数据结构",
            "机器学习",
            "深度学习",
            "考研",
            "复习",
            "讲义",
            "讲座",
            "lecture",
            "course",
            "tutorial",
            "mit",
            "stanford",
        )
    )


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


def _win32_read_foreground_and_idle() -> Tuple[str, str, float]:
    """纯 Win32 ctypes 读取前台窗口标题、进程名与键鼠空闲秒数（0 弹窗、0 子进程）。"""
    if os.name != "nt":
        return ("Desktop Workspace", "desktop", 0.0)

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    window_title = ""
    process_name = ""
    idle_seconds = 0.0

    try:
        hwnd = user32.GetForegroundWindow()
        if hwnd:
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                window_title = buf.value.strip()

            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value:
                hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
                if hproc:
                    try:
                        size = ctypes.c_ulong(1024)
                        path_buf = ctypes.create_unicode_buffer(1024)
                        if kernel32.QueryFullProcessImageNameW(hproc, 0, path_buf, ctypes.byref(size)):
                            process_name = Path(path_buf.value).name
                    finally:
                        kernel32.CloseHandle(hproc)
    except Exception as exc:
        log.debug("Win32 foreground window probe degraded: %s", exc)

    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if user32.GetLastInputInfo(ctypes.byref(lii)):
            tick32 = int(kernel32.GetTickCount()) & 0xFFFFFFFF
            elapsed_ms = (tick32 - int(lii.dwTime)) & 0xFFFFFFFF
            idle_seconds = round(float(elapsed_ms) / 1000.0, 2)
    except Exception as exc:
        log.debug("Win32 GetLastInputInfo probe degraded: %s", exc)

    return window_title, process_name, idle_seconds


def _win32_tap_virtual_key(vk_code: int) -> bool:
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception as exc:
        log.warning("Win32 keybd_event(0x%X) failed: %s", vk_code, exc)
        return False


def capture_primary_screen_jpeg(*, max_width: int = 1600, quality: int = 86) -> bytes:
    """无感截取当前主屏高清图像并编码为 JPEG（支持缩放保清与传输提速）。"""
    from PIL import ImageGrab

    img = ImageGrab.grab().convert("RGB")
    w, h = img.size
    if w > max_width:
        new_h = max(1, int(round(h * (max_width / float(w)))))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(55, min(95, int(quality))), optimize=True)
    return buf.getvalue()


class OSController:
    """线程安全 Windows OS 遥测与动作执行器（支持单测回调注入与 `dry_run` 隔离）。"""

    def __init__(
        self,
        *,
        media_cooldown_s: float = DEFAULT_MEDIA_COOLDOWN_S,
        context_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        screen_capture_fn: Optional[Callable[[], bytes]] = None,
        key_tap_fn: Optional[Callable[[int], bool]] = None,
        clock_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self._media_cooldown_s = max(0.5, float(media_cooldown_s))
        self._context_fn = context_fn
        self._screen_capture_fn = screen_capture_fn
        self._key_tap_fn = key_tap_fn or _win32_tap_virtual_key
        self._clock_fn = clock_fn or time.monotonic

        self._lock = threading.RLock()
        self._is_muted: bool = False
        self._last_media_toggle_ts: float = -1e9
        self._last_pause_ts: float = -1e9

    @property
    def is_muted(self) -> bool:
        with self._lock:
            return self._is_muted

    def get_os_context(self) -> Dict[str, Any]:
        if self._context_fn is not None:
            raw = dict(self._context_fn() or {})
            wt = str(raw.get("window_title") or "")
            pn = str(raw.get("process_name") or "")
            cat = str(raw.get("app_category") or classify_app_category(wt, pn))
            idle = round(max(0.0, float(raw.get("idle_seconds", 0.0) or 0.0)), 2)
            muted = bool(raw.get("is_muted", self.is_muted))
            return {
                "ok": True,
                "window_title": wt,
                "process_name": pn,
                "app_category": cat,
                "idle_seconds": idle,
                "is_muted": muted,
                "timestamp": str(raw.get("timestamp") or _now_iso()),
            }

        wt, pn, idle = _win32_read_foreground_and_idle()
        return {
            "ok": True,
            "window_title": wt,
            "process_name": pn,
            "app_category": classify_app_category(wt, pn),
            "idle_seconds": idle,
            "is_muted": self.is_muted,
            "timestamp": _now_iso(),
        }

    def trigger_media_mute_pause(
        self,
        *,
        dry_run: bool = False,
        respect_cooldown: bool = True,
    ) -> Dict[str, Any]:
        """触发一键暂停播放 + 静音（VK_MEDIA_PLAY_PAUSE + VK_VOLUME_MUTE），带 >=4s 冷却防抖。"""
        now = float(self._clock_fn())
        with self._lock:
            elapsed = now - self._last_media_toggle_ts
            if respect_cooldown and elapsed < self._media_cooldown_s:
                remaining = round(self._media_cooldown_s - elapsed, 2)
                return {
                    "ok": True,
                    "action": "mute_pause",
                    "dry_run": bool(dry_run),
                    "debounced": True,
                    "cooldown_remaining_s": remaining,
                    "is_muted": self._is_muted,
                    "keys_sent": [],
                    "voice_prompt": "刚切换过静音，稍等几秒再试",
                    "timestamp": _now_iso(),
                }

            keys_sent = []
            if not dry_run:
                if self._key_tap_fn(VK_MEDIA_PLAY_PAUSE):
                    keys_sent.append("VK_MEDIA_PLAY_PAUSE")
                if self._key_tap_fn(VK_VOLUME_MUTE):
                    keys_sent.append("VK_VOLUME_MUTE")

            self._is_muted = not self._is_muted
            self._last_media_toggle_ts = now
            muted_now = self._is_muted

        voice = "已帮你暂停播放并静音" if muted_now else "已恢复声音与播放状态"
        return {
            "ok": True,
            "action": "mute_pause",
            "dry_run": bool(dry_run),
            "debounced": False,
            "cooldown_remaining_s": 0.0,
            "is_muted": muted_now,
            "keys_sent": keys_sent,
            "voice_prompt": voice,
            "timestamp": _now_iso(),
        }

    def trigger_media_pause_only(self, *, dry_run: bool = False) -> bool:
        """离座护屏时仅温和暂停当前媒体播放（不锁屏、不强制切换全局静音）。"""
        now = float(self._clock_fn())
        with self._lock:
            if (now - self._last_pause_ts) < self._media_cooldown_s:
                return False
            self._last_pause_ts = now
        if dry_run:
            return True
        return bool(self._key_tap_fn(VK_MEDIA_PLAY_PAUSE))

    def capture_screen(self) -> bytes:
        if self._screen_capture_fn is not None:
            return bytes(self._screen_capture_fn())
        return capture_primary_screen_jpeg()


_DEFAULT_OS_CONTROLLER = OSController()


def get_os_context() -> Dict[str, Any]:
    return _DEFAULT_OS_CONTROLLER.get_os_context()
