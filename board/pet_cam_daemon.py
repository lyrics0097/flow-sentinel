#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FlowSentinel 松果 CAM 统一守护 + 实体彩屏超萌小瑞 + 脱机独立自习引擎 (`board/pet_cam_daemon.py`)
=============================================================================================
核心工程突破（单进程同享 MaixPy 驱动，彻底根治跨进程 `AX_POOL` 冲突，省 ~80MB 内存）：
1. **100% 向后兼容 `:8776` 相机网关**（`FlowSentinel` 与通用 HTTP 客户端全兼容）：
   - `GET /health`、`GET /stream`、`GET /snapshot`、`POST|GET /release`；
   - 单线程锁保护 `CameraStreamManager`，按需打开相机、热拍不断流、空闲 4s 自动 `cam.close()` 并清理 `/maixapp/modelbest/run/busy`。
2. **新增松果实体屏小瑞协同接口**：
   - `POST /pet/state`：接收 `{ visual_state, label, bubble_text, focus_minutes, mode }`，即时唤醒实体彩屏刷新超萌无眼镜小瑞表情（`< 100ms` 响应）；
   - `GET /pet/status`：返回 `{ ok, screen_enabled, screen_w, screen_h, visual_state, label, bubble_text, standalone_mode, focus_minutes, mode }`；
   - `POST /shutdown-handoff`：供桌面启动器无缝接管 `:8776` 端口零冲突。
3. **单进程实体屏 UI + 脱机独立自习模式（不连电脑、仅插充电宝也能跑！）**：
   - 启动时无参 `display.Display()` 6×0.8s 重试防 VO 竞态；
   - 触屏点击左上角模式胶囊可在「PC协同 / 脱机自习」间一键切换；
   - 脱机自习模式下周期低功耗通过同进程 `CameraStreamManager` 抓单帧并立刻 `cam.close()`（0 `AX_POOL`），帧差触发时直连云端 `MiniCPM-V-4.7-1B`（只读 `/root/.modelbest_api_key`，0 硬编码，断网优雅降级）；识别刷手机瞬间切珊瑚红鼓腮表情并播放轻柔提示音（`aplay` 优雅降级）；
   - 点击右上角「退出」按钮干净释放相机/屏幕/busy，并拉起无头 `:8776` 守护以保 `:8776` 相机网关不断服务。
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse
import urllib.error
import urllib.request
import wave

from PIL import Image

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pet_renderer import (  # noqa: E402
    BoardFastCompositor,
    STATE_DEFAULT_BUBBLES,
    STATE_LABELS_ZH,
    compute_board_touch_layout,
    get_board_pet_spec,
    normalize_pet_state,
    render_board_pet_frame,
)

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8776
DEFAULT_MOUSE_UDP_PORT = 8777
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_PREVIEW_QUALITY = 65
DEFAULT_SNAPSHOT_QUALITY = 88
DEFAULT_TARGET_FPS = 12.0
DEFAULT_UI_FPS = 30.0
DEFAULT_IDLE_TIMEOUT_S = 4.0
DEFAULT_SETTLE_S = 0.55

BUSY_FILE = Path("/maixapp/modelbest/run/busy")
BOARD_API_KEY_FILE = Path("/root/.modelbest_api_key")
ALERT_WAV_FILE = Path("/tmp/flow_sentinel_pet_chime.wav")
ERROR_LOG_FILE = Path("/tmp/flow_sentinel_pet_last_error.log")
NPU_YOLO11_MODEL_PATH = Path("/root/models/yolo11n.mud")
MAP_CHAT_URL = "https://api.modelbest.cn/v1/chat/completions"
STANDALONE_VLM_MODEL = "MiniCPM-V-4.7-1B"
SENSE_WIDTH = 640
SENSE_HEIGHT = 480
SENSE_INTERVAL_S = 0.65
PERSON_CLASS_ID = 0
CELL_PHONE_CLASS_ID = 67

log = logging.getLogger("flow_sentinel.pet_daemon")

_MAIX_READY_EVENT = threading.Event()
_MAIX_PRELOAD_STARTED = False


class BusyGuard:
    """原子维护 `/maixapp/modelbest/run/busy` PID 标记。"""

    def __init__(self, path: Path = BUSY_FILE) -> None:
        self.path = Path(path)
        self.pid = os.getpid()

    def acquire(self) -> bool:
        if not self.path.parent.is_dir():
            return False
        tmp = self.path.with_name(f"{self.path.name}.{self.pid}")
        try:
            tmp.write_text(str(self.pid), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            return False

    def release(self) -> bool:
        try:
            if self.path.is_file() and self.path.read_text(encoding="utf-8").strip() == str(self.pid):
                self.path.unlink()
                return True
        except OSError:
            pass
        return False


def _default_maix_camera_factory(width: int, height: int) -> Any:
    if _MAIX_PRELOAD_STARTED and not _MAIX_READY_EVENT.is_set():
        _MAIX_READY_EVENT.wait(timeout=6.0)
    from maix import camera, image

    cam = camera.Camera(int(width), int(height), image.Format.FMT_RGB888)
    try:
        from maix._maix.camera import AeMode

        cam.exp_mode(AeMode.Auto)
    except Exception:
        pass
    return cam


def _encode_image_jpeg(img: Any, quality: int) -> bytes:
    encoded = img.to_jpeg(int(quality))
    if hasattr(encoded, "to_bytes"):
        return bytes(encoded.to_bytes())
    return bytes(encoded)


def _read_camera_nonblocking(cam: Any) -> Any:
    try:
        return cam.read(block=False)
    except TypeError:
        return cam.read()


def _drain_latest_frame(cam: Any, max_reads: int = 3) -> Any:
    latest = None
    for _ in range(max_reads):
        f = _read_camera_nonblocking(cam)
        if f is None:
            break
        latest = f
    return latest


def _fast_maix_frame_luma(frame: Any, fallback_jpeg: Optional[bytes] = None) -> float:
    """优先使用 Maix C++ `resize(32, 18)` 极速测环境亮度（<0.4ms，0 PIL JPEG 解码开销）。"""
    try:
        if hasattr(frame, "resize"):
            tiny = frame.resize(32, 18)
            raw = tiny.to_bytes() if hasattr(tiny, "to_bytes") else bytes(tiny)
            if raw:
                return sum(raw) / float(len(raw))
    except Exception:
        pass
    if fallback_jpeg:
        return _frame_mean_luma(fallback_jpeg)
    return 128.0


@dataclass
class _SnapshotRequest:
    quality: int
    requested_at: float
    event: threading.Event = field(default_factory=threading.Event)
    jpeg_bytes: Optional[bytes] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


class OnDevicePresenceDetector:
    """板载 NPU YOLO11n 零云端流量人体与手机感知器（~23ms/帧，优雅降级无 NPU 环境）。"""

    def __init__(self, model_path: Path = NPU_YOLO11_MODEL_PATH) -> None:
        self.model_path = Path(model_path)
        self._det: Optional[Any] = None
        self._init_attempted: bool = False
        self._available: bool = False

    def ensure_loaded(self) -> bool:
        if self._init_attempted:
            return self._available
        self._init_attempted = True
        if not self.model_path.is_file():
            return False
        try:
            from maix import nn

            self._det = nn.YOLO11(model=str(self.model_path), dual_buff=False)
            self._available = True
            log.info("On-device NPU YOLO11n loaded: %s", self.model_path)
        except Exception as exc:
            log.warning("On-device NPU YOLO11n unavailable, fallback disabled: %s", exc)
            self._det = None
            self._available = False
        return self._available

    def detect_frame(
        self,
        maix_frame: Any,
        *,
        person_conf_th: float = 0.45,
        phone_conf_th: float = 0.40,
        min_person_area_ratio: float = 0.025,
    ) -> Optional[Dict[str, Any]]:
        if not self.ensure_loaded() or self._det is None or maix_frame is None:
            return None
        try:
            fw = float(maix_frame.width()) if hasattr(maix_frame, "width") else 640.0
            fh = float(maix_frame.height()) if hasattr(maix_frame, "height") else 480.0
            frame_area = max(1.0, fw * fh)
            objs = self._det.detect(maix_frame, conf_th=min(person_conf_th, phone_conf_th), iou_th=0.45)
            has_person = False
            has_phone = False
            max_person_conf = 0.0
            max_phone_conf = 0.0
            for obj in objs:
                cid = int(getattr(obj, "class_id", -1))
                score = float(getattr(obj, "score", 0.0))
                if cid == PERSON_CLASS_ID and score >= person_conf_th:
                    area_ratio = (float(getattr(obj, "w", 0)) * float(getattr(obj, "h", 0))) / frame_area
                    if area_ratio >= min_person_area_ratio:
                        has_person = True
                        if score > max_person_conf:
                            max_person_conf = score
                elif cid == CELL_PHONE_CLASS_ID and score >= phone_conf_th:
                    has_phone = True
                    if score > max_phone_conf:
                        max_phone_conf = score
            return {
                "has_person": has_person,
                "has_phone": has_phone,
                "person_conf": round(max_person_conf, 3),
                "phone_conf": round(max_phone_conf, 3),
            }
        except Exception as exc:
            log.debug("NPU detect_frame skipped: %s", exc)
            return None


class CameraStreamManager:
    """线程安全单相机 MJPEG 流 + 热态/冷态秒拍管理器（与 `cam_stream_daemon.py` 100% 协议兼容）。"""

    def __init__(
        self,
        *,
        width: int = DEFAULT_WIDTH,
        height: int = DEFAULT_HEIGHT,
        preview_quality: int = DEFAULT_PREVIEW_QUALITY,
        target_fps: float = DEFAULT_TARGET_FPS,
        idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
        settle_s: float = DEFAULT_SETTLE_S,
        busy_file: Path = BUSY_FILE,
        camera_factory: Optional[Callable[[int, int], Any]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.width = max(320, min(2560, int(width)))
        self.height = max(240, min(1440, int(height)))
        self.preview_quality = max(40, min(92, int(preview_quality)))
        self.target_fps = max(1.0, min(30.0, float(target_fps)))
        self.idle_timeout_s = max(0.5, float(idle_timeout_s))
        self.settle_s = max(0.0, float(settle_s))
        self.busy = BusyGuard(busy_file)
        self._cam_factory = camera_factory or _default_maix_camera_factory
        self._clock = clock_fn
        self._sleep = sleep_fn

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._cam_op_lock = threading.Lock()

        self._active_clients = 0
        self._epoch = 0
        self._stop_requested = False
        self._worker: Optional[threading.Thread] = None
        self._cam_open = False
        self._latest_seq = 0
        self._latest_preview_jpeg: Optional[bytes] = None
        self._last_zero_clients_at = 0.0
        self._last_error = ""
        self._frame_times: Deque[float] = deque(maxlen=24)
        self._pending_snapshots: Deque[_SnapshotRequest] = deque()
        self._on_luma_sample: Optional[Callable[[float], None]] = None
        self._on_sense_frame: Optional[Callable[[Any, float], None]] = None
        self._sense_enabled: bool = False
        self._last_luma_check_ts = 0.0
        self._last_sense_check_ts = 0.0

    def enable_background_sense(
        self,
        on_sense_frame: Optional[Callable[[Any, float], None]] = None,
    ) -> None:
        """开启单线程协同低功耗 NPU+光感感知（与 MJPEG 实时流共用唯一相机属主，0 AX_POOL 冲突）。"""
        with self._lock:
            self._on_sense_frame = on_sense_frame
            self._sense_enabled = True
            self._stop_requested = False
            epoch = self._epoch
            if self._worker is None or not self._worker.is_alive():
                t = threading.Thread(target=self._worker_loop, args=(epoch,), name="flow-cam-stream", daemon=True)
                self._worker = t
                t.start()
            self._cond.notify_all()

    def get_health(self) -> Dict[str, Any]:
        with self._lock:
            fps = 0.0
            if len(self._frame_times) >= 2:
                span = self._frame_times[-1] - self._frame_times[0]
                if span > 0.05:
                    fps = round((len(self._frame_times) - 1) / span, 1)
            streaming = bool(
                self._active_clients > 0
                and self._worker is not None
                and self._worker.is_alive()
                and not self._stop_requested
            )
            return {
                "ok": True,
                "streaming": streaming,
                "cam_open": bool(self._cam_open),
                "sense_enabled": bool(self._sense_enabled),
                "active_clients": int(self._active_clients),
                "fps": fps if streaming else 0.0,
                "width": self.width,
                "height": self.height,
            }

    def subscribe_stream(self) -> int:
        with self._lock:
            self._active_clients += 1
            self._stop_requested = False
            self._last_error = ""
            epoch = self._epoch
            if self._worker is None or not self._worker.is_alive():
                t = threading.Thread(target=self._worker_loop, args=(epoch,), name="flow-cam-stream", daemon=True)
                self._worker = t
                t.start()
            self._cond.notify_all()
            return epoch

    def unsubscribe_stream(self) -> None:
        with self._lock:
            if self._active_clients > 0:
                self._active_clients -= 1
            if self._active_clients == 0:
                self._last_zero_clients_at = self._clock()
            self._cond.notify_all()

    def wait_next_frame(self, last_seq: int, epoch: int, timeout_s: float = 1.5) -> Tuple[int, Optional[bytes], bool]:
        deadline = self._clock() + timeout_s
        with self._lock:
            while True:
                if self._stop_requested or self._epoch != epoch:
                    return last_seq, None, False
                if self._latest_seq > last_seq and self._latest_preview_jpeg is not None:
                    return self._latest_seq, self._latest_preview_jpeg, True
                if self._last_error and (self._worker is None or not self._worker.is_alive()):
                    return last_seq, None, False
                rem = deadline - self._clock()
                if rem <= 0:
                    still_alive = self._worker is not None and self._worker.is_alive()
                    return last_seq, None, still_alive
                self._cond.wait(timeout=min(rem, 0.25))

    def wait_first_frame(self, epoch: int, timeout_s: float = 4.5) -> Tuple[int, Optional[bytes], Optional[str]]:
        deadline = self._clock() + timeout_s
        with self._lock:
            while True:
                if self._stop_requested or self._epoch != epoch:
                    return 0, None, "stream released"
                if self._latest_seq > 0 and self._latest_preview_jpeg is not None:
                    return self._latest_seq, self._latest_preview_jpeg, None
                if self._last_error and (self._worker is None or not self._worker.is_alive()):
                    return 0, None, self._last_error
                rem = deadline - self._clock()
                if rem <= 0:
                    return 0, None, self._last_error or "camera stream startup timeout"
                self._cond.wait(timeout=min(rem, 0.2))

    def capture_snapshot(
        self,
        *,
        quality: int = DEFAULT_SNAPSHOT_QUALITY,
        width: Optional[int] = None,
        height: Optional[int] = None,
        timeout_s: float = 6.0,
    ) -> Tuple[bytes, Dict[str, Any]]:
        q = max(50, min(95, int(quality)))
        req_w = max(320, min(2560, int(width or self.width)))
        req_h = max(240, min(1440, int(height or self.height)))

        hot_req: Optional[_SnapshotRequest] = None
        with self._lock:
            if self._worker is not None and self._worker.is_alive() and not self._stop_requested:
                hot_req = _SnapshotRequest(quality=q, requested_at=self._clock())
                self._pending_snapshots.append(hot_req)
                self._cond.notify_all()

        if hot_req is not None:
            if hot_req.event.wait(timeout=timeout_s):
                if hot_req.jpeg_bytes is not None:
                    return hot_req.jpeg_bytes, hot_req.meta
                if hot_req.error:
                    raise RuntimeError(hot_req.error)

        # 冷态单拍：严格锁内打开 -> 收敛 -> 读 1 帧 -> finally 立刻 cam.close()
        with self._cam_op_lock:
            t0 = self._clock()
            cam = None
            self.busy.acquire()
            try:
                cam = self._cam_factory(req_w, req_h)
                with self._lock:
                    self._cam_open = True
                end_settle = self._clock() + self.settle_s
                latest = None
                while self._clock() < end_settle:
                    f = _read_camera_nonblocking(cam)
                    if f is not None:
                        latest = f
                    self._sleep(0.04)
                for _ in range(12):
                    f = _read_camera_nonblocking(cam)
                    if f is not None:
                        latest = f
                        break
                    self._sleep(0.03)
                if latest is None:
                    raise RuntimeError("Camera returned no frame during snapshot")
                jpg = _encode_image_jpeg(latest, q)
                ms = round((self._clock() - t0) * 1000.0, 1)
                return jpg, {"width": req_w, "height": req_h, "quality": q, "capture_ms": ms, "hot_capture": False}
            finally:
                if cam is not None:
                    try:
                        cam.close()
                    except Exception:
                        pass
                with self._lock:
                    self._cam_open = False
                self.busy.release()

    def release(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_requested = True
            self._sense_enabled = False
            self._epoch += 1
            worker = self._worker
            self._cond.notify_all()
        if worker is not None and worker.is_alive():
            worker.join(timeout=3.5)
        with self._lock:
            self._cam_open = False
            self._latest_preview_jpeg = None
            self._active_clients = 0
            while self._pending_snapshots:
                req = self._pending_snapshots.popleft()
                req.error = "camera released"
                req.event.set()
        self.busy.release()
        return {"ok": True, "released": True}

    def _worker_loop(self, epoch: int) -> None:
        with self._cam_op_lock:
            cam = None
            cur_mode = ""  # "stream" (1280x720) | "sense" (640x480)
            self.busy.acquire()
            try:
                interval = 1.0 / self.target_fps
                while True:
                    with self._lock:
                        if self._stop_requested or self._epoch != epoch:
                            break
                        clients = self._active_clients
                        sense_on = self._sense_enabled
                        if clients > 0:
                            want_mode = "stream"
                        elif cur_mode == "stream" and (self._clock() - self._last_zero_clients_at) < self.idle_timeout_s:
                            want_mode = "stream"
                        elif sense_on:
                            want_mode = "sense"
                        else:
                            break

                    if want_mode != cur_mode:
                        if cam is not None:
                            try:
                                cam.close()
                            except Exception:
                                pass
                            cam = None
                        w, h = (self.width, self.height) if want_mode == "stream" else (SENSE_WIDTH, SENSE_HEIGHT)
                        cam = self._cam_factory(w, h)
                        cur_mode = want_mode
                        with self._lock:
                            self._cam_open = True
                            self._frame_times.clear()

                    t0 = self._clock()
                    frame = _drain_latest_frame(cam, max_reads=3 if cur_mode == "stream" else 2)
                    if frame is None:
                        self._sleep(0.025 if cur_mode == "stream" else 0.08)
                        continue

                    now = self._clock()
                    if cur_mode == "stream":
                        preview_jpg = _encode_image_jpeg(frame, self.preview_quality)
                        luma_val: Optional[float] = None
                        if (self._on_luma_sample is not None or self._on_sense_frame is not None) and (
                            now - self._last_luma_check_ts
                        ) >= 0.45:
                            self._last_luma_check_ts = now
                            luma_val = _fast_maix_frame_luma(frame, preview_jpg)
                            if self._on_luma_sample is not None:
                                try:
                                    self._on_luma_sample(luma_val)
                                except Exception:
                                    pass
                        if self._on_sense_frame is not None and (now - self._last_sense_check_ts) >= 0.85:
                            self._last_sense_check_ts = now
                            try:
                                eff_luma = luma_val if luma_val is not None else _fast_maix_frame_luma(frame, preview_jpg)
                                self._on_sense_frame(frame, eff_luma)
                            except Exception:
                                pass
                        snaps: List[_SnapshotRequest] = []
                        with self._lock:
                            self._latest_seq += 1
                            self._latest_preview_jpeg = preview_jpg
                            self._frame_times.append(now)
                            while self._pending_snapshots:
                                snaps.append(self._pending_snapshots.popleft())
                            self._cond.notify_all()
                        for req in snaps:
                            try:
                                jpg = _encode_image_jpeg(frame, req.quality)
                                req.jpeg_bytes = jpg
                                req.meta = {
                                    "width": self.width,
                                    "height": self.height,
                                    "quality": req.quality,
                                    "capture_ms": round((self._clock() - req.requested_at) * 1000.0, 1),
                                    "hot_capture": True,
                                }
                            except Exception as exc:
                                req.error = str(exc)
                            finally:
                                req.event.set()
                        rem = interval - (self._clock() - t0)
                        if rem > 0.005:
                            self._sleep(rem)
                    else:
                        # 低功耗 640x480 翻转感知态（~1.5Hz NPU + 光感，不编 MJPEG，几乎 0 CPU 占用）
                        luma_val = _fast_maix_frame_luma(frame, None)
                        if self._on_luma_sample is not None:
                            try:
                                self._on_luma_sample(luma_val)
                            except Exception:
                                pass
                        if self._on_sense_frame is not None:
                            try:
                                self._on_sense_frame(frame, luma_val)
                            except Exception:
                                pass
                        snaps = []
                        with self._lock:
                            while self._pending_snapshots:
                                snaps.append(self._pending_snapshots.popleft())
                        for req in snaps:
                            try:
                                jpg = _encode_image_jpeg(frame, req.quality)
                                req.jpeg_bytes = jpg
                                req.meta = {
                                    "width": SENSE_WIDTH,
                                    "height": SENSE_HEIGHT,
                                    "quality": req.quality,
                                    "capture_ms": round((self._clock() - req.requested_at) * 1000.0, 1),
                                    "hot_capture": True,
                                }
                            except Exception as exc:
                                req.error = str(exc)
                            finally:
                                req.event.set()
                        rem = SENSE_INTERVAL_S - (self._clock() - t0)
                        if rem > 0.01:
                            with self._lock:
                                if not self._stop_requested and self._epoch == epoch and self._active_clients == 0 and not self._pending_snapshots:
                                    self._cond.wait(timeout=rem)
            except Exception as exc:
                log.warning("Camera stream worker error: %s", exc)
                with self._lock:
                    self._last_error = str(exc)
                    while self._pending_snapshots:
                        req = self._pending_snapshots.popleft()
                        req.error = str(exc)
                        req.event.set()
                    self._cond.notify_all()
            finally:
                if cam is not None:
                    try:
                        cam.close()
                    except Exception:
                        pass
                with self._lock:
                    self._cam_open = False
                    self._worker = None
                    self._cond.notify_all()
                self.busy.release()


# ---------------------------------------------------------------------------
# Pet Screen Shared State Store
# ---------------------------------------------------------------------------

class PetStateStore:
    """线程安全板端小瑞实体屏状态容器（支持翻转即专注自动感知 + PC 协同 + 脱机自习）。"""

    def __init__(self, *, auto_presence: bool = False) -> None:
        self._lock = threading.RLock()
        self.changed_event = threading.Event()
        self._auto_presence: bool = bool(auto_presence)
        self._presence_active: bool = not self._auto_presence
        self._visual_state: str = "idle" if self._auto_presence else "focusing"
        self._label: str = "小瑞在线" if self._auto_presence else STATE_LABELS_ZH["focusing"]
        self._bubble_text: str = (
            "戳我看一眼屏幕，翻面进入专注~" if self._auto_presence else STATE_DEFAULT_BUBBLES["focusing"]
        )
        self._focus_minutes: float = 0.0
        self._mode: str = "pc_sync"  # pc_sync | standalone
        self._screen_enabled: bool = False
        self._screen_w: int = 0
        self._screen_h: int = 0
        self._show_chrome: bool = True
        self._dark_sleep_active: bool = False
        self._dark_hits: int = 0
        self._pre_sleep_state: str = self._visual_state
        self._standalone_silent: bool = True
        self._ui_fps: float = 0.0
        self._npu_ready: bool = False
        self._person_hits: int = 0
        self._absent_hits: int = 0
        self._phone_hits: int = 0
        self._no_phone_hits: int = 0
        self._last_person_conf: float = 0.0
        self._last_phone_conf: float = 0.0
        self._pc_override_until: float = 0.0
        self._poke_until_mono: float = 0.0
        self._poke_bubble: str = ""
        self._poke_idx: int = 0
        # 跨屏鼠标互动状态（来自 PC UDP :8777）
        self._rm_active: bool = False
        self._rm_x: int = 320
        self._rm_y: int = 240
        self._rm_left: bool = False
        self._rm_right: bool = False
        self._rm_last_rx_mono: float = 0.0
        self._rm_prev_left: bool = False
        self._rm_prev_right: bool = False
        self._rm_dragging: bool = False
        self._rm_drag_start_xy: Tuple[int, int] = (0, 0)
        self._rm_drag_grab_offset: Tuple[float, float] = (0.0, 0.0)
        self._rm_drag_moved: bool = False
        self._drag_ox: float = 0.0
        self._drag_oy: float = 0.0
        self._drag_vx: float = 0.0
        self._drag_vy: float = 0.0
        self._pinball_active: bool = False
        self._pinball_bounces: int = 0
        self._rm_samples: Deque[Tuple[float, float, float]] = deque(maxlen=8)
        self._squash_x: float = 1.0
        self._squash_y: float = 1.0
        self._micro_expr: str = ""
        self._micro_expr_until: float = 0.0
        self._model_badge: str = ""
        self._rm_bubble: str = ""
        self._rm_bubble_until: float = 0.0
        self._rm_cycle_idx: int = 0
        # 三屏唯一小瑞归属 + 破壁粒子传送特效状态
        self._pet_present: bool = True
        self._portal_exit_seq: int = 0
        self._portal_exit_reason: str = ""
        self._portal_exit_y: int = 240
        self._portal_exit_vx: float = 0.0
        self._portal_exit_vy: float = 0.0
        self._portal_flash: float = 0.0
        self._portal_y: float = 240.0
        self._portal_shake: float = 0.0
        self._portal_cracks: List[List[Tuple[float, float]]] = []
        self._particles: List[List[Any]] = []  # [x, y, vx, vy, ang, omega, sz, asp, glint, rgb, life, max_life]
        now_m = time.monotonic()
        self._started_mono: float = now_m
        self._focus_accum_s: float = 0.0
        self._focus_segment_start: Optional[float] = now_m if self._presence_active else None
        self._last_update_ts: float = time.time()
        # 按需 LCD 实体屏幕截屏/直录（平时 0 编码开销，仅拉流时热编码）
        self._lcd_jpeg: Optional[bytes] = None
        self._lcd_seq: int = 0
        self._lcd_cond = threading.Condition(self._lock)
        self._lcd_want_until: float = 0.0
        self._lcd_stream_clients: int = 0

    def wants_lcd_capture(self) -> bool:
        with self._lock:
            return self._lcd_stream_clients > 0 or (time.monotonic() <= self._lcd_want_until)

    def publish_lcd_jpeg(self, jpg: bytes) -> None:
        if not jpg:
            return
        with self._lcd_cond:
            self._lcd_jpeg = jpg
            self._lcd_seq += 1
            self._lcd_cond.notify_all()

    def request_lcd_snapshot(self, timeout_s: float = 1.2) -> Optional[bytes]:
        with self._lcd_cond:
            self._lcd_want_until = max(self._lcd_want_until, time.monotonic() + 3.0)
            self.changed_event.set()
            cur_seq = self._lcd_seq
            deadline = time.monotonic() + max(0.2, float(timeout_s))
            while self._lcd_seq == cur_seq:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._lcd_cond.wait(timeout=rem)
            return self._lcd_jpeg

    def subscribe_lcd_stream(self) -> int:
        with self._lcd_cond:
            self._lcd_stream_clients += 1
            self._lcd_want_until = max(self._lcd_want_until, time.monotonic() + 5.0)
            self.changed_event.set()
            return self._lcd_seq

    def unsubscribe_lcd_stream(self) -> None:
        with self._lcd_cond:
            self._lcd_stream_clients = max(0, self._lcd_stream_clients - 1)

    def wait_next_lcd_frame(self, last_seq: int, timeout_s: float = 1.5) -> Tuple[int, Optional[bytes]]:
        with self._lcd_cond:
            self._lcd_want_until = max(self._lcd_want_until, time.monotonic() + 3.0)
            deadline = time.monotonic() + max(0.1, float(timeout_s))
            while self._lcd_seq == last_seq:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return self._lcd_seq, None
                self._lcd_cond.wait(timeout=rem)
            return self._lcd_seq, self._lcd_jpeg

    def set_screen_info(self, enabled: bool, width: int = 0, height: int = 0) -> None:
        with self._lock:
            self._screen_enabled = bool(enabled)
            self._screen_w = int(width)
            self._screen_h = int(height)

    def set_npu_ready(self, ready: bool) -> None:
        with self._lock:
            self._npu_ready = bool(ready)

    def set_ui_fps(self, fps: float) -> None:
        with self._lock:
            self._ui_fps = round(max(0.0, float(fps)), 1)

    def _pause_focus_clock_locked(self, now_m: float) -> None:
        if self._focus_segment_start is not None:
            self._focus_accum_s += max(0.0, now_m - self._focus_segment_start)
            self._focus_segment_start = None

    def _resume_focus_clock_locked(self, now_m: float) -> None:
        if self._focus_segment_start is None:
            self._focus_segment_start = now_m

    def _spawn_portal_particles_locked(
        self,
        *,
        origin_x: float,
        origin_y: float,
        direction: int,  # +1 = burst right into board, -1 = burst left out to PC
        accent: Tuple[int, int, int],
        count: int = 28,
    ) -> None:
        self._portal_flash = 1.0
        self._portal_shake = 1.0
        self._portal_y = float(origin_y)

        # 生成从边界向屏内炸裂的蛛网状玻璃裂缝（含次级分叉）
        cracks: List[List[Tuple[float, float]]] = []
        for idx in range(8):
            base_ang = -1.18 + (2.36 * idx / 7.0) + random.uniform(-0.10, 0.10)
            pts: List[Tuple[float, float]] = [(0.0, float(origin_y) + random.uniform(-16.0, 16.0))]
            cx_c, cy_c = pts[0]
            segs = random.randint(3, 4)
            seg_len = random.uniform(24.0, 44.0)
            cur_ang = base_ang
            for s_i in range(segs):
                cur_ang += random.uniform(-0.34, 0.34)
                nx = cx_c + abs(math.cos(cur_ang)) * seg_len + seg_len * 0.28
                ny = cy_c + math.sin(cur_ang) * seg_len
                pts.append((nx, ny))
                # 中段衍生细微玻璃分叉裂纹
                if s_i == 1 and random.random() < 0.72:
                    f_ang = cur_ang + random.choice((-0.65, 0.65))
                    fl = seg_len * 0.75
                    cracks.append([(nx, ny), (nx + abs(math.cos(f_ang)) * fl, ny + math.sin(f_ang) * fl)])
                cx_c, cy_c = nx, ny
            cracks.append(pts)
        self._portal_cracks = cracks

        # 3D 翻滚锐角碎玻璃多边形（冷透青/冰白/品红微色散，绝无圆点塑料星）
        palette = (
            (110, 240, 255),
            (196, 246, 255),
            accent,
            (255, 255, 255),
            (165, 198, 255),
        )
        for i in range(count):
            ang = random.uniform(-1.05, 1.05)
            spd = random.uniform(220.0, 680.0) if i < count * 0.7 else random.uniform(95.0, 260.0)
            vx = math.cos(ang) * spd * (1.0 if direction >= 0 else -0.55)
            if direction < 0 and i % 3 == 0:
                vx = abs(vx) * 0.45  # 撞出去时也有少量玻璃反溅入屏内
            vy = math.sin(ang) * spd * 0.85 - random.uniform(10.0, 65.0)
            rot = random.uniform(0.0, math.tau)
            omega = random.uniform(-16.0, 16.0)
            sz = random.uniform(4.0, 11.5)
            asp = random.uniform(1.45, 2.65)
            glint = random.uniform(0.0, math.tau)
            col = palette[random.randrange(len(palette))]
            max_life = random.uniform(0.36, 0.76)
            self._particles.append([
                max(2.0, float(origin_x)) + random.uniform(0.0, 18.0),
                float(origin_y) + random.uniform(-34.0, 34.0),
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
        if len(self._particles) > 72:
            self._particles = self._particles[-72:]

    def handle_portal_action(
        self,
        action: str,
        *,
        entry_y: int = 240,
        visual_state: Optional[str] = None,
        pet_present: Optional[bool] = None,
        vx: float = 0.0,
        vy: float = 0.0,
    ) -> Dict[str, Any]:
        """处理三屏唯一小瑞破壁传送指令（enter=拖入/弹球甩入松果 / leave=离开松果 / sync_owner=静默对齐归属）。"""
        act = str(action or "").strip().lower()
        with self._lock:
            sw = self._screen_w or 640
            sh = self._screen_h or 480
            ey = max(72, min(sh - 72, int(entry_y)))
            if visual_state is not None:
                self._visual_state = normalize_pet_state(visual_state)
            acc = get_board_pet_spec(self._visual_state)["orb_outer"]
            now_m = time.monotonic()

            if act == "enter":
                self._pet_present = True
                base_cy = sh * (0.49 if self._show_chrome else 0.50)
                self._drag_ox = -sw * 0.36
                self._drag_oy = max(-72.0, min(72.0, ey - base_cy))
                if abs(float(vx)) >= 220.0:
                    # 弹球高速破壁轰入松果：延续惯性在 640×480 实体屏里弹跳！
                    self._drag_vx = max(320.0, min(920.0, abs(float(vx))))
                    self._drag_vy = max(-520.0, min(520.0, float(vy)))
                    self._pinball_active = True
                    self._pinball_bounces = 0
                    self._micro_expr = "flying"
                    self._micro_expr_until = now_m + 1.2
                    self._squash_x, self._squash_y = 1.24, 0.80
                    self._rm_bubble = "哇呀！弹球破壁轰进松果小屏啦~"
                else:
                    self._drag_vx = 520.0
                    self._drag_vy = 0.0
                    self._pinball_active = False
                    self._micro_expr = "delighted"
                    self._micro_expr_until = now_m + 1.3
                    self._squash_x, self._squash_y = 1.20, 0.84
                    self._rm_bubble = "破壁穿越成功！甩我一下当弹球玩~"
                self._rm_bubble_until = now_m + 2.8
                self._spawn_portal_particles_locked(origin_x=8.0, origin_y=float(ey), direction=1, accent=acc, count=28)
                self.changed_event.set()
            elif act == "leave":
                if self._pet_present:
                    self._pet_present = False
                    self._rm_dragging = False
                    self._spawn_portal_particles_locked(origin_x=14.0, origin_y=float(ey), direction=-1, accent=acc, count=26)
                    self.changed_event.set()
            elif act == "sync_owner" and pet_present is not None:
                want = bool(pet_present)
                if self._mode == "standalone" or self._dark_sleep_active:
                    want = True
                if self._pet_present != want:
                    self._pet_present = want
                    self.changed_event.set()
            return self.get_status()

    def trigger_poke(self) -> None:
        with self._lock:
            if self._mode == "standalone":
                self._pet_present = True
            if not self._presence_active:
                self._micro_expr = "curious"
                self._micro_expr_until = time.monotonic() + 2.0
                lines = (
                    "我在呢~",
                    "嘿嘿，别戳痒~",
                    "翻个面就开始专注咯",
                )
            else:
                lines = (
                    "专注中，加油~",
                    "比个大拇指记重点哦",
                    "我在认真陪你呢~",
                )
            self._poke_bubble = lines[self._poke_idx % len(lines)]
            self._poke_idx += 1
            self._poke_until_mono = time.monotonic() + 2.2
            self.changed_event.set()

    def get_poke_state(self, now_mono: Optional[float] = None) -> Tuple[float, str]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            rem = self._poke_until_mono - now
            if rem <= 0.0:
                if now < self._rm_bubble_until and self._rm_bubble:
                    return 0.0, self._rm_bubble
                return 0.0, ""
            return min(1.0, rem / 1.5), self._poke_bubble

    def update_remote_mouse(
        self,
        *,
        active: bool,
        x: int = 0,
        y: int = 0,
        left_down: bool = False,
        right_down: bool = False,
        now_mono: Optional[float] = None,
    ) -> None:
        """接收 PC 跨屏鼠标 UDP 包，实时刷新松果小屏上的虚拟指针与按键状态。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            self._rm_active = bool(active)
            if self._rm_active:
                self._rm_x = max(0, min(max(639, self._screen_w - 1), int(x)))
                self._rm_y = max(0, min(max(479, self._screen_h - 1), int(y)))
                self._rm_left = bool(left_down)
                self._rm_right = bool(right_down)
                self._rm_last_rx_mono = now
                if self._dark_sleep_active and (self._rm_left or self._rm_right):
                    self._dark_sleep_active = False
                    self._dark_hits = 0
                    self._show_chrome = True
                    self._visual_state = "focusing" if self._presence_active else "idle"
                    self._label = STATE_LABELS_ZH[self._visual_state] if self._presence_active else "纯电子宠物 · 待机中"
                    self._bubble_text = "鼠标把我点醒啦~"
            else:
                self._rm_left = False
                self._rm_right = False
                self._rm_dragging = False
            self.changed_event.set()

    def step_remote_mouse_physics(
        self,
        dt: float,
        sw: int,
        sh: int,
        layout: Dict[str, Tuple[int, int, int, int]],
        *,
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        """每帧推进 30FPS 跨屏把玩物理：眼神追鼠标 + 左键拖小瑞 + 松手 Q 弹回位 + 右键花式切表情。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        dt_c = max(0.005, min(0.08, float(dt)))
        cycle_order: Tuple[Tuple[str, str], ...] = (
            ("thumb_bookmark", ""),
            ("palm_mute", ""),
            ("phone_alert", ""),
            ("speaking", ""),
            ("drowsy", ""),
            ("focusing", ""),
        )
        with self._lock:
            if self._rm_active and (now - self._rm_last_rx_mono) > 2.8:
                self._rm_active = False
                self._rm_left = False
                self._rm_right = False
                self._rm_dragging = False

            base_cx = sw * 0.5
            base_cy = sh * (0.49 if self._show_chrome else 0.50)
            base_r = min(sw, sh) * (0.255 if self._visual_state != "idle" else 0.215)

            if self._rm_active:
                mx, my = self._rm_x, self._rm_y
                l_now, r_now = self._rm_left, self._rm_right
                l_pressed = l_now and not self._rm_prev_left
                l_released = (not l_now) and self._rm_prev_left
                r_pressed = r_now and not self._rm_prev_right
                self._rm_prev_left = l_now
                self._rm_prev_right = r_now

                cur_orb_x = base_cx + self._drag_ox
                cur_orb_y = base_cy + self._drag_oy
                dist_orb = math.hypot(mx - cur_orb_x, my - cur_orb_y)

                if l_pressed:
                    self._rm_drag_start_xy = (mx, my)
                    self._rm_drag_moved = False
                    self._rm_samples.clear()
                    if self._pet_present and dist_orb <= base_r * 1.25:
                        self._rm_dragging = True
                        self._pinball_active = False
                        self._rm_drag_grab_offset = (cur_orb_x - mx, cur_orb_y - my)
                        self._drag_vx = 0.0
                        self._drag_vy = 0.0
                        self._rm_samples.append((now, self._drag_ox, self._drag_oy))
                        self._micro_expr = "grabbed"
                        self._micro_expr_until = now + 0.6
                        self._squash_x, self._squash_y = 0.90, 1.14
                elif l_now and self._rm_dragging and self._pet_present:
                    if math.hypot(mx - self._rm_drag_start_xy[0], my - self._rm_drag_start_xy[1]) > 10.0:
                        self._rm_drag_moved = True
                    # 向最左边缘拖出 -> 破壁传回 PC 主屏！
                    if self._rm_drag_moved and mx <= 24:
                        self._rm_dragging = False
                        self._pinball_active = False
                        self._pet_present = False
                        self._drag_ox = self._drag_oy = self._drag_vx = self._drag_vy = 0.0
                        self._portal_exit_seq += 1
                        self._portal_exit_reason = "drag_back"
                        self._portal_exit_y = int(my)
                        self._portal_exit_vx = 0.0
                        self._portal_exit_vy = 0.0
                        acc = get_board_pet_spec(self._visual_state)["orb_outer"]
                        self._spawn_portal_particles_locked(origin_x=10.0, origin_y=float(my), direction=-1, accent=acc, count=28)
                    else:
                        target_ox = (mx + self._rm_drag_grab_offset[0]) - base_cx
                        target_oy = (my + self._rm_drag_grab_offset[1]) - base_cy
                        max_ox = max(60.0, sw * 0.36)
                        max_oy = max(30.0, sh * 0.22)
                        self._drag_ox = max(-max_ox, min(max_ox, target_ox))
                        self._drag_oy = max(-max_oy, min(max_oy, target_oy))
                        self._rm_samples.append((now, self._drag_ox, self._drag_oy))
                        while len(self._rm_samples) > 2 and (now - self._rm_samples[0][0]) > 0.14:
                            self._rm_samples.popleft()
                        self._micro_expr = "grabbed"
                        self._micro_expr_until = now + 0.3
                elif l_released:
                    was_drag = self._rm_dragging and self._rm_drag_moved
                    self._rm_dragging = False
                    if was_drag:
                        fling_vx, fling_vy = 0.0, 0.0
                        if len(self._rm_samples) >= 2 and (now - self._rm_samples[-1][0]) < 0.14:
                            t0_s, x0_s, y0_s = self._rm_samples[0]
                            t1_s, x1_s, y1_s = self._rm_samples[-1]
                            dt_s = t1_s - t0_s
                            if dt_s >= 0.01:
                                fling_vx = max(-1100.0, min(1100.0, (x1_s - x0_s) / dt_s))
                                fling_vy = max(-800.0, min(800.0, (y1_s - y0_s) / dt_s))
                        if math.hypot(fling_vx, fling_vy) >= 260.0:
                            self._drag_vx = fling_vx
                            self._drag_vy = fling_vy
                            self._pinball_active = True
                            self._pinball_bounces = 0
                            self._micro_expr = "flying"
                            self._micro_expr_until = now + 1.1
                            self._squash_x, self._squash_y = 1.22, 0.82
                        else:
                            self._rm_bubble = ""
                            self._rm_bubble_until = now + 2.2
                    else:
                        mx0, my0, mx1, my1 = layout["mode_btn"]
                        if mx0 - 10 <= mx <= mx1 + 18 and 0 <= my <= my1 + 14:
                            self.toggle_mode()
                        else:
                            self.trigger_poke()

                if r_pressed:
                    vs_next, bub_next = cycle_order[self._rm_cycle_idx % len(cycle_order)]
                    self._rm_cycle_idx += 1
                    self._visual_state = vs_next
                    self._label = STATE_LABELS_ZH[vs_next]
                    self._bubble_text = bub_next
                    self._pc_override_until = now + 5.0
                    self._rm_bubble = bub_next
                    self._rm_bubble_until = now + 3.0
                    self._poke_idx += 1
                    self._last_update_ts = time.time()

                # 眼神温柔跟随跨屏鼠标指针
                look_dx = max(-10.0, min(10.0, (mx - (base_cx + self._drag_ox)) * 0.045))
                look_dy = max(-7.0, min(7.0, (my - (base_cy + self._drag_oy)) * 0.038))
                cursor_xy: Optional[Tuple[int, int]] = (mx, my)
            else:
                self._rm_prev_left = False
                self._rm_prev_right = False
                self._rm_dragging = False
                look_dx, look_dy = 0.0, 0.0
                cursor_xy = None

            # 弹球惯性物理（640×480 实体小屏弹性反弹 + 向左高速破壁飞回 PC 主屏！）
            if self._pinball_active and not self._rm_dragging and self._pet_present:
                self._drag_vy += 120.0 * dt_c
                damp = 0.980 ** (dt_c * 30.0)
                self._drag_vx *= damp
                self._drag_vy *= damp
                self._drag_ox += self._drag_vx * dt_c
                self._drag_oy += self._drag_vy * dt_c
                lim_x = max(80.0, sw * 0.36)
                lim_y = max(45.0, sh * 0.20)
                # 向左高速撞穿松果左边缘 -> 破壁飞回 PC 主屏继续弹！
                if self._drag_ox < -lim_x and self._drag_vx < -240.0 and self._mode == "pc_sync":
                    exit_y = int(max(60.0, min(sh - 60.0, base_cy + self._drag_oy)))
                    out_vx, out_vy = self._drag_vx, self._drag_vy
                    self._pinball_active = False
                    self._pet_present = False
                    self._drag_ox = self._drag_oy = self._drag_vx = self._drag_vy = 0.0
                    self._portal_exit_seq += 1
                    self._portal_exit_reason = "pinball_fling"
                    self._portal_exit_y = exit_y
                    self._portal_exit_vx = round(out_vx, 1)
                    self._portal_exit_vy = round(out_vy, 1)
                    acc = get_board_pet_spec(self._visual_state)["orb_outer"]
                    self._spawn_portal_particles_locked(origin_x=10.0, origin_y=float(exit_y), direction=-1, accent=acc, count=30)
                    self._rm_bubble = "弹球破壁飞回主屏啦！"
                    self._rm_bubble_until = now + 2.2
                else:
                    bounced = False
                    if self._drag_ox > lim_x:
                        self._drag_ox = lim_x
                        self._drag_vx = -abs(self._drag_vx) * 0.82
                        self._squash_x, self._squash_y = 0.76, 1.24
                        bounced = True
                    elif self._drag_ox < -lim_x:
                        self._drag_ox = -lim_x
                        self._drag_vx = abs(self._drag_vx) * 0.82
                        self._squash_x, self._squash_y = 0.76, 1.24
                        bounced = True
                    if self._drag_oy > lim_y:
                        self._drag_oy = lim_y
                        self._drag_vy = -abs(self._drag_vy) * 0.82
                        self._squash_x, self._squash_y = 1.24, 0.76
                        bounced = True
                    elif self._drag_oy < -lim_y:
                        self._drag_oy = -lim_y
                        self._drag_vy = abs(self._drag_vy) * 0.82
                        self._squash_x, self._squash_y = 1.24, 0.76
                        bounced = True
                    if bounced:
                        self._pinball_bounces += 1
                        self._micro_expr = "bonk"
                        self._micro_expr_until = now + 0.22
                    elif math.hypot(self._drag_vx, self._drag_vy) > 180.0 and now >= self._micro_expr_until:
                        self._micro_expr = "flying"
                        self._micro_expr_until = now + 0.18
                    if math.hypot(self._drag_vx, self._drag_vy) < 75.0:
                        self._pinball_active = False
                        if self._pinball_bounces >= 2:
                            self._micro_expr = "dizzy"
                            self._micro_expr_until = now + 1.7
                            self._rm_bubble = "哇呀呀弹晕啦~ 蚊香眼转圈中！"
                            self._rm_bubble_until = now + 2.5
            # 松手后阻尼弹簧 Q 弹回位（k=135, c=13，带轻微过冲超可爱）
            elif not self._rm_dragging and (
                abs(self._drag_ox) > 0.25 or abs(self._drag_oy) > 0.25 or abs(self._drag_vx) > 0.5 or abs(self._drag_vy) > 0.5
            ):
                ax = -135.0 * self._drag_ox - 13.0 * self._drag_vx
                ay = -135.0 * self._drag_oy - 13.0 * self._drag_vy
                self._drag_vx += ax * dt_c
                self._drag_vy += ay * dt_c
                self._drag_ox += self._drag_vx * dt_c
                self._drag_oy += self._drag_vy * dt_c
                if abs(self._drag_ox) < 0.35 and abs(self._drag_oy) < 0.35 and abs(self._drag_vx) < 2.0 and abs(self._drag_vy) < 2.0:
                    self._drag_ox = self._drag_oy = self._drag_vx = self._drag_vy = 0.0

            # 平滑回弹果冻缩放 + 清理过期微表情
            self._squash_x += (1.0 - self._squash_x) * min(1.0, dt_c * 14.0)
            self._squash_y += (1.0 - self._squash_y) * min(1.0, dt_c * 14.0)
            if self._micro_expr and now >= self._micro_expr_until and not self._rm_dragging and not self._pinball_active:
                self._micro_expr = ""

            # 推进破壁碎玻璃物理 + 玻璃裂痕自愈 + 撞击微震
            if self._portal_flash > 0.0:
                self._portal_flash = max(0.0, self._portal_flash - dt_c * 2.05)
                if self._portal_flash <= 0.01:
                    self._portal_cracks = []
            if self._portal_shake > 0.0:
                self._portal_shake = max(0.0, self._portal_shake - dt_c * 6.5)
            shake_x = math.sin(now * 85.0) * 6.5 * self._portal_shake if self._portal_shake > 0.02 else 0.0
            shake_y = math.cos(now * 72.0) * 4.5 * self._portal_shake if self._portal_shake > 0.02 else 0.0

            alive_particles: List[List[Any]] = []
            render_particles: List[Tuple[Any, ...]] = []
            for pt in self._particles:
                pt[10] -= dt_c
                if pt[10] <= 0.0:
                    continue
                pt[0] += pt[2] * dt_c
                pt[1] += pt[3] * dt_c
                pt[2] *= 0.905
                pt[3] = pt[3] * 0.91 + 175.0 * dt_c
                pt[4] += pt[5] * dt_c
                alpha = max(0.0, min(1.0, pt[10] / max(0.05, pt[11])))
                alive_particles.append(pt)
                render_particles.append((pt[0], pt[1], pt[2], pt[3], pt[4], pt[6] * (0.55 + 0.45 * alpha), pt[7], pt[8], pt[9], alpha))
            self._particles = alive_particles

            return {
                "cursor_xy": cursor_xy,
                "drag_offset": (self._drag_ox + shake_x, self._drag_oy + shake_y),
                "eye_look": (look_dx, look_dy),
                "is_dragging": self._rm_dragging,
                "pet_present": self._pet_present,
                "particles": render_particles,
                "portal_flash": self._portal_flash,
                "portal_y": self._portal_y,
                "cracks": self._portal_cracks,
                "micro_expr": self._micro_expr,
                "squash_xy": (self._squash_x, self._squash_y),
            }

    def observe_person_presence(
        self,
        has_person: bool,
        has_phone: bool = False,
        *,
        person_conf: float = 0.0,
        phone_conf: float = 0.0,
        activate_hits: int = 2,
        standby_hits: int = 5,
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        """端侧 NPU 翻转感知状态机：镜头对人 -> 自动激活专注计时；没对人 -> 待机静默纯电子宠物。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            self._last_person_conf = round(float(person_conf), 3)
            self._last_phone_conf = round(float(phone_conf), 3)
            if not self._auto_presence or self._dark_sleep_active:
                return {
                    "changed": False,
                    "presence_active": self._presence_active,
                    "phone_alert_candidate": False,
                }

            changed = False
            phone_alert_candidate = False
            if has_person:
                self._absent_hits = 0
                self._person_hits += 1
                if not self._presence_active and self._person_hits >= max(1, int(activate_hits)):
                    self._presence_active = True
                    self._resume_focus_clock_locked(now)
                    self._visual_state = "focusing"
                    self._label = "脱机专注中" if self._mode == "standalone" else STATE_LABELS_ZH["focusing"]
                    if self._mode == "pc_sync" and self._pet_present:
                        # 核心规则：相机开始对人时，若小瑞正放在松果上则自动破壁跳回主屏！
                        self._pet_present = False
                        self._rm_dragging = False
                        self._portal_exit_seq += 1
                        self._portal_exit_reason = "camera_person_jump"
                        self._portal_exit_y = int((self._screen_h or 480) * 0.5)
                        self._spawn_portal_particles_locked(
                            origin_x=14.0,
                            origin_y=float(self._portal_exit_y),
                            direction=-1,
                            accent=(16, 185, 129),
                            count=30,
                        )
                        self._bubble_text = "开始专注啦，我先回主屏陪你~"
                    else:
                        self._bubble_text = "看到你啦，专注计时开始！"
                    self._last_update_ts = time.time()
                    self.changed_event.set()
                    changed = True

                if self._presence_active and self._mode == "standalone":
                    if has_phone:
                        self._no_phone_hits = 0
                        self._phone_hits += 1
                        if self._phone_hits >= 2:
                            phone_alert_candidate = True
                    else:
                        self._phone_hits = 0
                        self._no_phone_hits += 1
                        if self._visual_state == "phone_alert" and self._no_phone_hits >= 2:
                            self._visual_state = "focusing"
                            self._label = "脱机专注中"
                            self._bubble_text = "放下手机啦 · 继续稳步专注！"
                            self._last_update_ts = time.time()
                            self.changed_event.set()
                            changed = True
            else:
                self._person_hits = 0
                self._phone_hits = 0
                self._no_phone_hits = 0
                self._absent_hits += 1
                if self._presence_active and self._absent_hits >= max(1, int(standby_hits)) and now >= self._pc_override_until:
                    self._pause_focus_clock_locked(now)
                    self._presence_active = False
                    self._visual_state = "idle"
                    self._label = "小瑞在线"
                    self._bubble_text = "休息一下，戳我看看屏幕，翻面继续专注~"
                    self._last_update_ts = time.time()
                    self.changed_event.set()
                    changed = True

            return {
                "changed": changed,
                "presence_active": self._presence_active,
                "phone_alert_candidate": phone_alert_candidate,
            }

    def observe_ambient_luma(self, mean_luma: float, *, dark_threshold: float = 26.0, wake_threshold: float = 42.0) -> bool:
        """物理光感自动暗房睡觉彩蛋：关灯骤暗 (<26) 连续 2 次隐去一切文字切纯净吹泡泡睡觉，开灯 (>42) 自动醒来。"""
        val = float(mean_luma)
        now = time.monotonic()
        with self._lock:
            if val < dark_threshold:
                self._dark_hits += 1
                if self._dark_hits >= 2 and not self._dark_sleep_active:
                    self._pre_sleep_state = self._visual_state
                    self._pause_focus_clock_locked(now)
                    self._dark_sleep_active = True
                    self._pet_present = True  # 暗房关灯彩蛋：保证小瑞一定出现在桌角微光屏上吹泡泡睡觉
                    self._visual_state = "drowsy"
                    self._show_chrome = False
                    self._label = ""
                    self._bubble_text = ""
                    self._last_update_ts = time.time()
                    self.changed_event.set()
                    return True
            elif val > wake_threshold:
                self._dark_hits = 0
                if self._dark_sleep_active:
                    self._dark_sleep_active = False
                    self._show_chrome = True
                    if self._presence_active:
                        self._resume_focus_clock_locked(now)
                        self._visual_state = self._pre_sleep_state if self._pre_sleep_state != "drowsy" else "focusing"
                        self._label = STATE_LABELS_ZH[self._visual_state]
                        self._bubble_text = STATE_DEFAULT_BUBBLES[self._visual_state]
                    else:
                        self._visual_state = "idle"
                        self._label = "纯电子宠物 · 待机中"
                        self._bubble_text = "电子宠物待机中 · 镜头对人自动专注"
                    self._last_update_ts = time.time()
                    self.changed_event.set()
                    return True
            else:
                if not self._dark_sleep_active:
                    self._dark_hits = 0
            return False

    def wake_from_dark_sleep(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if not self._dark_sleep_active:
                return False
            self._dark_sleep_active = False
            self._dark_hits = 0
            self._show_chrome = True
            if self._presence_active:
                self._resume_focus_clock_locked(now)
                self._visual_state = self._pre_sleep_state if self._pre_sleep_state != "drowsy" else "focusing"
                self._label = STATE_LABELS_ZH[self._visual_state]
                self._bubble_text = STATE_DEFAULT_BUBBLES[self._visual_state]
            else:
                self._visual_state = "idle"
                self._label = "纯电子宠物 · 待机中"
                self._bubble_text = "电子宠物待机中 · 镜头对人自动专注"
            self._last_update_ts = time.time()
            self.changed_event.set()
            return True

    def update_state(
        self,
        *,
        visual_state: Optional[str] = None,
        label: Optional[str] = None,
        bubble_text: Optional[str] = None,
        focus_minutes: Optional[float] = None,
        mode: Optional[str] = None,
        show_chrome: Optional[bool] = None,
        model_badge: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if model_badge is not None:
                self._model_badge = str(model_badge).strip()[:28]
            if show_chrome is not None:
                self._show_chrome = bool(show_chrome)
                self._dark_sleep_active = (not self._show_chrome) and (normalize_pet_state(visual_state or self._visual_state) == "drowsy")
            elif self._dark_sleep_active:
                return self.get_status()

            norm_vs = normalize_pet_state(visual_state) if visual_state is not None else None
            # 开启翻转感知且镜头未对人（纯电子宠物待机）时：忽略 PC 常规 focusing/idle 心跳（即使携带 mode），仅放行明确动作/演练状态
            if self._auto_presence and (not self._presence_active) and show_chrome is None:
                if mode is not None:
                    m = str(mode).strip().lower()
                    if m in ("pc_sync", "standalone"):
                        self._mode = m
                if norm_vs in (None, "idle", "focusing"):
                    self._visual_state = "idle"
                    self._label = "小助手 · 待机"
                    return self.get_status()
                if norm_vs in ("phone_alert", "thumb_bookmark", "palm_mute", "away_shield", "speaking", "drowsy"):
                    self._pc_override_until = now + 6.0

            if norm_vs is not None:
                self._visual_state = norm_vs
            if label is not None:
                self._label = str(label).strip()[:32] or (STATE_LABELS_ZH[self._visual_state] if self._show_chrome else "")
            elif norm_vs is not None:
                self._label = STATE_LABELS_ZH[self._visual_state] if self._show_chrome else ""
            if bubble_text is not None:
                self._bubble_text = str(bubble_text).strip()[:64]
            elif norm_vs is not None:
                self._bubble_text = STATE_DEFAULT_BUBBLES[self._visual_state] if self._show_chrome else ""
            if focus_minutes is not None:
                try:
                    self._focus_minutes = max(0.0, float(focus_minutes))
                except (TypeError, ValueError):
                    pass
            if mode is not None:
                m = str(mode).strip().lower()
                if m in ("pc_sync", "standalone"):
                    self._mode = m
            self._last_update_ts = time.time()
            self.changed_event.set()
            return self.get_status()

    def toggle_mode(self) -> str:
        with self._lock:
            self._mode = "standalone" if self._mode == "pc_sync" else "pc_sync"
            if self._mode == "standalone":
                self._pet_present = True
            if not self._presence_active:
                self._visual_state = "idle"
                self._label = "纯电子宠物 · 待机中"
                self._bubble_text = (
                    "已切脱机模式 · 翻面镜头对人自动专注"
                    if self._mode == "standalone"
                    else "已切PC协同 · 翻面镜头对人自动专注"
                )
            elif self._mode == "standalone":
                self._visual_state = "focusing"
                self._label = "脱机专注中"
                self._bubble_text = "脱机专注中 · 不连电脑也陪你"
            else:
                self._visual_state = "focusing"
                self._label = STATE_LABELS_ZH["focusing"]
                self._bubble_text = "已切回 PC 专注 · 表情实时同步"
            self._last_update_ts = time.time()
            self.changed_event.set()
            return self._mode

    def get_focus_seconds(self, now_mono: Optional[float] = None) -> int:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            if self._auto_presence:
                live = max(0.0, now - self._focus_segment_start) if self._focus_segment_start is not None else 0.0
                return max(0, int(round(self._focus_accum_s + live)))
            if self._mode == "standalone":
                return max(0, int(now - self._started_mono))
            if self._focus_minutes > 0:
                return int(round(self._focus_minutes * 60.0))
            return max(0, int(now - self._started_mono))

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            f_sec = self.get_focus_seconds()
            return {
                "ok": True,
                "screen_enabled": self._screen_enabled,
                "screen_w": self._screen_w,
                "screen_h": self._screen_h,
                "visual_state": self._visual_state,
                "label": self._label,
                "bubble_text": self._bubble_text,
                "standalone_mode": self._mode == "standalone",
                "standalone_silent": self._standalone_silent,
                "show_chrome": self._show_chrome,
                "dark_sleep_active": self._dark_sleep_active,
                "auto_presence": self._auto_presence,
                "presence_active": self._presence_active,
                "pet_standby": not self._presence_active,
                "npu_ready": self._npu_ready,
                "person_conf": self._last_person_conf,
                "phone_conf": self._last_phone_conf,
                "poke_seq": self._poke_idx,
                "remote_mouse_active": self._rm_active,
                "pet_present": self._pet_present,
                "portal_exit_seq": self._portal_exit_seq,
                "portal_exit_reason": self._portal_exit_reason,
                "portal_exit_y": self._portal_exit_y,
                "portal_exit_vx": self._portal_exit_vx,
                "portal_exit_vy": self._portal_exit_vy,
                "model_badge": self._model_badge,
                "mode": self._mode,
                "ui_fps": self._ui_fps,
                "focus_seconds": f_sec,
                "focus_minutes": round(f_sec / 60.0, 1),
                "last_update_ts": round(self._last_update_ts, 2),
            }


# ---------------------------------------------------------------------------
# Standalone Audio Chime & MiniCPM-V-4.7-1B Unplugged Study Monitor
# ---------------------------------------------------------------------------

def _ensure_gentle_chime_wav(path: Path = ALERT_WAV_FILE) -> Path:
    if path.is_file() and path.stat().st_size > 1000:
        return path
    sr = 24000
    segments = [(659.25, 0.08), (0.0, 0.03), (523.25, 0.12), (0.0, 0.03), (783.99, 0.14)]
    pcm = bytearray()
    for freq, dur in segments:
        n = int(sr * dur)
        for i in range(n):
            if freq <= 0.0:
                val = 0
            else:
                env = min(1.0, i / 160.0, (n - i) / 160.0)
                val = int(9500 * env * math.sin(2.0 * math.pi * freq * i / sr))
            pcm.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return path


def play_board_gentle_chime() -> bool:
    """板端播放柔和提示音（`aplay -D plughw:0,1` 优先，离线/无喇叭静默降级）。"""
    try:
        wav = _ensure_gentle_chime_wav()
        for cmd in (["aplay", "-D", "plughw:0,1", "-q", str(wav)], ["aplay", "-q", str(wav)]):
            try:
                proc = subprocess.run(cmd, timeout=3.0, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if proc.returncode == 0:
                    return True
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                continue
    except Exception:
        pass
    return False


def _read_board_api_key() -> str:
    env_k = (os.environ.get("MODELBEST_API_KEY") or "").strip()
    if env_k:
        return env_k
    try:
        if BOARD_API_KEY_FILE.is_file():
            return BOARD_API_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _frame_gray_signature(jpeg_bytes: bytes) -> List[int]:
    with Image.open(io.BytesIO(jpeg_bytes)) as im:
        g = im.convert("L").resize((48, 36))
        return list(g.getdata())


def _frame_mean_luma(jpeg_bytes: bytes) -> float:
    with Image.open(io.BytesIO(jpeg_bytes)) as im:
        g = im.convert("L").resize((32, 18))
        vals = list(g.getdata())
        return (sum(vals) / float(len(vals))) if vals else 128.0


def _signature_diff(a: Sequence[int], b: Sequence[int]) -> float:
    if not a or len(a) != len(b):
        return 99.0
    return sum(abs(x - y) for x, y in zip(a, b)) / float(len(a))


def analyze_standalone_frame_cloud(jpeg_bytes: bytes, *, timeout_s: float = 8.0) -> Optional[Dict[str, Any]]:
    """脱机自习模式直连云端 MiniCPM-V-4.7-1B（仅读 `/root/.modelbest_api_key`，断网静默返回 None）。"""
    api_key = _read_board_api_key()
    if not api_key:
        return None
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    payload = {
        "model": STANDALONE_VLM_MODEL,
        "temperature": 0.1,
        "max_tokens": 160,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "你是脱机桌宠自习哨兵，请判断画面中的人是否在专注学习/看书，还是在低头玩手机、犯困或已离座。"
                            "只输出 JSON：{\"state\":\"focusing|phone_alert|drowsy|away_shield\",\"note\":\"12字以内中文\"}"
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
    }
    req = urllib.request.Request(
        MAP_CHAT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = str((data.get("choices") or [{}])[0].get("message", {}).get("content", ""))
        m = re.search(r"\{.*\}", content, flags=re.S)
        if not m:
            return None
        parsed = json.loads(m.group(0))
        return {
            "visual_state": normalize_pet_state(str(parsed.get("state") or "focusing")),
            "note": str(parsed.get("note") or "").strip()[:24],
        }
    except Exception:
        return None


# ---------------------------------------------------------------------------
# HTTP Server Factory (:8776 Compatible + /pet/state & /pet/status)
# ---------------------------------------------------------------------------

class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_pet_daemon_server(
    manager: CameraStreamManager,
    pet_store: PetStateStore,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    shutdown_evt: Optional[threading.Event] = None,
) -> ThreadingHTTPServer:
    class PetCamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("HTTP %s - " + fmt, self.address_string(), *args)

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0 or length > 65536:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path == "/release":
                self._send_json(200, manager.release())
                return
            if path == "/pet/state":
                body = self._read_json_body()
                updated = pet_store.update_state(
                    visual_state=body.get("visual_state"),
                    label=body.get("label"),
                    bubble_text=body.get("bubble_text"),
                    focus_minutes=body.get("focus_minutes"),
                    mode=body.get("mode"),
                    show_chrome=body.get("show_chrome"),
                    model_badge=body.get("model_badge"),
                )
                self._send_json(200, updated)
                return
            if path == "/pet/portal":
                body = self._read_json_body()
                updated = pet_store.handle_portal_action(
                    str(body.get("action") or "enter"),
                    entry_y=int(body.get("entry_y", 240) or 240),
                    visual_state=body.get("visual_state"),
                    pet_present=body.get("pet_present"),
                    vx=float(body.get("vx", 0.0) or 0.0),
                    vy=float(body.get("vy", 0.0) or 0.0),
                )
                self._send_json(200, updated)
                return
            if path == "/shutdown-handoff":
                self._send_json(200, {"ok": True, "handoff": True})
                if shutdown_evt is not None:
                    shutdown_evt.set()
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/health":
                h = manager.get_health()
                ps = pet_store.get_status()
                h["pet_screen_enabled"] = ps["screen_enabled"]
                h["visual_state"] = ps["visual_state"]
                h["standalone_mode"] = ps["standalone_mode"]
                h["presence_active"] = ps["presence_active"]
                h["pet_standby"] = ps["pet_standby"]
                self._send_json(200, h)
                return

            if path == "/pet/status":
                self._send_json(200, pet_store.get_status())
                return

            if path == "/pet/screen.jpg":
                jpg = pet_store.request_lcd_snapshot(timeout_s=1.5)
                if not jpg:
                    self._send_json(503, {"ok": False, "error": "LCD screen frame unavailable"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(jpg)
                return

            if path == "/pet/screen_stream":
                seq = pet_store.subscribe_lcd_stream()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        seq, frame_jpg = pet_store.wait_next_lcd_frame(seq, timeout_s=1.5)
                        if frame_jpg:
                            hdr = (
                                b"--frame\r\nContent-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(frame_jpg)}\r\n\r\n".encode("ascii")
                            )
                            self.wfile.write(hdr)
                            self.wfile.write(frame_jpg)
                            self.wfile.write(b"\r\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    pet_store.unsubscribe_lcd_stream()
                return

            if path == "/release":
                self._send_json(200, manager.release())
                return

            if path == "/snapshot":
                try:
                    q = int((qs.get("quality") or [str(DEFAULT_SNAPSHOT_QUALITY)])[0])
                    w = int((qs.get("width") or [str(manager.width)])[0])
                    h = int((qs.get("height") or [str(manager.height)])[0])
                except ValueError:
                    q, w, h = DEFAULT_SNAPSHOT_QUALITY, manager.width, manager.height
                try:
                    jpg, meta = manager.capture_snapshot(quality=q, width=w, height=h)
                except Exception as exc:
                    self._send_json(503, {"ok": False, "error": str(exc)})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Width", str(meta.get("width", w)))
                self.send_header("X-Height", str(meta.get("height", h)))
                self.send_header("X-Capture-Ms", str(meta.get("capture_ms", 0)))
                self.send_header("X-Hot-Capture", "1" if meta.get("hot_capture") else "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(jpg)
                return

            if path == "/stream":
                epoch = manager.subscribe_stream()
                try:
                    seq, first_jpg, err = manager.wait_first_frame(epoch, timeout_s=4.5)
                    if first_jpg is None:
                        self._send_json(503, {"ok": False, "error": err or "Camera stream unavailable"})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    def _write_frame(data: bytes) -> None:
                        hdr = (
                            b"--frame\r\nContent-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                        )
                        self.wfile.write(hdr)
                        self.wfile.write(data)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()

                    _write_frame(first_jpg)
                    while True:
                        seq, frame_jpg, keep = manager.wait_next_frame(seq, epoch, timeout_s=1.5)
                        if not keep:
                            break
                        if frame_jpg is not None:
                            _write_frame(frame_jpg)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    manager.unsubscribe_stream()
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

    return _ReusableThreadingHTTPServer((host, int(port)), PetCamHandler)


# ---------------------------------------------------------------------------
# Physical Screen & Standalone Study Loop (Runs on Main Thread in --with-screen)
# ---------------------------------------------------------------------------

def _open_display_with_retry(attempts: int = 6, delay_s: float = 0.8) -> Any:
    from maix import display

    last_exc: Optional[BaseException] = None
    for idx in range(max(1, attempts)):
        try:
            return display.Display()
        except Exception as exc:
            last_exc = exc
            if idx + 1 < attempts:
                time.sleep(delay_s)
    assert last_exc is not None
    raise last_exc


def _pil_to_maix_image(pil_rgb: Image.Image) -> Any:
    from maix import image

    rgb = pil_rgb if pil_rgb.mode == "RGB" else pil_rgb.convert("RGB")
    return image.from_bytes(rgb.width, rgb.height, image.Format.FMT_RGB888, rgb.tobytes())


def _run_standalone_study_worker(
    manager: CameraStreamManager,
    pet_store: PetStateStore,
    shutdown_evt: threading.Event,
) -> None:
    """脱机独立自习后台监测线程（仅在 `mode == 'standalone'` 时每 5s 轻量抓 1 帧并立刻关相机）。"""
    prev_sig: Optional[List[int]] = None
    last_vlm_ts = 0.0
    last_alert_sound_ts = 0.0
    while not shutdown_evt.is_set():
        st = pet_store.get_status()
        if not st.get("standalone_mode"):
            prev_sig = None
            shutdown_evt.wait(0.8)
            continue

        try:
            jpg, _meta = manager.capture_snapshot(quality=72, width=640, height=360, timeout_s=4.0)
            sig = _frame_gray_signature(jpg)
            mean_luma = (sum(sig) / float(len(sig))) if sig else 128.0
            pet_store.observe_ambient_luma(mean_luma)
            if pet_store.get_status().get("dark_sleep_active"):
                shutdown_evt.wait(2.0)
                continue
            if mean_luma < 26.0:
                # 首次检测到关灯骤暗：0.6s 快速二次确认，确保脱机态关灯 1.5s 内顺滑入睡
                shutdown_evt.wait(0.6)
                continue
            diff = _signature_diff(prev_sig, sig) if prev_sig is not None else 20.0
            prev_sig = sig
            now = time.monotonic()

            if diff >= 6.5 or (now - last_vlm_ts) >= 18.0:
                last_vlm_ts = now
                res = analyze_standalone_frame_cloud(jpg, timeout_s=8.0)
                if res is not None:
                    vs = res["visual_state"]
                    note = res["note"] or STATE_DEFAULT_BUBBLES.get(vs, "")
                    pet_store.update_state(visual_state=vs, bubble_text=note, model_badge="MiniCPM-V 1B")
                    if vs == "phone_alert" and not st.get("standalone_silent", True) and (now - last_alert_sound_ts) >= 12.0:
                        last_alert_sound_ts = now
                        threading.Thread(target=play_board_gentle_chime, daemon=True).start()
                elif diff >= 12.0:
                    pet_store.update_state(visual_state="focusing", bubble_text="离线护航中 · 检测到桌面活动")
        except Exception as exc:
            log.debug("Standalone sample skipped: %s", exc)

        shutdown_evt.wait(5.0)


def _run_remote_mouse_udp_worker(
    pet_store: PetStateStore,
    shutdown_evt: threading.Event,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_MOUSE_UDP_PORT,
) -> None:
    """监听 UDP `:8777` 接收来自 PC 主机的无感跨屏鼠标坐标与按键包（<0.5ms 极低延迟）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, int(port)))
        sock.settimeout(0.25)
        log.info("Remote mouse UDP listener ready on %s:%d", host, int(port))
        while not shutdown_evt.is_set():
            try:
                data, _addr = sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                pkt = json.loads(data.decode("utf-8", errors="ignore"))
                if isinstance(pkt, dict):
                    pet_store.update_remote_mouse(
                        active=bool(pkt.get("a", 0)),
                        x=int(pkt.get("x", 0)),
                        y=int(pkt.get("y", 0)),
                        left_down=bool(pkt.get("l", 0)),
                        right_down=bool(pkt.get("r", 0)),
                    )
            except Exception:
                continue
    except OSError as exc:
        log.warning("Remote mouse UDP listener skipped on port %d: %s", int(port), exc)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _run_screen_loop(
    manager: CameraStreamManager,
    pet_store: PetStateStore,
    shutdown_evt: threading.Event,
    *,
    enable_touch: bool = True,
) -> bool:
    """主线程物理彩屏 30 FPS 丝滑超萌小瑞渲染 + 零延迟触控循环；返回 True 表示用户主动退出。"""
    disp = None
    ts = None
    user_exited = False
    try:
        from maix import app as maix_app, image as maix_image

        disp = _open_display_with_retry()
        sw = int(disp.width()) if hasattr(disp, "width") and disp.width() > 0 else 640
        sh = int(disp.height()) if hasattr(disp, "height") and disp.height() > 0 else 480
        pet_store.set_screen_info(True, sw, sh)
        if enable_touch:
            try:
                from maix import touchscreen

                ts = touchscreen.TouchScreen()
            except Exception as exc:
                log.warning("TouchScreen init skipped: %s", exc)
                ts = None

        compositor = BoardFastCompositor(sw, sh)
        layout = compute_board_touch_layout(sw, sh)
        frame_budget = 1.0 / DEFAULT_UI_FPS
        phase = 0.0
        last_t = time.monotonic()
        next_blink = last_t + 3.2
        blinking = False
        blink_phase = 0.0
        touch_down = False
        touch_down_ts = 0.0
        last_touch_xy = (0, 0)
        fps_window: Deque[float] = deque(maxlen=30)
        last_fps_report = last_t

        while not shutdown_evt.is_set():
            frame_t0 = time.monotonic()
            try:
                if maix_app.need_exit():
                    shutdown_evt.set()
                    break
            except Exception:
                pass

            dt = min(0.12, max(0.008, frame_t0 - last_t))
            last_t = frame_t0
            phase += dt

            # 丝滑自然眨眼（30fps 下 180ms 约 5~6 帧连续闭合睁开）
            if not blinking and frame_t0 >= next_blink:
                blinking = True
                blink_phase = 0.0
            if blinking:
                blink_phase += dt / 0.18
                if blink_phase >= 1.0:
                    blinking = False
                    blink_closed = 0.0
                    next_blink = frame_t0 + 3.4
                else:
                    blink_closed = math.sin(blink_phase * math.pi)
            else:
                blink_closed = 0.0

            # 30Hz 即时触控：左上切模式 / 右上退出 / 中央轻戳小瑞互动（暗房睡眠轻点即醒）
            if ts is not None:
                try:
                    tx, ty, pressed = ts.read()
                    if pressed:
                        last_touch_xy = (int(tx), int(ty))
                        if not touch_down:
                            touch_down = True
                            touch_down_ts = frame_t0
                        elif (frame_t0 - touch_down_ts) >= 2.5:
                            user_exited = True
                            shutdown_evt.set()
                            break
                    elif touch_down:
                        touch_down = False
                        if pet_store.wake_from_dark_sleep():
                            pass
                        else:
                            ux, uy = last_touch_xy
                            ex0, ey0, ex1, ey1 = layout["exit_btn"]
                            mx0, my0, mx1, my1 = layout["mode_btn"]
                            if ex0 - 16 <= ux <= ex1 + 16 and 0 <= uy <= ey1 + 20:
                                user_exited = True
                                shutdown_evt.set()
                                break
                            elif mx0 - 16 <= ux <= mx1 + 28 and 0 <= uy <= my1 + 20:
                                pet_store.toggle_mode()
                            else:
                                pet_store.trigger_poke()
                except Exception:
                    pass

            st = pet_store.get_status()
            rm_phys = pet_store.step_remote_mouse_physics(dt, sw, sh, layout, now_mono=frame_t0)
            poke_boost, poke_bubble = pet_store.get_poke_state(frame_t0)
            show_chrome = bool(st.get("show_chrome", True))
            eff_bubble = poke_bubble if (poke_bubble and show_chrome) else st["bubble_text"]

            maix_frame = compositor.render_maix_frame(
                maix_image,
                visual_state=st["visual_state"],
                label=st["label"],
                bubble_text=eff_bubble,
                focus_seconds=pet_store.get_focus_seconds(),
                mode=st["mode"],
                phase=phase,
                blink_closed=blink_closed,
                show_chrome=show_chrome,
                poke_boost=poke_boost if show_chrome else 0.0,
                presence_active=bool(st.get("presence_active", True)),
                cursor_xy=rm_phys["cursor_xy"],
                drag_offset=rm_phys["drag_offset"],
                eye_look=rm_phys["eye_look"],
                is_dragging=bool(rm_phys["is_dragging"]),
                pet_present=bool(rm_phys["pet_present"]),
                particles=rm_phys["particles"],
                portal_flash=float(rm_phys["portal_flash"]),
                portal_y=float(rm_phys["portal_y"]),
                cracks=rm_phys["cracks"],
                micro_expr=str(rm_phys.get("micro_expr") or ""),
                squash_xy=rm_phys.get("squash_xy", (1.0, 1.0)),
                model_badge=str(st.get("model_badge") or ""),
            )
            disp.show(maix_frame)
            if pet_store.wants_lcd_capture():
                try:
                    enc = maix_frame.to_jpeg(quality=85)
                    pet_store.publish_lcd_jpeg(enc.to_bytes() if hasattr(enc, "to_bytes") else bytes(enc))
                except Exception:
                    pass

            frame_t1 = time.monotonic()
            fps_window.append(frame_t1)
            if (frame_t1 - last_fps_report) >= 1.0 and len(fps_window) >= 4:
                span = fps_window[-1] - fps_window[0]
                if span > 0.05:
                    pet_store.set_ui_fps((len(fps_window) - 1) / span)
                last_fps_report = frame_t1

            # 精准 30 FPS 帧预算控速：PC 推送立即唤醒，空闲期仅休眠剩余毫秒
            rem = frame_budget - (frame_t1 - frame_t0)
            if rem > 0.002:
                pet_store.changed_event.wait(timeout=rem)
            pet_store.changed_event.clear()

    except Exception as exc:
        log.error("Board screen loop failed: %s", exc)
        try:
            ERROR_LOG_FILE.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} screen_loop error: {exc}\n", encoding="utf-8")
        except OSError:
            pass
    finally:
        pet_store.set_screen_info(False, 0, 0)
        pet_store.set_ui_fps(0.0)
        if disp is not None:
            try:
                disp.close()
            except Exception:
                pass
    return user_exited


def request_existing_daemon_handoff(port: int = DEFAULT_PORT, timeout_s: float = 1.0) -> bool:
    """优雅请求旧的无头 `:8776` 守护让出端口，便于实体屏统一进程零冲突接管。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for path in ("/release", "/shutdown-handoff"):
        req = urllib.request.Request(f"http://127.0.0.1:{int(port)}{path}", data=b"", method="POST")
        try:
            with opener.open(req, timeout=timeout_s):
                pass
        except Exception:
            pass
    time.sleep(0.35)
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="FlowSentinel 松果实体屏超萌小瑞 + :8776 统一相机网关")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    ap.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    ap.add_argument("--fps", type=float, default=DEFAULT_TARGET_FPS)
    ap.add_argument("--with-screen", action="store_true", help="开启松果实体彩屏超萌小瑞与触控自习模式")
    ap.add_argument("--mouse-udp-port", type=int, default=DEFAULT_MOUSE_UDP_PORT, help="接收 PC 跨屏鼠标的 UDP 端口")
    ap.add_argument("--standalone", action="store_true", help="启动即进入脱机独立自习模式")
    ap.add_argument("--no-auto-presence", action="store_true", help="关闭端侧 NPU 翻转对人自动激活专注计时")
    ap.add_argument("--handoff-port", action="store_true", help="启动前优雅请求本机旧 :8776 守护让出端口")
    ap.add_argument("--respawn-headless-on-exit", action="store_true", help="用户点击退出实体屏后自动在后台续跑无头 :8776")
    ap.add_argument("--verbose", action="store_true")
    raw_argv = [a for a in (sys.argv[1:] if argv is None else list(argv)) if a != ""]
    args, _ = ap.parse_known_args(raw_argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.handoff_port:
        request_existing_daemon_handoff(port=args.port)

    global _MAIX_PRELOAD_STARTED
    _MAIX_PRELOAD_STARTED = True
    _MAIX_READY_EVENT.clear()

    auto_presence = bool(args.with_screen and not args.no_auto_presence)
    manager = CameraStreamManager(width=args.width, height=args.height, target_fps=args.fps)
    pet_store = PetStateStore(auto_presence=auto_presence)
    manager._on_luma_sample = pet_store.observe_ambient_luma
    if args.standalone:
        pet_store.update_state(mode="standalone")

    shutdown_evt = threading.Event()
    server = create_pet_daemon_server(manager, pet_store, host=args.host, port=args.port, shutdown_evt=shutdown_evt)
    srv_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="flow-pet-http",
        daemon=True,
    )
    srv_thread.start()

    try:
        from maix import camera as _c, display as _d, image as _i  # noqa: F401
    except ImportError:
        pass
    finally:
        _MAIX_READY_EVENT.set()

    def _handle_sig(_signum: int, _frame: Any) -> None:
        shutdown_evt.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_sig)
            except (ValueError, OSError):
                pass

    if auto_presence:
        detector = OnDevicePresenceDetector()
        vlm_in_flight = threading.Event()
        last_cloud_ts = [0.0]
        last_alert_sound_ts = [0.0]

        def _async_standalone_vlm(jpg_bytes: bytes) -> None:
            try:
                res = analyze_standalone_frame_cloud(jpg_bytes, timeout_s=8.0)
                st_now = pet_store.get_status()
                if not st_now.get("presence_active") or st_now.get("dark_sleep_active"):
                    return
                if res is not None:
                    vs = res["visual_state"]
                    note = res["note"] or STATE_DEFAULT_BUBBLES.get(vs, "")
                    pet_store.update_state(visual_state=vs, bubble_text=note, model_badge="MiniCPM-V 1B")
                    if vs == "phone_alert" and not st_now.get("standalone_silent", True) and (time.monotonic() - last_alert_sound_ts[0]) >= 12.0:
                        last_alert_sound_ts[0] = time.monotonic()
                        threading.Thread(target=play_board_gentle_chime, daemon=True).start()
                else:
                    # 断网兜底：端侧 NPU 已确认手持手机，直接离线红脸提醒！
                    pet_store.update_state(visual_state="phone_alert", bubble_text="别刷手机啦！快回来看书")
            finally:
                vlm_in_flight.clear()

        def _on_sense_frame(frame: Any, luma: float) -> None:
            if luma < 20.0:
                return
            det_res = detector.detect_frame(frame)
            if det_res is None:
                return
            pet_store.set_npu_ready(True)
            obs = pet_store.observe_person_presence(
                bool(det_res["has_person"]),
                bool(det_res["has_phone"]),
                person_conf=float(det_res["person_conf"]),
                phone_conf=float(det_res["phone_conf"]),
            )
            if obs.get("phone_alert_candidate") and not vlm_in_flight.is_set():
                now_m = time.monotonic()
                if (now_m - last_cloud_ts[0]) >= 6.0:
                    last_cloud_ts[0] = now_m
                    vlm_in_flight.set()
                    try:
                        jpg = _encode_image_jpeg(frame, 72)
                        threading.Thread(target=_async_standalone_vlm, args=(jpg,), daemon=True).start()
                    except Exception:
                        vlm_in_flight.clear()

        manager.enable_background_sense(_on_sense_frame)

        def _sense_watchdog() -> None:
            while not shutdown_evt.is_set():
                shutdown_evt.wait(2.5)
                if shutdown_evt.is_set():
                    break
                if not manager._sense_enabled and not manager.get_health().get("cam_open"):
                    manager.enable_background_sense(_on_sense_frame)

        threading.Thread(target=_sense_watchdog, name="flow-sense-watchdog", daemon=True).start()
    else:
        standalone_thread = threading.Thread(
            target=_run_standalone_study_worker,
            args=(manager, pet_store, shutdown_evt),
            name="flow-standalone-study",
            daemon=True,
        )
        standalone_thread.start()

    user_exited = False
    try:
        if args.with_screen:
            threading.Thread(
                target=_run_remote_mouse_udp_worker,
                args=(pet_store, shutdown_evt),
                kwargs={"host": args.host, "port": args.mouse_udp_port},
                name="flow-remote-mouse-udp",
                daemon=True,
            ).start()
            user_exited = _run_screen_loop(manager, pet_store, shutdown_evt, enable_touch=True)
        else:
            while not shutdown_evt.is_set() and srv_thread.is_alive():
                shutdown_evt.wait(timeout=0.5)
    finally:
        shutdown_evt.set()
        server.shutdown()
        srv_thread.join(timeout=3.0)
        manager.release()
        server.server_close()

    if user_exited and args.respawn_headless_on_exit:
        try:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--port", str(args.port)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
