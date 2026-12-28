# -*- coding: utf-8 -*-
"""Windows 本机内置 Webcam 按需零抢占采帧 + 双视角拼图融合 (`flow_sentinel/pc_webcam.py`)。

设计铁律：
1. 平时绝不常驻独占笔记本摄像头，探测可用性走只读注册表 `KSCATEGORY_VIDEO_CAMERA`（0 亮灯、0 占用）；
2. 仅当用户开启 `pc_webcam_enabled=True` 且真正触发 VLM 研判或手动巡检瞬间才 `VideoCapture` 抓 1 帧，
   并在 `finally:` 中 **100% 立即 `cap.release()`**，绝不抢占腾讯会议 / Windows Hello；
3. 双视角拼图（左：`[PC前置·正脸视线]` / 右：`[松果CAM·桌面手部视角]`）纯内存完成，阅后即焚绝不写盘。
"""
from __future__ import annotations

import io
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("flow_sentinel.pc_webcam")

WIN_CAMERA_CLASS_GUIDS: Tuple[str, ...] = (
    r"SYSTEM\CurrentControlSet\Control\DeviceClasses\{e5323777-f976-4f5b-9b55-b94699c46e44}",
    r"SYSTEM\CurrentControlSet\Control\DeviceClasses\{65e8773d-8f56-11d0-a3b9-00a0c9223196}",
)

DUAL_FONT_CANDIDATES: Tuple[str, ...] = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def _load_banner_font(size: int = 16) -> Any:
    for p in DUAL_FONT_CANDIDATES:
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _probe_windows_camera_registry() -> bool:
    """只读探测 Windows 摄像头设备接口注册表，0 亮灯、0 占摄像头、耗时 <1ms。"""
    if os.name != "nt":
        return False
    try:
        import winreg

        for subkey in WIN_CAMERA_CLASS_GUIDS:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                    subcount = int(winreg.QueryInfoKey(key)[0])
                    if subcount > 0:
                        return True
            except OSError:
                continue
    except Exception:  # fallback(reason=registry_probe_failure_falls_back_cleanly)
        return False
    return False


def compose_dual_view_jpeg(
    pc_front_bytes: bytes,
    board_desk_bytes: bytes,
    *,
    panel_w: int = 512,
    panel_h: int = 320,
    quality: int = 84,
) -> bytes:
    """将 PC 前置正脸帧与松果 CAM 桌面帧纯内存左右拼接为双视角标注融合图（0 落盘）。"""
    pw = max(240, int(panel_w))
    ph = max(180, int(panel_h))
    banner_h = 34
    gap = 4

    def _fit_panel(raw_bytes: bytes) -> Image.Image:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            scale = min(pw / max(1.0, float(w)), ph / max(1.0, float(h)))
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            resized = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
            panel = Image.new("RGB", (pw, ph), (12, 16, 26))
            panel.paste(resized, ((pw - nw) // 2, (ph - nh) // 2))
            return panel

    left_panel = _fit_panel(pc_front_bytes)
    right_panel = _fit_panel(board_desk_bytes)

    total_w = pw * 2 + gap
    total_h = banner_h + ph
    canvas = Image.new("RGB", (total_w, total_h), (14, 20, 34))
    dr = ImageDraw.Draw(canvas)
    font = _load_banner_font(15)

    # 左标题栏：PC 前置正脸视线
    dr.rectangle([0, 0, pw, banner_h], fill=(22, 34, 58))
    dr.text((12, 7), "[PC前置·正脸视线]", fill=(125, 211, 252), font=font)

    # 右标题栏：松果 CAM 桌面手部视角
    rx0 = pw + gap
    dr.rectangle([rx0, 0, total_w, banner_h], fill=(18, 44, 48))
    dr.text((rx0 + 12, 7), "[松果CAM·桌面手部视角]", fill=(110, 231, 183), font=font)

    # 中间分隔细线
    dr.rectangle([pw, 0, rx0, total_h], fill=(56, 72, 98))

    canvas.paste(left_panel, (0, banner_h))
    canvas.paste(right_panel, (rx0, banner_h))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=max(55, min(95, int(quality))), optimize=True)
    return buf.getvalue()


class PCWebcamClient:
    """Windows 本机内置 Webcam 零常驻、按需即开即放（`finally: cap.release()`）客户端。"""

    def __init__(
        self,
        *,
        device_index: int = 0,
        capture_width: int = 640,
        capture_height: int = 360,
        jpeg_quality: int = 78,
        probe_cache_ttl_s: float = 15.0,
        probe_fn: Optional[Callable[[], bool]] = None,
        capture_fn: Optional[Callable[[], Optional[bytes]]] = None,
        cv2_module: Optional[Any] = None,
    ) -> None:
        self.device_index = int(device_index)
        self.capture_width = max(320, int(capture_width))
        self.capture_height = max(240, int(capture_height))
        self.jpeg_quality = max(55, min(92, int(jpeg_quality)))
        self._probe_cache_ttl_s = max(1.0, float(probe_cache_ttl_s))
        self._probe_fn = probe_fn
        self._capture_fn = capture_fn
        self._cv2_override = cv2_module

        self._lock = threading.RLock()
        self._cached_avail: Optional[bool] = None
        self._cached_avail_mono: float = 0.0

    def _get_cv2(self) -> Optional[Any]:
        if self._cv2_override is not None:
            return self._cv2_override
        try:
            import cv2  # type: ignore

            return cv2
        except Exception:  # fallback(reason=cv2_optional_dependency_degrades_gracefully)
            return None

    def probe_available(self, *, force_refresh: bool = False) -> bool:
        """零抢占探测本机内置摄像头是否可用（无 cv2 或无设备时优雅返回 False 永不崩溃）。"""
        if self._probe_fn is not None:
            try:
                return bool(self._probe_fn())
            except Exception as exc:
                log.warning("Custom pc_webcam probe_fn error: %s", exc)
                return False

        now = time.monotonic()
        with self._lock:
            if (not force_refresh) and self._cached_avail is not None and (now - self._cached_avail_mono) < self._probe_cache_ttl_s:
                return self._cached_avail

        cv2 = self._get_cv2()
        if cv2 is None:
            avail = False
        elif os.name == "nt":
            avail = _probe_windows_camera_registry()
        else:
            avail = Path(f"/dev/video{self.device_index}").exists()

        with self._lock:
            self._cached_avail = avail
            self._cached_avail_mono = now
        return avail

    def capture_single_frame(self) -> Optional[bytes]:
        """按需瞬时抓 1 帧 `640×360` 轻量 JPEG，并在 `finally:` 100% 立即 `cap.release()`。"""
        if self._capture_fn is not None:
            try:
                raw = self._capture_fn()
                return bytes(raw) if raw else None
            except Exception as exc:
                log.warning("Custom pc_webcam capture_fn error: %s", exc)
                return None

        cv2 = self._get_cv2()
        if cv2 is None:
            return None

        with self._lock:
            cap = None
            try:
                dshow = getattr(cv2, "CAP_DSHOW", None)
                if os.name == "nt" and dshow is not None:
                    cap = cv2.VideoCapture(self.device_index, dshow)
                else:
                    cap = cv2.VideoCapture(self.device_index)

                if cap is None or not cap.isOpened():
                    return None

                prop_w = getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3)
                prop_h = getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4)
                try:
                    cap.set(prop_w, self.capture_width)
                    cap.set(prop_h, self.capture_height)
                except Exception as exc:  # fallback(reason=webcam_driver_resolution_hint_optional)
                    log.debug("Webcam resolution hint ignored: %s", exc)

                frame = None
                for _ in range(3):
                    ok, f = cap.read()
                    if ok and f is not None:
                        frame = f
                if frame is None:
                    return None

                # OpenCV BGR -> RGB -> PIL JPEG（零落盘、可控分辨率）
                rgb_arr = frame[:, :, ::-1] if getattr(frame, "ndim", 0) == 3 and frame.shape[2] >= 3 else frame
                pil_im = Image.fromarray(rgb_arr)
                if pil_im.width > self.capture_width:
                    new_h = max(1, int(round(pil_im.height * (self.capture_width / float(pil_im.width)))))
                    pil_im = pil_im.resize((self.capture_width, new_h), Image.Resampling.BILINEAR)
                buf = io.BytesIO()
                pil_im.convert("RGB").save(buf, format="JPEG", quality=self.jpeg_quality, optimize=True)
                return buf.getvalue()
            except Exception as exc:
                log.warning("PC webcam single-frame capture degraded gracefully: %s", exc)
                return None
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception as exc:  # fallback(reason=best_effort_opencv_capture_release)
                        log.debug("Webcam release ignored: %s", exc)
