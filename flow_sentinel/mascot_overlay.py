#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
松果心流副驾 FlowSentinel · 超萌会看主人的星眸桌宠 (`flow_sentinel/mascot_overlay.py`)
=============================================================================
基于反重力星眸球纯矢量美学基因独立孵化，专属于 FlowSentinel 的 100% 自包含超萌桌面副驾
（接入松果 CAM 真实物理视觉，化身“会看主人的超萌星眸小团子”）：
  1. 独立 Win32 单实例互斥锁 `Local\\FlowSentinel_XiaoRui_Eye_Mascot`（零冲突独立共存）；
  2. 无边框透明置顶 + Win32 `WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST` +
     `WM_MOUSEACTIVATE -> MA_NOACTIVATE`：永不抢编辑器/网课焦点、不占任务栏；
  3. 默认锚定主屏右下角安全留白（单屏/录屏一镜到底即见），支持左键任意跨屏拖拽并持久化至
     `runtime_data/mascot_config.json`；
  4. 纯 PySide6 `QPainter` 矢量抗锯齿渲染（0 外部贴图、0 眼镜框）：
     - 圆润 Q 弹深空果冻球体 + 3D 倾斜双层星轨 + 顶部软萌星光呆毛感应点；
     - 水灵灵大萌眼（一大一小双高光星点）+ 软萌渐变珊瑚粉腮红 + 灵动迷你 1.5px 小表情嘴；
     - 8 种一眼可辨的超萌治愈微表情 + 顶部圆角磨砂自适应吐槽气泡；
  5. 独立无浏览器生存闭环：每 800ms 轮询本地 `/api/monitor/tick?auto_act=1&vlm_enabled=1&client=mascot`，
     当 `mascot_should_speak=true`（浏览器未活跃 >3.5s）时自主调 `/api/voice/speak` 异步播放 WAV，
     与浏览器 0 双声道重音；支持左键无焦点快捷菜单、右键人设/静音/自动控电脑菜单；
  6. 内置 `--render-sheet <path.png>` 离线高清 8 态矢量渲染验收工具。
"""
from __future__ import annotations

from collections import deque
import argparse
import ctypes
from ctypes import wintypes
import json
import math
import os
import random
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

from .sfx import CuteSfxPlayer

PKG_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PKG_ROOT / "runtime_data"
DEFAULT_CONFIG_PATH = DEFAULT_DATA_DIR / "mascot_config.json"
DEFAULT_LOG_PATH = DEFAULT_DATA_DIR / "mascot_overlay.log"
DEFAULT_PID_FILENAME = "mascot.pid"

MASCOT_MUTEX_NAME = r"Local\FlowSentinel_XiaoRui_Eye_Mascot"
DEFAULT_SERVER_URL = "http://127.0.0.1:8795"

# 画布预留充足上下空间：顶部圆角气泡 + 球体/双星轨/萌系动效 + 底部状态微胶囊，绝不裁切
CANVAS_WIDTH = 264
CANVAS_HEIGHT = 224
DEFAULT_MARGIN_RIGHT = 20
DEFAULT_MARGIN_BOTTOM = 16

ACTIVE_FPS = 48
IDLE_FPS = 14
POLL_INTERVAL_MS = 450
BUBBLE_HOLD_SECONDS = 5.2

VALID_VISUAL_STATES: Tuple[str, ...] = (
    "focusing",
    "phone_alert",
    "thumb_bookmark",
    "palm_mute",
    "away_shield",
    "speaking",
    "drowsy",
    "idle",
)
ACTIVE_VISUAL_STATES = frozenset(
    {
        "focusing",
        "phone_alert",
        "thumb_bookmark",
        "palm_mute",
        "away_shield",
        "speaking",
        "drowsy",
    }
)

VISUAL_STATE_LABELS: Dict[str, str] = {
    "focusing": "专注中",
    "phone_alert": "别玩手机",
    "thumb_bookmark": "已记重点",
    "palm_mute": "已静音",
    "away_shield": "暂离护屏",
    "speaking": "聊天中",
    "drowsy": "有点困啦",
    "idle": "待机",
}

VISUAL_STATE_DEFAULT_BUBBLES: Dict[str, str] = {
    "focusing": "",
    "phone_alert": "别刷手机啦，快回来看电脑",
    "thumb_bookmark": "好嘞，这页帮你记下了！",
    "palm_mute": "已静音暂停",
    "away_shield": "先帮你把屏幕盖住啦",
    "speaking": "欢迎回来，接着忙吧",
    "drowsy": "有点困啦，起来喝口水？",
    "idle": "",
}

# Win32 constants for strict zero-focus-steal floating tool window
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3


# ---------------------------------------------------------------------------
# Pure Helpers (100% Headless Unit-Testable)
# ---------------------------------------------------------------------------

def _log_mascot(msg: str, log_path: Path = DEFAULT_LOG_PATH) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
        if log_path.stat().st_size > 256_000:
            tail = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-250:]
            log_path.write_text("\n".join(tail) + "\n", encoding="utf-8")
    except OSError:  # fallback(reason=mascot_log_write_must_never_crash_ui)
        pass


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:  # fallback(reason=cleanup_temp_file_on_config_write_error)
        try:
            os.unlink(tmp_name)
        except OSError:  # fallback(reason=best_effort_temp_cleanup)
            pass
        raise


def load_mascot_config(config_path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "schema_version": 1,
        "offset_from_right": DEFAULT_MARGIN_RIGHT,
        "offset_from_bottom": DEFAULT_MARGIN_BOTTOM,
        "screen_name": "",
        "local_muted": False,
        "sfx_enabled": True,
        "show_micro_label": False,
    }
    p = Path(config_path)
    if not p.is_file():
        return defaults
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            out = dict(defaults)
            for k in ("offset_from_right", "offset_from_bottom"):
                if k in raw and isinstance(raw[k], (int, float)):
                    out[k] = max(0, int(round(raw[k])))
            if isinstance(raw.get("screen_name"), str):
                out["screen_name"] = raw["screen_name"].strip()
            for k in ("local_muted", "sfx_enabled", "show_micro_label"):
                if k in raw and isinstance(raw[k], bool):
                    out[k] = raw[k]
            return out
    except Exception:  # fallback(reason=corrupt_mascot_config_falls_back_to_defaults)
        pass
    return defaults


def save_mascot_config(cfg: Dict[str, Any], config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    p = Path(config_path)
    merged = load_mascot_config(p)
    merged.update(cfg)
    merged["schema_version"] = 1
    _atomic_write_json(p, merged)
    return p


def normalize_visual_state(raw_state: Optional[str]) -> str:
    s = (raw_state or "").strip().lower()
    if s in VALID_VISUAL_STATES:
        return s
    upper = s.upper()
    return map_engine_to_visual_state(upper)


def map_engine_to_visual_state(
    engine_state: Optional[str],
    *,
    privacy_shield_active: bool = False,
    speaking: bool = False,
    demo_state: Optional[str] = None,
) -> str:
    """将后端核心状态机确定性映射到 8 种超萌松果小瑞视觉态。"""
    if demo_state:
        ds = str(demo_state).strip().lower()
        if ds in VALID_VISUAL_STATES:
            return ds

    st = (engine_state or "IDLE").strip().upper()
    if privacy_shield_active or st == "AWAY":
        return "away_shield"
    if st == "PHONE_ALERT":
        return "phone_alert"
    if st == "GESTURE_THUMB":
        return "thumb_bookmark"
    if st == "GESTURE_PALM":
        return "palm_mute"
    if st == "DROWSY":
        return "drowsy"
    if speaking:
        return "speaking"
    if st in ("FOCUSING", "PAPER_STUDY"):
        return "focusing"
    return "idle"


def _char_display_units(ch: str) -> float:
    code = ord(ch)
    if code < 128:
        return 0.56 if ch.isalnum() or ch in "._-/:()[]" else 0.42
    if 0x2E80 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF or 0xFF00 <= code <= 0xFFEF:
        return 1.0
    return 0.85


def format_bubble_lines(
    text: str,
    *,
    max_units_per_line: float = 11.5,
    max_lines: int = 2,
) -> List[str]:
    """将中文/中英混排提示优雅换行至最多 2 行并自动省略号截断，杜绝溢出画布。"""
    cleaned = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split()).strip()
    if not cleaned:
        return []

    lines: List[str] = []
    cur_chars: List[str] = []
    cur_units = 0.0
    idx = 0
    n = len(cleaned)

    while idx < n:
        ch = cleaned[idx]
        w = _char_display_units(ch)
        if cur_units + w <= max_units_per_line or not cur_chars:
            cur_chars.append(ch)
            cur_units += w
            idx += 1
            continue

        if len(lines) + 1 >= max_lines:
            while cur_chars and (cur_units + 0.85 > max_units_per_line):
                popped = cur_chars.pop()
                cur_units -= _char_display_units(popped)
            line_str = "".join(cur_chars).rstrip(" ，,。.;；:：!！?？·-")
            lines.append((line_str or "".join(cur_chars[:1])) + "…")
            return lines

        split_at = len(cur_chars)
        for back in range(1, min(4, len(cur_chars))):
            cand = cur_chars[-back]
            if cand in " ，,。！!？?·：:;；":
                split_at = len(cur_chars) - back + 1
                break
        if split_at < len(cur_chars):
            head = "".join(cur_chars[:split_at]).strip()
            tail = cur_chars[split_at:]
            lines.append(head)
            cur_chars = list(tail)
            cur_units = sum(_char_display_units(c) for c in cur_chars)
        else:
            lines.append("".join(cur_chars).strip())
            cur_chars = []
            cur_units = 0.0

    if cur_chars:
        lines.append("".join(cur_chars).strip())

    return [ln for ln in lines[:max_lines] if ln]


def select_target_screen_info(
    screens: Sequence[Dict[str, Any]],
    *,
    preferred_screen_name: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    FlowSentinel 桌宠屏幕锚定策略：
      1. 若用户曾手动拖拽并持久化了某块屏幕 `preferred_screen_name` 且该屏幕仍在线，则恢复到该屏；
      2. 默认首次启动优先锚定 **主屏（is_primary=True）** 右下角安全留白（单屏/录屏一镜到底即见）。
    """
    if not screens:
        return None
    pref = (preferred_screen_name or "").strip()
    if pref:
        for sc in screens:
            if str(sc.get("name") or "").strip() == pref or str(sc.get("device") or "").strip() == pref:
                return dict(sc)

    for sc in screens:
        if bool(sc.get("is_primary")):
            return dict(sc)
    return dict(screens[0])


def compute_anchor_position(
    avail_rect: Tuple[int, int, int, int],
    widget_w: int,
    widget_h: int,
    *,
    offset_from_right: int = DEFAULT_MARGIN_RIGHT,
    offset_from_bottom: int = DEFAULT_MARGIN_BOTTOM,
) -> Tuple[int, int]:
    """根据可用工作区计算右下角锚定坐标，并严格夹紧在屏幕安全区内。"""
    ax, ay, aw, ah = (int(avail_rect[0]), int(avail_rect[1]), int(avail_rect[2]), int(avail_rect[3]))
    ww = max(1, int(widget_w))
    wh = max(1, int(widget_h))
    raw_x = ax + aw - ww - int(offset_from_right)
    raw_y = ay + ah - wh - int(offset_from_bottom)
    min_x = ax
    max_x = max(ax, ax + aw - ww)
    min_y = ay
    max_y = max(ay, ay + ah - wh)
    return (
        max(min_x, min(max_x, raw_x)),
        max(min_y, min(max_y, raw_y)),
    )


def compute_relative_offsets(
    avail_rect: Tuple[int, int, int, int],
    pos_x: int,
    pos_y: int,
    widget_w: int,
    widget_h: int,
) -> Tuple[int, int]:
    """将拖拽后的左上角坐标转换为距屏幕右下角的相对偏移，便于分辨率/DPI 变化自愈。"""
    ax, ay, aw, ah = (int(avail_rect[0]), int(avail_rect[1]), int(avail_rect[2]), int(avail_rect[3]))
    off_r = (ax + aw - int(widget_w)) - int(pos_x)
    off_b = (ay + ah - int(widget_h)) - int(pos_y)
    return (
        max(0, min(max(0, aw - int(widget_w)), off_r)),
        max(0, min(max(0, ah - int(widget_h)), off_b)),
    )


def should_mascot_speak_event(
    *,
    mascot_should_speak: bool,
    local_muted: bool,
    voice_prompt: str,
    voice_seq: int,
    last_spoken_seq: int,
    last_spoken_text: str,
    last_spoken_ts: float,
    now_ts: float,
    repeat_cooldown_s: float = 4.0,
) -> bool:
    """确定性双声道防重音 + 去重防复读仲裁器。"""
    txt = (voice_prompt or "").strip()
    if not txt or local_muted or not mascot_should_speak:
        return False
    if voice_seq > 0 and voice_seq <= last_spoken_seq:
        return False
    if txt == (last_spoken_text or "").strip() and (now_ts - last_spoken_ts) < repeat_cooldown_s:
        return False
    return True


def compute_target_fps(visual_state: str, *, animating_transition: bool = False) -> int:
    """活跃/过渡态 48fps 丝滑动画；省电守门态 `idle` 降至 14fps（CPU < 1%）。"""
    if animating_transition or str(visual_state) in ACTIVE_VISUAL_STATES:
        return ACTIVE_FPS
    return IDLE_FPS


class PinballPhysics:
    """纯 Python 无 GUI 依赖的多屏弹球惯性物理引擎（副屏 ⇄ PC 主屏 ⇄ 松果 CAM 破壁联动）。"""

    FLING_SPEED_THRESHOLD = 520.0
    MAX_SPEED = 3600.0
    STOP_SPEED = 72.0
    RESTITUTION = 0.84
    GRAVITY = 95.0
    DRAG_PER_48FPS = 0.9855

    def __init__(self) -> None:
        self.active: bool = False
        self.x: float = 0.0
        self.y: float = 0.0
        self.vx: float = 0.0
        self.vy: float = 0.0
        self.bounce_count: int = 0
        self.last_screen_name: str = ""
        self._samples: Deque[Tuple[float, float, float]] = deque(maxlen=12)

    def clear_samples(self) -> None:
        self._samples.clear()

    def record_drag_sample(self, t_mono: float, px: float, py: float) -> None:
        self._samples.append((float(t_mono), float(px), float(py)))
        cutoff = float(t_mono) - 0.125
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def compute_release_velocity(self, now_mono: Optional[float] = None) -> Tuple[float, float]:
        if len(self._samples) < 2:
            return (0.0, 0.0)
        now = self._samples[-1][0] if now_mono is None else float(now_mono)
        # 若松手前手已经停顿 >110ms，视为温柔摆位而非甩出
        if (now - self._samples[-1][0]) > 0.11:
            return (0.0, 0.0)
        t0, x0, y0 = self._samples[0]
        t1, x1, y1 = self._samples[-1]
        dt = t1 - t0
        if dt < 0.008:
            return (0.0, 0.0)
        vx = (x1 - x0) / dt
        vy = (y1 - y0) / dt
        spd = math.hypot(vx, vy)
        if spd > self.MAX_SPEED:
            scale = self.MAX_SPEED / spd
            vx *= scale
            vy *= scale
        return (vx, vy)

    def launch(
        self,
        x: float,
        y: float,
        vx: float,
        vy: float,
        *,
        screen_name: str = "",
        force: bool = False,
    ) -> bool:
        spd = math.hypot(vx, vy)
        if (not force) and spd < self.FLING_SPEED_THRESHOLD:
            return False
        if spd > self.MAX_SPEED:
            scale = self.MAX_SPEED / spd
            vx *= scale
            vy *= scale
        self.active = True
        self.x = float(x)
        self.y = float(y)
        self.vx = float(vx)
        self.vy = float(vy)
        self.bounce_count = 0
        self.last_screen_name = str(screen_name or "")
        return True

    def stop(self) -> None:
        self.active = False
        self.vx = 0.0
        self.vy = 0.0

    @staticmethod
    def _find_screen_for_point(screens: Sequence[Dict[str, Any]], cx: float, cy: float) -> Optional[Dict[str, Any]]:
        for sc in screens:
            gx = float(sc["phys_geom_x"])
            gy = float(sc["phys_geom_y"])
            gw = float(sc["phys_geom_w"])
            gh = float(sc["phys_geom_h"])
            if gx <= cx < gx + gw and gy <= cy < gy + gh:
                return sc
        return None

    @staticmethod
    def _point_in_avail(screens: Sequence[Dict[str, Any]], px: float, py: float) -> Optional[Dict[str, Any]]:
        for sc in screens:
            ax = float(sc["phys_avail_x"])
            ay = float(sc["phys_avail_y"])
            aw = float(sc["phys_avail_w"])
            ah = float(sc["phys_avail_h"])
            if ax <= px <= ax + aw and ay <= py <= ay + ah:
                return sc
        return None

    @classmethod
    def clamp_position_to_screens(
        cls,
        x: float,
        y: float,
        screens: Sequence[Dict[str, Any]],
        widget_w: float,
        widget_h: float,
    ) -> Tuple[float, float, Optional[Dict[str, Any]]]:
        """保证小瑞球体核心 100% 停留在某块在线显示器的可见工作区内，永不穿墙消失。"""
        if not screens:
            return (float(x), float(y), None)
        half_w = widget_w * 0.5
        orb_cy_off = widget_h * 0.61
        orb_r = min(widget_w, widget_h) * 0.24
        cx = float(x) + half_w
        cy = float(y) + orb_cy_off
        target = cls._point_in_avail(screens, cx, cy) or cls._find_screen_for_point(screens, cx, cy)
        if target is None:
            target = min(
                screens,
                key=lambda s: math.hypot(
                    cx - max(float(s["phys_avail_x"]), min(float(s["phys_avail_x"]) + float(s["phys_avail_w"]), cx)),
                    cy - max(float(s["phys_avail_y"]), min(float(s["phys_avail_y"]) + float(s["phys_avail_h"]), cy)),
                ),
            )
        ax0 = float(target["phys_avail_x"])
        ay0 = float(target["phys_avail_y"])
        ax1 = ax0 + float(target["phys_avail_w"])
        ay1 = ay0 + float(target["phys_avail_h"])
        clamped_cx = max(ax0 + orb_r, min(ax1 - orb_r, cx))
        clamped_cy = max(ay0 + orb_r, min(ay1 - orb_r, cy))
        return (clamped_cx - half_w, clamped_cy - orb_cy_off, target)

    def step(
        self,
        dt: float,
        screens: Sequence[Dict[str, Any]],
        widget_w: float,
        widget_h: float,
        *,
        board_online: bool = False,
    ) -> Dict[str, Any]:
        """子步进推进弹球物理：严格基于多屏物理工作区并集防穿墙，杜绝异形拼接/副屏外沿飞丢。"""
        if not self.active or not screens:
            return {"active": False}
        dt_total = max(0.004, min(0.05, float(dt)))
        half_w = widget_w * 0.5
        orb_cy_off = widget_h * 0.61
        orb_r = min(widget_w, widget_h) * 0.24

        # 先确保当前起点在有效屏内（防止松手时半个身子已在副屏左沿外）
        cx = self.x + half_w
        cy = self.y + orb_cy_off
        active_sc = self._point_in_avail(screens, cx, cy)
        if active_sc is None:
            self.x, self.y, active_sc = self.clamp_position_to_screens(self.x, self.y, screens, widget_w, widget_h)
            cx = self.x + half_w
            cy = self.y + orb_cy_off
        assert active_sc is not None

        # 速度阻尼与轻重力
        self.vy += self.GRAVITY * dt_total
        damp = self.DRAG_PER_48FPS ** (dt_total * 48.0)
        self.vx *= damp
        self.vy *= damp

        rightmost = max(screens, key=lambda s: float(s["phys_geom_x"]) + float(s["phys_geom_w"]))
        rightmost_edge = float(rightmost["phys_geom_x"]) + float(rightmost["phys_geom_w"])
        rightmost_top = float(rightmost["phys_geom_y"])
        rightmost_h = max(1.0, float(rightmost["phys_geom_h"]))

        # 按每子步 <= 18px 细分，彻底杜绝高速穿墙 tunneling
        dist_est = math.hypot(self.vx * dt_total, self.vy * dt_total)
        n_sub = max(1, min(14, int(math.ceil(dist_est / 18.0))))
        sub_dt = dt_total / float(n_sub)

        crossed_seam = False
        seam_dir = 0.0
        bounced_edge = ""
        bounce_speed = 0.0

        for _ in range(n_sub):
            # ── X 轴推进与碰撞 ──
            cand_cx = cx + self.vx * sub_dt
            # 1) 右甩过 PC 主屏 最右边界且松果在线 -> 破壁轰进松果小屏！
            if (
                board_online
                and self.vx > 190.0
                and (cand_cx + orb_r) >= (rightmost_edge - 8.0)
                and cy >= (rightmost_top + 90.0)
                and active_sc is rightmost
            ):
                y_ratio = max(0.10, min(0.90, (cy - rightmost_top) / rightmost_h))
                board_vx = max(320.0, min(920.0, self.vx * 0.38))
                board_vy = max(-520.0, min(520.0, self.vy * 0.34))
                self.active = False
                return {
                    "active": False,
                    "portal_to_board": True,
                    "entry_y_ratio": y_ratio,
                    "board_vx": board_vx,
                    "board_vy": board_vy,
                    "x": int(round(rightmost_edge - widget_w * 0.72)),
                    "y": int(round(cy - orb_cy_off)),
                }

            edge_probe_x = cand_cx + (orb_r if self.vx >= 0 else -orb_r)
            sc_center_x = self._point_in_avail(screens, cand_cx, cy)
            sc_edge_x = self._point_in_avail(screens, edge_probe_x, cy)
            if sc_center_x is not None and sc_edge_x is not None:
                cx = cand_cx
                if sc_center_x is not active_sc:
                    next_name = str(sc_center_x.get("name") or "")
                    if self.last_screen_name and next_name != self.last_screen_name:
                        crossed_seam = True
                        seam_dir = 1.0 if self.vx >= 0 else -1.0
                    self.last_screen_name = next_name
                    active_sc = sc_center_x
            else:
                # 碰到了外墙（含副屏最左边界 / 主屏左上阶梯空虚区）-> 严格反向弹性反弹并锁在当前屏安全边！
                ax0 = float(active_sc["phys_avail_x"])
                ax1 = ax0 + float(active_sc["phys_avail_w"])
                if self.vx < 0:
                    cx = max(ax0 + orb_r, min(ax1 - orb_r, cx))
                    bounce_speed = max(bounce_speed, abs(self.vx))
                    self.vx = abs(self.vx) * self.RESTITUTION
                    bounced_edge = bounced_edge or "left"
                elif self.vx > 0:
                    cx = max(ax0 + orb_r, min(ax1 - orb_r, cx))
                    bounce_speed = max(bounce_speed, abs(self.vx))
                    self.vx = -abs(self.vx) * self.RESTITUTION
                    bounced_edge = bounced_edge or "right"

            # ── Y 轴推进与碰撞 ──
            cand_cy = cy + self.vy * sub_dt
            edge_probe_y = cand_cy + (orb_r if self.vy >= 0 else -orb_r)
            sc_center_y = self._point_in_avail(screens, cx, cand_cy)
            sc_edge_y = self._point_in_avail(screens, cx, edge_probe_y)
            if sc_center_y is not None and sc_edge_y is not None:
                cy = cand_cy
                if sc_center_y is not active_sc:
                    next_name = str(sc_center_y.get("name") or "")
                    if self.last_screen_name and next_name != self.last_screen_name:
                        crossed_seam = True
                        seam_dir = 1.0 if self.vx >= 0 else -1.0
                    self.last_screen_name = next_name
                    active_sc = sc_center_y
            else:
                ay0 = float(active_sc["phys_avail_y"])
                ay1 = ay0 + float(active_sc["phys_avail_h"])
                if self.vy < 0:
                    cy = max(ay0 + orb_r, min(ay1 - orb_r, cy))
                    bounce_speed = max(bounce_speed, abs(self.vy))
                    self.vy = abs(self.vy) * self.RESTITUTION
                    bounced_edge = bounced_edge or "top"
                elif self.vy > 0:
                    cy = max(ay0 + orb_r, min(ay1 - orb_r, cy))
                    bounce_speed = max(bounce_speed, abs(self.vy))
                    self.vy = -abs(self.vy) * self.RESTITUTION
                    bounced_edge = bounced_edge or "bottom"

        if bounced_edge:
            self.bounce_count += 1

        # 终极兜底钳制：绝不允许球心超出有效屏幕半像素
        self.x, self.y, active_sc = self.clamp_position_to_screens(
            cx - half_w, cy - orb_cy_off, screens, widget_w, widget_h
        )
        spd_now = math.hypot(self.vx, self.vy)
        settled = False
        if spd_now < self.STOP_SPEED:
            self.active = False
            self.vx = 0.0
            self.vy = 0.0
            settled = True

        return {
            "active": self.active,
            "x": int(round(self.x)),
            "y": int(round(self.y)),
            "vx": self.vx,
            "vy": self.vy,
            "speed": spd_now,
            "bounced_edge": bounced_edge,
            "bounce_speed": bounce_speed,
            "bounce_count": self.bounce_count,
            "crossed_seam": crossed_seam,
            "seam_dir": seam_dir,
            "settled": settled,
            "screen": active_sc,
        }


def compute_flow_orb_visual_spec(visual_state: str) -> Dict[str, Any]:
    """返回 8 大「超萌会看主人的松果小瑞」配色、Q 弹尺寸、眼型、腮红浓度与小表情嘴参数。"""
    st = normalize_visual_state(visual_state)

    if st == "focusing":
        return {
            "visual_state": "focusing",
            "diameter": 94.0,
            "alpha": 0.97,
            "core_top": (18, 62, 68),
            "core_bot": (9, 28, 38),
            "glow_primary": (16, 185, 129),      # 温润翡翠柔光 #10B981
            "glow_secondary": (110, 231, 183),   # 柔雾薄荷 #6EE7B7
            "eye_color": (196, 255, 238),
            "eye_mode": "focused",
            "mouth_mode": "smile",
            "blush_color": (255, 134, 168),
            "blush_alpha": 0.62,
            "bubble_border": (16, 185, 129),
            "orbit_speed": 0.90,
            "float_amp": 2.6,
            "show_ripples": False,
            "show_pout_puff": False,
            "show_sparkles": False,
            "show_mute_wave": False,
            "show_shield_halo": False,
            "show_sleep_bubble": False,
        }

    if st == "phone_alert":
        return {
            "visual_state": "phone_alert",
            "diameter": 100.0,
            "alpha": 0.99,
            "core_top": (92, 30, 52),
            "core_bot": (46, 14, 28),
            "glow_primary": (251, 113, 133),     # 珊瑚粉红（气鼓鼓但不吓人）#FB7185
            "glow_secondary": (244, 63, 94),     # 娇嗔玫红 #F43F5E
            "eye_color": (255, 224, 206),
            "eye_mode": "pout_stare",
            "mouth_mode": "pout_wave",
            "blush_color": (255, 102, 138),
            "blush_alpha": 0.92,
            "bubble_border": (244, 63, 94),
            "orbit_speed": 2.5,
            "float_amp": 3.4,
            "show_ripples": False,
            "show_pout_puff": True,
            "show_sparkles": False,
            "show_mute_wave": False,
            "show_shield_halo": False,
            "show_sleep_bubble": False,
        }

    if st == "thumb_bookmark":
        return {
            "visual_state": "thumb_bookmark",
            "diameter": 96.0,
            "alpha": 0.98,
            "core_top": (38, 42, 104),
            "core_bot": (18, 20, 56),
            "glow_primary": (129, 140, 248),     # 梦幻靛紫蓝 #818CF8
            "glow_secondary": (56, 189, 248),    # 星尘天青 #38BDF8
            "eye_color": (236, 246, 255),
            "eye_mode": "star",
            "mouth_mode": "cat_happy",
            "blush_color": (255, 128, 178),
            "blush_alpha": 0.78,
            "bubble_border": (99, 102, 241),
            "orbit_speed": 2.1,
            "float_amp": 3.5,
            "show_ripples": False,
            "show_pout_puff": False,
            "show_sparkles": True,
            "show_mute_wave": False,
            "show_shield_halo": False,
            "show_sleep_bubble": False,
        }

    if st == "palm_mute":
        return {
            "visual_state": "palm_mute",
            "diameter": 92.0,
            "alpha": 0.96,
            "core_top": (78, 52, 24),
            "core_bot": (38, 24, 12),
            "glow_primary": (245, 158, 11),      # 暖琥珀蜜糖 #F59E0B
            "glow_secondary": (253, 224, 71),    # 柔金 #FDE047
            "eye_color": (255, 244, 214),
            "eye_mode": "wink",
            "mouth_mode": "cat_wink",
            "blush_color": (255, 136, 152),
            "blush_alpha": 0.72,
            "bubble_border": (245, 158, 11),
            "orbit_speed": 0.65,
            "float_amp": 2.0,
            "show_ripples": False,
            "show_pout_puff": False,
            "show_sparkles": False,
            "show_mute_wave": True,
            "show_shield_halo": False,
            "show_sleep_bubble": False,
        }

    if st == "away_shield":
        return {
            "visual_state": "away_shield",
            "diameter": 92.0,
            "alpha": 0.96,
            "core_top": (28, 38, 88),
            "core_bot": (13, 18, 48),
            "glow_primary": (96, 165, 250),      # 深空星梦蓝 #60A5FA
            "glow_secondary": (129, 140, 248),   # 守护星靛 #818CF8
            "eye_color": (214, 230, 255),
            "eye_mode": "sentry_gentle",
            "mouth_mode": "calm_smile",
            "blush_color": (244, 142, 186),
            "blush_alpha": 0.48,
            "bubble_border": (99, 102, 241),
            "orbit_speed": 0.68,
            "float_amp": 2.0,
            "show_ripples": False,
            "show_pout_puff": False,
            "show_sparkles": False,
            "show_mute_wave": False,
            "show_shield_halo": True,
            "show_sleep_bubble": False,
        }

    if st == "speaking":
        return {
            "visual_state": "speaking",
            "diameter": 96.0,
            "alpha": 0.98,
            "core_top": (86, 40, 56),
            "core_bot": (42, 18, 30),
            "glow_primary": (251, 146, 60),      # 暖桃粉金 #FB923C
            "glow_secondary": (255, 122, 162),   # 甜桃粉 #FF7AA2
            "eye_color": (255, 240, 222),
            "eye_mode": "happy",
            "mouth_mode": "speaking",
            "blush_color": (255, 114, 154),
            "blush_alpha": 0.88,
            "bubble_border": (251, 146, 60),
            "orbit_speed": 1.70,
            "float_amp": 3.2,
            "show_ripples": True,
            "show_pout_puff": False,
            "show_sparkles": False,
            "show_mute_wave": False,
            "show_shield_halo": False,
            "show_sleep_bubble": False,
        }

    if st == "drowsy":
        return {
            "visual_state": "drowsy",
            "diameter": 90.0,
            "alpha": 0.95,
            "core_top": (74, 44, 28),
            "core_bot": (36, 20, 14),
            "glow_primary": (249, 115, 22),      # 暖橘柔光 #F97316
            "glow_secondary": (253, 186, 116),   # 杏子奶橘 #FDBA74
            "eye_color": (255, 232, 206),
            "eye_mode": "sleepy_droop",
            "mouth_mode": "sleepy_o",
            "blush_color": (255, 134, 154),
            "blush_alpha": 0.68,
            "bubble_border": (249, 115, 22),
            "orbit_speed": 0.48,
            "float_amp": 2.4,
            "show_ripples": False,
            "show_pout_puff": False,
            "show_sparkles": False,
            "show_mute_wave": False,
            "show_shield_halo": False,
            "show_sleep_bubble": True,
        }

    # Default: `idle` (Q 弹迷你星眸小团子 · 14fps 省电守门)
    return {
        "visual_state": "idle",
        "diameter": 70.0,
        "alpha": 0.82,
        "core_top": (26, 46, 90),
        "core_bot": (12, 22, 48),
        "glow_primary": (96, 165, 250),          # 星眸软蓝
        "glow_secondary": (103, 232, 249),       # 柔青微光
        "eye_color": (196, 236, 255),
        "eye_mode": "idle_cute",
        "mouth_mode": "calm_smile",
        "blush_color": (255, 138, 174),
        "blush_alpha": 0.52,
        "bubble_border": (96, 165, 250),
        "orbit_speed": 0.34,
        "float_amp": 1.9,
        "show_ripples": False,
        "show_pout_puff": False,
        "show_sparkles": False,
        "show_mute_wave": False,
        "show_shield_halo": False,
        "show_sleep_bubble": False,
    }


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_rgb(c1: Sequence[float], c2: Sequence[float], t: float) -> Tuple[float, float, float]:
    return (
        _lerp(float(c1[0]), float(c2[0]), t),
        _lerp(float(c1[1]), float(c2[1]), t),
        _lerp(float(c1[2]), float(c2[2]), t),
    )


# ---------------------------------------------------------------------------
# Pure Vector QPainter Renderer (Kawaii Star-Mochi Edition · 0 Glasses)
# ---------------------------------------------------------------------------

def _build_four_point_star_path(cx: float, cy: float, outer_r: float, inner_r: float):
    from PySide6.QtGui import QPainterPath

    path = QPainterPath()
    for i in range(8):
        ang = -math.pi * 0.5 + i * (math.pi * 0.25)
        rad = outer_r if i % 2 == 0 else inner_r
        px = cx + math.cos(ang) * rad
        py = cy + math.sin(ang) * rad
        if i == 0:
            path.moveTo(px, py)
        else:
            path.lineTo(px, py)
    path.closeSubpath()
    return path


def _draw_dewy_big_eye(
    painter: Any,
    ex: float,
    ey: float,
    ew: float,
    eh: float,
    *,
    eye_color: Any,
    glow_color: Any,
    is_active: bool,
    clip_path: Any = None,
) -> None:
    """绘制水灵灵大萌眼：柔光晕 + 上亮下深宝石渐变椭圆 + 一大一小双高光星点。"""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QBrush, QColor, QLinearGradient, QRadialGradient

    # 柔和眼周光晕
    eg = QRadialGradient(QPointF(ex, ey), max(ew, eh) * 1.18)
    eg.setColorAt(0.0, QColor(eye_color.red(), eye_color.green(), eye_color.blue(), 135 if is_active else 88))
    eg.setColorAt(1.0, QColor(eye_color.red(), eye_color.green(), eye_color.blue(), 0))
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(eg))
    painter.drawEllipse(QPointF(ex, ey), max(ew, eh) * 1.18, max(ew, eh) * 1.08)

    painter.save()
    if clip_path is not None:
        painter.setClipPath(clip_path)

    erect = QRectF(ex - ew * 0.5, ey - eh * 0.5, ew, eh)
    # 宝石水润渐变：上方清澈亮光，下方微微融入主题星色
    eye_grad = QLinearGradient(ex, erect.top(), ex, erect.bottom())
    eye_grad.setColorAt(0.0, QColor(min(255, eye_color.red() + 20), min(255, eye_color.green() + 20), min(255, eye_color.blue() + 20), 255))
    eye_grad.setColorAt(0.62, eye_color)
    eye_grad.setColorAt(1.0, QColor(
        int(eye_color.red() * 0.65 + glow_color.red() * 0.35),
        int(eye_color.green() * 0.65 + glow_color.green() * 0.35),
        int(eye_color.blue() * 0.65 + glow_color.blue() * 0.35),
        255,
    ))
    painter.setBrush(QBrush(eye_grad))
    painter.drawRoundedRect(erect, min(ew, eh) * 0.49, min(ew, eh) * 0.49)

    # 下沿一抹水光折射柔弧（让眼睛立刻“水汪汪”）
    if eh > 8.0:
        shimmer_rect = QRectF(ex - ew * 0.28, ey + eh * 0.16, ew * 0.56, eh * 0.24)
        painter.setBrush(QColor(255, 255, 255, 86))
        painter.drawEllipse(shimmer_rect)

    # 一大一小双高光星点（大白高光点 + 右下微星闪）
    if eh > 6.5:
        big_r = max(1.8, ew * 0.23)
        painter.setBrush(QColor(255, 255, 255, 250))
        painter.drawEllipse(QPointF(ex - ew * 0.17, ey - eh * 0.21), big_r, big_r)

        small_r = max(1.1, ew * 0.125)
        painter.setBrush(QColor(255, 255, 255, 232))
        painter.drawEllipse(QPointF(ex + ew * 0.19, ey + eh * 0.18), small_r, small_r)

    painter.restore()


def _draw_kawaii_blush(
    painter: Any,
    cx: float,
    cy: float,
    r: float,
    *,
    blush_color: Any,
    blush_alpha: float,
) -> None:
    """绘制双眼下方左右两团软萌渐变珊瑚粉腮红。"""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QBrush, QColor, QRadialGradient

    if blush_alpha <= 0.02:
        return
    bx_off = r * 0.45
    by = cy + r * 0.20
    rx = r * 0.21
    ry = r * 0.115
    peak_a = int(max(0, min(210, blush_alpha * 185)))

    painter.save()
    painter.setPen(Qt.NoPen)
    for side in (-1.0, 1.0):
        bx = cx + side * bx_off
        painter.save()
        painter.translate(bx, by)
        painter.scale(1.0, ry / max(1.0, rx))
        grad = QRadialGradient(QPointF(0.0, 0.0), rx)
        grad.setColorAt(0.0, QColor(blush_color.red(), blush_color.green(), blush_color.blue(), peak_a))
        grad.setColorAt(0.58, QColor(blush_color.red(), blush_color.green(), blush_color.blue(), int(peak_a * 0.45)))
        grad.setColorAt(1.0, QColor(blush_color.red(), blush_color.green(), blush_color.blue(), 0))
        painter.setBrush(QBrush(grad))
        painter.drawEllipse(QRectF(-rx, -rx, rx * 2.0, rx * 2.0))
        painter.restore()
    painter.restore()


def _draw_mini_expression_mouth(
    painter: Any,
    cx: float,
    cy: float,
    r: float,
    *,
    mouth_mode: str,
    eye_color: Any,
    phase: float,
) -> None:
    """绘制极简精致 1.6px 矢量迷你小表情嘴，克制灵动不花哨。"""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QPainterPath, QPen

    my = cy + r * 0.175
    stroke_w = max(1.4, min(2.0, r * 0.038))
    pen = QPen(QColor(eye_color.red(), eye_color.green(), eye_color.blue(), 230), stroke_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

    painter.save()
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)

    if mouth_mode in ("smile", "calm_smile"):
        # 乖巧小微笑弧 ◡
        mw = r * (0.20 if mouth_mode == "smile" else 0.16)
        mh = r * (0.11 if mouth_mode == "smile" else 0.075)
        path = QPainterPath()
        path.moveTo(cx - mw * 0.5, my - mh * 0.15)
        path.quadTo(cx, my + mh, cx + mw * 0.5, my - mh * 0.15)
        painter.drawPath(path)

    elif mouth_mode in ("cat_happy", "cat_wink"):
        # 软萌小猫嘴 ω
        mw = r * 0.24
        mh = r * 0.105
        path = QPainterPath()
        path.moveTo(cx - mw * 0.5, my - mh * 0.10)
        path.quadTo(cx - mw * 0.25, my + mh, cx, my + mh * 0.05)
        path.quadTo(cx + mw * 0.25, my + mh, cx + mw * 0.5, my - mh * 0.10)
        painter.drawPath(path)

    elif mouth_mode == "pout_wave":
        # 抓包刷手机：气鼓鼓傲娇小波浪撇嘴
        mw = r * 0.23
        mh = r * 0.085
        path = QPainterPath()
        path.moveTo(cx - mw * 0.5, my + mh * 0.45)
        path.quadTo(cx - mw * 0.24, my - mh * 0.75, cx, my + mh * 0.25)
        path.quadTo(cx + mw * 0.24, my - mh * 0.75, cx + mw * 0.5, my + mh * 0.45)
        painter.drawPath(path)

    elif mouth_mode == "speaking":
        # 说话轻盈律动可爱小嘴（柔和半圆微笑随声波微张合）
        open_k = 0.55 + 0.45 * abs(math.sin(phase * 8.5))
        mw = r * 0.21
        mh = r * (0.09 + 0.09 * open_k)
        path = QPainterPath()
        path.moveTo(cx - mw * 0.5, my - mh * 0.15)
        path.quadTo(cx, my + mh * 1.15, cx + mw * 0.5, my - mh * 0.15)
        path.quadTo(cx, my + mh * 0.18, cx - mw * 0.5, my - mh * 0.15)
        painter.setBrush(QColor(255, 152, 178, 175))
        painter.drawPath(path)

    elif mouth_mode == "sleepy_o":
        # 犯困软萌小 o 嘴
        mr = max(2.2, r * 0.072)
        painter.setBrush(QColor(255, 168, 180, 120))
        painter.drawEllipse(QPointF(cx, my + r * 0.03), mr, mr * 1.12)

    elif mouth_mode == "surprised_o":
        # 被拎起/惊喜软萌小圆惊呼嘴
        mr = max(2.8, r * 0.095)
        painter.setBrush(QColor(255, 140, 172, 168))
        painter.drawEllipse(QPointF(cx, my + r * 0.04), mr * 0.92, mr * 1.18)

    elif mouth_mode == "flying_yay":
        # 弹球飞行超爽开心大张小嘴
        mw = r * 0.25
        mh = r * 0.16
        path = QPainterPath()
        path.moveTo(cx - mw * 0.5, my - mh * 0.18)
        path.quadTo(cx, my + mh * 1.25, cx + mw * 0.5, my - mh * 0.18)
        path.quadTo(cx, my + mh * 0.08, cx - mw * 0.5, my - mh * 0.18)
        painter.setBrush(QColor(255, 128, 164, 195))
        painter.drawPath(path)

    elif mouth_mode == "dizzy_wave":
        # 弹晕软萌波浪小晕嘴
        mw = r * 0.26
        mh = r * 0.075
        wob = math.sin(phase * 12.0) * 1.1
        path = QPainterPath()
        path.moveTo(cx - mw * 0.5, my + wob)
        path.quadTo(cx - mw * 0.25, my - mh * 1.1 - wob, cx, my + wob * 0.5)
        path.quadTo(cx + mw * 0.25, my + mh * 1.1 + wob, cx + mw * 0.5, my - wob)
        painter.drawPath(path)

    painter.restore()


def _draw_mini_heart(painter: Any, cx: float, cy: float, size: float, *, color: Any) -> None:
    """绘制飘浮萌系迷你小爱心（开心/夸夸微表情专属）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPainterPath

    painter.save()
    painter.translate(cx, cy)
    p = QPainterPath()
    p.moveTo(0.0, size * 0.42)
    p.cubicTo(-size * 0.95, -size * 0.15, -size * 0.55, -size * 0.95, 0.0, -size * 0.35)
    p.cubicTo(size * 0.55, -size * 0.95, size * 0.95, -size * 0.15, 0.0, size * 0.42)
    p.closeSubpath()
    painter.setPen(Qt.NoPen)
    painter.setBrush(color)
    painter.drawPath(p)
    painter.restore()


def _draw_dizzy_spiral_eye(painter: Any, ex: float, ey: float, r_max: float, *, color: Any, phase: float, side: float) -> None:
    """绘制超萌旋转蚊香螺旋眼（弹球高速连撞停下后晕乎乎专用）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPainterPath, QPen

    path = QPainterPath()
    steps = 30
    rot_off = phase * 9.5 * side
    for i in range(steps + 1):
        u = i / float(steps)
        ang = rot_off + u * 2.65 * math.tau
        rad = r_max * u
        px = ex + math.cos(ang) * rad
        py = ey + math.sin(ang) * rad
        if i == 0:
            path.moveTo(px, py)
        else:
            path.lineTo(px, py)
    painter.save()
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(color, max(1.8, r_max * 0.22), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.drawPath(path)
    painter.restore()


def _draw_pout_puff_mark(painter: Any, x: float, y: float, size: float, *, color: Any) -> None:
    """绘制萌系动漫风小生气微星花（4 条柔和外凸小弧，可爱傲娇不凶恶）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QPainterPath, QPen

    painter.save()
    painter.translate(x, y)
    painter.rotate(14.0)
    pen = QPen(QColor(color.red(), color.green(), color.blue(), 238), max(1.8, size * 0.22), Qt.SolidLine, Qt.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    for ang_deg in (0, 90, 180, 270):
        painter.save()
        painter.rotate(ang_deg)
        p = QPainterPath()
        p.moveTo(size * 0.24, -size * 0.85)
        p.quadTo(size * 0.24, -size * 0.24, size * 0.85, -size * 0.24)
        painter.drawPath(p)
        painter.restore()
    painter.restore()


def _draw_top_speech_bubble(
    painter: Any,
    cx: float,
    anchor_bottom_y: float,
    canvas_width: int,
    *,
    text: str,
    border_color: Any,
    opacity: float,
) -> None:
    """绘制球体正上方自适应圆角磨砂气泡（最多 2 行，绝不溢出画布）。"""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainterPath, QPen

    if not text or opacity <= 0.03:
        return
    lines = format_bubble_lines(text, max_units_per_line=11.5, max_lines=2)
    if not lines:
        return

    painter.save()
    painter.setOpacity(max(0.0, min(1.0, opacity)))
    font = QFont("Microsoft YaHei UI", 8, QFont.DemiBold)
    painter.setFont(font)
    fm = painter.fontMetrics()

    pad_x = 12.0
    pad_y = 6.0
    line_gap = 2.0
    line_h = float(fm.height())
    max_line_w = max(float(fm.horizontalAdvance(ln)) for ln in lines)
    max_allowed_w = float(canvas_width - 16)
    bw = min(max_allowed_w, max(64.0, max_line_w + pad_x * 2.0))
    bh = pad_y * 2.0 + line_h * len(lines) + line_gap * max(0, len(lines) - 1)
    tail_h = 6.0
    tail_half_w = 5.5

    bx = max(8.0, min(float(canvas_width) - bw - 8.0, cx - bw * 0.5))
    by = max(5.0, anchor_bottom_y - tail_h - bh)
    rad = min(12.0, bh * 0.45)

    tail_cx = max(bx + rad + tail_half_w + 2.0, min(bx + bw - rad - tail_half_w - 2.0, cx))
    path = QPainterPath()
    path.moveTo(bx + rad, by)
    path.lineTo(bx + bw - rad, by)
    path.quadTo(bx + bw, by, bx + bw, by + rad)
    path.lineTo(bx + bw, by + bh - rad)
    path.quadTo(bx + bw, by + bh, bx + bw - rad, by + bh)
    path.lineTo(tail_cx + tail_half_w, by + bh)
    path.lineTo(tail_cx, by + bh + tail_h)
    path.lineTo(tail_cx - tail_half_w, by + bh)
    path.lineTo(bx + rad, by + bh)
    path.quadTo(bx, by + bh, bx, by + bh - rad)
    path.lineTo(bx, by + rad)
    path.quadTo(bx, by, bx + rad, by)
    path.closeSubpath()

    painter.setPen(
        QPen(
            QColor(border_color.red(), border_color.green(), border_color.blue(), 66),
            3.2,
            Qt.SolidLine,
            Qt.RoundCap,
            Qt.RoundJoin,
        )
    )
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(path)

    bg = QLinearGradient(bx, by, bx, by + bh)
    bg.setColorAt(0.0, QColor(17, 25, 45, 232))
    bg.setColorAt(1.0, QColor(11, 17, 32, 238))
    painter.setBrush(QBrush(bg))
    painter.setPen(
        QPen(
            QColor(border_color.red(), border_color.green(), border_color.blue(), 220),
            1.35,
            Qt.SolidLine,
            Qt.RoundCap,
            Qt.RoundJoin,
        )
    )
    painter.drawPath(path)

    painter.setPen(QColor(244, 249, 255, 248))
    inner_w = int(max(24.0, bw - pad_x * 1.4))
    y_cursor = by + pad_y
    for ln in lines:
        elided = fm.elidedText(ln, Qt.ElideRight, inner_w)
        painter.drawText(QRectF(bx + pad_x * 0.7, y_cursor, inner_w, line_h + 1.0), Qt.AlignCenter, elided)
        y_cursor += line_h + line_gap

    painter.restore()


def paint_flow_mascot_orb(
    painter: Any,
    width: int,
    height: int,
    *,
    visual_state: str,
    diameter: float,
    alpha: float,
    core_top: Tuple[float, float, float],
    core_bot: Tuple[float, float, float],
    glow_primary: Tuple[float, float, float],
    glow_secondary: Tuple[float, float, float],
    eye_color: Tuple[float, float, float],
    eye_mode: str,
    mouth_mode: str,
    blush_color: Tuple[float, float, float],
    blush_alpha: float,
    bubble_border: Tuple[float, float, float],
    phase: float,
    orbit_angle: float,
    blink_closed: float,
    float_amp: float,
    show_ripples: bool = False,
    show_pout_puff: bool = False,
    show_sparkles: bool = False,
    show_mute_wave: bool = False,
    show_shield_halo: bool = False,
    show_sleep_bubble: bool = False,
    bubble_text: str = "",
    bubble_opacity: float = 0.0,
    label_text: str = "",
    label_opacity: float = 0.0,
    eye_look: Tuple[float, float] = (0.0, 0.0),
    head_tilt_deg: float = 0.0,
    squash_x: float = 1.0,
    squash_y: float = 1.0,
    micro_expr: str = "",
    model_badge: str = "",
) -> None:
    """纯 PySide6 矢量渲染 FlowSentinel「超萌会看主人的星眸小瑞」（0 眼镜、水灵双高光萌眼 + 粉腮红 + 表情嘴）。"""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import (
        QBrush,
        QColor,
        QConicalGradient,
        QFont,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QRadialGradient,
    )

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)

    is_active = visual_state in ACTIVE_VISUAL_STATES
    cx = width * 0.5
    base_cy = height * 0.61
    sway_x = math.sin(phase * 1.9) * 1.8 if visual_state == "drowsy" else 0.0
    float_y = math.sin(phase * 1.85) * float_amp
    cy = base_cy + float_y
    cx_eff = cx + sway_x

    # 柔和 Q 弹呼吸形变 + 物理挤压拉伸（像活生生的软萌星辰果冻团子）
    puff_extra = 0.032 * abs(math.sin(phase * 4.5)) if show_pout_puff else 0.0
    q_squash = 0.018 * math.sin(phase * 3.1) + puff_extra
    sx_body = (1.0 + q_squash) * max(0.68, min(1.36, float(squash_x)))
    sy_body = (1.0 - q_squash * 0.72) * max(0.68, min(1.36, float(squash_y)))
    mx_expr = str(micro_expr or "").strip().lower()

    r = max(24.0, diameter * 0.5)
    g1 = QColor(int(glow_primary[0]), int(glow_primary[1]), int(glow_primary[2]))
    g2 = QColor(int(glow_secondary[0]), int(glow_secondary[1]), int(glow_secondary[2]))
    ct = QColor(int(core_top[0]), int(core_top[1]), int(core_top[2]))
    cb = QColor(int(core_bot[0]), int(core_bot[1]), int(core_bot[2]))
    ec = QColor(int(eye_color[0]), int(eye_color[1]), int(eye_color[2]))
    bc = QColor(int(blush_color[0]), int(blush_color[1]), int(blush_color[2]))
    bb = QColor(int(bubble_border[0]), int(bubble_border[1]), int(bubble_border[2]))

    painter.setOpacity(max(0.24, min(1.0, alpha)))

    # ── Layer 1: Dreamy Soft Starlight Halo ──
    halo_r = r * (1.48 + 0.06 * math.sin(phase * (3.6 if show_pout_puff else 2.2)))
    halo = QRadialGradient(QPointF(cx_eff, cy), halo_r)
    halo.setColorAt(0.0, QColor(g1.red(), g1.green(), g1.blue(), 142 if is_active else 84))
    halo.setColorAt(0.55, QColor(g2.red(), g2.green(), g2.blue(), 58 if is_active else 28))
    halo.setColorAt(1.0, QColor(g2.red(), g2.green(), g2.blue(), 0))
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(halo))
    painter.drawEllipse(QPointF(cx_eff, cy), halo_r, halo_r)

    # ── Layer 2: State-Specific Cute Aura Rings & Stardust ──
    if show_pout_puff:
        # 抓包刷手机：柔和珊瑚粉气鼓鼓波纹圈（萌系吐槽）
        for idx in range(2):
            wp = (phase * 1.35 + idx * 0.5) % 1.0
            rad = r * 1.04 + wp * 19.0
            a_ring = int(max(0.0, (1.0 - wp) * 195))
            painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), a_ring), max(1.3, 2.6 * (1.0 - wp))))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(cx_eff, cy), rad, rad)

    elif show_ripples:
        # 语音播报：暖桃粉金柔和声波跳动环 + 轻盈律动音符条
        for idx in range(2):
            wp = (phase * 1.05 + idx * 0.5) % 1.0
            rad = r * 1.04 + wp * 18.0
            a_ring = int(max(0.0, (1.0 - wp) * 185))
            painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), a_ring), max(1.2, 2.4 * (1.0 - wp))))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(cx_eff, cy), rad, rad)
        n_bars = 18
        bar_base_r = r + 5.0
        for b in range(n_bars):
            ang = (2.0 * math.pi * b / n_bars) + phase * 0.45
            bar_len = 2.0 + 7.0 * abs(math.sin(phase * 6.4 + b * 0.9))
            x1 = cx_eff + math.cos(ang) * bar_base_r
            y1 = cy + math.sin(ang) * bar_base_r
            x2 = cx_eff + math.cos(ang) * (bar_base_r + bar_len)
            y2 = cy + math.sin(ang) * (bar_base_r + bar_len)
            painter.setPen(QPen(QColor(g2.red(), g2.green(), g2.blue(), 175), 1.8, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    elif show_shield_halo:
        # 离座护屏：深空星梦蓝柔光守护环（双层呼吸柔环 + 细星点）
        ring_r = r + 8.5 + 1.5 * math.sin(phase * 2.0)
        painter.setPen(QPen(QColor(129, 140, 248, 85), 5.0, Qt.SolidLine, Qt.RoundCap))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QPointF(cx_eff, cy), ring_r, ring_r)
        painter.setPen(QPen(QColor(165, 196, 255, 185), 1.6, Qt.DashLine, Qt.RoundCap))
        painter.drawEllipse(QPointF(cx_eff, cy), ring_r, ring_r)

    elif show_mute_wave:
        # 张手掌静音：轻柔暖琥珀静音圆波
        for idx in range(2):
            rad = r + 6.5 + idx * 7.0
            painter.setPen(QPen(QColor(251, 191, 36, 130 - idx * 50), 1.7, Qt.DotLine, Qt.RoundCap))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(cx_eff, cy), rad, rad)

    elif show_sparkles:
        # 竖大拇指存重点：周围梦幻漂浮星尘与闪亮四角星
        spark_specs = [
            (-1.26, -0.56, 6.4, 0.0),
            (1.28, -0.44, 5.6, 1.4),
            (-1.16, 0.56, 4.6, 2.5),
            (1.18, 0.60, 5.2, 3.8),
        ]
        for dx_k, dy_k, sr, p_off in spark_specs:
            scale = 0.72 + 0.36 * abs(math.sin(phase * 3.2 + p_off))
            sx = cx_eff + r * dx_k
            sy = cy + r * dy_k
            sp_path = _build_four_point_star_path(sx, sy, sr * scale, sr * scale * 0.30)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(214, 240, 255, 238))
            painter.drawPath(sp_path)

    # ── Layer 3A: Back Half of Tilted 3D Double Floating Star Orbit Rings ──
    orbit_rx = r * 1.32
    orbit_ry = r * 0.42
    orbit_tilt_1 = -17.0 + 1.8 * math.sin(phase * 0.9)
    orbit_tilt_2 = 15.0 - 1.5 * math.cos(phase * 0.75)

    def _draw_double_orbit_half(front: bool) -> None:
        painter.save()
        painter.translate(cx_eff, cy)
        painter.rotate(orbit_tilt_2)
        rect2 = QRectF(-orbit_rx * 0.92, -orbit_ry * 0.86, orbit_rx * 1.84, orbit_ry * 1.72)
        a_sub = (112 if front else 46) if is_active else (72 if front else 30)
        painter.setPen(
            QPen(QColor(g2.red(), g2.green(), g2.blue(), a_sub), 1.25 if front else 0.9, Qt.SolidLine, Qt.RoundCap)
        )
        painter.setBrush(Qt.NoBrush)
        painter.drawArc(rect2, int((180.0 if front else 0.0) * 16), int(180.0 * 16))
        painter.restore()

        painter.save()
        painter.translate(cx_eff, cy)
        painter.rotate(orbit_tilt_1)
        rect1 = QRectF(-orbit_rx, -orbit_ry, orbit_rx * 2.0, orbit_ry * 2.0)
        grad = QLinearGradient(-orbit_rx, 0.0, orbit_rx, 0.0)
        a_ring = (210 if front else 90) if is_active else (130 if front else 54)
        grad.setColorAt(0.0, QColor(g2.red(), g2.green(), g2.blue(), a_ring))
        grad.setColorAt(0.5, QColor(g1.red(), g1.green(), g1.blue(), min(255, int(a_ring * 1.15))))
        grad.setColorAt(1.0, QColor(255, 255, 255, min(230, a_ring)))
        ring_w = (2.5 if front else 1.6) if is_active else (1.7 if front else 1.1)
        painter.setPen(QPen(QBrush(grad), ring_w, Qt.SolidLine, Qt.RoundCap))
        painter.setBrush(Qt.NoBrush)
        painter.drawArc(rect1, int((180.0 if front else 0.0) * 16), int(180.0 * 16))

        norm_ang = orbit_angle % (2.0 * math.pi)
        is_front_half = norm_ang <= math.pi
        if is_front_half == front:
            sx = math.cos(norm_ang) * orbit_rx
            sy = math.sin(norm_ang) * orbit_ry
            dot_r = 3.5 if is_active else 2.4
            sg = QRadialGradient(QPointF(sx, sy), dot_r * 2.5)
            sg.setColorAt(0.0, QColor(255, 255, 255, 245))
            sg.setColorAt(0.42, QColor(g1.red(), g1.green(), g1.blue(), 200))
            sg.setColorAt(1.0, QColor(g1.red(), g1.green(), g1.blue(), 0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(sg))
            painter.drawEllipse(QPointF(sx, sy), dot_r * 2.5, dot_r * 2.5)
            painter.setBrush(QColor(255, 255, 255, 245))
            painter.drawEllipse(QPointF(sx, sy), dot_r * 0.62, dot_r * 0.62)
        painter.restore()

    _draw_double_orbit_half(front=False)

    # ── Layer 4: Round Q-Bounce Deep-Space Jelly Orb Sphere ──
    painter.save()
    painter.translate(cx_eff, cy)
    if abs(head_tilt_deg) > 0.15:
        painter.rotate(max(-24.0, min(24.0, float(head_tilt_deg))))
    painter.scale(sx_body, sy_body)

    body_grad = QRadialGradient(QPointF(-r * 0.28, -r * 0.34), r * 1.28)
    body_grad.setColorAt(0.0, QColor(min(255, ct.red() + 56), min(255, ct.green() + 62), min(255, ct.blue() + 72), 248))
    body_grad.setColorAt(0.46, QColor(ct.red(), ct.green(), ct.blue(), 244))
    body_grad.setColorAt(0.84, QColor(cb.red(), cb.green(), cb.blue(), 250))
    body_grad.setColorAt(1.0, QColor(g1.red(), g1.green(), g1.blue(), 228 if is_active else 168))
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(body_grad))
    painter.drawEllipse(QPointF(0.0, 0.0), r, r)

    # Iridescent Fresnel rim stroke
    rim_grad = QConicalGradient(QPointF(0.0, 0.0), (phase * 40.0) % 360.0 if show_pout_puff else 130.0)
    rim_grad.setColorAt(0.0, QColor(g1.red(), g1.green(), g1.blue(), 238 if is_active else 168))
    rim_grad.setColorAt(0.35, QColor(255, 255, 255, 205 if is_active else 118))
    rim_grad.setColorAt(0.65, QColor(g2.red(), g2.green(), g2.blue(), 220 if is_active else 135))
    rim_grad.setColorAt(1.0, QColor(g1.red(), g1.green(), g1.blue(), 238 if is_active else 168))
    painter.setPen(QPen(QBrush(rim_grad), 2.3 if is_active else 1.7))
    painter.setBrush(Qt.NoBrush)
    painter.drawEllipse(QPointF(0.0, 0.0), r - 0.8, r - 0.8)

    # Rounder warm-cosmic glass face visor (plenty of room for big dewy eyes + blush + tiny mouth!)
    visor_w = r * 1.52
    visor_h = r * 0.96
    visor_rect = QRectF(-visor_w * 0.5, -visor_h * 0.44, visor_w, visor_h)
    visor_grad = QLinearGradient(visor_rect.left(), visor_rect.top(), visor_rect.left(), visor_rect.bottom())
    visor_grad.setColorAt(0.0, QColor(10, 16, 34, 214))
    visor_grad.setColorAt(1.0, QColor(17, 26, 52, 232))
    painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), 102 if is_active else 58), 1.0))
    painter.setBrush(QBrush(visor_grad))
    painter.drawRoundedRect(visor_rect, visor_h * 0.46, visor_h * 0.46)

    # Upper-left plump jelly dome highlight
    spec_rect = QRectF(-r * 0.64, -r * 0.82, r * 1.02, r * 0.46)
    spec_grad = QLinearGradient(spec_rect.left(), spec_rect.top(), spec_rect.left(), spec_rect.bottom())
    spec_grad.setColorAt(0.0, QColor(255, 255, 255, 128 if is_active else 88))
    spec_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(spec_grad))
    painter.drawEllipse(spec_rect)

    # ── Layer 5A: Soft Rosy Coral-Pink Cheeks (Blush) ──
    eff_blush_a = min(1.0, blush_alpha + (0.28 if mx_expr in ("delighted", "dizzy", "grabbed") else 0.0))
    _draw_kawaii_blush(painter, 0.0, 0.0, r, blush_color=bc, blush_alpha=eff_blush_a)

    # ── Layer 5B: Ultra-Cute Sparkling & Dynamic Micro-Expression Eyes (0 Glasses!) ──
    eff_eye_mode = eye_mode
    eff_mouth_mode = mouth_mode
    if mx_expr == "dizzy":
        eff_eye_mode = "dizzy_spiral"
        eff_mouth_mode = "dizzy_wave"
    elif mx_expr == "flying":
        eff_eye_mode = "chevron_joy"
        eff_mouth_mode = "flying_yay"
    elif mx_expr == "bonk":
        eff_eye_mode = "chevron_bonk"
        eff_mouth_mode = "pout_wave"
    elif mx_expr == "grabbed":
        eff_eye_mode = "wide_surprise"
        eff_mouth_mode = "surprised_o"
    elif mx_expr == "curious":
        eff_eye_mode = "curious_scan"
        eff_mouth_mode = "cat_happy"
    elif mx_expr == "delighted":
        eff_eye_mode = "happy"
        eff_mouth_mode = "cat_happy"

    eye_spacing = r * 0.365
    look_x = max(-6.5, min(6.5, float(eye_look[0])))
    look_y = max(-4.5, min(4.5, float(eye_look[1])))
    eye_cy = -r * 0.02 + look_y

    for side in (-1.0, 1.0):
        ex = side * eye_spacing + look_x
        ey = eye_cy

        if eff_eye_mode == "dizzy_spiral":
            _draw_dizzy_spiral_eye(painter, ex, ey, r * 0.21, color=ec, phase=phase, side=side)

        elif eff_eye_mode in ("chevron_joy", "chevron_bonk"):
            # 超生动 `> <` 表情眼（弹球飞行爽飞 / 撞墙 Q 弹委屈）
            cw = r * 0.23
            ch = r * (0.21 if eff_eye_mode == "chevron_joy" else 0.18)
            p_ch = QPainterPath()
            if side < 0:
                p_ch.moveTo(ex - cw * 0.55, ey - ch * 0.58)
                p_ch.lineTo(ex + cw * 0.45, ey)
                p_ch.lineTo(ex - cw * 0.55, ey + ch * 0.58)
            else:
                p_ch.moveTo(ex + cw * 0.55, ey - ch * 0.58)
                p_ch.lineTo(ex - cw * 0.45, ey)
                p_ch.lineTo(ex + cw * 0.55, ey + ch * 0.58)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), 135), max(4.2, r * 0.14), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPath(p_ch)
            painter.setPen(QPen(ec, max(2.4, r * 0.088), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPath(p_ch)

        elif eff_eye_mode == "wide_surprise":
            # 被拎起：睁大圆滚滚水灵大眼 + 微微颤抖可爱感
            ew = r * 0.35
            eh = r * 0.44
            _draw_dewy_big_eye(painter, ex, ey, ew, eh, eye_color=ec, glow_color=g1, is_active=True)

        elif eff_eye_mode == "curious_scan":
            # MiniCPM 读屏思考中：一大一小好奇萌眼 + 眸内迷你旋转扫描星环
            ew = r * (0.34 if side < 0 else 0.28)
            eh = max(2.8, r * (0.42 if side < 0 else 0.31) * (1.0 - 0.78 * blink_closed))
            _draw_dewy_big_eye(painter, ex, ey, ew, eh, eye_color=ec, glow_color=g2, is_active=True)
            ring_r = min(ew, eh) * 0.46
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(125, 211, 252, 220), 1.4, Qt.DashLine))
            painter.drawArc(
                QRectF(ex - ring_r, ey - ring_r, ring_r * 2.0, ring_r * 2.0),
                int(((phase * 220.0 * side) % 360.0) * 16),
                int(175.0 * 16),
            )

        elif eff_eye_mode == "happy":
            # 经典治愈弯弯月牙眼 ^ ^
            bounce = math.sin(phase * 7.5) * (r * 0.03)
            arc_w = r * 0.36
            arc_h = r * 0.25
            path = QPainterPath()
            path.moveTo(ex - arc_w * 0.5, ey + arc_h * 0.24 + bounce)
            path.quadTo(ex, ey - arc_h * 0.78 + bounce, ex + arc_w * 0.5, ey + arc_h * 0.24 + bounce)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), 130), max(4.0, r * 0.15), Qt.SolidLine, Qt.RoundCap))
            painter.drawPath(path)
            painter.setPen(QPen(ec, max(2.4, r * 0.092), Qt.SolidLine, Qt.RoundCap))
            painter.drawPath(path)

        elif eff_eye_mode == "star":
            # 闪亮四角星星眼（大闪星 + 亮白核 + 迷你星点）
            star_r = r * 0.25 * (0.94 + 0.10 * math.sin(phase * 6.0))
            sp_glow = QRadialGradient(QPointF(ex, ey), star_r * 1.75)
            sp_glow.setColorAt(0.0, QColor(147, 197, 253, 185))
            sp_glow.setColorAt(1.0, QColor(99, 102, 241, 0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(sp_glow))
            painter.drawEllipse(QPointF(ex, ey), star_r * 1.75, star_r * 1.75)

            star_path = _build_four_point_star_path(ex, ey, star_r, star_r * 0.35)
            painter.setBrush(ec)
            painter.drawPath(star_path)
            painter.setBrush(QColor(255, 255, 255, 250))
            painter.drawEllipse(QPointF(ex, ey), star_r * 0.26, star_r * 0.26)
            # 旁侧微小星星闪点
            painter.drawEllipse(QPointF(ex + star_r * 0.58, ey - star_r * 0.52), max(1.1, r * 0.032), max(1.1, r * 0.032))

        elif eff_eye_mode == "pout_stare":
            # 抓包刷手机：可爱鼓腮斜盯委屈/生气眼（保留水灵双高光，萌系不凶恶！）
            ew = r * 0.31
            eh = r * 0.37
            clip_poly = QPainterPath()
            top_outer = ey - eh * 0.52
            top_inner = ey - eh * 0.14
            if side < 0:
                clip_poly.moveTo(ex - ew * 0.65, top_outer)
                clip_poly.lineTo(ex + ew * 0.65, top_inner)
            else:
                clip_poly.moveTo(ex - ew * 0.65, top_inner)
                clip_poly.lineTo(ex + ew * 0.65, top_outer)
            clip_poly.lineTo(ex + ew * 0.65, ey + eh * 0.65)
            clip_poly.lineTo(ex - ew * 0.65, ey + eh * 0.65)
            clip_poly.closeSubpath()

            _draw_dewy_big_eye(painter, ex, ey, ew, eh, eye_color=ec, glow_color=g1, is_active=True, clip_path=clip_poly)

            # 萌系短小柔斜眉
            brow_pen = QPen(QColor(255, 168, 180, 240), max(1.8, r * 0.052), Qt.SolidLine, Qt.RoundCap)
            painter.setPen(brow_pen)
            if side < 0:
                painter.drawLine(QPointF(ex - ew * 0.38, top_outer - 2.2), QPointF(ex + ew * 0.42, top_inner - 2.2))
            else:
                painter.drawLine(QPointF(ex - ew * 0.42, top_inner - 2.2), QPointF(ex + ew * 0.38, top_outer - 2.2))

        elif eff_eye_mode == "wink":
            # 张手掌静音：超萌单眼 Wink（左眼水灵大眼 + 右眼弯弯俏皮 Wink 眼！）
            if side < 0:
                ew = r * 0.30
                eh = max(2.4, r * 0.38 * (1.0 - 0.85 * blink_closed))
                _draw_dewy_big_eye(painter, ex, ey, ew, eh, eye_color=ec, glow_color=g1, is_active=True)
            else:
                arc_w = r * 0.34
                arc_h = r * 0.22
                path = QPainterPath()
                path.moveTo(ex - arc_w * 0.48, ey + arc_h * 0.24)
                path.quadTo(ex, ey - arc_h * 0.72, ex + arc_w * 0.48, ey + arc_h * 0.24)
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), 125), max(3.6, r * 0.13), Qt.SolidLine, Qt.RoundCap))
                painter.drawPath(path)
                painter.setPen(QPen(ec, max(2.3, r * 0.088), Qt.SolidLine, Qt.RoundCap))
                painter.drawPath(path)

        elif eff_eye_mode == "sentry_gentle":
            # 离座护屏：乖巧半闭守望眼（柔和半弧盖住上半，温润不冷硬）
            ew = r * 0.31
            eh = r * 0.22
            eg = QRadialGradient(QPointF(ex, ey + eh * 0.1), ew * 1.1)
            eg.setColorAt(0.0, QColor(147, 197, 253, 130))
            eg.setColorAt(1.0, QColor(96, 165, 250, 0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(eg))
            painter.drawEllipse(QPointF(ex, ey + eh * 0.1), ew * 1.1, eh * 1.7)

            # 乖巧下弧柔眼 + 柔和微光点
            arc_w = r * 0.32
            arc_h = r * 0.16
            path = QPainterPath()
            path.moveTo(ex - arc_w * 0.5, ey - arc_h * 0.10)
            path.quadTo(ex, ey + arc_h * 0.92, ex + arc_w * 0.5, ey - arc_h * 0.10)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(g1.red(), g1.green(), g1.blue(), 115), max(3.4, r * 0.12), Qt.SolidLine, Qt.RoundCap))
            painter.drawPath(path)
            painter.setPen(QPen(ec, max(2.2, r * 0.082), Qt.SolidLine, Qt.RoundCap))
            painter.drawPath(path)

        elif eff_eye_mode == "sleepy_droop":
            # 犯困打盹：困困半垂软萌眼
            ew = r * 0.29
            base_eh = r * 0.27
            eh = max(2.4, base_eh * (1.0 - 0.72 * blink_closed))
            clip_poly = QPainterPath()
            if side < 0:
                clip_poly.moveTo(ex - ew * 0.65, ey - eh * 0.16)
                clip_poly.lineTo(ex + ew * 0.65, ey - eh * 0.48)
            else:
                clip_poly.moveTo(ex - ew * 0.65, ey - eh * 0.48)
                clip_poly.lineTo(ex + ew * 0.65, ey - eh * 0.16)
            clip_poly.lineTo(ex + ew * 0.65, ey + eh * 0.65)
            clip_poly.lineTo(ex - ew * 0.65, ey + eh * 0.65)
            clip_poly.closeSubpath()

            _draw_dewy_big_eye(painter, ex, ey + r * 0.02, ew, eh, eye_color=ec, glow_color=g1, is_active=True, clip_path=clip_poly)

            # 柔和垂眼皮弧线
            lid_pen = QPen(QColor(253, 186, 116, 225), max(1.7, r * 0.048), Qt.SolidLine, Qt.RoundCap)
            painter.setPen(lid_pen)
            if side < 0:
                painter.drawLine(QPointF(ex - ew * 0.46, ey - eh * 0.16), QPointF(ex + ew * 0.42, ey - eh * 0.46))
            else:
                painter.drawLine(QPointF(ex - ew * 0.42, ey - eh * 0.46), QPointF(ex + ew * 0.46, ey - eh * 0.16))

        else:
            # focused（专注水灵大萌眼） / idle_cute（Q 弹迷你小团子萌眼）
            is_idle = eye_mode == "idle_cute"
            ew = r * (0.31 if not is_idle else 0.30)
            base_eh = r * (0.40 if not is_idle else 0.34)
            eh = max(2.4, base_eh * (1.0 - 0.88 * blink_closed))
            _draw_dewy_big_eye(painter, ex, ey, ew, eh, eye_color=ec, glow_color=g1, is_active=not is_idle)

    # ── Layer 5C: Minimalist Cute Expression Mouth ──
    _draw_mini_expression_mouth(
        painter,
        look_x * 0.42,
        look_y * 0.35,
        r,
        mouth_mode=eff_mouth_mode,
        eye_color=ec,
        phase=phase,
    )
    painter.restore()

    # ── Layer 6: Top Floating Sensor Star Dot (Cute Floating Starlight Antenna) ──
    star_y = cy - r * sy_body - (5.2 if is_active else 4.0) - math.sin(phase * 2.4) * 1.3
    star_r = 2.8 if is_active else 2.0
    sg_top = QRadialGradient(QPointF(cx_eff, star_y), star_r * 2.7)
    sg_top.setColorAt(0.0, QColor(255, 255, 255, 245 if is_active else 185))
    sg_top.setColorAt(0.45, QColor(g1.red(), g1.green(), g1.blue(), 195 if is_active else 120))
    sg_top.setColorAt(1.0, QColor(g1.red(), g1.green(), g1.blue(), 0))
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(sg_top))
    painter.drawEllipse(QPointF(cx_eff, star_y), star_r * 2.7, star_r * 2.7)
    painter.setBrush(QColor(255, 255, 255, 248 if is_active else 195))
    painter.drawEllipse(QPointF(cx_eff, star_y), star_r * 0.62, star_r * 0.62)

    # ── Layer 3B: Front Half of 3D Double Orbit Ring ──
    _draw_double_orbit_half(front=True)

    # ── Layer 7: Cute State Accents (Pout Puff / Sleep Bubble / Shield / Mute) ──
    if show_pout_puff:
        # 顶部右上方萌系小生气微星花
        _draw_pout_puff_mark(
            painter,
            cx_eff + r * 0.86,
            cy - r * 0.76 + math.sin(phase * 5.0) * 1.2,
            size=max(7.5, r * 0.17),
            color=QColor(255, 132, 152),
        )

    elif show_sleep_bubble:
        # 犯困软萌半透明小泡泡（贴近软萌小 o 嘴边随呼吸轻轻鼓大缩小）+ 轻柔 zZ
        bub_r = max(6.8, r * 0.185) * (0.86 + 0.22 * abs(math.sin(phase * 1.9)))
        bx = cx_eff + r * 0.25
        by = cy + r * 0.29
        bub_grad = QRadialGradient(QPointF(bx - bub_r * 0.3, by - bub_r * 0.3), bub_r * 1.3)
        bub_grad.setColorAt(0.0, QColor(255, 255, 255, 210))
        bub_grad.setColorAt(0.55, QColor(196, 232, 255, 125))
        bub_grad.setColorAt(1.0, QColor(253, 186, 116, 175))
        painter.setPen(QPen(QColor(255, 244, 232, 215), 1.3))
        painter.setBrush(QBrush(bub_grad))
        painter.drawEllipse(QPointF(bx, by), bub_r, bub_r)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255, 235))
        painter.drawEllipse(QPointF(bx - bub_r * 0.30, by - bub_r * 0.30), bub_r * 0.24, bub_r * 0.24)

        f_z = QFont("Segoe UI", 8, QFont.Bold)
        painter.setFont(f_z)
        painter.setPen(QColor(253, 186, 116, 225))
        painter.drawText(QPointF(cx_eff + r * 0.90, cy - r * 0.60 + math.sin(phase * 1.8) * 2.0), "zZ")

    elif show_shield_halo:
        # 右下精致小护盾微徽标
        bx = cx_eff + r * 0.76
        by = cy + r * 0.64
        sr = max(9.0, r * 0.22)
        sh = QPainterPath()
        sh.moveTo(bx, by - sr)
        sh.lineTo(bx + sr * 0.84, by - sr * 0.56)
        sh.lineTo(bx + sr * 0.78, by + sr * 0.14)
        sh.quadTo(bx + sr * 0.50, by + sr * 0.76, bx, by + sr)
        sh.quadTo(bx - sr * 0.50, by + sr * 0.76, bx - sr * 0.78, by + sr * 0.14)
        sh.lineTo(bx - sr * 0.84, by - sr * 0.56)
        sh.closeSubpath()
        painter.setBrush(QColor(24, 34, 82, 236))
        painter.setPen(QPen(QColor(147, 197, 253, 245), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(sh)
        painter.setPen(QPen(QColor(232, 242, 255, 245), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawLine(QPointF(bx - sr * 0.28, by + sr * 0.02), QPointF(bx - sr * 0.04, by + sr * 0.26))
        painter.drawLine(QPointF(bx - sr * 0.04, by + sr * 0.26), QPointF(bx + sr * 0.34, by - sr * 0.22))

    elif show_mute_wave:
        # 右下精致静音小圆徽
        bx = cx_eff + r * 0.76
        by = cy + r * 0.62
        br = max(9.0, r * 0.21)
        painter.setBrush(QColor(52, 34, 14, 236))
        painter.setPen(QPen(QColor(253, 224, 71, 240), 1.5))
        painter.drawEllipse(QPointF(bx, by), br, br)
        spk = QPainterPath()
        spk.moveTo(bx - br * 0.44, by - br * 0.18)
        spk.lineTo(bx - br * 0.18, by - br * 0.18)
        spk.lineTo(bx + br * 0.18, by - br * 0.44)
        spk.lineTo(bx + br * 0.18, by + br * 0.44)
        spk.lineTo(bx - br * 0.18, by + br * 0.18)
        spk.lineTo(bx - br * 0.44, by + br * 0.18)
        spk.closeSubpath()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 244, 214, 240))
        painter.drawPath(spk)
        painter.setPen(QPen(QColor(245, 158, 11, 250), 1.9, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(bx - br * 0.46, by - br * 0.46), QPointF(bx + br * 0.48, by + br * 0.48))

    # ── Layer 7B: Micro-Expression Cute Props (Dizzy Orbit Stars / Delighted Hearts / MiniCPM Scan Halo) ──
    if mx_expr == "dizzy":
        for i in range(3):
            ang = phase * 5.2 + i * (math.tau / 3.0)
            sx = cx_eff + math.cos(ang) * (r * 0.85)
            sy = cy - r * 0.92 + math.sin(ang) * (r * 0.22)
            sp = _build_four_point_star_path(sx, sy, 5.2, 1.9)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(253, 224, 71, 240))
            painter.drawPath(sp)
    elif mx_expr == "delighted":
        for i, (dx_k, dy_k) in enumerate(((-0.96, -0.58), (0.98, -0.44))):
            lift = ((phase * 1.4 + i * 0.5) % 1.0) * 10.0
            a_h = int(235 * (1.0 - lift / 12.0))
            _draw_mini_heart(
                painter,
                cx_eff + r * dx_k,
                cy + r * dy_k - lift,
                size=max(5.5, r * 0.14),
                color=QColor(255, 118, 166, max(40, a_h)),
            )
    elif mx_expr == "curious":
        # MiniCPM 视觉思考扫描外环（柔和靛青旋转弧）
        scan_r = r + 10.0
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(99, 102, 241, 210), 2.4, Qt.SolidLine, Qt.RoundCap))
        painter.drawArc(
            QRectF(cx_eff - scan_r, cy - scan_r, scan_r * 2.0, scan_r * 2.0),
            int(((phase * 180.0) % 360.0) * 16),
            int(110.0 * 16),
        )
        painter.setPen(QPen(QColor(56, 189, 248, 220), 2.0, Qt.SolidLine, Qt.RoundCap))
        painter.drawArc(
            QRectF(cx_eff - scan_r, cy - scan_r, scan_r * 2.0, scan_r * 2.0),
            int(((phase * 180.0 + 180.0) % 360.0) * 16),
            int(95.0 * 16),
        )

    # ── Layer 8: Top Adaptive Frosted Speech Bubble ──
    if bubble_text and bubble_opacity > 0.03:
        _draw_top_speech_bubble(
            painter,
            cx_eff,
            anchor_bottom_y=min(cy - r * sy_body - 14.0, 66.0),
            canvas_width=width,
            text=bubble_text,
            border_color=bb,
            opacity=bubble_opacity,
        )

    # ── Layer 9: Bottom Translucent Micro Status Capsule (仅在用户主动开启 show_micro_label 时显示) ──
    eff_capsule_text = label_text
    eff_capsule_op = label_opacity
    if eff_capsule_text and eff_capsule_op > 0.03:
        painter.save()
        painter.setOpacity(max(0.0, min(1.0, eff_capsule_op)))
        font = QFont("Microsoft YaHei UI", 8, QFont.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(eff_capsule_text)
        th = fm.height()
        pw = min(float(width - 14), tw + 16.0)
        ph = th + 5.0
        px = cx_eff - pw * 0.5
        py = min(height - ph - 3.0, cy + r + 13.0)
        prect = QRectF(px, py, pw, ph)
        is_minicpm_badge = "minicpm" in eff_capsule_text.lower() or "voxcpm" in eff_capsule_text.lower()
        border_c = QColor(129, 140, 248, 215) if is_minicpm_badge else QColor(g1.red(), g1.green(), g1.blue(), 165)
        painter.setPen(QPen(border_c, 1.2 if is_minicpm_badge else 1.05))
        painter.setBrush(QColor(16, 20, 48, 224) if is_minicpm_badge else QColor(10, 16, 32, 212))
        painter.drawRoundedRect(prect, ph * 0.5, ph * 0.5)
        painter.setPen(QColor(224, 236, 255, 252) if is_minicpm_badge else QColor(235, 248, 255, 245))
        painter.drawText(prect, Qt.AlignCenter, fm.elidedText(eff_capsule_text, Qt.ElideRight, int(pw - 8)))
        painter.restore()

    painter.restore()


# ---------------------------------------------------------------------------
# Win32 Helpers (Zero-Focus Styles, Monitor PMv2, Mutex)
# ---------------------------------------------------------------------------

def _apply_win32_noactivate_styles(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
        get_wl = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
        set_wl = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
        get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
        get_wl.restype = ctypes.c_ssize_t
        set_wl.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_wl.restype = ctypes.c_ssize_t

        cur = int(get_wl(wintypes.HWND(hwnd), GWL_EXSTYLE))
        desired = cur | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        if desired != cur:
            set_wl(wintypes.HWND(hwnd), GWL_EXSTYLE, desired)
        return True
    except Exception:  # fallback(reason=win32_exstyle_best_effort_qt_flags_still_apply)
        return False


def _enable_win32_pmv2_dpi() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:  # fallback(reason=dpi_context_may_already_be_set_by_qt)
        pass


def _enumerate_win32_monitors() -> List[Dict[str, Any]]:
    if os.name != "nt":
        return []
    _enable_win32_pmv2_dpi()

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    u32 = ctypes.windll.user32
    out: List[Dict[str, Any]] = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    def _cb(hmon, _hdc, _lprect, _lparam):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            m = mi.rcMonitor
            w = mi.rcWork
            out.append(
                {
                    "device": str(mi.szDevice),
                    "is_primary": bool(mi.dwFlags & 1),
                    "phys_geom_x": int(m.left),
                    "phys_geom_y": int(m.top),
                    "phys_geom_w": int(m.right - m.left),
                    "phys_geom_h": int(m.bottom - m.top),
                    "phys_avail_x": int(w.left),
                    "phys_avail_y": int(w.top),
                    "phys_avail_w": int(w.right - w.left),
                    "phys_avail_h": int(w.bottom - w.top),
                }
            )
        return True

    try:
        u32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
    except Exception:  # fallback(reason=win32_monitor_enum_optional)
        return []
    return out


def _win32_get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    if os.name != "nt" or not hwnd:
        return None
    rect = wintypes.RECT()
    try:
        if ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return int(rect.left), int(rect.top), int(rect.right - rect.left), int(rect.bottom - rect.top)
    except Exception:  # fallback(reason=getwindowrect_best_effort)
        pass
    return None


def _win32_get_cursor_pos() -> Optional[Tuple[int, int]]:
    if os.name != "nt":
        return None
    pt = wintypes.POINT()
    try:
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:  # fallback(reason=getcursorpos_best_effort)
        pass
    return None


def _win32_set_window_pos_phys(hwnd: int, phys_x: int, phys_y: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    HWND_TOPMOST = ctypes.c_void_p(-1)
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    try:
        u32 = ctypes.windll.user32
        u32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        return bool(
            u32.SetWindowPos(
                wintypes.HWND(hwnd),
                HWND_TOPMOST,
                int(phys_x),
                int(phys_y),
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE,
            )
        )
    except Exception:  # fallback(reason=setwindowpos_fallback_to_qt_move)
        return False


def _qt_screens_to_info(app: Any) -> List[Dict[str, Any]]:
    prim = app.primaryScreen()
    w32_mons = _enumerate_win32_monitors()
    items: List[Dict[str, Any]] = []
    for idx, sc in enumerate(app.screens()):
        ag = sc.availableGeometry()
        g = sc.geometry()
        dpr = float(sc.devicePixelRatio()) or 1.0
        is_prim = sc == prim
        matched_w32: Optional[Dict[str, Any]] = None
        for wm in w32_mons:
            if wm["phys_geom_x"] == int(g.x()) and wm["phys_geom_y"] == int(g.y()):
                matched_w32 = wm
                break
        if matched_w32 is None:
            for wm in w32_mons:
                if wm["is_primary"] == is_prim:
                    matched_w32 = wm
                    break
        items.append(
            {
                "index": idx,
                "name": sc.name(),
                "device": matched_w32["device"] if matched_w32 else sc.name(),
                "is_primary": is_prim,
                "dpr": dpr,
                "geom_x": int(g.x()),
                "geom_y": int(g.y()),
                "geom_w": int(g.width()),
                "geom_h": int(g.height()),
                "avail_x": int(ag.x()),
                "avail_y": int(ag.y()),
                "avail_w": int(ag.width()),
                "avail_h": int(ag.height()),
                "phys_geom_x": matched_w32["phys_geom_x"] if matched_w32 else int(g.x()),
                "phys_geom_y": matched_w32["phys_geom_y"] if matched_w32 else int(g.y()),
                "phys_geom_w": matched_w32["phys_geom_w"] if matched_w32 else int(round(g.width() * dpr)),
                "phys_geom_h": matched_w32["phys_geom_h"] if matched_w32 else int(round(g.height() * dpr)),
                "phys_avail_x": matched_w32["phys_avail_x"] if matched_w32 else int(ag.x()),
                "phys_avail_y": matched_w32["phys_avail_y"] if matched_w32 else int(ag.y()),
                "phys_avail_w": matched_w32["phys_avail_w"] if matched_w32 else int(round(ag.width() * dpr)),
                "phys_avail_h": matched_w32["phys_avail_h"] if matched_w32 else int(round(ag.height() * dpr)),
            }
        )
    return items


def is_mascot_running(mutex_name: str = MASCOT_MUTEX_NAME) -> bool:
    """零子进程 Win32 互斥锁探活，判断 FlowSentinel 桌宠是否已在运行。"""
    if os.name != "nt":
        return False
    SYNCHRONIZE = 0x00100000
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    h = kernel32.OpenMutexW(SYNCHRONIZE, False, mutex_name)
    if h:
        kernel32.CloseHandle(h)
        return True
    return False


# ---------------------------------------------------------------------------
# Local HTTP Helper (Direct Localhost Bypass Proxy)
# ---------------------------------------------------------------------------

def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout_s: float = 2.0,
) -> Optional[Dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
    except Exception:  # fallback(reason=local_backend_poll_retry_silently_on_restart)
        return None


def _http_bytes(url: str, *, timeout_s: float = 4.0) -> Optional[bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return resp.read()
    except Exception:  # fallback(reason=audio_fetch_failure_must_not_crash_mascot)
        return None


# ---------------------------------------------------------------------------
# Live PySide6 Zero-Focus Desktop Mascot Widget
# ---------------------------------------------------------------------------

def build_flow_mascot_widget_class():
    """延迟构建 PySide6 桌宠窗口类，确保纯无头单测导入零 GUI 开销。"""
    from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, QUrl, Signal
    from PySide6.QtGui import (
        QAction,
        QActionGroup,
        QBrush,
        QColor,
        QCursor,
        QDesktopServices,
        QFont,
        QGuiApplication,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPolygonF,
        QRadialGradient,
    )
    from PySide6.QtWidgets import QMenu, QWidget

    class DesktopPrivacyShieldOverlay(QWidget):
        """原生全屏深空磨砂隐私护屏幕布（仅覆盖主屏，离座自动柔和淡入遮蔽代码，回座瞬间秒解）。"""

        unlock_requested = Signal()

        def __init__(self) -> None:
            super().__init__(None)
            self.setWindowTitle("FlowSentinel 隐私护屏")
            self.setWindowFlags(
                Qt.FramelessWindowHint
                | Qt.WindowStaysOnTopHint
                | Qt.Tool
                | Qt.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
            self.setFocusPolicy(Qt.NoFocus)
            self._active: bool = False
            self._opacity: float = 0.0
            self._pulse: float = 0.0
            self._summary: str = "已自动保存当前工作心流断点，回座后立即接续"
            self._window_label: str = ""
            self._created_at: str = ""
            self._anim_timer = QTimer(self)
            self._anim_timer.setInterval(24)
            self._anim_timer.timeout.connect(self._step_anim)

        def set_shield_state(
            self,
            active: bool,
            *,
            summary: str = "",
            window_label: str = "",
            created_at: str = "",
        ) -> None:
            if summary:
                self._summary = str(summary).strip()[:120]
            if window_label:
                self._window_label = str(window_label).strip()[:64]
            if created_at:
                self._created_at = str(created_at).strip()[11:19] if len(str(created_at)) >= 19 else str(created_at)

            prev = self._active
            self._active = bool(active)
            if self._active:
                sc = QGuiApplication.primaryScreen()
                if sc is not None:
                    self.setGeometry(sc.geometry())
                if not self.isVisible():
                    self._opacity = 0.0
                    self.setWindowOpacity(0.0)
                    self.show()
                if not self._anim_timer.isActive():
                    self._anim_timer.start()
                self.update()
            elif prev or self.isVisible():
                if not self._anim_timer.isActive():
                    self._anim_timer.start()

        def _step_anim(self) -> None:
            self._pulse = (self._pulse + 0.055) % (2.0 * math.pi)
            if self._active:
                self._opacity = min(1.0, self._opacity + 0.085)
                self.setWindowOpacity(self._opacity)
                self.update()
            else:
                self._opacity = max(0.0, self._opacity - 0.12)
                self.setWindowOpacity(self._opacity)
                if self._opacity <= 0.01:
                    self._anim_timer.stop()
                    self.hide()
                else:
                    self.update()

        def mousePressEvent(self, event) -> None:  # type: ignore[override]
            if event.button() == Qt.LeftButton and self._active:
                self.unlock_requested.emit()
            event.accept()

        def paintEvent(self, _event) -> None:  # type: ignore[override]
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.TextAntialiasing, True)
            w, h = float(self.width()), float(self.height())
            if w < 10 or h < 10:
                return

            # 1) 全屏深空微透磨砂暗幕（强遮蔽隐私代码，保留极低通透质感）
            bg = QLinearGradient(0, 0, w, h)
            bg.setColorAt(0.0, QColor(8, 12, 24, 240))
            bg.setColorAt(0.5, QColor(11, 16, 30, 244))
            bg.setColorAt(1.0, QColor(7, 11, 22, 242))
            p.fillRect(QRectF(0, 0, w, h), QBrush(bg))

            # 2) 中心柔和呼吸氛围光晕
            cx, cy = w * 0.5, h * 0.48
            breath = 0.5 + 0.5 * math.sin(self._pulse)
            aura = QRadialGradient(cx, cy, min(w, h) * 0.42)
            aura.setColorAt(0.0, QColor(116, 136, 255, int(34 + 18 * breath)))
            aura.setColorAt(0.45, QColor(45, 212, 191, int(18 + 10 * breath)))
            aura.setColorAt(1.0, QColor(8, 12, 24, 0))
            p.fillRect(QRectF(0, 0, w, h), QBrush(aura))

            # 3) 中央毛玻璃护屏卡片
            card_w = min(700.0, w * 0.72)
            card_h = 330.0
            card_rect = QRectF(cx - card_w * 0.5, cy - card_h * 0.5, card_w, card_h)
            card_path = QPainterPath()
            card_path.addRoundedRect(card_rect, 28.0, 28.0)

            card_bg = QLinearGradient(card_rect.left(), card_rect.top(), card_rect.right(), card_rect.bottom())
            card_bg.setColorAt(0.0, QColor(24, 32, 54, 232))
            card_bg.setColorAt(1.0, QColor(16, 22, 38, 238))
            p.fillPath(card_path, QBrush(card_bg))

            border_grad = QLinearGradient(card_rect.left(), card_rect.top(), card_rect.right(), card_rect.bottom())
            border_grad.setColorAt(0.0, QColor(129, 140, 248, int(155 + 60 * breath)))
            border_grad.setColorAt(0.5, QColor(45, 212, 191, int(130 + 50 * breath)))
            border_grad.setColorAt(1.0, QColor(167, 139, 250, int(145 + 55 * breath)))
            p.setPen(QPen(QBrush(border_grad), 2.0))
            p.drawPath(card_path)

            # 4) 顶部矢量发光守护盾牌
            sx, sy = cx, card_rect.top() + 56.0
            shield_glow = QRadialGradient(sx, sy, 38.0)
            shield_glow.setColorAt(0.0, QColor(99, 179, 237, int(90 + 40 * breath)))
            shield_glow.setColorAt(1.0, QColor(99, 179, 237, 0))
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(shield_glow))
            p.drawEllipse(QPointF(sx, sy), 38.0, 38.0)

            sp = QPainterPath()
            sp.moveTo(sx, sy - 22.0)
            sp.lineTo(sx + 19.0, sy - 14.0)
            sp.lineTo(sx + 16.0, sy + 6.0)
            sp.quadTo(sx + 11.0, sy + 18.0, sx, sy + 24.0)
            sp.quadTo(sx - 11.0, sy + 18.0, sx - 16.0, sy + 6.0)
            sp.lineTo(sx - 19.0, sy - 14.0)
            sp.closeSubpath()
            p.setBrush(QColor(56, 189, 248, 42))
            p.setPen(QPen(QColor(125, 211, 252, 235), 2.2))
            p.drawPath(sp)
            # 盾牌内小对勾
            p.setPen(QPen(QColor(110, 231, 183, 245), 2.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawLine(QPointF(sx - 7.0, sy + 1.0), QPointF(sx - 1.5, sy + 7.0))
            p.drawLine(QPointF(sx - 1.5, sy + 7.0), QPointF(sx + 8.5, sy - 5.5))

            # 5) 主标题 + 状态副标题
            f_title = QFont("Microsoft YaHei UI", 21, QFont.Bold)
            p.setFont(f_title)
            p.setPen(QColor(241, 245, 249, 248))
            p.drawText(
                QRectF(card_rect.left() + 32, card_rect.top() + 92, card_w - 64, 38),
                Qt.AlignCenter,
                "隐私护屏已开启 · 主人暂离",
            )

            f_tag = QFont("Microsoft YaHei UI", 10, QFont.DemiBold)
            p.setFont(f_tag)
            p.setPen(QColor(94, 234, 212, 230))
            tag_txt = "FlowSentinel · MiniCPM 心流断点已自动锁定"
            if self._created_at:
                tag_txt += f"  ({self._created_at})"
            p.drawText(
                QRectF(card_rect.left() + 32, card_rect.top() + 132, card_w - 64, 24),
                Qt.AlignCenter,
                tag_txt,
            )

            # 6) 断点摘要内框
            box_rect = QRectF(card_rect.left() + 42, card_rect.top() + 168, card_w - 84, 96)
            box_path = QPainterPath()
            box_path.addRoundedRect(box_rect, 16.0, 16.0)
            p.fillPath(box_path, QColor(10, 15, 28, 175))
            p.setPen(QPen(QColor(148, 163, 184, 52), 1.0))
            p.drawPath(box_path)

            f_body = QFont("Microsoft YaHei UI", 12)
            p.setFont(f_body)
            p.setPen(QColor(226, 232, 240, 238))
            body_text = self._summary or "已自动保存离座前工作上下文，回座后直接续写"
            p.drawText(
                box_rect.adjusted(20, 12, -20, -34),
                Qt.AlignCenter | Qt.TextWordWrap,
                body_text,
            )

            if self._window_label:
                f_win = QFont("Microsoft YaHei UI", 9)
                p.setFont(f_win)
                p.setPen(QColor(148, 163, 184, 210))
                p.drawText(
                    box_rect.adjusted(20, 62, -20, -8),
                    Qt.AlignCenter,
                    f"工作窗口：{self._window_label}",
                )

            # 7) 底部回座秒解提示
            f_hint = QFont("Microsoft YaHei UI", 10)
            p.setFont(f_hint)
            p.setPen(QColor(148, 163, 184, int(165 + 55 * breath)))
            p.drawText(
                QRectF(card_rect.left() + 32, card_rect.bottom() - 44, card_w - 64, 26),
                Qt.AlignCenter,
                "检测到回座将自动秒解并恢复进度 · 点击屏幕任意位置可提前手动解锁",
            )

    class FlowSentinelMascotWidget(QWidget):
        tick_received = Signal(dict)
        action_feedback = Signal(str, str)

        def __init__(
            self,
            *,
            server_url: str = DEFAULT_SERVER_URL,
            config_path: Path = DEFAULT_CONFIG_PATH,
            log_path: Path = DEFAULT_LOG_PATH,
            initial_state: Optional[str] = None,
        ) -> None:
            super().__init__(None)
            self.server_url = str(server_url or DEFAULT_SERVER_URL).rstrip("/")
            self.config_path = Path(config_path)
            self.log_path = Path(log_path)
            self.cfg = load_mascot_config(self.config_path)

            self.setWindowTitle("松果小瑞 · FlowSentinel")
            self.setWindowFlags(
                Qt.FramelessWindowHint
                | Qt.WindowStaysOnTopHint
                | Qt.Tool
                | Qt.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
            self.setFocusPolicy(Qt.NoFocus)
            self.setFixedSize(CANVAS_WIDTH, CANVAS_HEIGHT)

            init_vs = normalize_visual_state(initial_state) if initial_state else "idle"
            self._visual_state = init_vs
            self._target_spec = compute_flow_orb_visual_spec(init_vs)
            self._cur_diameter = float(self._target_spec["diameter"])
            self._cur_alpha = float(self._target_spec["alpha"])
            self._cur_core_top = tuple(float(v) for v in self._target_spec["core_top"])
            self._cur_core_bot = tuple(float(v) for v in self._target_spec["core_bot"])
            self._cur_glow1 = tuple(float(v) for v in self._target_spec["glow_primary"])
            self._cur_glow2 = tuple(float(v) for v in self._target_spec["glow_secondary"])
            self._cur_eye = tuple(float(v) for v in self._target_spec["eye_color"])
            self._cur_blush = tuple(float(v) for v in self._target_spec["blush_color"])
            self._cur_blush_alpha = float(self._target_spec["blush_alpha"])
            self._cur_bubble_border = tuple(float(v) for v in self._target_spec["bubble_border"])

            self._label_text = VISUAL_STATE_LABELS.get(init_vs, "省电守门")
            self._label_opacity = 0.88 if init_vs in ACTIVE_VISUAL_STATES else 0.0
            self._bubble_text = ""
            self._bubble_opacity = 0.0
            self._bubble_until_mono = 0.0
            self._last_bubble_sig = ""

            self._persona = "sharp"
            self._auto_os_actions = True
            self._privacy_shield_active = False
            self._shield_overlay = DesktopPrivacyShieldOverlay()
            self._shield_overlay.unlock_requested.connect(self._on_shield_manual_unlock)
            self._local_muted = bool(self.cfg.get("local_muted", False))

            # Audio dedup, cute SFX & rotating temp wav slots
            self._last_spoken_seq = 0
            self._last_spoken_text = ""
            self._last_spoken_ts = 0.0
            self._wav_slot = 0
            self._audio_lock = threading.Lock()
            self._local_speaking_until = 0.0
            self._sfx_enabled = bool(self.cfg.get("sfx_enabled", True))
            self._sfx = CuteSfxPlayer(enabled=self._sfx_enabled)
            threading.Thread(target=self._sfx.preload_all, daemon=True, name="flow_sfx_preload").start()

            # Animation & Rich Natural Micro-Expressions state
            self._phase = 0.0
            self._orbit_angle = 0.0
            self._last_tick_mono = time.monotonic()
            self._blink_closed = 0.0
            self._blink_phase = 0.0
            self._blinking = False
            self._double_blink_pending = False
            self._next_blink_ts = time.monotonic() + random.uniform(2.4, 5.0)
            self._eye_look_x = 0.0
            self._eye_look_y = 0.0
            self._idle_gaze_tx = 0.0
            self._idle_gaze_ty = 0.0
            self._next_idle_gaze_ts = time.monotonic() + random.uniform(2.2, 4.5)
            self._head_tilt_deg = 0.0
            self._target_tilt_deg = 0.0
            self._squash_x = 1.0
            self._squash_y = 1.0
            self._squash_vx = 0.0
            self._squash_vy = 0.0
            self._micro_expr = ""
            self._micro_expr_until = 0.0
            self._model_badge = ""
            self._peek_in_flight = False
            self._pending_click_pos: Optional[QPoint] = None
            self._single_click_timer = QTimer(self)
            self._single_click_timer.setSingleShot(True)
            self._single_click_timer.setInterval(215)
            self._single_click_timer.timeout.connect(self._on_single_click_confirmed)

            # Pinball physics + Drag vs Click + 三屏唯一小瑞破壁粒子传送状态
            self._pinball = PinballPhysics()
            self._dragging = False
            self._moved_during_press = False
            self._press_global_pos = QPoint(0, 0)
            self._drag_offset = QPoint(0, 0)
            self._drag_phys_offset: Tuple[int, int] = (0, 0)
            self._last_drag_px: Optional[int] = None
            self._current_screen_info: Optional[Dict[str, Any]] = None
            self._last_drag_screen_name: str = ""
            self._pet_owner: str = "pc"
            self._board_pet_online: bool = False
            self._last_portal_fx_seq: int = 0
            self._portal_particles: List[List[Any]] = []  # [x, y, vx, vy, ang, omega, sz, asp, glint, rgb, life, max_life]
            self._portal_cracks: List[List[Tuple[float, float]]] = []
            self._portal_ring_flash: float = 0.0
            self._portal_ring_side: str = "center"  # center | right | left
            self._portal_breach_dir: float = 1.0
            self._portal_shake: float = 0.0
            self._portal_exiting_until: float = 0.0
            self._portal_orb_scale: float = 1.0
            self._arrive_glide_start: Optional[Tuple[int, int]] = None
            self._arrive_glide_target: Optional[Tuple[int, int]] = None
            self._arrive_glide_t0: float = 0.0
            self._arrive_glide_dur: float = 0.42
            self._portal_transfer_cooldown_until: float = 0.0

            self._cur_fps = compute_target_fps(init_vs)
            self._anim_timer = QTimer(self)
            self._anim_timer.setInterval(int(round(1000.0 / self._cur_fps)))
            self._anim_timer.timeout.connect(self._on_anim_tick)
            self._anim_timer.start()

            self._stop_event = threading.Event()
            self.tick_received.connect(self._apply_tick_payload)
            self.action_feedback.connect(self._on_action_feedback)
            self._poll_thread = threading.Thread(target=self._poll_backend_loop, daemon=True, name="flow_mascot_poll")
            self._poll_thread.start()

            app = QGuiApplication.instance()
            if app is not None:
                app.screenAdded.connect(self._on_screens_changed)
                app.screenRemoved.connect(self._on_screens_changed)
            self.reposition_to_target_screen()

        def showEvent(self, event) -> None:
            super().showEvent(event)
            try:
                _apply_win32_noactivate_styles(int(self.winId()))
            except Exception:  # fallback(reason=winid_exstyle_hook_optional)
                pass

        def nativeEvent(self, event_type, message):
            if os.name == "nt":
                try:
                    msg = wintypes.MSG.from_address(int(message))
                    if msg.message == WM_MOUSEACTIVATE:
                        return True, MA_NOACTIVATE
                except Exception:  # fallback(reason=native_event_fallback_to_qt_default)
                    pass
            return super().nativeEvent(event_type, message)

        def _is_point_on_orb(self, pos: QPoint) -> bool:
            cx = self.width() * 0.5
            cy = self.height() * 0.61
            hit_r = max(46.0, self._cur_diameter * 0.64)
            dx = float(pos.x()) - cx
            dy = float(pos.y()) - cy
            return (dx * dx + dy * dy) <= (hit_r * hit_r)

        def _poll_backend_loop(self) -> None:
            interval_s = POLL_INTERVAL_MS / 1000.0
            settings_counter = 0
            while not self._stop_event.is_set():
                t0 = time.monotonic()
                tick = _http_json(
                    f"{self.server_url}/api/monitor/tick?auto_act=1&vlm_enabled=1&client=mascot",
                    timeout_s=1.8,
                )
                if tick is not None and tick.get("ok"):
                    settings_counter += 1
                    if settings_counter % 8 == 1:
                        st_resp = _http_json(f"{self.server_url}/api/settings", timeout_s=1.2)
                        if st_resp and isinstance(st_resp.get("settings"), dict):
                            tick["_settings"] = st_resp["settings"]
                    self.tick_received.emit(tick)
                elapsed = time.monotonic() - t0
                sleep_s = max(0.12, interval_s - elapsed)
                self._stop_event.wait(sleep_s)

        def _spawn_portal_burst(
            self,
            *,
            side: str = "center",  # center | right | left
            direction_x: float = 0.0,  # +1 right, -1 left, 0 radial
            count: int = 30,
        ) -> None:
            """硬核次元破壁特效：玻璃蛛网裂痕 + RGB 色散空间撕裂 + 3D 翻滚锐角碎玻璃片 + 撞击微震。"""
            cx = self.width() * (0.94 if side == "right" else (0.06 if side == "left" else 0.50))
            cy = self.height() * 0.61
            acc = tuple(int(round(v)) for v in self._cur_glow1)
            dir_eff = 1.0 if direction_x >= 0 else -1.0

            # 1) 玻璃撞击蛛网裂痕（带分叉折线，从破壁点放射撕开）
            cracks: List[List[Tuple[float, float]]] = []
            for idx in range(9):
                if side == "right":
                    base_ang = math.pi + (-1.15 + 2.30 * idx / 8.0) + random.uniform(-0.12, 0.12)
                elif side == "left":
                    base_ang = (-1.15 + 2.30 * idx / 8.0) + random.uniform(-0.12, 0.12)
                else:
                    base_ang = (2.0 * math.pi * idx / 9.0) + random.uniform(-0.16, 0.16)
                pts: List[Tuple[float, float]] = [(cx + random.uniform(-5.0, 5.0), cy + random.uniform(-14.0, 14.0))]
                px_c, py_c = pts[0]
                cur_ang = base_ang
                for seg_i in range(random.randint(3, 4)):
                    cur_ang += random.uniform(-0.36, 0.36)
                    sl = random.uniform(16.0, 32.0)
                    nx = px_c + math.cos(cur_ang) * sl
                    ny = py_c + math.sin(cur_ang) * sl
                    pts.append((nx, ny))
                    if seg_i == 1 and random.random() < 0.72:
                        fa = cur_ang + random.choice((-0.68, 0.68))
                        fl = sl * 0.72
                        cracks.append([(nx, ny), (nx + math.cos(fa) * fl, ny + math.sin(fa) * fl)])
                    px_c, py_c = nx, ny
                cracks.append(pts)
            self._portal_cracks = cracks

            # 2) 锐角 3D 翻滚碎玻璃多边形（冷透冰青/炽白/微色散，零塑料小星星）
            palette = (
                (110, 242, 255),
                (204, 248, 255),
                acc,
                (255, 255, 255),
                (165, 200, 255),
            )
            for i in range(count):
                if abs(direction_x) > 0.1:
                    ang = random.uniform(-1.05, 1.05)
                    spd = random.uniform(160.0, 440.0) if i < count * 0.72 else random.uniform(70.0, 190.0)
                    vx = math.cos(ang) * spd * dir_eff
                    if side == "right" and direction_x > 0 and i % 2 == 0:
                        vx = -abs(vx) * 0.65  # 撞破右边框时碎玻璃向屏内反弹飞溅
                    vy = math.sin(ang) * spd * 0.85 - random.uniform(10.0, 55.0)
                else:
                    ang = random.uniform(0.0, math.tau)
                    spd = random.uniform(130.0, 360.0)
                    vx = math.cos(ang) * spd
                    vy = math.sin(ang) * spd - 30.0
                rot = random.uniform(0.0, math.tau)
                omega = random.uniform(-18.0, 18.0)
                sz = random.uniform(3.2, 8.8)
                asp = random.uniform(1.45, 2.75)
                glint = random.uniform(0.0, math.tau)
                col = palette[random.randrange(len(palette))]
                max_life = random.uniform(0.34, 0.72)
                self._portal_particles.append([
                    cx + random.uniform(-10.0, 10.0),
                    cy + random.uniform(-22.0, 22.0),
                    vx,
                    vy,
                    rot,
                    omega,
                    sz,
                    asp,
                    glint,
                    col,
                    max_life,
                    max_life,
                ])
            if len(self._portal_particles) > 84:
                self._portal_particles = self._portal_particles[-84:]
            self._portal_ring_flash = 1.0
            self._portal_ring_side = side
            self._portal_breach_dir = dir_eff
            self._portal_shake = 1.0
            self._update_fps_mode()

        def _play_sfx(self, kind: str, *, min_gap_s: float = 0.065) -> None:
            self._sfx.enabled = bool(self._sfx_enabled)
            self._sfx.play(
                kind,
                muted=self._local_muted,
                speaking_active=(time.monotonic() < self._local_speaking_until),
                min_gap_s=min_gap_s,
            )

        def _set_micro_expr(self, expr: str, duration_s: float) -> None:
            self._micro_expr = str(expr or "").strip().lower()
            self._micro_expr_until = time.monotonic() + max(0.05, float(duration_s))
            self._update_fps_mode()

        def _kick_squash(self, sx: float, sy: float) -> None:
            self._squash_x = max(0.70, min(1.34, float(sx)))
            self._squash_y = max(0.70, min(1.34, float(sy)))
            self._squash_vx = 0.0
            self._squash_vy = 0.0

        def _start_pc_portal_arrival(
            self,
            entry_y_ratio: float,
            reason: str,
            *,
            in_vx: float = 0.0,
            in_vy: float = 0.0,
        ) -> None:
            """唯一小瑞从松果实体屏破壁跳回/拖回/弹球飞回 PC 主屏 主屏（可爱破壁音效 + 碎玻璃 + 弹性滑入或延续弹球）。"""
            app = QGuiApplication.instance()
            if app is None:
                return
            screens = _qt_screens_to_info(app)
            primary = select_target_screen_info(screens, preferred_screen_name="")
            if primary is None:
                return
            self._current_screen_info = primary
            dpr = float(primary.get("dpr") or 1.0)
            w_phys = int(round(self.width() * dpr))
            h_phys = int(round(self.height() * dpr))
            phys_avail = (
                int(primary["phys_avail_x"]),
                int(primary["phys_avail_y"]),
                int(primary["phys_avail_w"]),
                int(primary["phys_avail_h"]),
            )
            # 起点在 PC 主屏 最右破壁边缘
            start_x = int(primary["phys_geom_x"]) + int(primary["phys_geom_w"]) - int(round(w_phys * 0.72))
            start_y = int(round(int(primary["phys_geom_y"]) + max(0.10, min(0.88, entry_y_ratio)) * int(primary["phys_geom_h"]) - h_phys * 0.6))
            start_y = max(phys_avail[1], min(phys_avail[1] + phys_avail[3] - h_phys, start_y))

            self._portal_exiting_until = 0.0
            self._portal_orb_scale = 0.58
            self._pinball.stop()
            if not self.isVisible():
                self.show()
            _apply_win32_noactivate_styles(int(self.winId()))
            if os.name == "nt":
                _win32_set_window_pos_phys(int(self.winId()), start_x, start_y)
            self._spawn_portal_burst(side="right", direction_x=-1.0, count=32)
            self._play_sfx("breach_in", min_gap_s=0.12)
            self._kick_squash(1.24, 0.82)

            # 若是从松果高速弹球甩回来的 -> 直接在 PC 主屏 主屏延续弹球惯性飞弹！
            if reason == "pinball_fling" or abs(in_vx) >= 180.0:
                pc_vx = min(-950.0, max(-2800.0, float(in_vx) * 2.4 if in_vx < -100.0 else -1450.0))
                pc_vy = max(-1100.0, min(1100.0, float(in_vy) * 2.1))
                self._arrive_glide_start = None
                self._arrive_glide_target = None
                self._pinball.launch(start_x, start_y, pc_vx, pc_vy, screen_name=str(primary.get("name") or ""), force=True)
                self._set_micro_expr("flying", 1.2)
            else:
                target_x, target_y = compute_anchor_position(
                    phys_avail,
                    w_phys,
                    h_phys,
                    offset_from_right=int(round(DEFAULT_MARGIN_RIGHT * dpr)),
                    offset_from_bottom=int(round(DEFAULT_MARGIN_BOTTOM * dpr)),
                )
                self._arrive_glide_start = (start_x, start_y)
                self._arrive_glide_target = (target_x, target_y)
                self._arrive_glide_t0 = time.monotonic()
                self._set_micro_expr("delighted", 1.35)
                self.cfg["offset_from_right"] = DEFAULT_MARGIN_RIGHT
                self.cfg["offset_from_bottom"] = DEFAULT_MARGIN_BOTTOM
                self.cfg["screen_name"] = str(primary.get("name") or "")
            _log_mascot(f"PORTAL_ARRIVE_PC reason={reason} start=({start_x},{start_y}) in_v=({in_vx:.0f},{in_vy:.0f})", self.log_path)

        def _trigger_transfer_to_board(
            self,
            entry_y_ratio: float,
            *,
            reason: str = "manual_drag",
            board_vx: float = 0.0,
            board_vy: float = 0.0,
        ) -> None:
            """把主屏小瑞拖/甩过最右边缘 -> 破壁特效+可爱音效后移交松果 CAM 实体屏（支持弹球速度透传！）。"""
            now_m = time.monotonic()
            if now_m < self._portal_transfer_cooldown_until:
                return
            self._portal_transfer_cooldown_until = now_m + 1.0
            self._dragging = False
            self._moved_during_press = False
            self._pinball.stop()
            self._pet_owner = "board"
            self._portal_exiting_until = now_m + 0.44
            self._spawn_portal_burst(side="right", direction_x=1.0, count=32)
            self._play_sfx("breach_out", min_gap_s=0.12)
            self._kick_squash(1.28, 0.78)
            self._bubble_text = "弹球破壁轰进松果小屏啦~" if reason == "pinball_fling" else "破壁飞向松果小屏啦~"
            self._bubble_until_mono = now_m + 0.45

            def _post_portal() -> None:
                _http_json(
                    f"{self.server_url}/api/pet/portal",
                    method="POST",
                    payload={
                        "target": "board",
                        "entry_y_ratio": round(entry_y_ratio, 3),
                        "reason": reason,
                        "vx": round(float(board_vx), 1),
                        "vy": round(float(board_vy), 1),
                    },
                    timeout_s=1.5,
                )

            threading.Thread(target=_post_portal, daemon=True, name="flow_portal_tx").start()

        def _on_shield_manual_unlock(self) -> None:
            self._privacy_shield_active = False
            self._shield_overlay.set_shield_state(False)

            def _do_resume() -> None:
                _http_json(f"{self.server_url}/api/actions/return_resume", method="POST", payload={}, timeout_s=4.0)

            threading.Thread(target=_do_resume, daemon=True, name="flow_shield_unlock").start()

        def closeEvent(self, event) -> None:  # type: ignore[override]
            try:
                self._shield_overlay.set_shield_state(False)
                self._shield_overlay.close()
            except Exception:  # fallback(reason=shield_overlay_cleanup_on_mascot_exit)
                pass
            super().closeEvent(event)

        def _apply_tick_payload(self, tick: Dict[str, Any]) -> None:
            now_m = time.monotonic()
            prev_shield = self._privacy_shield_active
            self._privacy_shield_active = bool(tick.get("privacy_shield_active", False))
            bp = tick.get("active_breakpoint") if isinstance(tick.get("active_breakpoint"), dict) else {}
            self._shield_overlay.set_shield_state(
                self._privacy_shield_active,
                summary=str(bp.get("summary") or ""),
                window_label=str(bp.get("window_title") or bp.get("process_name") or ""),
                created_at=str(bp.get("created_at") or ""),
            )
            if self._privacy_shield_active and self.isVisible():
                self.raise_()
            elif prev_shield and (not self._privacy_shield_active):
                self._play_sfx("poke", min_gap_s=0.35)
                self._kick_squash(1.16, 0.86)
            if isinstance(tick.get("_settings"), dict):
                st_cfg = tick["_settings"]
                self._persona = str(st_cfg.get("persona") or self._persona)
                self._auto_os_actions = bool(st_cfg.get("auto_os_actions", True))

            mascot_info = tick.get("mascot") if isinstance(tick.get("mascot"), dict) else {}
            self._board_pet_online = bool(mascot_info.get("board_pet_online", tick.get("board_pet_synced", False)))
            owner = str(mascot_info.get("pet_owner") or "pc")
            fx_seq = int(mascot_info.get("portal_fx_seq") or 0)
            fx_y = float(mascot_info.get("portal_fx_y_ratio") or 0.5)
            fx_reason = str(mascot_info.get("portal_fx_reason") or "")
            fx_vx = float(mascot_info.get("portal_fx_vx") or 0.0)
            fx_vy = float(mascot_info.get("portal_fx_vy") or 0.0)
            if not self._peek_in_flight:
                self._model_badge = str(mascot_info.get("model_badge") or "")

            # 三屏唯一小瑞归属协调：在松果上时主屏透明小瑞隐身；跳回/拖回/弹球甩回主屏时从右边缘破壁出场！
            if now_m >= self._portal_transfer_cooldown_until:
                if owner == "board":
                    if self._pet_owner != "board":
                        self._pet_owner = "board"
                        if self.isVisible() and self._portal_exiting_until <= 0.0:
                            self._portal_exiting_until = now_m + 0.42
                            self._spawn_portal_burst(side="right", direction_x=1.0, count=26)
                            self._play_sfx("breach_out", min_gap_s=0.12)
                else:
                    was_board = (self._pet_owner == "board") or (not self.isVisible())
                    self._pet_owner = "pc"
                    if fx_seq > self._last_portal_fx_seq or was_board:
                        self._last_portal_fx_seq = max(self._last_portal_fx_seq, fx_seq)
                        self._start_pc_portal_arrival(fx_y, fx_reason or "return", in_vx=fx_vx, in_vy=fx_vy)
            if fx_seq > self._last_portal_fx_seq:
                self._last_portal_fx_seq = fx_seq
            raw_vs = mascot_info.get("visual_state")
            if raw_vs in VALID_VISUAL_STATES:
                vs = str(raw_vs)
            else:
                vs = map_engine_to_visual_state(
                    str(tick.get("state") or "IDLE"),
                    privacy_shield_active=self._privacy_shield_active,
                    speaking=(now_m < self._local_speaking_until),
                )

            if now_m < self._local_speaking_until and vs in ("focusing", "idle"):
                vs = "speaking"

            prev_vs = self._visual_state
            self._visual_state = vs
            self._target_spec = compute_flow_orb_visual_spec(vs)
            self._label_text = str(mascot_info.get("label") or VISUAL_STATE_LABELS.get(vs, ""))

            if vs != prev_vs:
                if vs == "thumb_bookmark":
                    self._play_sfx("poke", min_gap_s=0.35)
                    self._kick_squash(1.18, 0.84)
                elif vs == "palm_mute":
                    self._kick_squash(0.88, 1.14)
                elif vs == "phone_alert":
                    self._play_sfx("dizzy", min_gap_s=1.0)
                    self._kick_squash(1.14, 0.88)

            voice_prompt = str(tick.get("voice_prompt") or "").strip()
            bubble_cand = str(mascot_info.get("bubble_text") or "").strip() or voice_prompt
            if bubble_cand:
                sig = f"{vs}|{bubble_cand}"
                if sig != self._last_bubble_sig:
                    self._last_bubble_sig = sig
                    self._bubble_text = bubble_cand
                    self._bubble_until_mono = now_m + BUBBLE_HOLD_SECONDS
            elif vs == "idle":
                self._last_bubble_sig = ""

            voice_seq = int(tick.get("voice_seq") or 0)
            silent_mode = bool(tick.get("silent_mode", False))
            if isinstance(tick.get("_settings"), dict) and bool(tick["_settings"].get("silent_mode", False)):
                silent_mode = True
            if should_mascot_speak_event(
                mascot_should_speak=(False if silent_mode else bool(tick.get("mascot_should_speak", False))),
                local_muted=self._local_muted,
                voice_prompt=voice_prompt,
                voice_seq=voice_seq,
                last_spoken_seq=self._last_spoken_seq,
                last_spoken_text=self._last_spoken_text,
                last_spoken_ts=self._last_spoken_ts,
                now_ts=now_m,
            ):
                self._last_spoken_seq = max(self._last_spoken_seq, voice_seq)
                self._last_spoken_text = voice_prompt
                self._last_spoken_ts = now_m
                threading.Thread(
                    target=self._speak_async_worker,
                    args=(voice_prompt,),
                    daemon=True,
                    name="flow_mascot_tts",
                ).start()

            self._update_fps_mode()

        def _speak_async_worker(self, text: str) -> None:
            resp = _http_json(
                f"{self.server_url}/api/voice/speak",
                method="POST",
                payload={"text": text[:280], "timeout_s": 10.0},
                timeout_s=12.0,
            )
            if not resp or not resp.get("ok") or not resp.get("audio_url"):
                return
            audio_url = str(resp["audio_url"])
            full_url = audio_url if audio_url.startswith("http") else f"{self.server_url}{audio_url}"
            wav_bytes = _http_bytes(full_url, timeout_s=6.0)
            if not wav_bytes or wav_bytes[:4] != b"RIFF":
                return

            est_dur = min(11.0, max(2.4, len(text) * 0.22))
            self._local_speaking_until = time.monotonic() + est_dur
            if os.name == "nt":
                try:
                    import winsound

                    with self._audio_lock:
                        self._wav_slot = 1 - self._wav_slot
                        wav_file = Path(tempfile.gettempdir()) / f"flow_sentinel_mascot_tts_{self._wav_slot}.wav"
                        wav_file.write_bytes(wav_bytes)
                        winsound.PlaySound(str(wav_file), winsound.SND_FILENAME | winsound.SND_ASYNC)
                except Exception as exc:  # fallback(reason=winsound_playback_must_never_crash_ui)
                    _log_mascot(f"AUDIO_PLAY_WARN err={exc}", self.log_path)

        def _trigger_minicpm_peek(self) -> None:
            """双击小瑞或菜单触发：用 MiniCPM-V-4.7-35B 实时读屏+看桌并由 VoxCPM2 开口吐槽/夸夸！"""
            if self._peek_in_flight:
                return
            self._peek_in_flight = True
            self._play_sfx("scan_ping", min_gap_s=0.1)
            self._set_micro_expr("curious", 12.0)
            self._kick_squash(0.92, 1.10)
            self._model_badge = ""
            self._bubble_text = ""
            self._bubble_until_mono = 0.0

            def _worker() -> None:
                try:
                    res = _http_json(
                        f"{self.server_url}/api/mascot/minicpm_peek",
                        method="POST",
                        payload={"include_board_cam": True, "speak": not self._local_muted},
                        timeout_s=20.0,
                    )
                    if not res or not res.get("ok"):
                        self.action_feedback.emit("curious_fail|" + self._visual_state, "刚才走神啦，再点我一次试试~")
                        return
                    vs = str(res.get("visual_state") or "focusing")
                    mood = str(res.get("mood") or "delighted")
                    comment = str(res.get("comment_zh") or "看你正忙着呢，继续加油！")
                    self._model_badge = ""
                    self.action_feedback.emit(f"peek|{mood}|{vs}", comment)
                    if bool(res.get("should_speak", False)) and not self._local_muted and comment:
                        self._speak_async_worker(comment)
                finally:
                    self._peek_in_flight = False

            threading.Thread(target=_worker, daemon=True, name="flow_minicpm_peek").start()

        def _on_action_feedback(self, vs: str, bubble: str) -> None:
            raw_vs = str(vs or "")
            if raw_vs.startswith("peek|"):
                parts = raw_vs.split("|")
                mood = parts[1] if len(parts) > 1 else "delighted"
                target_vs = parts[2] if len(parts) > 2 else self._visual_state
                if target_vs in VALID_VISUAL_STATES:
                    self._visual_state = target_vs
                    self._target_spec = compute_flow_orb_visual_spec(target_vs)
                    self._label_text = VISUAL_STATE_LABELS.get(target_vs, "")
                if mood in ("delighted", "curious"):
                    self._set_micro_expr(mood, 3.8)
                else:
                    self._micro_expr = ""
                    self._micro_expr_until = 0.0
                self._kick_squash(1.16, 0.88)
                self._play_sfx("poke", min_gap_s=0.1)
            elif raw_vs.startswith("curious_fail|"):
                self._micro_expr = ""
                self._micro_expr_until = 0.0
                self._model_badge = ""
            elif raw_vs in VALID_VISUAL_STATES:
                self._visual_state = raw_vs
                self._target_spec = compute_flow_orb_visual_spec(raw_vs)
                self._label_text = VISUAL_STATE_LABELS.get(raw_vs, "")
            if bubble:
                self._bubble_text = bubble
                self._last_bubble_sig = f"{self._visual_state}|{bubble}"
                self._bubble_until_mono = time.monotonic() + BUBBLE_HOLD_SECONDS
            self._update_fps_mode()

        def _fire_backend_action(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> None:
            def _worker() -> None:
                res = _http_json(f"{self.server_url}{path}", method=method, payload=payload, timeout_s=15.0)
                if not res or not res.get("ok"):
                    self.action_feedback.emit(self._visual_state, "本地服务暂未响应")
                    return
                if path == "/api/actions/bookmark_screen":
                    bm = res.get("bookmark") or {}
                    title = str(bm.get("title") or "已截屏记下重点！")
                    self.action_feedback.emit("thumb_bookmark", f"已存重点：{title}")
                elif path == "/api/actions/media_toggle":
                    self.action_feedback.emit("palm_mute", "已静音暂停" if res.get("is_muted") else "已恢复播放声音")
                elif path == "/api/actions/away_freeze":
                    self.action_feedback.emit("away_shield", "主人暂离 · 护屏守卫中")
                elif path == "/api/actions/return_resume":
                    self.action_feedback.emit("speaking", str(res.get("voice_prompt") or "欢迎归位！护屏已解除"))
                elif path == "/api/monitor/analyze_now":
                    st = map_engine_to_visual_state(
                        str(res.get("state") or "FOCUSING"),
                        privacy_shield_active=bool(res.get("privacy_shield_active")),
                    )
                    ev = str(res.get("voice_prompt") or res.get("evidence_zh") or "双模态巡检完成")
                    self.action_feedback.emit(st, ev)
                elif path == "/api/settings" and isinstance(res.get("settings"), dict):
                    st_cfg = res["settings"]
                    self._persona = str(st_cfg.get("persona") or self._persona)
                    self._auto_os_actions = bool(st_cfg.get("auto_os_actions", True))
                    persona_zh = {"sharp": "毒舌教官", "gentle": "温柔学姐", "mentor": "沉稳导师"}.get(self._persona, self._persona)
                    self.action_feedback.emit(self._visual_state, f"已更新设置 · {persona_zh}")

            threading.Thread(target=_worker, daemon=True, name="flow_mascot_act").start()

        def _update_fps_mode(self) -> None:
            now_m = time.monotonic()
            transitioning = (
                abs(self._cur_diameter - float(self._target_spec["diameter"])) > 1.2
                or abs(self._cur_alpha - float(self._target_spec["alpha"])) > 0.03
                or self._bubble_opacity > 0.04
                or now_m < self._bubble_until_mono
                or self._blinking
                or bool(self._portal_particles)
                or self._portal_ring_flash > 0.02
                or self._portal_exiting_until > 0.0
                or self._arrive_glide_target is not None
                or self._pinball.active
                or self._dragging
                or (bool(self._micro_expr) and now_m < self._micro_expr_until)
                or abs(self._squash_x - 1.0) > 0.015
            )
            desired_fps = compute_target_fps(self._visual_state, animating_transition=transitioning)
            if desired_fps != self._cur_fps:
                self._cur_fps = desired_fps
                self._anim_timer.setInterval(int(round(1000.0 / self._cur_fps)))

        def _persist_current_window_anchor(self, target: Optional[Dict[str, Any]] = None) -> None:
            app = QGuiApplication.instance()
            wrect = _win32_get_window_rect(int(self.winId()))
            sc_use = target or self._current_screen_info
            if app is not None and wrect is not None:
                screens = _qt_screens_to_info(app)
                if screens:
                    # 强制将静止落点钳制在可见显示器安全区内，杜绝拖拽或弹球停在屏幕边缘外不见
                    cx_f, cy_f, clamped_sc = PinballPhysics.clamp_position_to_screens(
                        wrect[0], wrect[1], screens, float(wrect[2]), float(wrect[3])
                    )
                    if abs(cx_f - wrect[0]) > 2.0 or abs(cy_f - wrect[1]) > 2.0:
                        if os.name == "nt":
                            _win32_set_window_pos_phys(int(self.winId()), int(round(cx_f)), int(round(cy_f)))
                        wrect = (int(round(cx_f)), int(round(cy_f)), wrect[2], wrect[3])
                    if clamped_sc is not None:
                        sc_use = clamped_sc
            self._current_screen_info = sc_use
            if sc_use is None:
                return
            dpr = float(sc_use.get("dpr") or 1.0)
            if wrect is not None:
                phys_avail = (
                    int(sc_use["phys_avail_x"]),
                    int(sc_use["phys_avail_y"]),
                    int(sc_use["phys_avail_w"]),
                    int(sc_use["phys_avail_h"]),
                )
                off_rp, off_bp = compute_relative_offsets(phys_avail, wrect[0], wrect[1], wrect[2], wrect[3])
                off_r = int(round(off_rp / max(0.5, dpr)))
                off_b = int(round(off_bp / max(0.5, dpr)))
            else:
                avail = (sc_use["avail_x"], sc_use["avail_y"], sc_use["avail_w"], sc_use["avail_h"])
                off_r, off_b = compute_relative_offsets(avail, self.x(), self.y(), self.width(), self.height())
            self.cfg["offset_from_right"] = off_r
            self.cfg["offset_from_bottom"] = off_b
            self.cfg["screen_name"] = str(sc_use.get("name") or "")
            try:
                save_mascot_config(self.cfg, self.config_path)
            except OSError:  # fallback(reason=drag_offset_persist_optional)
                pass

        def _on_anim_tick(self) -> None:
            now = time.monotonic()
            dt = min(0.12, max(0.005, now - self._last_tick_mono))
            self._last_tick_mono = now

            # 0) 推进三屏弹球惯性物理（高速飞行 -> 跨接缝破壁 -> 撞边 Q 弹反弹 -> 右甩轰进松果 -> 减速停稳转蚊香眼）
            if self._pinball.active and not self._dragging and self.isVisible():
                app = QGuiApplication.instance()
                screens = _qt_screens_to_info(app) if app is not None else []
                wrect = _win32_get_window_rect(int(self.winId()))
                dpr = float((self._current_screen_info or {}).get("dpr") or 1.0)
                w_phys = float(wrect[2]) if wrect else float(self.width() * dpr)
                h_phys = float(wrect[3]) if wrect else float(self.height() * dpr)
                res = self._pinball.step(
                    dt,
                    screens,
                    w_phys,
                    h_phys,
                    board_online=self._board_pet_online,
                )
                if res.get("portal_to_board"):
                    if os.name == "nt":
                        _win32_set_window_pos_phys(int(self.winId()), int(res["x"]), int(res["y"]))
                    self._trigger_transfer_to_board(
                        float(res["entry_y_ratio"]),
                        reason="pinball_fling",
                        board_vx=float(res["board_vx"]),
                        board_vy=float(res["board_vy"]),
                    )
                else:
                    if os.name == "nt":
                        _win32_set_window_pos_phys(int(self.winId()), int(res["x"]), int(res["y"]))
                    if res.get("screen"):
                        self._current_screen_info = res["screen"]
                    if res.get("crossed_seam"):
                        self._spawn_portal_burst(side="center", direction_x=float(res.get("seam_dir") or 1.0), count=30)
                        self._play_sfx("breach_in", min_gap_s=0.10)
                        self._kick_squash(1.26, 0.78)
                    b_edge = str(res.get("bounced_edge") or "")
                    if b_edge:
                        b_spd = float(res.get("bounce_speed") or 500.0)
                        if b_edge in ("left", "right"):
                            self._kick_squash(0.74, 1.24)
                        else:
                            self._kick_squash(1.25, 0.74)
                        self._set_micro_expr("bonk", 0.24)
                        sfx_k = "bounce_high" if b_spd > 1350.0 else ("bounce_low" if b_spd < 480.0 else "bounce")
                        self._play_sfx(sfx_k, min_gap_s=0.055)
                    elif res.get("active"):
                        spd = float(res.get("speed") or 0.0)
                        if spd > 420.0 and (self._micro_expr != "bonk" or now >= self._micro_expr_until):
                            self._set_micro_expr("flying", 0.22)
                            stretch = min(0.18, (spd - 350.0) / 8500.0)
                            if abs(float(res.get("vx") or 0.0)) >= abs(float(res.get("vy") or 0.0)):
                                self._squash_x = _lerp(self._squash_x, 1.0 + stretch, min(1.0, dt * 16.0))
                                self._squash_y = _lerp(self._squash_y, 1.0 - stretch * 0.7, min(1.0, dt * 16.0))
                            else:
                                self._squash_x = _lerp(self._squash_x, 1.0 - stretch * 0.7, min(1.0, dt * 16.0))
                                self._squash_y = _lerp(self._squash_y, 1.0 + stretch, min(1.0, dt * 16.0))
                        self._target_tilt_deg = max(-22.0, min(22.0, float(res.get("vx") or 0.0) * 0.011))
                    if res.get("settled"):
                        self._target_tilt_deg = 0.0
                        self._persist_current_window_anchor(res.get("screen"))
                        if int(res.get("bounce_count") or 0) >= 2:
                            self._set_micro_expr("dizzy", 1.75)
                            self._play_sfx("dizzy", min_gap_s=0.2)
                            self._bubble_text = "晕乎乎啦~"
                            self._bubble_until_mono = now + 1.8
                        else:
                            self._set_micro_expr("delighted", 1.0)

            # 0B) Q 弹果冻阻尼弹簧回弹（squash_x / squash_y -> 1.0）
            if not self._pinball.active:
                ax_s = -175.0 * (self._squash_x - 1.0) - 14.5 * self._squash_vx
                ay_s = -175.0 * (self._squash_y - 1.0) - 14.5 * self._squash_vy
                self._squash_vx += ax_s * dt
                self._squash_vy += ay_s * dt
                self._squash_x = max(0.68, min(1.36, self._squash_x + self._squash_vx * dt))
                self._squash_y = max(0.68, min(1.36, self._squash_y + self._squash_vy * dt))
                if abs(self._squash_x - 1.0) < 0.002 and abs(self._squash_vx) < 0.01:
                    self._squash_x, self._squash_vx = 1.0, 0.0
                if abs(self._squash_y - 1.0) < 0.002 and abs(self._squash_vy) < 0.01:
                    self._squash_y, self._squash_vy = 1.0, 0.0

            # 0C) 自然微表情定时结束 + 歪头与实时鼠标眼神追随
            if self._micro_expr and now >= self._micro_expr_until and not self._dragging and not self._pinball.active and not self._peek_in_flight:
                self._micro_expr = ""
            if self._micro_expr == "curious":
                self._target_tilt_deg = 10.5 * math.sin(self._phase * 1.4 + 0.6)
            elif self._micro_expr == "dizzy":
                self._target_tilt_deg = 9.0 * math.sin(self._phase * 9.0)
            elif not self._dragging and not self._pinball.active:
                self._target_tilt_deg = 2.6 * math.sin(self._phase * 0.85)
            self._head_tilt_deg = _lerp(self._head_tilt_deg, self._target_tilt_deg, min(1.0, dt * 10.0))

            # 实时眼神追踪鼠标指针（靠近时亮晶晶盯着鼠标看，远时偶尔温柔自然眼动！）
            target_lx, target_ly = 0.0, 0.0
            if self.isVisible() and not self._pinball.active:
                cur_pt = _win32_get_cursor_pos()
                wrect = _win32_get_window_rect(int(self.winId()))
                if cur_pt is not None and wrect is not None:
                    orb_cx = wrect[0] + wrect[2] * 0.5
                    orb_cy = wrect[1] + wrect[3] * 0.61
                    dx_m = cur_pt[0] - orb_cx
                    dy_m = cur_pt[1] - orb_cy
                    dist_m = math.hypot(dx_m, dy_m)
                    if dist_m < 920.0:
                        gain_g = max(0.25, 1.0 - dist_m / 1100.0)
                        target_lx = max(-5.8, min(5.8, (dx_m / max(120.0, dist_m)) * 5.8 * gain_g))
                        target_ly = max(-4.0, min(4.0, (dy_m / max(120.0, dist_m)) * 4.0 * gain_g))
                    else:
                        if now >= self._next_idle_gaze_ts:
                            self._next_idle_gaze_ts = now + random.uniform(2.5, 5.2)
                            if random.random() < 0.45:
                                self._idle_gaze_tx, self._idle_gaze_ty = 0.0, 0.0
                            else:
                                self._idle_gaze_tx = random.uniform(-3.6, 3.6)
                                self._idle_gaze_ty = random.uniform(-2.2, 1.8)
                        target_lx, target_ly = self._idle_gaze_tx, self._idle_gaze_ty
            elif self._pinball.active:
                spd_p = max(1.0, math.hypot(self._pinball.vx, self._pinball.vy))
                target_lx = (self._pinball.vx / spd_p) * 5.2
                target_ly = (self._pinball.vy / spd_p) * 3.4
            self._eye_look_x = _lerp(self._eye_look_x, target_lx, min(1.0, dt * 11.0))
            self._eye_look_y = _lerp(self._eye_look_y, target_ly, min(1.0, dt * 11.0))

            # 推进破壁碎玻璃物理、裂痕自愈与撞击微震
            if self._portal_ring_flash > 0.0:
                self._portal_ring_flash = max(0.0, self._portal_ring_flash - dt * 2.1)
                if self._portal_ring_flash <= 0.01:
                    self._portal_cracks = []
            if self._portal_shake > 0.0:
                self._portal_shake = max(0.0, self._portal_shake - dt * 6.8)
            if self._portal_particles:
                alive: List[List[Any]] = []
                for pt in self._portal_particles:
                    pt[10] -= dt
                    if pt[10] <= 0.0:
                        continue
                    pt[0] += pt[2] * dt
                    pt[1] += pt[3] * dt
                    pt[2] *= 0.905
                    pt[3] = pt[3] * 0.91 + 165.0 * dt
                    pt[4] += pt[5] * dt
                    alive.append(pt)
                self._portal_particles = alive

            # 破壁离开松果动画：渐缩消散后隐藏主屏小瑞（严格唯一真身）
            if self._portal_exiting_until > 0.0:
                rem_exit = self._portal_exiting_until - now
                if rem_exit <= 0.0:
                    self._portal_exiting_until = 0.0
                    self._portal_orb_scale = 1.0
                    if self._pet_owner == "board" and self.isVisible():
                        self.hide()
                else:
                    self._portal_orb_scale = max(0.08, rem_exit / 0.46)
            else:
                self._portal_orb_scale = _lerp(self._portal_orb_scale, 1.0, min(1.0, dt * 12.0))

            # 从松果破壁跃迁回主屏：弹性滑入右下角
            if self._arrive_glide_start is not None and self._arrive_glide_target is not None:
                u = (now - self._arrive_glide_t0) / max(0.08, self._arrive_glide_dur)
                if u >= 1.0:
                    tx, ty = self._arrive_glide_target
                    if os.name == "nt":
                        _win32_set_window_pos_phys(int(self.winId()), tx, ty)
                    self._arrive_glide_start = None
                    self._arrive_glide_target = None
                else:
                    ease = 1.0 - math.pow(1.0 - u, 3.0)
                    sx, sy = self._arrive_glide_start
                    tx, ty = self._arrive_glide_target
                    gx = int(round(sx + (tx - sx) * ease))
                    gy = int(round(sy + (ty - sy) * ease))
                    if os.name == "nt":
                        _win32_set_window_pos_phys(int(self.winId()), gx, gy)

            spec = self._target_spec
            self._phase += dt
            self._orbit_angle = (self._orbit_angle + dt * float(spec["orbit_speed"])) % (2.0 * math.pi)

            k = min(1.0, dt * (11.0 if self._visual_state in ACTIVE_VISUAL_STATES else 6.5))
            self._cur_diameter = _lerp(self._cur_diameter, float(spec["diameter"]), k)
            self._cur_alpha = _lerp(self._cur_alpha, float(spec["alpha"]), k)
            self._cur_core_top = _lerp_rgb(self._cur_core_top, spec["core_top"], k)
            self._cur_core_bot = _lerp_rgb(self._cur_core_bot, spec["core_bot"], k)
            self._cur_glow1 = _lerp_rgb(self._cur_glow1, spec["glow_primary"], k)
            self._cur_glow2 = _lerp_rgb(self._cur_glow2, spec["glow_secondary"], k)
            self._cur_eye = _lerp_rgb(self._cur_eye, spec["eye_color"], k)
            self._cur_blush = _lerp_rgb(self._cur_blush, spec["blush_color"], k)
            self._cur_blush_alpha = _lerp(self._cur_blush_alpha, float(spec["blush_alpha"]), k)
            self._cur_bubble_border = _lerp_rgb(self._cur_bubble_border, spec["bubble_border"], k)

            want_bubble = bool(self._bubble_text) and (now < self._bubble_until_mono)
            target_bubble_op = 0.96 if want_bubble else 0.0
            self._bubble_opacity = _lerp(self._bubble_opacity, target_bubble_op, min(1.0, dt * (9.5 if want_bubble else 4.2)))

            want_label = bool(self.cfg.get("show_micro_label", False)) and bool(self._label_text) and (
                self._visual_state in ACTIVE_VISUAL_STATES
            )
            target_lbl_op = 0.90 if want_label else 0.0
            self._label_opacity = _lerp(self._label_opacity, target_lbl_op, min(1.0, dt * 7.5))

            if spec["eye_mode"] in ("focused", "sleepy_droop", "idle_cute", "wink") or self._micro_expr == "curious":
                if not self._blinking and now >= self._next_blink_ts:
                    self._blinking = True
                    self._blink_phase = 0.0
                    self._double_blink_pending = (random.random() < 0.28)
                if self._blinking:
                    self._blink_phase += dt / 0.145
                    if self._blink_phase >= 1.0:
                        self._blinking = False
                        self._blink_closed = 0.0
                        if self._double_blink_pending:
                            self._double_blink_pending = False
                            self._next_blink_ts = now + 0.11
                        else:
                            self._next_blink_ts = now + random.uniform(2.4, 5.2)
                    else:
                        self._blink_closed = math.sin(self._blink_phase * math.pi)
            else:
                self._blinking = False
                self._blink_closed = 0.0

            self._update_fps_mode()
            self.update()

        def paintEvent(self, event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing, True)
            spec = self._target_spec
            eff_diam = max(12.0, self._cur_diameter * self._portal_orb_scale)
            eff_alpha = self._cur_alpha * (min(1.0, self._portal_orb_scale * 1.4) if self._portal_exiting_until > 0.0 else 1.0)
            if eff_alpha > 0.05:
                painter.save()
                if self._portal_shake > 0.02:
                    sx = math.sin(self._phase * 92.0) * 4.5 * self._portal_shake
                    sy = math.cos(self._phase * 76.0) * 3.0 * self._portal_shake
                    painter.translate(sx, sy)
                paint_flow_mascot_orb(
                    painter,
                    self.width(),
                    self.height(),
                    visual_state=self._visual_state,
                    diameter=eff_diam,
                    alpha=eff_alpha,
                    core_top=self._cur_core_top,
                    core_bot=self._cur_core_bot,
                    glow_primary=self._cur_glow1,
                    glow_secondary=self._cur_glow2,
                    eye_color=self._cur_eye,
                    eye_mode=str(spec["eye_mode"]),
                    mouth_mode=str(spec["mouth_mode"]),
                    blush_color=self._cur_blush,
                    blush_alpha=self._cur_blush_alpha,
                    bubble_border=self._cur_bubble_border,
                    phase=self._phase,
                    orbit_angle=self._orbit_angle,
                    blink_closed=self._blink_closed,
                    float_amp=float(spec["float_amp"]),
                    show_ripples=bool(spec["show_ripples"]),
                    show_pout_puff=bool(spec["show_pout_puff"]),
                    show_sparkles=bool(spec["show_sparkles"]),
                    show_mute_wave=bool(spec["show_mute_wave"]),
                    show_shield_halo=bool(spec["show_shield_halo"]),
                    show_sleep_bubble=bool(spec["show_sleep_bubble"]),
                    bubble_text=self._bubble_text,
                    bubble_opacity=self._bubble_opacity,
                    label_text=self._label_text,
                    label_opacity=self._label_opacity,
                    eye_look=(self._eye_look_x, self._eye_look_y),
                    head_tilt_deg=self._head_tilt_deg,
                    squash_x=self._squash_x,
                    squash_y=self._squash_y,
                    micro_expr=self._micro_expr,
                    model_badge=self._model_badge,
                )
                painter.restore()

            # 叠加绘制硬核次元破壁特效：玻璃裂痕 + RGB 色散空间撕裂 + 3D 翻滚碎玻璃片 + 动量拉丝
            if self._portal_ring_flash > 0.02 or self._portal_particles:
                f = max(0.0, min(1.0, self._portal_ring_flash))
                if f > 0.02:
                    rx = self.width() * (0.94 if self._portal_ring_side == "right" else (0.06 if self._portal_ring_side == "left" else 0.50))
                    ry = self.height() * 0.61
                    # 1) 空间撕裂亮缝（青/品红色散 + 炽白裂芯）
                    tear_h = 68.0 * (0.35 + 0.65 * f)
                    tear_w = 10.0 * f
                    for ox, oy, col in ((-2.0, 0.0, (0, 238, 255, int(155 * f))), (2.0, 1.0, (255, 62, 146, int(115 * f))), (0.0, 0.0, (248, 253, 255, int(245 * f)))):
                        seam = QPolygonF([
                            QPointF(rx + ox, ry - tear_h + oy),
                            QPointF(rx + tear_w + ox, ry + oy),
                            QPointF(rx + ox, ry + tear_h + oy),
                            QPointF(rx - tear_w + ox, ry + oy),
                        ])
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(*col))
                        painter.drawPolygon(seam)

                    # 2) 玻璃蛛网裂痕（青/红/白三层色散折线）
                    painter.setBrush(Qt.NoBrush)
                    for branch in self._portal_cracks:
                        if len(branch) < 2:
                            continue
                        for ox, oy, col, pw in (
                            (-2.0, 1.0, (24, 232, 255, int(170 * f)), 2.2),
                            (2.0, -1.0, (255, 62, 144, int(125 * f)), 1.8),
                            (0.0, 0.0, (250, 253, 255, int(245 * f)), 1.6),
                        ):
                            painter.setPen(QPen(QColor(*col), pw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                            poly_c = QPolygonF([QPointF(p[0] + ox, p[1] + oy) for p in branch])
                            painter.drawPolyline(poly_c)

                    # 3) 定向破壁冲击弧
                    wave_r = (1.0 - f) * 108.0 + 18.0
                    painter.setPen(QPen(QColor(0, 232, 255, int(190 * f)), max(1.5, 4.0 * f)))
                    painter.drawEllipse(QPointF(rx, ry), wave_r, wave_r * 0.88)
                    painter.setPen(QPen(QColor(255, 255, 255, int(215 * f)), max(1.0, 2.2 * f)))
                    painter.drawEllipse(QPointF(rx, ry), wave_r * 0.84, wave_r * 0.74)

                # 4) 3D 翻滚锐角碎玻璃多边形 + 高速动量光尾
                for px, py, vx, vy, ang, _om, sz, asp, glint, col, life, max_life in self._portal_particles:
                    a = max(0.0, min(1.0, life / max(0.05, max_life)))
                    if a <= 0.04:
                        continue
                    spd = math.hypot(vx, vy)
                    if spd > 95.0 and a > 0.28:
                        t_len = min(34.0, spd * 0.065) * a
                        ux, uy = vx / spd, vy / spd
                        painter.setPen(QPen(QColor(col[0], col[1], col[2], int(155 * a)), 1.8, Qt.SolidLine, Qt.RoundCap))
                        painter.drawLine(QPointF(px, py), QPointF(px - ux * t_len, py - uy * t_len))

                    s_cur = sz * (0.55 + 0.45 * a)
                    ca, sa = math.cos(ang), math.sin(ang)
                    L = s_cur * asp
                    W = s_cur * (0.40 + 0.60 * abs(math.cos(ang * 1.4 + glint)))
                    local_pts = [(L, 0.0), (-L * 0.36, -W), (-L * 0.94, W * 0.16), (-L * 0.18, W * 0.84)]
                    w_pts = [QPointF(px + x * ca - y * sa, py + x * sa + y * ca) for x, y in local_pts]

                    if s_cur >= 4.5 and a > 0.35:
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(0, 224, 255, int(85 * a)))
                        painter.drawPolygon(QPolygonF([QPointF(p.x() - 1.8, p.y()) for p in w_pts]))
                        painter.setBrush(QColor(255, 64, 140, int(70 * a)))
                        painter.drawPolygon(QPolygonF([QPointF(p.x() + 1.8, p.y()) for p in w_pts]))

                    is_flash = abs(math.cos(ang * 1.7 + glint)) > 0.76
                    if is_flash:
                        fill_q = QColor(244, 251, 255, int(238 * a))
                    else:
                        fill_q = QColor(
                            int(col[0] * 0.55 + 90),
                            int(col[1] * 0.65 + 85),
                            int(col[2] * 0.75 + 64),
                            int(180 * a),
                        )
                    painter.setBrush(fill_q)
                    painter.setPen(QPen(QColor(232, 250, 255, int(248 * a)), 1.1))
                    painter.drawPolygon(QPolygonF(w_pts))
            painter.end()

        def _on_screens_changed(self, _screen=None) -> None:
            QTimer.singleShot(250, self.reposition_to_target_screen)

        def _apply_phys_anchor(self, target: Dict[str, Any]) -> Tuple[int, int]:
            dpr = float(target.get("dpr") or 1.0)
            off_r_phys = int(round(int(self.cfg.get("offset_from_right", DEFAULT_MARGIN_RIGHT)) * dpr))
            off_b_phys = int(round(int(self.cfg.get("offset_from_bottom", DEFAULT_MARGIN_BOTTOM)) * dpr))
            phys_avail = (
                int(target["phys_avail_x"]),
                int(target["phys_avail_y"]),
                int(target["phys_avail_w"]),
                int(target["phys_avail_h"]),
            )
            w_phys = int(round(self.width() * dpr))
            h_phys = int(round(self.height() * dpr))
            hwnd = int(self.winId())
            px, py = compute_anchor_position(
                phys_avail,
                w_phys,
                h_phys,
                offset_from_right=off_r_phys,
                offset_from_bottom=off_b_phys,
            )
            if os.name == "nt" and _win32_set_window_pos_phys(hwnd, px, py):
                return px, py
            avail = (target["avail_x"], target["avail_y"], target["avail_w"], target["avail_h"])
            lx, ly = compute_anchor_position(
                avail,
                self.width(),
                self.height(),
                offset_from_right=int(self.cfg.get("offset_from_right", DEFAULT_MARGIN_RIGHT)),
                offset_from_bottom=int(self.cfg.get("offset_from_bottom", DEFAULT_MARGIN_BOTTOM)),
            )
            self.move(lx, ly)
            return lx, ly

        def reposition_to_target_screen(self, *, reset_offsets: bool = False) -> bool:
            app = QGuiApplication.instance()
            if app is None:
                return False
            screens = _qt_screens_to_info(app)
            if reset_offsets:
                self.cfg["offset_from_right"] = DEFAULT_MARGIN_RIGHT
                self.cfg["offset_from_bottom"] = DEFAULT_MARGIN_BOTTOM
                self.cfg["screen_name"] = ""
                try:
                    save_mascot_config(self.cfg, self.config_path)
                except OSError:  # fallback(reason=config_save_optional)
                    pass

            target = select_target_screen_info(
                screens,
                preferred_screen_name=str(self.cfg.get("screen_name") or ""),
            )
            self._current_screen_info = target
            if target is None:
                return False

            if not self.isVisible():
                self.show()
            _apply_win32_noactivate_styles(int(self.winId()))
            px, py = self._apply_phys_anchor(target)
            QTimer.singleShot(120, lambda t=dict(target): self._settle_phys_anchor(t))
            _log_mascot(
                f"SCREEN_ANCHOR name={target['name']!r} primary={target['is_primary']} phys_pos=({px},{py}) dpr={target['dpr']}",
                self.log_path,
            )
            return True

        def _settle_phys_anchor(self, target: Dict[str, Any]) -> None:
            if not self.isVisible() or self._dragging:
                return
            hwnd = int(self.winId())
            rect = _win32_get_window_rect(hwnd)
            dpr = float(target.get("dpr") or 1.0)
            w_phys = rect[2] if rect else int(round(self.width() * dpr))
            h_phys = rect[3] if rect else int(round(self.height() * dpr))
            off_r_phys = int(round(int(self.cfg.get("offset_from_right", DEFAULT_MARGIN_RIGHT)) * dpr))
            off_b_phys = int(round(int(self.cfg.get("offset_from_bottom", DEFAULT_MARGIN_BOTTOM)) * dpr))
            phys_avail = (
                int(target["phys_avail_x"]),
                int(target["phys_avail_y"]),
                int(target["phys_avail_w"]),
                int(target["phys_avail_h"]),
            )
            px, py = compute_anchor_position(
                phys_avail,
                w_phys,
                h_phys,
                offset_from_right=off_r_phys,
                offset_from_bottom=off_b_phys,
            )
            _win32_set_window_pos_phys(hwnd, px, py)
            _apply_win32_noactivate_styles(hwnd)

        def _on_single_click_confirmed(self) -> None:
            pos = self._pending_click_pos
            self._pending_click_pos = None
            self._show_left_quick_menu(pos)

        def mouseDoubleClickEvent(self, event) -> None:
            if event.button() == Qt.LeftButton and self._is_point_on_orb(event.position().toPoint()):
                self._single_click_timer.stop()
                self._pending_click_pos = None
                self._dragging = False
                self._pinball.stop()
                self._trigger_minicpm_peek()
                event.accept()
                return
            super().mouseDoubleClickEvent(event)

        def mousePressEvent(self, event) -> None:
            local_pt = event.position().toPoint()
            if not self._is_point_on_orb(local_pt):
                event.ignore()
                return
            if event.button() == Qt.LeftButton:
                self._pinball.stop()
                self._arrive_glide_start = None
                self._arrive_glide_target = None
                self._dragging = True
                self._moved_during_press = False
                self._press_global_pos = event.globalPosition().toPoint()
                self._pinball.clear_samples()
                cur_pt = _win32_get_cursor_pos()
                wrect = _win32_get_window_rect(int(self.winId()))
                if cur_pt is not None and wrect is not None:
                    self._drag_phys_offset = (cur_pt[0] - wrect[0], cur_pt[1] - wrect[1])
                    self._last_drag_px = cur_pt[0]
                    self._pinball.record_drag_sample(time.monotonic(), wrect[0], wrect[1])
                else:
                    self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self._last_drag_screen_name = str((self._current_screen_info or {}).get("name") or "")
                self._kick_squash(1.12, 0.90)
                event.accept()
                return
            if event.button() == Qt.RightButton:
                self._single_click_timer.stop()
                self._show_right_menu(event.globalPosition().toPoint())
                event.accept()
                return
            super().mousePressEvent(event)

        def mouseMoveEvent(self, event) -> None:
            if self._dragging and (event.buttons() & Qt.LeftButton):
                delta = event.globalPosition().toPoint() - self._press_global_pos
                if (abs(delta.x()) + abs(delta.y())) >= 5:
                    if not self._moved_during_press:
                        self._moved_during_press = True
                        self._single_click_timer.stop()
                        self._set_micro_expr("grabbed", 1.5)
                        self._kick_squash(0.90, 1.14)
                if self._moved_during_press:
                    cur_pt = _win32_get_cursor_pos()
                    if cur_pt is not None and os.name == "nt":
                        new_wx = cur_pt[0] - self._drag_phys_offset[0]
                        new_wy = cur_pt[1] - self._drag_phys_offset[1]
                        app = QGuiApplication.instance()
                        screens = _qt_screens_to_info(app) if app is not None else []
                        # 拖拽时同步防止把球拖出最左/最上/最下屏边界（仅最右屏右沿留给松果破壁入口）
                        wrect_cur = _win32_get_window_rect(int(self.winId()))
                        if screens and wrect_cur is not None:
                            rightmost_d = max(screens, key=lambda s: int(s["phys_geom_x"]) + int(s["phys_geom_w"]))
                            r_edge_d = int(rightmost_d["phys_geom_x"]) + int(rightmost_d["phys_geom_w"])
                            near_portal = self._board_pet_online and cur_pt[0] >= (r_edge_d - 24) and cur_pt[1] >= (int(rightmost_d["phys_geom_y"]) + 90)
                            if not near_portal:
                                cl_x, cl_y, _ = PinballPhysics.clamp_position_to_screens(
                                    new_wx, new_wy, screens, float(wrect_cur[2]), float(wrect_cur[3])
                                )
                                new_wx, new_wy = int(round(cl_x)), int(round(cl_y))
                        _win32_set_window_pos_phys(int(self.winId()), new_wx, new_wy)
                        now_m = time.monotonic()
                        self._pinball.record_drag_sample(now_m, new_wx, new_wy)
                        if self._last_drag_px is not None:
                            dx_step = cur_pt[0] - self._last_drag_px
                            self._target_tilt_deg = max(-22.0, min(22.0, -dx_step * 0.65))
                        self._last_drag_px = cur_pt[0]
                        self._set_micro_expr("grabbed", 0.35)
                        if screens:
                            if True:
                                rightmost = max(screens, key=lambda s: int(s["phys_geom_x"]) + int(s["phys_geom_w"]))
                                right_edge = int(rightmost["phys_geom_x"]) + int(rightmost["phys_geom_w"])
                                # 1) 拖过 PC 主屏 最右边缘 -> 破壁传送进松果 CAM 实体小屏（带入屏初速度）！
                                if self._board_pet_online and cur_pt[0] >= (right_edge - 8) and cur_pt[1] >= (int(rightmost["phys_geom_y"]) + 100):
                                    y_ratio = (cur_pt[1] - int(rightmost["phys_geom_y"])) / float(max(1, int(rightmost["phys_geom_h"])))
                                    rvx, rvy = self._pinball.compute_release_velocity(now_m)
                                    is_fast = rvx > 450.0
                                    self._trigger_transfer_to_board(
                                        y_ratio,
                                        reason="pinball_fling" if is_fast else "manual_drag",
                                        board_vx=max(320.0, min(880.0, rvx * 0.35)) if is_fast else 0.0,
                                        board_vy=max(-460.0, min(460.0, rvy * 0.32)) if is_fast else 0.0,
                                    )
                                    event.accept()
                                    return
                                # 2) 拖过 副屏 ⇄ PC 主屏 屏幕接缝 -> 绚丽玻璃破壁 + 可爱破壁音效！
                                for sc in screens:
                                    if (
                                        int(sc["phys_geom_x"]) <= cur_pt[0] < int(sc["phys_geom_x"]) + int(sc["phys_geom_w"])
                                        and int(sc["phys_geom_y"]) <= cur_pt[1] < int(sc["phys_geom_y"]) + int(sc["phys_geom_h"])
                                    ):
                                        sname = str(sc.get("name") or "")
                                        if self._last_drag_screen_name and sname != self._last_drag_screen_name:
                                            dir_x = 1.0 if int(sc["phys_geom_x"]) >= 0 else -1.0
                                            self._spawn_portal_burst(side="center", direction_x=dir_x, count=30)
                                            self._play_sfx("breach_in", min_gap_s=0.14)
                                            self._kick_squash(1.24, 0.80)
                                        self._last_drag_screen_name = sname
                                        self._current_screen_info = sc
                                        break
                    else:
                        self.move(event.globalPosition().toPoint() - self._drag_offset)
                event.accept()
                return
            super().mouseMoveEvent(event)

        def mouseReleaseEvent(self, event) -> None:
            if event.button() == Qt.LeftButton and self._dragging:
                self._dragging = False
                self._last_drag_px = None
                if not self._moved_during_press:
                    # 延迟 215ms 确认单击，避免和双击触发 MiniCPM 读屏冲突
                    self._pending_click_pos = event.globalPosition().toPoint()
                    self._single_click_timer.start()
                    event.accept()
                    return

                now_m = time.monotonic()
                vx, vy = self._pinball.compute_release_velocity(now_m)
                wrect = _win32_get_window_rect(int(self.winId()))
                if wrect is not None and self._pinball.launch(
                    wrect[0],
                    wrect[1],
                    vx,
                    vy,
                    screen_name=self._last_drag_screen_name,
                ):
                    self._play_sfx("fling", min_gap_s=0.08)
                    self._set_micro_expr("flying", 0.9)
                    self._kick_squash(1.22, 0.82)
                    self._bubble_text = "哇哦——飞起来啦！！"
                    self._bubble_until_mono = now_m + 1.8
                    event.accept()
                    return

                self._target_tilt_deg = 0.0
                self._set_micro_expr("delighted", 0.65)
                self._kick_squash(1.14, 0.88)
                self._persist_current_window_anchor()
                event.accept()
                return
            super().mouseReleaseEvent(event)

        def _styled_menu(self) -> QMenu:
            menu = QMenu(self)
            menu.setStyleSheet(
                "QMenu { background-color: #0F172A; color: #F1F5F9; border: 1px solid #334155; "
                "border-radius: 10px; padding: 6px; font-family: 'Microsoft YaHei UI'; font-size: 9pt; }"
                "QMenu::item { padding: 7px 16px; border-radius: 6px; }"
                "QMenu::item:selected { background-color: #10B981; color: #052E16; font-weight: 600; }"
                "QMenu::separator { height: 1px; background: #1E293B; margin: 4px 8px; }"
            )
            return menu

        def _show_left_quick_menu(self, global_pos) -> None:
            menu = self._styled_menu()

            act_peek = QAction("看一眼我在干嘛 (双击小瑞)", menu)
            act_peek.triggered.connect(self._trigger_minicpm_peek)
            menu.addAction(act_peek)

            act_look = QAction("立刻看我一眼", menu)
            act_look.triggered.connect(
                lambda: self._fire_backend_action(
                    "POST", "/api/monitor/analyze_now", {"capture_from_board": True, "auto_act": True}
                )
            )
            menu.addAction(act_look)

            act_bm = QAction("截屏存重点 (竖拇指)", menu)
            act_bm.triggered.connect(lambda: self._fire_backend_action("POST", "/api/actions/bookmark_screen", {}))
            menu.addAction(act_bm)

            act_mute = QAction("一键静音暂停 (张手掌)", menu)
            act_mute.triggered.connect(lambda: self._fire_backend_action("POST", "/api/actions/media_toggle", {}))
            menu.addAction(act_mute)

            if self._privacy_shield_active:
                act_shield = QAction("回座解锁护屏", menu)
                act_shield.triggered.connect(lambda: self._fire_backend_action("POST", "/api/actions/return_resume", {}))
            else:
                act_shield = QAction("离座护屏 / 记断点", menu)
                act_shield.triggered.connect(lambda: self._fire_backend_action("POST", "/api/actions/away_freeze", {}))
            menu.addAction(act_shield)

            menu.addSeparator()
            act_console = QAction(f"打开完整控制台 ({self.server_url.split('//')[-1]})", menu)
            act_console.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(self.server_url)))
            menu.addAction(act_console)

            menu.exec(global_pos if global_pos is not None else QCursor.pos())

        def _show_right_menu(self, global_pos) -> None:
            menu = self._styled_menu()

            persona_menu = menu.addMenu("切换语音人设")
            persona_menu.setStyleSheet(menu.styleSheet())
            group = QActionGroup(persona_menu)
            group.setExclusive(True)
            for key, label in (("sharp", "毒舌教官"), ("gentle", "温柔学姐"), ("mentor", "沉稳导师")):
                act = QAction(label, persona_menu, checkable=True)
                act.setChecked(self._persona == key)
                act.triggered.connect(
                    lambda _checked=False, p=key: self._fire_backend_action("POST", "/api/settings", {"persona": p})
                )
                group.addAction(act)
                persona_menu.addAction(act)

            mute_txt = "恢复桌宠语音播报" if self._local_muted else "静音桌宠语音播报"
            act_local_mute = QAction(mute_txt, menu)

            def _toggle_local_mute() -> None:
                self._local_muted = not self._local_muted
                self.cfg["local_muted"] = self._local_muted
                try:
                    save_mascot_config(self.cfg, self.config_path)
                except OSError:  # fallback(reason=config_save_optional)
                    pass
                self._on_action_feedback(
                    "palm_mute" if self._local_muted else self._visual_state,
                    "桌宠语音已静音" if self._local_muted else "桌宠语音已恢复",
                )

            act_local_mute.triggered.connect(_toggle_local_mute)
            menu.addAction(act_local_mute)

            sfx_txt = "关闭破壁/弹球可爱音效" if self._sfx_enabled else "开启破壁/弹球可爱音效"
            act_sfx = QAction(sfx_txt, menu)

            def _toggle_sfx() -> None:
                self._sfx_enabled = not self._sfx_enabled
                self._sfx.enabled = self._sfx_enabled
                self.cfg["sfx_enabled"] = self._sfx_enabled
                try:
                    save_mascot_config(self.cfg, self.config_path)
                except OSError:  # fallback(reason=config_save_optional)
                    pass
                if self._sfx_enabled:
                    self._play_sfx("poke", min_gap_s=0.05)

            act_sfx.triggered.connect(_toggle_sfx)
            menu.addAction(act_sfx)

            auto_txt = "关闭自动控电脑动作" if self._auto_os_actions else "开启自动控电脑动作"
            act_auto = QAction(auto_txt, menu)
            act_auto.triggered.connect(
                lambda: self._fire_backend_action(
                    "POST", "/api/settings", {"auto_os_actions": not self._auto_os_actions}
                )
            )
            menu.addAction(act_auto)

            act_reset = QAction("重置回主屏右下角", menu)
            act_reset.triggered.connect(lambda: self.reposition_to_target_screen(reset_offsets=True))
            menu.addAction(act_reset)

            menu.addSeparator()
            act_quit = QAction("隐藏 / 退出桌面小瑞", menu)
            act_quit.triggered.connect(self.close)
            menu.addAction(act_quit)

            menu.exec(global_pos if global_pos is not None else QCursor.pos())

        def closeEvent(self, event) -> None:
            self._stop_event.set()
            super().closeEvent(event)

    return FlowSentinelMascotWidget


# ---------------------------------------------------------------------------
# Offline 8-State Vector Showcase Sheet Renderer (--render-sheet)
# ---------------------------------------------------------------------------

def render_mascot_sheet(out_path: Path) -> Path:
    """无头渲染 8 态「超萌会看主人的松果小瑞」高清深色背景展示合集图（0 眼镜框，2 行 × 4 列）。"""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QLinearGradient, QPainter, QPen

    app = QGuiApplication.instance() or QGuiApplication([])
    _ = app

    showcase_items = [
        ("focusing", "专注陪学", "专注护航中 · 心流稳定", "专注陪学", 1.2),
        ("phone_alert", "抓包刷手机（气鼓鼓）", "别刷手机了！server.py 还等着你写完呢", "抓包刷手机", 1.8),
        ("thumb_bookmark", "竖大拇指存重点", "已截屏记下重点！", "存重点书签", 2.3),
        ("palm_mute", "张手掌静音（单眼 Wink）", "已静音暂停", "已静音暂停", 2.9),
        ("away_shield", "离座防窥守屏", "主人暂离 · 护屏守卫中", "离座护屏中", 3.4),
        ("speaking", "回座欢迎 / 语音播报", "欢迎归位！护屏已撤，接着推进", "语音播报中", 4.1),
        ("drowsy", "犯困打盹（软萌泡泡）", "有点困啦，起来活动下？", "犯困提醒", 4.8),
        ("idle", "本地省电守门 (14fps)", "", "省电守门", 5.5),
    ]

    cols = 4
    rows = 2
    card_w = CANVAS_WIDTH + 24
    card_h = CANVAS_HEIGHT + 52
    gap_x = 18
    gap_y = 18
    margin_x = 28
    header_h = 68
    footer_h = 26

    total_w = margin_x * 2 + cols * card_w + (cols - 1) * gap_x
    total_h = header_h + rows * card_h + (rows - 1) * gap_y + footer_h

    img = QImage(total_w, total_h, QImage.Format_ARGB32)
    img.fill(QColor(11, 16, 28, 255))

    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)

    bg_grad = QLinearGradient(0, 0, total_w, total_h)
    bg_grad.setColorAt(0.0, QColor(11, 17, 30, 255))
    bg_grad.setColorAt(0.5, QColor(15, 22, 40, 255))
    bg_grad.setColorAt(1.0, QColor(10, 15, 28, 255))
    p.fillRect(0, 0, total_w, total_h, bg_grad)

    p.setPen(QColor(238, 246, 255))
    p.setFont(QFont("Microsoft YaHei UI", 15, QFont.Bold))
    p.drawText(
        QRectF(margin_x, 12, total_w - margin_x * 2, 28),
        Qt.AlignCenter,
        "松果心流副驾 FlowSentinel · 超萌会看主人的星眸小瑞 8 态矢量渲染实景",
    )
    p.setPen(QColor(148, 163, 184))
    p.setFont(QFont("Microsoft YaHei UI", 9, QFont.Normal))
    p.drawText(
        QRectF(margin_x, 40, total_w - margin_x * 2, 20),
        Qt.AlignCenter,
        "100% 纯 PySide6 QPainter 矢量 · 水灵双高光大萌眼 + 软萌粉腮红 + 灵动小表情嘴 + 3D 星轨 + 磨砂气泡",
    )

    for idx, (vs, title_zh, bubble, pill_label, ph) in enumerate(showcase_items):
        r_idx = idx // cols
        c_idx = idx % cols
        ox = margin_x + c_idx * (card_w + gap_x)
        oy = header_h + r_idx * (card_h + gap_y)

        spec = compute_flow_orb_visual_spec(vs)
        g1 = spec["glow_primary"]

        card_rect = QRectF(ox, oy, card_w, card_h)
        p.setPen(QPen(QColor(int(g1[0]), int(g1[1]), int(g1[2]), 76), 1.2))
        p.setBrush(QColor(17, 25, 44, 188))
        p.drawRoundedRect(card_rect, 14.0, 14.0)

        p.save()
        p.translate(ox + 12, oy + 6)
        paint_flow_mascot_orb(
            p,
            CANVAS_WIDTH,
            CANVAS_HEIGHT,
            visual_state=vs,
            diameter=float(spec["diameter"]),
            alpha=float(spec["alpha"]),
            core_top=spec["core_top"],
            core_bot=spec["core_bot"],
            glow_primary=spec["glow_primary"],
            glow_secondary=spec["glow_secondary"],
            eye_color=spec["eye_color"],
            eye_mode=str(spec["eye_mode"]),
            mouth_mode=str(spec["mouth_mode"]),
            blush_color=spec["blush_color"],
            blush_alpha=float(spec["blush_alpha"]),
            bubble_border=spec["bubble_border"],
            phase=ph,
            orbit_angle=0.72 + idx * 0.65,
            blink_closed=0.0,
            float_amp=float(spec["float_amp"]),
            show_ripples=bool(spec["show_ripples"]),
            show_pout_puff=bool(spec["show_pout_puff"]),
            show_sparkles=bool(spec["show_sparkles"]),
            show_mute_wave=bool(spec["show_mute_wave"]),
            show_shield_halo=bool(spec["show_shield_halo"]),
            show_sleep_bubble=bool(spec["show_sleep_bubble"]),
            bubble_text=bubble,
            bubble_opacity=0.96 if bubble else 0.0,
            label_text=pill_label,
            label_opacity=0.90 if vs in ACTIVE_VISUAL_STATES else 0.72,
        )
        p.restore()

        p.setPen(QColor(226, 232, 240))
        p.setFont(QFont("Microsoft YaHei UI", 10, QFont.DemiBold))
        p.drawText(QRectF(ox, oy + CANVAS_HEIGHT + 6, card_w, 20), Qt.AlignCenter, title_zh)
        p.setPen(QColor(148, 163, 184))
        p.setFont(QFont("Consolas", 8, QFont.Normal))
        p.drawText(QRectF(ox, oy + CANVAS_HEIGHT + 27, card_w, 18), Qt.AlignCenter, f"visual_state={vs}")

    p.end()
    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_p))
    return out_p


# ---------------------------------------------------------------------------
# Entrypoint & Single-Instance Lifecycle
# ---------------------------------------------------------------------------

def run_mascot_overlay(
    *,
    server_url: str = DEFAULT_SERVER_URL,
    data_dir: Path = DEFAULT_DATA_DIR,
    config_path: Optional[Path] = None,
    initial_state: Optional[str] = None,
) -> int:
    """运行单实例零焦点「超萌会看主人的松果小瑞」桌面悬浮宠。"""
    target_data_dir = Path(data_dir)
    target_data_dir.mkdir(parents=True, exist_ok=True)
    cfg_p = Path(config_path) if config_path is not None else (target_data_dir / "mascot_config.json")
    log_p = target_data_dir / "mascot_overlay.log"
    pid_p = target_data_dir / DEFAULT_PID_FILENAME

    mutex = None
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        mutex = kernel32.CreateMutexW(None, False, MASCOT_MUTEX_NAME)
        if not mutex:
            _log_mascot("FATAL CreateMutexW failed", log_p)
            return 1
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            _log_mascot("EXIT FlowSentinel mascot instance already running", log_p)
            return 0

    try:
        try:
            pid_p.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:  # fallback(reason=pid_file_write_optional)
            pass

        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtWidgets import QApplication

        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
        app = QApplication.instance() or QApplication(sys.argv[:1])
        app.setQuitOnLastWindowClosed(True)

        WidgetCls = build_flow_mascot_widget_class()
        win = WidgetCls(
            server_url=server_url,
            config_path=cfg_p,
            log_path=log_p,
            initial_state=initial_state,
        )
        _log_mascot(f"FLOW_MASCOT_READY pid={os.getpid()} server_url={server_url}", log_p)
        _ = win
        return int(app.exec())
    except KeyboardInterrupt:  # fallback(reason=graceful_ctrl_c_shutdown_for_mascot)
        return 0
    except Exception as exc:
        _log_mascot(f"FLOW_MASCOT_FATAL {type(exc).__name__}: {exc}", log_p)
        return 1
    finally:
        try:
            if pid_p.is_file() and pid_p.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_p.unlink()
        except OSError:  # fallback(reason=pid_file_cleanup_optional)
            pass
        if os.name == "nt" and mutex:
            ctypes.windll.kernel32.CloseHandle(mutex)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="FlowSentinel 超萌会看主人的星眸小瑞桌宠")
    parser.add_argument("--server-url", type=str, default=DEFAULT_SERVER_URL, help="FlowSentinel 后端地址")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="运行时配置与 PID 目录")
    parser.add_argument("--config", type=Path, default=None, help="自定义 mascot_config.json 路径")
    parser.add_argument("--state", type=str, default=None, help="初始演示视觉态 (focusing/phone_alert/...)")
    parser.add_argument("--render-sheet", type=Path, default=None, help="无头渲染 8 态矢量合集展示图并退出")
    parser.add_argument("--check-screens", action="store_true", help="输出屏幕锚定诊断 JSON 并退出")
    args = parser.parse_args(argv)

    if args.check_screens:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance() or QGuiApplication([])
        screens = _qt_screens_to_info(app)
        sel = select_target_screen_info(screens)
        print(json.dumps({"ok": True, "screens": screens, "selected": sel}, ensure_ascii=False, indent=2))
        return 0

    if args.render_sheet is not None:
        out = render_mascot_sheet(args.render_sheet)
        print(json.dumps({"ok": out.is_file(), "path": str(out)}, ensure_ascii=False))
        return 0 if out.is_file() else 1

    return run_mascot_overlay(
        server_url=args.server_url,
        data_dir=args.data_dir,
        config_path=args.config,
        initial_state=args.state,
    )


if __name__ == "__main__":
    raise SystemExit(main())
