#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
松果 CAM 实体彩屏 · 超萌无眼镜小瑞 8 态纯 PIL 矢量渲染器 (`board/pet_renderer.py`)
=============================================================================
100% 纯 Pillow (PIL) 零外部贴图、零眼镜框绘制，兼顾 MaixCAM2 实屏高速渲染（`640×480` / 任意实屏
自适应）与 PC 端离线 8 态单测自检：
  - 深空果冻球体 + 柔光星晕 + 3D 倾斜星轨环 + 顶部星光感应点；
  - 水灵灵大萌眼（一大一小双高光星点）+ 软萌珊瑚粉腮红 + 极简灵动小表情嘴；
  - 8 种一眼可辨的超萌状态：`focusing | phone_alert | thumb_bookmark | palm_mute |
    away_shield | speaking | drowsy | idle`（含单眼 Wink、星星眼、月牙眼 `^ ^`、
    气鼓鼓小生气星花、犯困软萌小泡泡、离座柔和护盾环）；
  - 顶部清爽状态栏（协同/脱机模式 + 专注计时 `MM:SS` + 触控退出按钮）与底部气泡胶囊。
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

VALID_PET_STATES: Tuple[str, ...] = (
    "focusing",
    "phone_alert",
    "thumb_bookmark",
    "palm_mute",
    "away_shield",
    "speaking",
    "drowsy",
    "idle",
)

STATE_LABELS_ZH: Dict[str, str] = {
    "focusing": "专注中",
    "phone_alert": "别玩手机啦",
    "thumb_bookmark": "已记下重点",
    "palm_mute": "已静音暂停",
    "away_shield": "主人暂离",
    "speaking": "聊天中",
    "drowsy": "有点困啦",
    "idle": "小瑞在线",
}

STATE_DEFAULT_BUBBLES: Dict[str, str] = {
    "focusing": "乖乖陪着你~",
    "phone_alert": "别刷手机啦，快回来看屏幕",
    "thumb_bookmark": "好嘞，这页重点帮你记下啦！",
    "palm_mute": "收到，已经静音暂停啦",
    "away_shield": "先帮你盖好屏幕啦",
    "speaking": "欢迎回来，接着忙吧~",
    "drowsy": "有点困啦，起来喝口水？",
    "idle": "随时戳我呀~",
}

FONT_CANDIDATES: Tuple[str, ...] = (
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
    "/maixapp/share/font/sans.ttf",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)

_FONT_CACHE: Dict[int, Any] = {}
_BG_CACHE: Dict[Tuple[int, int, str], Image.Image] = {}
_ORB_SPRITE_CACHE: Dict[Tuple[int, int, str], Tuple[Image.Image, float, float]] = {}
_CURSOR_SPRITE_CACHE: Optional[Image.Image] = None


def _get_cursor_sprite() -> Image.Image:
    """预渲染清晰锐利的 Windows 风格白色跨屏鼠标指针（黑描边 + 轻阴影，26×30 RGBA）。"""
    global _CURSOR_SPRITE_CACHE
    if _CURSOR_SPRITE_CACHE is not None:
        return _CURSOR_SPRITE_CACHE
    sp = Image.new("RGBA", (26, 30), (0, 0, 0, 0))
    dr = ImageDraw.Draw(sp, "RGBA")
    # 经典白色箭头几何点（热点在 (2, 2)）
    pts = [
        (2, 2),
        (2, 24),
        (8, 19),
        (12, 27),
        (16, 25),
        (12, 17),
        (19, 17),
    ]
    shadow = [(x + 2, y + 2) for x, y in pts]
    dr.polygon(shadow, fill=(0, 0, 0, 115))
    dr.polygon(pts, fill=(255, 255, 255, 255), outline=(14, 18, 28, 255))
    # 加粗描边防暗屏锯齿
    dr.line(pts + [pts[0]], fill=(14, 18, 28, 255), width=2)
    _CURSOR_SPRITE_CACHE = sp
    return sp


def normalize_pet_state(raw: Optional[str]) -> str:
    s = (raw or "focusing").strip().lower()
    if s in VALID_PET_STATES:
        return s
    aliases = {
        "paper_study": "focusing",
        "focus": "focusing",
        "phone": "phone_alert",
        "gesture_thumb": "thumb_bookmark",
        "thumb": "thumb_bookmark",
        "gesture_palm": "palm_mute",
        "palm": "palm_mute",
        "away": "away_shield",
        "sleepy": "drowsy",
    }
    return aliases.get(s, "focusing")


def _load_font(size: int) -> Any:
    sz = max(10, int(size))
    if sz in _FONT_CACHE:
        return _FONT_CACHE[sz]
    for path_str in FONT_CANDIDATES:
        p = Path(path_str)
        if p.is_file():
            try:
                f = ImageFont.truetype(str(p), sz)
                _FONT_CACHE[sz] = f
                return f
            except OSError:
                continue
    f = ImageFont.load_default()
    _FONT_CACHE[sz] = f
    return f


def get_board_pet_spec(visual_state: str) -> Dict[str, Any]:
    """返回板端 8 态超萌小瑞视觉规格（严格 0 眼镜框，与 PC 端萌系同源）。"""
    st = normalize_pet_state(visual_state)
    specs: Dict[str, Dict[str, Any]] = {
        "focusing": {
            "visual_state": "focusing",
            "bg_top": (10, 24, 34),
            "bg_bot": (7, 15, 26),
            "orb_outer": (16, 185, 129),
            "orb_fill": (18, 62, 68),
            "orb_rim": (110, 231, 183),
            "eye_color": (196, 255, 238),
            "eye_mode": "focused",
            "mouth_mode": "smile",
            "blush_color": (255, 130, 168),
            "blush_alpha": 148,
            "accent": (52, 211, 153),
        },
        "phone_alert": {
            "visual_state": "phone_alert",
            "bg_top": (42, 12, 24),
            "bg_bot": (22, 8, 16),
            "orb_outer": (251, 113, 133),
            "orb_fill": (96, 28, 52),
            "orb_rim": (253, 164, 175),
            "eye_color": (255, 224, 206),
            "eye_mode": "pout_stare",
            "mouth_mode": "pout_wave",
            "blush_color": (255, 96, 134),
            "blush_alpha": 205,
            "accent": (244, 63, 94),
        },
        "thumb_bookmark": {
            "visual_state": "thumb_bookmark",
            "bg_top": (16, 20, 48),
            "bg_bot": (10, 12, 30),
            "orb_outer": (129, 140, 248),
            "orb_fill": (38, 42, 104),
            "orb_rim": (125, 211, 252),
            "eye_color": (236, 246, 255),
            "eye_mode": "star",
            "mouth_mode": "cat_happy",
            "blush_color": (255, 128, 178),
            "blush_alpha": 175,
            "accent": (99, 102, 241),
        },
        "palm_mute": {
            "visual_state": "palm_mute",
            "bg_top": (34, 24, 12),
            "bg_bot": (18, 12, 8),
            "orb_outer": (245, 158, 11),
            "orb_fill": (78, 52, 24),
            "orb_rim": (253, 224, 71),
            "eye_color": (255, 244, 214),
            "eye_mode": "wink",
            "mouth_mode": "cat_happy",
            "blush_color": (255, 136, 152),
            "blush_alpha": 168,
            "accent": (251, 191, 36),
        },
        "away_shield": {
            "visual_state": "away_shield",
            "bg_top": (14, 18, 44),
            "bg_bot": (8, 11, 28),
            "orb_outer": (96, 165, 250),
            "orb_fill": (28, 38, 88),
            "orb_rim": (165, 180, 252),
            "eye_color": (214, 230, 255),
            "eye_mode": "sentry_gentle",
            "mouth_mode": "calm_smile",
            "blush_color": (244, 142, 186),
            "blush_alpha": 122,
            "accent": (129, 140, 248),
        },
        "speaking": {
            "visual_state": "speaking",
            "bg_top": (38, 18, 28),
            "bg_bot": (20, 10, 18),
            "orb_outer": (251, 146, 60),
            "orb_fill": (86, 40, 56),
            "orb_rim": (255, 172, 196),
            "eye_color": (255, 240, 222),
            "eye_mode": "happy",
            "mouth_mode": "speaking",
            "blush_color": (255, 114, 154),
            "blush_alpha": 195,
            "accent": (251, 146, 60),
        },
        "drowsy": {
            "visual_state": "drowsy",
            "bg_top": (34, 20, 14),
            "bg_bot": (18, 11, 9),
            "orb_outer": (249, 115, 22),
            "orb_fill": (74, 44, 28),
            "orb_rim": (253, 186, 116),
            "eye_color": (255, 232, 206),
            "eye_mode": "sleepy_droop",
            "mouth_mode": "sleepy_o",
            "blush_color": (255, 134, 154),
            "blush_alpha": 160,
            "accent": (249, 115, 22),
        },
        "idle": {
            "visual_state": "idle",
            "bg_top": (12, 20, 38),
            "bg_bot": (7, 12, 24),
            "orb_outer": (96, 165, 250),
            "orb_fill": (26, 46, 90),
            "orb_rim": (147, 197, 253),
            "eye_color": (196, 236, 255),
            "eye_mode": "idle_cute",
            "mouth_mode": "calm_smile",
            "blush_color": (255, 138, 174),
            "blush_alpha": 132,
            "accent": (96, 165, 250),
        },
    }
    return specs[st]


def _get_cached_bg(width: int, height: int, visual_state: str) -> Image.Image:
    key = (int(width), int(height), visual_state)
    cached = _BG_CACHE.get(key)
    if cached is not None:
        return cached.copy()

    spec = get_board_pet_spec(visual_state)
    t_rgb = spec["bg_top"]
    b_rgb = spec["bg_bot"]
    glow = spec["orb_outer"]

    bg = Image.new("RGB", (width, height), (b_rgb[0], b_rgb[1], b_rgb[2]))
    dr = ImageDraw.Draw(bg, "RGBA")
    # 垂直深空渐变（按 4px 条带加速 ARM64 渲染）
    step = 4
    for y in range(0, height, step):
        k = y / max(1.0, float(height - 1))
        col = (
            int(t_rgb[0] + (b_rgb[0] - t_rgb[0]) * k),
            int(t_rgb[1] + (b_rgb[1] - t_rgb[1]) * k),
            int(t_rgb[2] + (b_rgb[2] - t_rgb[2]) * k),
            255,
        )
        dr.rectangle([0, y, width, min(height, y + step)], fill=col)

    # 居中柔和真透明星晕（RGB 画布 + RGBA 画笔实现真正 alpha 融合）
    cx = width // 2
    cy = int(height * 0.49)
    max_r = int(min(width, height) * 0.44)
    for ring_i in range(10, 0, -1):
        rr = int(max_r * (ring_i / 10.0))
        a = int(6 + (11 - ring_i) * 5)
        dr.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=(glow[0], glow[1], glow[2], a))

    if len(_BG_CACHE) > 24:
        _BG_CACHE.clear()
    _BG_CACHE[key] = bg
    return bg.copy()


def _star_points(cx: float, cy: float, outer_r: float, inner_r: float) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    for i in range(8):
        ang = -math.pi * 0.5 + i * (math.pi * 0.25)
        rad = outer_r if i % 2 == 0 else inner_r
        pts.append((cx + math.cos(ang) * rad, cy + math.sin(ang) * rad))
    return pts


def _draw_dewy_eye_pil(
    dr: ImageDraw.ImageDraw,
    ex: float,
    ey: float,
    ew: float,
    eh: float,
    *,
    eye_rgb: Tuple[int, int, int],
    glow_rgb: Tuple[int, int, int],
) -> None:
    # 柔光晕
    gr_x = ew * 0.72
    gr_y = eh * 0.72
    dr.ellipse([ex - gr_x, ey - gr_y, ex + gr_x, ey + gr_y], fill=(glow_rgb[0], glow_rgb[1], glow_rgb[2], 70))
    # 圆润大眼主体
    rad = max(3, int(min(ew, eh) * 0.48))
    dr.rounded_rectangle(
        [ex - ew * 0.5, ey - eh * 0.5, ex + ew * 0.5, ey + eh * 0.5],
        radius=rad,
        fill=(eye_rgb[0], eye_rgb[1], eye_rgb[2], 255),
    )
    # 底部水光折射微光
    if eh > 14:
        dr.ellipse(
            [ex - ew * 0.26, ey + eh * 0.14, ex + ew * 0.26, ey + eh * 0.36],
            fill=(255, 255, 255, 92),
        )
    # 一大一小双高光星点
    if eh > 11:
        r1 = max(2.8, ew * 0.22)
        dr.ellipse(
            [ex - ew * 0.18 - r1, ey - eh * 0.20 - r1, ex - ew * 0.18 + r1, ey - eh * 0.20 + r1],
            fill=(255, 255, 255, 252),
        )
        r2 = max(1.6, ew * 0.115)
        dr.ellipse(
            [ex + ew * 0.18 - r2, ey + eh * 0.17 - r2, ex + ew * 0.18 + r2, ey + eh * 0.17 + r2],
            fill=(255, 255, 255, 232),
        )


def _draw_arc_curve(
    dr: ImageDraw.ImageDraw,
    pts: Sequence[Tuple[float, float]],
    *,
    color: Tuple[int, int, int, int],
    width: int,
) -> None:
    if len(pts) < 2:
        return
    dr.line(list(pts), fill=color, width=max(1, int(width)), joint="curve")
    r_cap = max(1.0, width * 0.45)
    for px, py in (pts[0], pts[-1]):
        dr.ellipse([px - r_cap, py - r_cap, px + r_cap, py + r_cap], fill=color)


def _quad_curve_pts(
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    steps: int = 12,
) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / float(steps)
        mt = 1.0 - t
        x = mt * mt * p0[0] + 2.0 * mt * t * p1[0] + t * t * p2[0]
        y = mt * mt * p0[1] + 2.0 * mt * t * p1[1] + t * t * p2[1]
        out.append((x, y))
    return out


def compute_board_touch_layout(width: int, height: int) -> Dict[str, Tuple[int, int, int, int]]:
    """计算实体屏顶部触控按钮热区（模式切换 + 退出按钮）。"""
    pad = max(8, width // 48)
    top_h = max(36, int(height * 0.115))
    exit_w = max(58, int(width * 0.14))
    exit_h = max(24, top_h - 10)
    mode_w = max(86, int(width * 0.24))
    return {
        "mode_btn": (pad, 5, pad + mode_w, 5 + exit_h),
        "exit_btn": (width - pad - exit_w, 5, width - pad, 5 + exit_h),
    }


def _get_cached_orb_sprite(width: int, height: int, visual_state: str) -> Tuple[Image.Image, float, float]:
    """预渲染静态果冻球体 + 3D 星轨环 + 柔光面罩 + 珊瑚粉腮红 + 顶部星光点（RGBA 透明精灵，每态仅绘一次）。"""
    st = normalize_pet_state(visual_state)
    key = (int(width), int(height), st)
    cached = _ORB_SPRITE_CACHE.get(key)
    if cached is not None:
        return cached

    spec = get_board_pet_spec(st)
    g1 = spec["orb_outer"]
    rim = spec["orb_rim"]
    fill = spec["orb_fill"]
    bc = spec["blush_color"]

    base_r = min(width, height) * (0.255 if st != "idle" else 0.215)
    sw = max(64, int(math.ceil(base_r * 3.05)))
    sh = max(64, int(math.ceil(base_r * 2.85)))
    scx = sw * 0.5
    scy = sh * 0.52

    sprite = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    dr = ImageDraw.Draw(sprite, "RGBA")

    # 3D 倾斜星轨环（后半）
    orb_rx = base_r * 1.36
    orb_ry = base_r * 0.42
    tilt = math.radians(-16.0)
    cos_t = math.cos(tilt)
    sin_t = math.sin(tilt)
    back_pts: List[Tuple[float, float]] = []
    front_pts: List[Tuple[float, float]] = []
    for deg in range(0, 361, 8):
        rad = math.radians(deg)
        ux = math.cos(rad) * orb_rx
        uy = math.sin(rad) * orb_ry
        px = scx + ux * cos_t - uy * sin_t
        py = scy + ux * sin_t + uy * cos_t
        if deg <= 180:
            front_pts.append((px, py))
        else:
            back_pts.append((px, py))
    _draw_arc_curve(dr, back_pts, color=(rim[0], rim[1], rim[2], 95), width=max(2, int(base_r * 0.032)))

    # 果冻球体主体
    rx_orb = base_r
    ry_orb = base_r
    dr.ellipse([scx - rx_orb, scy - ry_orb, scx + rx_orb, scy + ry_orb], fill=(fill[0], fill[1], fill[2], 248))
    inner_r = base_r * 0.86
    dr.ellipse(
        [scx - inner_r * 0.92, scy - inner_r * 0.96, scx + inner_r * 0.72, scy + inner_r * 0.65],
        fill=(min(255, fill[0] + 26), min(255, fill[1] + 32), min(255, fill[2] + 38), 115),
    )
    dr.ellipse(
        [scx - rx_orb, scy - ry_orb, scx + rx_orb, scy + ry_orb],
        outline=(rim[0], rim[1], rim[2], 235),
        width=max(3, int(base_r * 0.042)),
    )

    # 圆润深空可爱面罩底
    vw = rx_orb * 1.54
    vh = ry_orb * 0.98
    vr = max(12, int(vh * 0.46))
    dr.rounded_rectangle(
        [scx - vw * 0.5, scy - vh * 0.44, scx + vw * 0.5, scy + vh * 0.56],
        radius=vr,
        fill=(12, 18, 38, 228),
        outline=(g1[0], g1[1], g1[2], 110),
        width=2,
    )

    # 顶部圆润果冻反光带
    dr.ellipse(
        [scx - base_r * 0.56, scy - base_r * 0.80, scx + base_r * 0.42, scy - base_r * 0.36],
        fill=(255, 255, 255, 38),
    )
    dr.ellipse(
        [scx - base_r * 0.42, scy - base_r * 0.76, scx + base_r * 0.22, scy - base_r * 0.52],
        fill=(255, 255, 255, 42),
    )

    # 软萌粉嫩腮红
    blush_a = int(spec["blush_alpha"])
    blush_rx = base_r * 0.21
    blush_ry = base_r * 0.115
    blush_y = scy + base_r * 0.21
    for side in (-1.0, 1.0):
        bx = scx + side * base_r * 0.45
        dr.ellipse(
            [bx - blush_rx, blush_y - blush_ry, bx + blush_rx, blush_y + blush_ry],
            fill=(bc[0], bc[1], bc[2], int(blush_a * 0.42)),
        )
        dr.ellipse(
            [bx - blush_rx * 0.65, blush_y - blush_ry * 0.65, bx + blush_rx * 0.65, blush_y + blush_ry * 0.65],
            fill=(bc[0], bc[1], bc[2], int(blush_a * 0.68)),
        )

    # 3D 星轨环（前半）
    _draw_arc_curve(dr, front_pts, color=(rim[0], rim[1], rim[2], 215), width=max(3, int(base_r * 0.042)))

    # 顶部星光呆毛感应点
    top_y = scy - ry_orb - base_r * 0.12
    tr = max(4.0, base_r * 0.055)
    dr.ellipse([scx - tr * 2.2, top_y - tr * 2.2, scx + tr * 2.2, top_y + tr * 2.2], fill=(g1[0], g1[1], g1[2], 140))
    dr.ellipse([scx - tr, top_y - tr, scx + tr, top_y + tr], fill=(255, 255, 255, 248))

    if len(_ORB_SPRITE_CACHE) > 24:
        _ORB_SPRITE_CACHE.clear()
    entry = (sprite, scx, scy)
    _ORB_SPRITE_CACHE[key] = entry
    return entry


def _draw_chrome_layer(
    dr: ImageDraw.ImageDraw,
    width: int,
    height: int,
    *,
    visual_state: str,
    label: str,
    bubble_text: str,
    focus_seconds: int,
    mode: str,
    presence_active: bool = True,
    model_badge: str = "",
) -> None:
    st = normalize_pet_state(visual_state)
    spec = get_board_pet_spec(st)
    acc = spec["accent"]

    layout = compute_board_touch_layout(width, height)
    top_h = max(36, int(height * 0.115))
    dr.rectangle([0, 0, width, top_h], fill=(8, 13, 24, 185))

    f_sm = _load_font(max(12, int(height * 0.036)))
    f_md = _load_font(max(14, int(height * 0.042)))

    mx0, my0, mx1, my1 = layout["mode_btn"]
    is_standalone = str(mode).lower() == "standalone"
    if not presence_active:
        mode_txt = "小助手"
        mode_col = (129, 140, 248, 230)
    else:
        mode_txt = "脱机专注" if is_standalone else "专注中"
        mode_col = (245, 158, 11, 220) if is_standalone else (16, 185, 129, 220)
    dr.rounded_rectangle([mx0, my0, mx1, my1], radius=10, fill=(20, 32, 54, 225), outline=mode_col, width=2)
    dr.text(((mx0 + mx1) * 0.5, (my0 + my1) * 0.5), mode_txt, fill=(238, 246, 255, 250), font=f_sm, anchor="mm")

    mins = max(0, int(focus_seconds) // 60)
    secs = max(0, int(focus_seconds) % 60)
    if not presence_active:
        timer_txt = f"已专注 {mins:02d}:{secs:02d}" if focus_seconds > 0 else "小瑞在线"
        timer_col = (180, 206, 255, 245)
    else:
        timer_txt = f"专注 {mins:02d}:{secs:02d}"
        timer_col = (176, 245, 218, 250)
    dr.text((width * 0.54, top_h * 0.5), timer_txt, fill=timer_col, font=f_sm, anchor="mm")

    ex0, ey0, ex1, ey1 = layout["exit_btn"]
    dr.rounded_rectangle([ex0, ey0, ex1, ey1], radius=10, fill=(185, 38, 56, 225))
    dr.text(((ex0 + ex1) * 0.5, (ey0 + ey1) * 0.5), "退出", fill=(255, 255, 255, 252), font=f_sm, anchor="mm")

    bot_txt = (bubble_text or "").strip() or (label or "").strip() or STATE_DEFAULT_BUBBLES.get(st, STATE_LABELS_ZH[st])
    if len(bot_txt) > 22:
        bot_txt = bot_txt[:21] + "…"
    bot_h = max(44, int(height * 0.125))
    by1 = height - max(10, int(height * 0.025))
    by0 = by1 - bot_h
    bx0 = max(18, int(width * 0.06))
    bx1 = width - bx0
    dr.rounded_rectangle(
        [bx0, by0, bx1, by1],
        radius=bot_h // 2,
        fill=(12, 19, 36, 226),
        outline=(acc[0], acc[1], acc[2], 225),
        width=2,
    )
    dr.text((width * 0.5, (by0 + by1) * 0.5), bot_txt, fill=(244, 249, 255, 252), font=f_md, anchor="mm")


def _draw_pet_dynamic_onto(
    target_rgb: Image.Image,
    *,
    full_w: int,
    full_h: int,
    offset_x: int,
    offset_y: int,
    visual_state: str,
    phase: float,
    blink_closed: float,
    show_chrome: bool,
    poke_boost: float = 0.0,
    drag_offset: Tuple[float, float] = (0.0, 0.0),
    eye_look: Tuple[float, float] = (0.0, 0.0),
    is_dragging: bool = False,
    micro_expr: str = "",
    squash_xy: Tuple[float, float] = (1.0, 1.0),
) -> None:
    """在目标画布（全屏或局部脏矩形）上用缓存精灵 + 极简动态前景高速合成小瑞（支持跨屏鼠标眼神追踪、弹球形变与丰富微表情）。"""
    st = normalize_pet_state(visual_state)
    spec = get_board_pet_spec(st)
    g1 = spec["orb_outer"]
    ec = spec["eye_color"]
    mx_expr = str(micro_expr or "").strip().lower()

    base_r = min(full_w, full_h) * (0.255 if st != "idle" else 0.215)
    cx = full_w * 0.5 - offset_x
    base_cy = full_h * (0.49 if show_chrome else 0.50) - offset_y
    float_y = math.sin(phase * 1.9) * (full_h * 0.015)
    if poke_boost > 0.0:
        float_y -= math.sin(poke_boost * math.pi) * (full_h * 0.032)
    sway_x = 0.0
    if st == "drowsy":
        sway_x = math.sin(phase * 1.6) * (full_w * 0.008)
    elif st == "phone_alert":
        sway_x = math.sin(phase * 12.0) * (full_w * 0.006)
    cx_eff = cx + sway_x + float(drag_offset[0])
    cy = base_cy + float_y + float(drag_offset[1])

    dr = ImageDraw.Draw(target_rgb, "RGBA")

    # ── 1. 外圈萌系光效（位于球体背后）──
    if st == "phone_alert":
        for idx in range(2):
            wp = (phase * 1.3 + idx * 0.5) % 1.0
            rr = base_r * 1.04 + wp * (base_r * 0.28)
            a_ring = int((1.0 - wp) * 190)
            dr.ellipse([cx_eff - rr, cy - rr, cx_eff + rr, cy + rr], outline=(g1[0], g1[1], g1[2], a_ring), width=3)
    elif st == "speaking":
        for idx in range(2):
            wp = (phase * 1.1 + idx * 0.5) % 1.0
            rr = base_r * 1.04 + wp * (base_r * 0.26)
            a_ring = int((1.0 - wp) * 175)
            dr.ellipse([cx_eff - rr, cy - rr, cx_eff + rr, cy + rr], outline=(g1[0], g1[1], g1[2], a_ring), width=3)
    elif st == "away_shield":
        rr = base_r * 1.16
        dr.ellipse([cx_eff - rr, cy - rr, cx_eff + rr, cy + rr], outline=(147, 197, 253, 120), width=5)
        dr.ellipse([cx_eff - rr - 4, cy - rr - 4, cx_eff + rr + 4, cy + rr + 4], outline=(165, 180, 252, 180), width=2)
    elif st == "palm_mute":
        for idx in range(2):
            rr = base_r * (1.10 + idx * 0.09)
            dr.ellipse([cx_eff - rr, cy - rr, cx_eff + rr, cy + rr], outline=(251, 191, 36, 130 - idx * 45), width=2)
    elif st == "thumb_bookmark":
        for dx_k, dy_k, sr_k in ((-1.30, -0.56, 0.14), (1.32, -0.45, 0.12), (-1.20, 0.54, 0.10), (1.22, 0.56, 0.12)):
            sr = base_r * sr_k * (0.82 + 0.25 * abs(math.sin(phase * 3.0 + dx_k)))
            dr.polygon(_star_points(cx_eff + base_r * dx_k, cy + base_r * dy_k, sr, sr * 0.32), fill=(214, 240, 255, 235))

    # ── 2. 一键贴入预渲染高精果冻球体精灵（遇撞墙/高速弹球支持轻量 Q 弹缩放）──
    sprite, scx, scy = _get_cached_orb_sprite(full_w, full_h, st)
    sx_q = max(0.72, min(1.30, float(squash_xy[0])))
    sy_q = max(0.72, min(1.30, float(squash_xy[1])))
    if abs(sx_q - 1.0) > 0.03 or abs(sy_q - 1.0) > 0.03:
        nw = max(32, int(round(sprite.width * sx_q)))
        nh = max(32, int(round(sprite.height * sy_q)))
        sp_use = sprite.resize((nw, nh), Image.Resampling.BILINEAR)
        paste_x = int(round(cx_eff - scx * sx_q))
        paste_y = int(round(cy - scy * sy_q))
        target_rgb.paste(sp_use, (paste_x, paste_y), sp_use)
    else:
        paste_x = int(round(cx_eff - scx))
        paste_y = int(round(cy - scy))
        target_rgb.paste(sprite, (paste_x, paste_y), sprite)

    # ── 3. 超萌大眼睛（支持 8 态 + 蚊香晕眩/飞行 `>_<`/撞墙/惊讶/好奇/开心 6 种自然微表情 + 鼠标眼神追踪）──
    if mx_expr == "dizzy":
        eye_mode = "dizzy_spiral"
    elif mx_expr in ("flying", "bonk"):
        eye_mode = "chevron_joy"
    elif mx_expr == "grabbed":
        eye_mode = "wide_surprise"
    elif mx_expr == "curious":
        eye_mode = "curious_scan"
    elif mx_expr == "delighted" or poke_boost > 0.05 or is_dragging:
        eye_mode = "happy"
    else:
        eye_mode = str(spec["eye_mode"])
    eye_sep = base_r * 0.365 * sx_q
    look_x = max(-10.0, min(10.0, float(eye_look[0])))
    look_y = max(-7.0, min(7.0, float(eye_look[1])))
    eye_cy = cy - base_r * 0.01 + look_y
    stroke_eye = max(4, int(base_r * 0.088))

    for side in (-1.0, 1.0):
        ex = cx_eff + side * eye_sep + look_x
        ey = eye_cy

        if eye_mode == "dizzy_spiral":
            r_sp = base_r * 0.22
            pts_sp: List[Tuple[float, float]] = []
            rot_off = phase * 9.0 * side
            for si in range(22):
                u = si / 21.0
                ang = rot_off + u * 2.5 * math.tau
                pts_sp.append((ex + math.cos(ang) * r_sp * u, ey + math.sin(ang) * r_sp * u))
            _draw_arc_curve(dr, pts_sp, color=(ec[0], ec[1], ec[2], 252), width=max(3, int(base_r * 0.052)))

        elif eye_mode == "chevron_joy":
            cw = base_r * 0.24
            ch = base_r * 0.22
            if side < 0:
                pts_c = [(ex - cw * 0.55, ey - ch * 0.55), (ex + cw * 0.45, ey), (ex - cw * 0.55, ey + ch * 0.55)]
            else:
                pts_c = [(ex + cw * 0.55, ey - ch * 0.55), (ex - cw * 0.45, ey), (ex + cw * 0.55, ey + ch * 0.55)]
            _draw_arc_curve(dr, pts_c, color=(g1[0], g1[1], g1[2], 125), width=stroke_eye + 3)
            _draw_arc_curve(dr, pts_c, color=(ec[0], ec[1], ec[2], 255), width=stroke_eye)

        elif eye_mode == "wide_surprise":
            _draw_dewy_eye_pil(dr, ex, ey, base_r * 0.35, base_r * 0.44, eye_rgb=ec, glow_rgb=g1)

        elif eye_mode == "curious_scan":
            ew = base_r * (0.34 if side < 0 else 0.28)
            eh = max(5.0, base_r * (0.42 if side < 0 else 0.31) * (1.0 - 0.78 * blink_closed))
            _draw_dewy_eye_pil(dr, ex, ey, ew, eh, eye_rgb=ec, glow_rgb=g1)

        elif eye_mode == "happy":
            aw = base_r * 0.36
            ah = base_r * 0.25
            pts = _quad_curve_pts((ex - aw * 0.5, ey + ah * 0.24), (ex, ey - ah * 0.78), (ex + aw * 0.5, ey + ah * 0.24), steps=8)
            _draw_arc_curve(dr, pts, color=(g1[0], g1[1], g1[2], 125), width=stroke_eye + 4)
            _draw_arc_curve(dr, pts, color=(ec[0], ec[1], ec[2], 255), width=stroke_eye)

        elif eye_mode == "star":
            sr = base_r * 0.26 * (0.94 + 0.08 * math.sin(phase * 5.5))
            dr.ellipse([ex - sr * 1.2, ey - sr * 1.2, ex + sr * 1.2, ey + sr * 1.2], fill=(129, 140, 248, 95))
            dr.polygon(_star_points(ex, ey, sr, sr * 0.35), fill=(ec[0], ec[1], ec[2], 255))
            cr = sr * 0.25
            dr.ellipse([ex - cr, ey - cr, ex + cr, ey + cr], fill=(255, 255, 255, 252))

        elif eye_mode == "pout_stare":
            ew = base_r * 0.31
            eh = base_r * 0.36
            _draw_dewy_eye_pil(dr, ex, ey, ew, eh, eye_rgb=ec, glow_rgb=g1)
            y_out = ey - eh * 0.52
            y_in = ey - eh * 0.10
            if side < 0:
                poly = [(ex - ew * 0.62, y_out - 6), (ex + ew * 0.62, y_out - 6), (ex + ew * 0.62, y_in), (ex - ew * 0.62, y_out)]
                brow = [(ex - ew * 0.42, y_out - 3), (ex + ew * 0.44, y_in - 3)]
            else:
                poly = [(ex - ew * 0.62, y_out - 6), (ex + ew * 0.62, y_out - 6), (ex + ew * 0.62, y_out), (ex - ew * 0.62, y_in)]
                brow = [(ex - ew * 0.44, y_in - 3), (ex + ew * 0.42, y_out - 3)]
            dr.polygon(poly, fill=(12, 18, 38, 250))
            _draw_arc_curve(dr, brow, color=(255, 168, 182, 245), width=max(3, int(base_r * 0.05)))

        elif eye_mode == "wink":
            if side < 0:
                ew = base_r * 0.31
                eh = max(4.0, base_r * 0.38 * (1.0 - 0.85 * blink_closed))
                _draw_dewy_eye_pil(dr, ex, ey, ew, eh, eye_rgb=ec, glow_rgb=g1)
            else:
                aw = base_r * 0.35
                ah = base_r * 0.23
                pts = _quad_curve_pts((ex - aw * 0.48, ey + ah * 0.22), (ex, ey - ah * 0.72), (ex + aw * 0.48, ey + ah * 0.22), steps=8)
                _draw_arc_curve(dr, pts, color=(g1[0], g1[1], g1[2], 125), width=stroke_eye + 3)
                _draw_arc_curve(dr, pts, color=(ec[0], ec[1], ec[2], 255), width=stroke_eye)

        elif eye_mode == "sentry_gentle":
            aw = base_r * 0.32
            ah = base_r * 0.16
            pts = _quad_curve_pts((ex - aw * 0.5, ey - ah * 0.10), (ex, ey + ah * 0.92), (ex + aw * 0.5, ey - ah * 0.10), steps=8)
            _draw_arc_curve(dr, pts, color=(g1[0], g1[1], g1[2], 115), width=stroke_eye + 3)
            _draw_arc_curve(dr, pts, color=(ec[0], ec[1], ec[2], 255), width=stroke_eye)

        elif eye_mode == "sleepy_droop":
            if not show_chrome:
                aw = base_r * 0.34
                ah = base_r * 0.17
                pts = _quad_curve_pts((ex - aw * 0.5, ey - ah * 0.08), (ex, ey + ah * 0.92), (ex + aw * 0.5, ey - ah * 0.08), steps=8)
                _draw_arc_curve(dr, pts, color=(g1[0], g1[1], g1[2], 125), width=stroke_eye + 3)
                _draw_arc_curve(dr, pts, color=(ec[0], ec[1], ec[2], 255), width=stroke_eye)
            else:
                ew = base_r * 0.29
                eh = max(4.0, base_r * 0.26 * (1.0 - 0.72 * blink_closed))
                _draw_dewy_eye_pil(dr, ex, ey + base_r * 0.03, ew, eh, eye_rgb=ec, glow_rgb=g1)
                if side < 0:
                    lid = [(ex - ew * 0.52, ey - eh * 0.12), (ex + ew * 0.46, ey - eh * 0.42)]
                else:
                    lid = [(ex - ew * 0.46, ey - eh * 0.42), (ex + ew * 0.52, ey - eh * 0.12)]
                _draw_arc_curve(dr, lid, color=(253, 186, 116, 235), width=max(3, int(base_r * 0.048)))

        else:
            ew = base_r * 0.31
            eh = max(4.0, base_r * (0.40 if eye_mode == "focused" else 0.34) * (1.0 - 0.88 * blink_closed))
            _draw_dewy_eye_pil(dr, ex, ey, ew, eh, eye_rgb=ec, glow_rgb=g1)

    # ── 4. 极简灵动小表情嘴 ──
    if mx_expr == "dizzy":
        mouth_mode = "pout_wave"
    elif mx_expr == "flying":
        mouth_mode = "speaking"
    elif mx_expr == "grabbed":
        mouth_mode = "sleepy_o"
    elif mx_expr in ("delighted", "curious") or poke_boost > 0.05 or is_dragging:
        mouth_mode = "cat_happy"
    else:
        mouth_mode = str(spec["mouth_mode"])
    my = cy + base_r * 0.18
    mw_stroke = max(2, int(base_r * 0.038))
    m_col = (ec[0], ec[1], ec[2], 235)
    if mouth_mode in ("smile", "calm_smile"):
        mw = base_r * (0.21 if mouth_mode == "smile" else 0.16)
        mh = base_r * (0.11 if mouth_mode == "smile" else 0.075)
        pts = _quad_curve_pts((cx_eff - mw * 0.5, my - mh * 0.15), (cx_eff, my + mh), (cx_eff + mw * 0.5, my - mh * 0.15), steps=8)
        _draw_arc_curve(dr, pts, color=m_col, width=mw_stroke)
    elif mouth_mode == "cat_happy":
        mw = base_r * 0.25
        mh = base_r * 0.11
        p_l = _quad_curve_pts((cx_eff - mw * 0.5, my - mh * 0.1), (cx_eff - mw * 0.25, my + mh), (cx_eff, my + mh * 0.05), steps=6)
        p_r = _quad_curve_pts((cx_eff, my + mh * 0.05), (cx_eff + mw * 0.25, my + mh), (cx_eff + mw * 0.5, my - mh * 0.1), steps=6)
        _draw_arc_curve(dr, p_l + p_r[1:], color=m_col, width=mw_stroke)
    elif mouth_mode == "pout_wave":
        mw = base_r * 0.24
        mh = base_r * 0.09
        p_l = _quad_curve_pts((cx_eff - mw * 0.5, my + mh * 0.45), (cx_eff - mw * 0.24, my - mh * 0.8), (cx_eff, my + mh * 0.25), steps=6)
        p_r = _quad_curve_pts((cx_eff, my + mh * 0.25), (cx_eff + mw * 0.24, my - mh * 0.8), (cx_eff + mw * 0.5, my + mh * 0.45), steps=6)
        _draw_arc_curve(dr, p_l + p_r[1:], color=m_col, width=mw_stroke)
    elif mouth_mode == "speaking":
        mw = base_r * 0.22
        mh = base_r * (0.11 + 0.06 * abs(math.sin(phase * 8.0)))
        dr.pieslice([cx_eff - mw * 0.5, my - mh * 0.7, cx_eff + mw * 0.5, my + mh * 1.1], 0, 180, fill=(255, 148, 178, 195), outline=m_col, width=mw_stroke)
    elif mouth_mode == "sleepy_o":
        mr = max(4.0, base_r * 0.075)
        dr.ellipse([cx_eff - mr, my - mr * 0.5, cx_eff + mr, my + mr * 1.6], fill=(255, 168, 180, 130), outline=m_col, width=mw_stroke)

    # ── 5. 轨道亮星（30fps 丝滑滑行）──
    orb_rx = base_r * 1.36
    orb_ry = base_r * 0.42
    tilt = math.radians(-16.0)
    sat_ang = (phase * 1.1 + 0.7) % (2.0 * math.pi)
    if sat_ang <= math.pi:
        ux = math.cos(sat_ang) * orb_rx
        uy = math.sin(sat_ang) * orb_ry
        sx = cx_eff + ux * math.cos(tilt) - uy * math.sin(tilt)
        sy = cy + ux * math.sin(tilt) + uy * math.cos(tilt)
        sr = max(4.0, base_r * 0.062)
        dr.ellipse([sx - sr * 2.1, sy - sr * 2.1, sx + sr * 2.1, sy + sr * 2.1], fill=(g1[0], g1[1], g1[2], 145))
        dr.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(255, 255, 255, 250))

    # ── 6. 状态专属萌系小挂件 ──
    if mx_expr == "dizzy":
        for i in range(3):
            ang = phase * 5.2 + i * (math.tau / 3.0)
            sx_s = cx_eff + math.cos(ang) * (base_r * 0.85)
            sy_s = cy - base_r * 0.90 + math.sin(ang) * (base_r * 0.20)
            dr.polygon(_star_points(sx_s, sy_s, base_r * 0.10, base_r * 0.036), fill=(253, 224, 71, 245))
    elif st == "phone_alert":
        px = cx_eff + base_r * 0.88
        py = cy - base_r * 0.78
        sz = base_r * 0.18
        for a_deg in (0, 90, 180, 270):
            rad = math.radians(a_deg + 14)
            c, s = math.cos(rad), math.sin(rad)
            p0 = (px + (sz * 0.25) * c - (-sz * 0.85) * s, py + (sz * 0.25) * s + (-sz * 0.85) * c)
            p1 = (px + (sz * 0.25) * c - (-sz * 0.25) * s, py + (sz * 0.25) * s + (-sz * 0.25) * c)
            p2 = (px + (sz * 0.85) * c - (-sz * 0.25) * s, py + (sz * 0.85) * s + (-sz * 0.25) * c)
            _draw_arc_curve(dr, _quad_curve_pts(p0, p1, p2, steps=5), color=(255, 132, 152, 242), width=max(2, int(sz * 0.22)))
    elif st == "drowsy":
        br = base_r * 0.18 * (0.86 + 0.20 * (0.5 + 0.5 * math.sin(phase * 1.9)))
        bx = cx_eff + base_r * 0.25
        by = cy + base_r * 0.30
        dr.ellipse([bx - br, by - br, bx + br, by + br], fill=(210, 236, 255, 125), outline=(255, 244, 232, 225), width=2)
        dr.ellipse([bx - br * 0.45, by - br * 0.45, bx - br * 0.10, by - br * 0.10], fill=(255, 255, 255, 235))
        zz_lift = math.sin(phase * 1.4) * (base_r * 0.06)
        dr.text((cx_eff + base_r * 0.85, cy - base_r * 0.72 + zz_lift), "zZ", fill=(253, 186, 116, 235), font=_load_font(max(14, int(base_r * 0.20))))


def _draw_empty_nest_radar(
    target_rgb: Image.Image,
    *,
    full_w: int,
    full_h: int,
    offset_x: int,
    offset_y: int,
    visual_state: str,
    phase: float,
    presence_active: bool,
) -> None:
    """当唯一小瑞位于电脑主屏/副屏时，松果实体屏呈现极简星轨光巢 + 物理眼雷达扫描态（零分身）。"""
    st = normalize_pet_state(visual_state)
    spec = get_board_pet_spec(st)
    g1 = spec["orb_outer"]
    rim = spec["orb_rim"]
    dr = ImageDraw.Draw(target_rgb, "RGBA")

    cx = full_w * 0.5 - offset_x
    cy = full_h * 0.49 - offset_y
    r_base = min(full_w, full_h) * 0.215

    # 外圈扩散物理眼雷达脉冲环
    for idx in range(2):
        wp = (phase * (0.75 if presence_active else 0.35) + idx * 0.5) % 1.0
        rr = r_base * 0.70 + wp * (r_base * 0.72)
        a_ring = int((1.0 - wp) * (155 if presence_active else 85))
        dr.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=(g1[0], g1[1], g1[2], a_ring), width=3)

    # 柔光虚线空巢核心（一眼识别「小瑞此刻在主屏，拖过来即可入驻」）
    dr.ellipse(
        [cx - r_base, cy - r_base, cx + r_base, cy + r_base],
        fill=(14, 24, 42, 165),
        outline=(rim[0], rim[1], rim[2], 140),
        width=2,
    )
    # 旋转扫描光弧
    ang_deg = (phase * (110.0 if presence_active else 45.0)) % 360.0
    dr.arc(
        [cx - r_base * 0.74, cy - r_base * 0.74, cx + r_base * 0.74, cy + r_base * 0.74],
        start=ang_deg,
        end=ang_deg + 75.0,
        fill=(g1[0], g1[1], g1[2], 230),
        width=4,
    )
    # 中心物理眼呼吸微光点 + 左边缘入口箭头提示
    dot_r = 7.0 + 2.5 * math.sin(phase * 3.0)
    dr.ellipse([cx - dot_r * 2.2, cy - dot_r * 2.2, cx + dot_r * 2.2, cy + dot_r * 2.2], fill=(g1[0], g1[1], g1[2], 70))
    dr.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=(226, 246, 255, 235))

    f_md = _load_font(max(15, int(full_h * 0.040)))
    f_sm = _load_font(max(12, int(full_h * 0.030)))
    title = "专注计时中" if presence_active else "小瑞在电脑屏幕上"
    sub = "小瑞已去主屏陪你" if presence_active else "拖过来一起玩 · 戳屏看一眼桌面"
    dr.text((cx, cy + r_base * 0.38), title, fill=(224, 244, 255, 235), font=f_md, anchor="mm")
    dr.text((cx, cy + r_base * 0.66), sub, fill=(158, 198, 224, 200), font=f_sm, anchor="mm")


def _draw_portal_fx_onto(
    target_rgb: Image.Image,
    *,
    offset_x: int,
    offset_y: int,
    particles: Sequence[Any],
    portal_flash: float,
    portal_y: float,
    accent: Tuple[int, int, int],
    cracks: Sequence[Sequence[Tuple[float, float]]] = (),
) -> None:
    """绘制硬核次元破壁特效：玻璃蛛网裂痕 + RGB 色散撕裂光缝 + 3D 翻滚锐角碎玻璃片 + 动量拖尾。"""
    dr = ImageDraw.Draw(target_rgb, "RGBA")
    py = portal_y - offset_y

    # 1. 屏幕左边框高能次元裂口 + 定向冲击波弧（带 RGB 色散）
    if portal_flash > 0.02:
        f = max(0.0, min(1.0, float(portal_flash)))
        tear_h = 118.0 * (0.35 + 0.65 * f)
        tear_w = 16.0 * f
        # 青/洋红色散错位撕裂缝
        dr.polygon(
            [(-offset_x, py - tear_h), (tear_w + 4 - offset_x, py - tear_h * 0.25), (tear_w + 8 - offset_x, py), (tear_w + 4 - offset_x, py + tear_h * 0.25), (-offset_x, py + tear_h)],
            fill=(0, 238, 255, int(145 * f)),
        )
        dr.polygon(
            [(-offset_x, py - tear_h * 0.92), (tear_w + 1 - offset_x, py - tear_h * 0.2), (tear_w + 5 - offset_x, py + 2), (tear_w + 1 - offset_x, py + tear_h * 0.2), (-offset_x, py + tear_h * 0.92)],
            fill=(255, 56, 138, int(105 * f)),
        )
        # 炽白核心裂口
        dr.polygon(
            [(-offset_x, py - tear_h * 0.78), (tear_w * 0.65 - offset_x, py - tear_h * 0.16), (tear_w * 0.9 - offset_x, py), (tear_w * 0.65 - offset_x, py + tear_h * 0.16), (-offset_x, py + tear_h * 0.78)],
            fill=(248, 253, 255, int(245 * f)),
        )

        # 定向破壁冲击波弧（仅向屏内炸开，非塑料全圆）
        wave_r = (1.0 - f) * 195.0 + 26.0
        bx0 = -wave_r - offset_x
        by0 = py - wave_r * 0.85
        bx1 = wave_r - offset_x
        by1 = py + wave_r * 0.85
        dr.arc([bx0 - 2, by0, bx1 - 2, by1], start=-68, end=68, fill=(0, 232, 255, int(195 * f)), width=max(2, int(5 * f)))
        dr.arc([bx0 + 2, by0, bx1 + 2, by1], start=-62, end=62, fill=(255, 72, 146, int(135 * f)), width=max(1, int(3 * f)))
        dr.arc([bx0, by0, bx1, by1], start=-54, end=54, fill=(255, 255, 255, int(235 * f)), width=max(1, int(3 * f)))

        # 2. 蛛网状玻璃裂痕（随 f 自愈收缩）
        for branch in cracks:
            if len(branch) < 2:
                continue
            pts_c = [(p[0] - offset_x, p[1] - offset_y) for p in branch]
            # 色散青/红副裂纹
            pts_cy = [(x - 2.0, y + 1.0) for x, y in pts_c]
            pts_mg = [(x + 2.0, y - 1.0) for x, y in pts_c]
            dr.line(pts_cy, fill=(36, 230, 255, int(165 * f)), width=2)
            dr.line(pts_mg, fill=(255, 64, 142, int(120 * f)), width=2)
            dr.line(pts_c, fill=(246, 252, 255, int(245 * f)), width=2)

    # 3. 3D 翻滚锐角碎玻璃多边形 + 高速动量拉丝尾
    for item in particles:
        if len(item) >= 9:
            px, py_p, vx, vy, ang, sz, asp, glint, col, alpha = item[0], item[1], item[2], item[3], item[4], item[5], item[6], item[7], item[8], item[9]
        else:
            # 向后兼容旧 5 元组格式
            px, py_p, sz, col, alpha = item[0], item[1], item[2], item[3], item[4]
            vx, vy, ang, asp, glint = 180.0, 0.0, 0.4, 2.0, 0.6
        if alpha <= 0.04:
            continue
        lx = px - offset_x
        ly = py_p - offset_y

        # 高速动量光丝拖尾（碎片刚炸裂时力量感拉满）
        spd = math.hypot(vx, vy)
        if spd > 120.0 and alpha > 0.30:
            t_len = min(46.0, spd * 0.065) * alpha
            ux, uy = vx / spd, vy / spd
            dr.line(
                [(lx, ly), (lx - ux * t_len, ly - uy * t_len)],
                fill=(col[0], col[1], col[2], int(150 * alpha)),
                width=2,
            )

        # 锐角不规则玻璃碎块（三角形/菱形尖刺随角速度自旋翻滚）
        ca, sa = math.cos(ang), math.sin(ang)
        L = sz * asp
        W = sz * (0.42 + 0.58 * abs(math.cos(ang * 1.4 + glint)))
        local_poly = [
            (L, 0.0),
            (-L * 0.35, -W),
            (-L * 0.92, W * 0.18),
            (-L * 0.18, W * 0.82),
        ]
        world_poly = [(lx + x * ca - y * sa, ly + x * sa + y * ca) for x, y in local_poly]

        # 镜面反光翻面高光：翻到正面闪锐白，侧面呈冷透玻璃青/晶蓝 + RGB 边缘色散
        is_flash = abs(math.cos(ang * 1.7 + glint)) > 0.76
        if is_flash:
            fill_c = (242, 250, 255, int(235 * alpha))
            edge_c = (255, 255, 255, int(255 * alpha))
        else:
            fill_c = (
                int(col[0] * 0.55 + 90),
                int(col[1] * 0.65 + 85),
                int(col[2] * 0.75 + 64),
                int(178 * alpha),
            )
            edge_c = (225, 248, 255, int(245 * alpha))

        # 大碎片附加 2px 青/红液晶色散残影
        if sz >= 5.5 and alpha > 0.35:
            cy_poly = [(x - 2.0, y) for x, y in world_poly]
            mg_poly = [(x + 2.0, y) for x, y in world_poly]
            dr.polygon(cy_poly, fill=(0, 224, 255, int(85 * alpha)))
            dr.polygon(mg_poly, fill=(255, 64, 140, int(70 * alpha)))

        dr.polygon(world_poly, fill=fill_c, outline=edge_c)


def render_board_pet_frame(
    width: int = 640,
    height: int = 480,
    *,
    visual_state: str = "focusing",
    label: str = "",
    bubble_text: str = "",
    focus_seconds: int = 0,
    mode: str = "pc_sync",
    phase: float = 0.0,
    blink_closed: float = 0.0,
    show_chrome: bool = True,
    poke_boost: float = 0.0,
    presence_active: bool = True,
) -> Image.Image:
    """渲染单帧松果实体屏「超萌星眸小瑞」（返回 RGB PIL.Image，使用精灵缓存高速绘制）。"""
    st = normalize_pet_state(visual_state)
    canvas = _get_cached_bg(width, height, st)
    _draw_pet_dynamic_onto(
        canvas,
        full_w=width,
        full_h=height,
        offset_x=0,
        offset_y=0,
        visual_state=st,
        phase=phase,
        blink_closed=blink_closed,
        show_chrome=show_chrome,
        poke_boost=poke_boost,
    )
    if show_chrome:
        dr = ImageDraw.Draw(canvas, "RGBA")
        _draw_chrome_layer(
            dr,
            width,
            height,
            visual_state=st,
            label=label,
            bubble_text=bubble_text,
            focus_seconds=focus_seconds,
            mode=mode,
            presence_active=presence_active,
        )
    return canvas if canvas.mode == "RGB" else canvas.convert("RGB")


class BoardFastCompositor:
    """松果实屏 30 FPS 局部脏矩形高速合成器（静止背景/顶栏/气泡每秒仅刷 1 次，动画区 ~5ms/帧）。"""

    def __init__(self, width: int = 640, height: int = 480) -> None:
        self.width = int(width)
        self.height = int(height)
        self._static_key: Optional[Tuple[Any, ...]] = None
        self._base_pil: Optional[Image.Image] = None
        self._base_maix: Optional[Any] = None
        self._bg_patch_key: Optional[Tuple[str, bool]] = None
        self._bg_patch_pil: Optional[Image.Image] = None
        self._roi: Tuple[int, int, int, int] = (0, 0, self.width, self.height)

    def _compute_roi(self, show_chrome: bool) -> Tuple[int, int, int, int]:
        w, h = self.width, self.height
        top_h = max(36, int(h * 0.115)) if show_chrome else 0
        bot_h = (max(44, int(h * 0.125)) + max(10, int(h * 0.025))) if show_chrome else 0
        y0 = max(0, top_h + 2) if show_chrome else max(0, int(h * 0.06))
        y1 = min(h, h - bot_h - 2) if show_chrome else min(h, int(h * 0.94))
        # 全宽中区以支持把小瑞拖到左右玩耍（640×344 仅增 1.5ms，仍稳 28~30 FPS）
        x0 = 0
        y0 = y0 & ~1
        rw = w & ~1
        rh = max(32, (y1 - y0) & ~1)
        return (x0, y0, rw, rh)

    def _ensure_static_layers(
        self,
        *,
        st: str,
        show_chrome: bool,
        mode: str,
        focus_seconds: int,
        label: str,
        bubble_text: str,
        presence_active: bool,
        model_badge: str,
        maix_image_mod: Optional[Any],
    ) -> None:
        sec_int = max(0, int(focus_seconds))
        key = (
            st,
            bool(show_chrome),
            str(mode),
            bool(presence_active),
            sec_int if show_chrome else 0,
            label if show_chrome else "",
            bubble_text if show_chrome else "",
            model_badge if show_chrome else "",
        )
        roi = self._compute_roi(bool(show_chrome))
        self._roi = roi

        bg_key = (st, bool(show_chrome))
        if self._bg_patch_key != bg_key or self._bg_patch_pil is None:
            bg_full = _get_cached_bg(self.width, self.height, st)
            x0, y0, rw, rh = roi
            self._bg_patch_pil = bg_full.crop((x0, y0, x0 + rw, y0 + rh))
            self._bg_patch_key = bg_key

        if self._static_key == key and self._base_pil is not None:
            if maix_image_mod is None or self._base_maix is not None:
                return

        base = _get_cached_bg(self.width, self.height, st)
        if show_chrome:
            dr = ImageDraw.Draw(base, "RGBA")
            _draw_chrome_layer(
                dr,
                self.width,
                self.height,
                visual_state=st,
                label=label,
                bubble_text=bubble_text,
                focus_seconds=sec_int,
                mode=mode,
                presence_active=presence_active,
                model_badge=model_badge,
            )
        self._base_pil = base
        if maix_image_mod is not None:
            self._base_maix = maix_image_mod.from_bytes(
                self.width,
                self.height,
                maix_image_mod.Format.FMT_RGB888,
                base.tobytes(),
            )
        else:
            self._base_maix = None
        self._static_key = key

    def render_maix_frame(
        self,
        maix_image_mod: Any,
        *,
        visual_state: str = "focusing",
        label: str = "",
        bubble_text: str = "",
        focus_seconds: int = 0,
        mode: str = "pc_sync",
        phase: float = 0.0,
        blink_closed: float = 0.0,
        show_chrome: bool = True,
        poke_boost: float = 0.0,
        presence_active: bool = True,
        cursor_xy: Optional[Tuple[int, int]] = None,
        drag_offset: Tuple[float, float] = (0.0, 0.0),
        eye_look: Tuple[float, float] = (0.0, 0.0),
        is_dragging: bool = False,
        pet_present: bool = True,
        particles: Sequence[Any] = (),
        portal_flash: float = 0.0,
        portal_y: float = 240.0,
        cracks: Sequence[Sequence[Tuple[float, float]]] = (),
        micro_expr: str = "",
        squash_xy: Tuple[float, float] = (1.0, 1.0),
        model_badge: str = "",
    ) -> Any:
        st = normalize_pet_state(visual_state)
        self._ensure_static_layers(
            st=st,
            show_chrome=show_chrome,
            mode=mode,
            focus_seconds=focus_seconds,
            label=label,
            bubble_text=bubble_text,
            presence_active=presence_active,
            model_badge=model_badge,
            maix_image_mod=maix_image_mod,
        )
        x0, y0, rw, rh = self._roi
        assert self._bg_patch_pil is not None and self._base_maix is not None and self._base_pil is not None
        patch = self._bg_patch_pil.copy()
        if pet_present:
            _draw_pet_dynamic_onto(
                patch,
                full_w=self.width,
                full_h=self.height,
                offset_x=x0,
                offset_y=y0,
                visual_state=st,
                phase=phase,
                blink_closed=blink_closed,
                show_chrome=show_chrome,
                poke_boost=poke_boost,
                drag_offset=drag_offset,
                eye_look=eye_look,
                is_dragging=is_dragging,
                micro_expr=micro_expr,
                squash_xy=squash_xy,
            )
        else:
            _draw_empty_nest_radar(
                patch,
                full_w=self.width,
                full_h=self.height,
                offset_x=x0,
                offset_y=y0,
                visual_state=st,
                phase=phase,
                presence_active=presence_active,
            )
        if particles or portal_flash > 0.02:
            _draw_portal_fx_onto(
                patch,
                offset_x=x0,
                offset_y=y0,
                particles=particles,
                portal_flash=portal_flash,
                portal_y=portal_y,
                accent=get_board_pet_spec(st)["orb_outer"],
                cracks=cracks,
            )
        cur_outside = False
        if cursor_xy is not None:
            cx_m, cy_m = int(cursor_xy[0]), int(cursor_xy[1])
            sp = _get_cursor_sprite()
            if y0 <= cy_m - 2 and (cy_m - 2 + sp.height) <= (y0 + rh):
                patch.paste(sp, (cx_m - 2 - x0, cy_m - 2 - y0), sp)
            else:
                cur_outside = True

        patch_mi = maix_image_mod.from_bytes(rw, rh, maix_image_mod.Format.FMT_RGB888, patch.tobytes())
        frame = self._base_maix.copy()
        frame.draw_image(x0, y0, patch_mi)

        if cur_outside and cursor_xy is not None:
            cx_m, cy_m = int(cursor_xy[0]), int(cursor_xy[1])
            sp = _get_cursor_sprite()
            px0 = max(0, min(self.width - 2, (cx_m - 2) & ~1))
            py0 = max(0, min(self.height - 2, (cy_m - 2) & ~1))
            px1 = min(self.width, px0 + sp.width + 4)
            py1 = min(self.height, py0 + sp.height + 4)
            cw = max(2, (px1 - px0) & ~1)
            ch = max(2, (py1 - py0) & ~1)
            cur_patch = self._base_pil.crop((px0, py0, px0 + cw, py0 + ch))
            ov_y0 = max(py0, y0)
            ov_y1 = min(py0 + ch, y0 + rh)
            if ov_y1 > ov_y0:
                sub = patch.crop((px0 - x0, ov_y0 - y0, px0 - x0 + cw, ov_y1 - y0))
                cur_patch.paste(sub, (0, ov_y0 - py0))
            cur_patch.paste(sp, (cx_m - 2 - px0, cy_m - 2 - py0), sp)
            cur_mi = maix_image_mod.from_bytes(cw, ch, maix_image_mod.Format.FMT_RGB888, cur_patch.tobytes())
            frame.draw_image(px0, py0, cur_mi)
        return frame

    def render_pil_frame(
        self,
        *,
        visual_state: str = "focusing",
        label: str = "",
        bubble_text: str = "",
        focus_seconds: int = 0,
        mode: str = "pc_sync",
        phase: float = 0.0,
        blink_closed: float = 0.0,
        show_chrome: bool = True,
        poke_boost: float = 0.0,
        presence_active: bool = True,
        cursor_xy: Optional[Tuple[int, int]] = None,
        drag_offset: Tuple[float, float] = (0.0, 0.0),
        eye_look: Tuple[float, float] = (0.0, 0.0),
        is_dragging: bool = False,
        pet_present: bool = True,
        particles: Sequence[Any] = (),
        portal_flash: float = 0.0,
        portal_y: float = 240.0,
        cracks: Sequence[Sequence[Tuple[float, float]]] = (),
        micro_expr: str = "",
        squash_xy: Tuple[float, float] = (1.0, 1.0),
        model_badge: str = "",
    ) -> Image.Image:
        st = normalize_pet_state(visual_state)
        self._ensure_static_layers(
            st=st,
            show_chrome=show_chrome,
            mode=mode,
            focus_seconds=focus_seconds,
            label=label,
            bubble_text=bubble_text,
            presence_active=presence_active,
            model_badge=model_badge,
            maix_image_mod=None,
        )
        x0, y0, _rw, _rh = self._roi
        assert self._bg_patch_pil is not None and self._base_pil is not None
        patch = self._bg_patch_pil.copy()
        if pet_present:
            _draw_pet_dynamic_onto(
                patch,
                full_w=self.width,
                full_h=self.height,
                offset_x=x0,
                offset_y=y0,
                visual_state=st,
                phase=phase,
                blink_closed=blink_closed,
                show_chrome=show_chrome,
                poke_boost=poke_boost,
                drag_offset=drag_offset,
                eye_look=eye_look,
                is_dragging=is_dragging,
                micro_expr=micro_expr,
                squash_xy=squash_xy,
            )
        else:
            _draw_empty_nest_radar(
                patch,
                full_w=self.width,
                full_h=self.height,
                offset_x=x0,
                offset_y=y0,
                visual_state=st,
                phase=phase,
                presence_active=presence_active,
            )
        if particles or portal_flash > 0.02:
            _draw_portal_fx_onto(
                patch,
                offset_x=x0,
                offset_y=y0,
                particles=particles,
                portal_flash=portal_flash,
                portal_y=portal_y,
                accent=get_board_pet_spec(st)["orb_outer"],
                cracks=cracks,
            )
        frame = self._base_pil.copy()
        frame.paste(patch, (x0, y0))
        if cursor_xy is not None:
            sp = _get_cursor_sprite()
            frame.paste(sp, (int(cursor_xy[0]) - 2, int(cursor_xy[1]) - 2), sp)
        return frame


def render_board_pet_sheet(out_path: Path, *, cell_w: int = 320, cell_h: int = 240) -> Path:
    """离线渲染板端 8 态超萌无眼镜小瑞实景合集图（2 行 × 4 列，用于 PC 端单测与目检）。"""
    cols, rows = 4, 2
    gap, pad, hdr = 14, 20, 52
    total_w = pad * 2 + cols * cell_w + (cols - 1) * gap
    total_h = hdr + pad + rows * (cell_h + 24) + (rows - 1) * gap
    sheet = Image.new("RGB", (total_w, total_h), (10, 15, 28))
    dr = ImageDraw.Draw(sheet)
    dr.text(
        (total_w * 0.5, 26),
        "松果 CAM 实体屏 · 超萌无眼镜小瑞 8 态实屏渲染自检",
        fill=(236, 246, 255),
        font=_load_font(20),
        anchor="mm",
    )
    f_cap = _load_font(13)
    for idx, st in enumerate(VALID_PET_STATES):
        r_i = idx // cols
        c_i = idx % cols
        ox = pad + c_i * (cell_w + gap)
        oy = hdr + r_i * (cell_h + 24 + gap)
        tile = render_board_pet_frame(
            cell_w,
            cell_h,
            visual_state=st,
            bubble_text=STATE_DEFAULT_BUBBLES[st],
            focus_seconds=12 * 60 + idx * 15,
            mode="standalone" if st == "drowsy" else "pc_sync",
            phase=1.2 + idx * 0.6,
            show_chrome=True,
        )
        sheet.paste(tile, (ox, oy))
        dr.text((ox + cell_w * 0.5, oy + cell_h + 12), f"{STATE_LABELS_ZH[st]} ({st})", fill=(186, 204, 228), font=f_cap, anchor="mm")

    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(str(p))
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="FlowSentinel 板端超萌小瑞 8 态离线渲染自检")
    ap.add_argument("--render-sheet", type=Path, required=True)
    args = ap.parse_args(argv)
    out = render_board_pet_sheet(args.render_sheet)
    print(f'{{"ok": true, "path": "{out}"}}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
