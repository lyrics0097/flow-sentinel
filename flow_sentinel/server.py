# -*- coding: utf-8 -*-
"""松果心流副驾 · FlowSentinel FastAPI 服务（独立监听 `:8795`）。

完整实现前后端共享契约（独立数据目录隔离，静态托管 `web/` 响应头强制 `Cache-Control: no-store`）。
"""
from __future__ import annotations

import argparse
import base64
import copy
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, Optional, Tuple

from fastapi import Body, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .board_camera import BoardCameraClient, BoardCameraOfflineError
from .cross_screen_mouse import CrossScreenMouseBridge
from .engine import FlowSentinelEngine
from .gate import AntiFalsePositiveGuard, LocalCloudGate
from .notifier import SilentNotifier
from .os_context import OSController
from .pc_webcam import PCWebcamClient
from .vlm_client import FlowVLMClient, VLMConfig

PKG_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PKG_ROOT / "web"
DEFAULT_DATA_DIR = PKG_ROOT / "runtime_data"

SAFE_AUDIO_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,120}\.wav$")
SAFE_BOOKMARK_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,48}$")
SAFE_WEB_ASSET_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}\.(html|css|js|svg|png|ico|webp)$")

DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap per server.log
DEFAULT_LOG_BACKUP_COUNT = 1

QUIET_ACCESS_LOG_PATHS: FrozenSet[str] = frozenset(
    {
        "/api/health",
        "/api/monitor/tick",
        "/api/settings",
        "/api/mascot/status",
        "/api/cross_mouse/status",
        "/api/camera/status",
        "/api/os/context",
        "/favicon.ico",
    }
)

_ACCESS_MSG_RE = re.compile(r'"(?P<method>[A-Z]+)\s+(?P<target>\S+)\s+HTTP/[^"]+"\s+(?P<status>\d{3})')


class QuietPollingAccessFilter(logging.Filter):
    """Suppress noisy 2xx/3xx uvicorn.access records for high-frequency polling endpoints.

    All 4xx/5xx responses, write methods (POST/PUT/DELETE), and business endpoints
    continue to be logged normally for diagnostics.
    """

    def __init__(
        self,
        quiet_paths: Optional[Iterable[str]] = None,
        *,
        quiet_methods: FrozenSet[str] = frozenset({"GET", "HEAD"}),
    ) -> None:
        super().__init__()
        self.quiet_paths: FrozenSet[str] = (
            frozenset(quiet_paths) if quiet_paths is not None else QUIET_ACCESS_LOG_PATHS
        )
        self.quiet_methods: FrozenSet[str] = quiet_methods

    @staticmethod
    def _extract_request_info(record: logging.LogRecord) -> Optional[Tuple[str, str, int]]:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            method = str(args[1]).upper()
            raw_target = str(args[2])
            path = raw_target.split("?", 1)[0]
            try:
                status = int(args[4])
            except (TypeError, ValueError):
                status = 0
            return method, path, status
        msg = record.getMessage()
        m = _ACCESS_MSG_RE.search(msg)
        if not m:
            return None
        method = m.group("method").upper()
        path = m.group("target").split("?", 1)[0]
        status = int(m.group("status"))
        return method, path, status

    def filter(self, record: logging.LogRecord) -> bool:
        info = self._extract_request_info(record)
        if info is None:
            return True
        method, path, status = info
        if method in self.quiet_methods and path in self.quiet_paths and 200 <= status < 400:
            return False
        return True


def install_quiet_access_log_filter(
    logger_name: str = "uvicorn.access",
    *,
    quiet_paths: Optional[Iterable[str]] = None,
) -> QuietPollingAccessFilter:
    """Idempotently attach QuietPollingAccessFilter onto uvicorn.access logger."""
    acc_logger = logging.getLogger(logger_name)
    for existing in acc_logger.filters:
        if isinstance(existing, QuietPollingAccessFilter):
            return existing
    flt = QuietPollingAccessFilter(quiet_paths=quiet_paths)
    acc_logger.addFilter(flt)
    return flt


def build_uvicorn_log_config(*, quiet_polling: bool = True) -> Dict[str, Any]:
    """Return a uvicorn logging config dict with QuietPollingAccessFilter wired in."""
    from uvicorn.config import LOGGING_CONFIG

    cfg = copy.deepcopy(LOGGING_CONFIG)
    if quiet_polling:
        cfg.setdefault("filters", {})["quiet_polling"] = {
            "()": "flow_sentinel.server.QuietPollingAccessFilter",
        }
        access_logger_cfg = cfg.setdefault("loggers", {}).setdefault(
            "uvicorn.access",
            {"handlers": ["access"], "level": "INFO", "propagate": False},
        )
        filters = list(access_logger_cfg.get("filters") or [])
        if "quiet_polling" not in filters:
            filters.append("quiet_polling")
        access_logger_cfg["filters"] = filters
    return cfg


class RotatingLogStream:
    """Thread-safe size-bounded text stream for redirecting stdout/stderr in pythonw launchers.

    Guarantees both active log and rotated backup stay strictly <= max_bytes (default 2 MiB),
    automatically compacting any pre-existing oversized log file on startup.
    """

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = DEFAULT_LOG_MAX_BYTES,
        backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self.encoding = encoding
        self.errors = errors
        self._lock = threading.RLock()
        self._fp: Optional[Any] = None
        self._cur_size: int = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._compact_oversized_on_init()
        self._open_append()

    def _backup_path(self, index: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{index}")

    def _compact_oversized_on_init(self) -> None:
        if not self.path.is_file():
            return
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size <= self.max_bytes:
            return
        tail_cap = min(self.max_bytes, max(4096, self.max_bytes // 4))
        tail_bytes = b""
        try:
            with open(self.path, "rb") as rf:
                rf.seek(max(0, size - tail_cap))
                tail_bytes = rf.read(tail_cap)
            nl = tail_bytes.find(b"\n")
            if nl != -1 and nl + 1 < len(tail_bytes):
                tail_bytes = tail_bytes[nl + 1 :]
        except OSError:
            tail_bytes = b""
        if self.backup_count >= 1 and tail_bytes:
            bak = self._backup_path(1)
            tmp_bak = self.path.with_name(f"{self.path.name}.1.tmp")
            try:
                tmp_bak.write_bytes(tail_bytes)
                os.replace(tmp_bak, bak)
            except OSError:
                try:
                    tmp_bak.unlink(missing_ok=True)
                except OSError:
                    pass
        try:
            with open(self.path, "wb") as wf:
                wf.truncate(0)
        except OSError:
            pass

    def _open_append(self) -> None:
        self._fp = open(self.path, "a", encoding=self.encoding, errors=self.errors, buffering=1)
        try:
            self._cur_size = int(self.path.stat().st_size)
        except OSError:
            self._cur_size = 0

    def _rotate_locked(self) -> None:
        if self._fp is not None:
            try:
                self._fp.flush()
                self._fp.close()
            except OSError:
                pass
            self._fp = None

        if self.backup_count <= 0:
            self._fp = open(self.path, "w", encoding=self.encoding, errors=self.errors, buffering=1)
            self._cur_size = 0
            return

        for idx in range(self.backup_count - 1, 0, -1):
            src = self._backup_path(idx)
            dst = self._backup_path(idx + 1)
            if src.exists():
                try:
                    os.replace(src, dst)
                except OSError:
                    pass

        dst1 = self._backup_path(1)
        rotated = False
        if self.path.exists():
            for _ in range(3):
                try:
                    os.replace(self.path, dst1)
                    rotated = True
                    break
                except OSError:
                    time.sleep(0.02)

        mode = "w" if not rotated else "a"
        self._fp = open(self.path, mode, encoding=self.encoding, errors=self.errors, buffering=1)
        self._cur_size = 0

    def write(self, data: str) -> int:
        if not data:
            return 0
        text = str(data)
        encoded_len = len(text.encode(self.encoding, errors=self.errors))
        with self._lock:
            if self._fp is None:
                self._open_append()
            if self._cur_size > 0 and (self._cur_size + encoded_len) > self.max_bytes:
                self._rotate_locked()
            if encoded_len > self.max_bytes:
                raw = text.encode(self.encoding, errors=self.errors)[-self.max_bytes :]
                text = raw.decode(self.encoding, errors="ignore")
                encoded_len = len(text.encode(self.encoding, errors=self.errors))
            assert self._fp is not None
            self._fp.write(text)
            self._cur_size += encoded_len
            return len(data)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        with self._lock:
            if self._fp is not None:
                try:
                    self._fp.flush()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                try:
                    self._fp.flush()
                    self._fp.close()
                except OSError:
                    pass
                self._fp = None

    def isatty(self) -> bool:
        return False

    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return True


class AnalyzeNowRequest(BaseModel):
    image_base64: Optional[str] = Field(default=None, max_length=16_000_000)
    capture_from_board: bool = True
    persona: Optional[str] = Field(default=None, max_length=24)
    auto_act: bool = False
    force_mock: bool = False


class BookmarkScreenRequest(BaseModel):
    screen_base64: Optional[str] = Field(default=None, max_length=24_000_000)
    note_hint: str = Field(default="", max_length=300)
    force_mock: bool = False


class MediaToggleRequest(BaseModel):
    dry_run: bool = False


class AwayFreezeRequest(BaseModel):
    dry_run: bool = False
    window_title: Optional[str] = Field(default=None, max_length=260)
    process_name: Optional[str] = Field(default=None, max_length=120)
    force_mock: bool = False


class SimulateScenarioRequest(BaseModel):
    scenario: str = Field(..., min_length=1, max_length=64)
    dry_run: bool = True


class SettingsUpdateRequest(BaseModel):
    persona: Optional[str] = Field(default=None, max_length=24)
    phone_alert_s: Optional[int] = Field(default=None, ge=10, le=60)
    away_freeze_s: Optional[int] = Field(default=None, ge=5, le=300)
    ephemeral_frames: Optional[bool] = None
    auto_os_actions: Optional[bool] = None
    vlm_enabled: Optional[bool] = None
    pc_webcam_enabled: Optional[bool] = None
    board_pet_screen_enabled: Optional[bool] = None
    silent_mode: Optional[bool] = None
    desktop_popup_enabled: Optional[bool] = None
    phone_push_enabled: Optional[bool] = None
    phone_notify_cooldown_s: Optional[int] = Field(default=None, ge=10, le=3600)
    desktop_notify_cooldown_s: Optional[int] = Field(default=None, ge=5, le=600)


class TestNotifyRequest(BaseModel):
    channel: str = Field(default="both", min_length=1, max_length=16)
    message: Optional[str] = Field(default=None, max_length=300)
    persona: Optional[str] = Field(default=None, max_length=24)
    dry_run: bool = False


class VoiceSpeakRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=300)
    timeout_s: float = Field(default=4.0, ge=0.5, le=15.0)


class MascotLaunchRequest(BaseModel):
    port: Optional[int] = Field(default=None, ge=1024, le=65535)
    dry_run: bool = False


class MascotDemoExpressionRequest(BaseModel):
    visual_state: str = Field(..., min_length=1, max_length=32)
    bubble_text: Optional[str] = Field(default=None, max_length=120)
    duration_s: float = Field(default=6.0, ge=0.5, le=60.0)


class CrossMouseConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    portal_edge: Optional[str] = Field(default=None, max_length=16)
    sensitivity: Optional[float] = Field(default=None, ge=0.15, le=3.0)


class PetPortalTransferRequest(BaseModel):
    target: str = Field(..., min_length=2, max_length=16)
    entry_y_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    reason: str = Field(default="manual_drag", max_length=48)
    vx: float = Field(default=0.0, ge=-6000.0, le=6000.0)
    vy: float = Field(default=0.0, ge=-6000.0, le=6000.0)


class MiniCPMPeekRequest(BaseModel):
    screen_base64: Optional[str] = Field(default=None, max_length=24_000_000)
    include_board_cam: bool = True
    persona: Optional[str] = Field(default=None, max_length=24)
    speak: bool = True
    force_mock: bool = False


def _decode_b64_image(raw_b64: str) -> bytes:
    try:
        payload = raw_b64.split(",")[-1].strip()
        raw = base64.b64decode(payload, validate=True)
        if not raw:
            raise ValueError("empty image bytes")
        return raw
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid base64 image: {exc}") from exc


def create_app(
    *,
    data_dir: Optional[Path] = None,
    vlm_config: Optional[VLMConfig] = None,
    vlm_client: Optional[FlowVLMClient] = None,
    board_camera: Optional[BoardCameraClient] = None,
    os_controller: Optional[OSController] = None,
    gate: Optional[LocalCloudGate] = None,
    fp_guard: Optional[AntiFalsePositiveGuard] = None,
    notifier: Optional[SilentNotifier] = None,
    pc_webcam: Optional[PCWebcamClient] = None,
    server_port: int = 8795,
    mascot_mutex_probe: Optional[Any] = None,
    mascot_launcher: Optional[Any] = None,
    mascot_stopper: Optional[Any] = None,
) -> FastAPI:
    target_dir = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
    engine = FlowSentinelEngine(
        data_dir=target_dir,
        vlm_config=vlm_config,
        vlm_client=vlm_client,
        board_camera=board_camera,
        os_controller=os_controller,
        gate=gate,
        fp_guard=fp_guard,
        notifier=notifier,
        pc_webcam=pc_webcam,
        server_port=server_port,
        mascot_mutex_probe=mascot_mutex_probe,
        mascot_launcher=mascot_launcher,
        mascot_stopper=mascot_stopper,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            bridge = getattr(_app.state, "cross_mouse", None)
            if bridge is not None:
                try:
                    bridge.stop()
                except Exception as exc:  # fallback(reason=best_effort_bridge_shutdown_on_lifespan_exit)
                    logging.getLogger("flow_sentinel.server").debug("CrossScreenMouseBridge stop skipped: %s", exc)
            engine.close()

    app = FastAPI(
        title="松果心流副驾 · FlowSentinel",
        version="1.0.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.engine = engine

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------ 1. 健康与相机路由
    @app.get("/api/health")
    def api_health() -> Dict[str, Any]:
        return engine.health_info()

    @app.get("/api/camera/status")
    def api_camera_status() -> Dict[str, Any]:
        return engine.get_camera_status()

    @app.get("/api/camera/stream")
    def api_camera_stream() -> StreamingResponse:
        try:
            stream_iter = engine.open_camera_stream()
        except BoardCameraOfflineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return StreamingResponse(
            stream_iter,
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
            },
        )

    @app.post("/api/camera/release")
    def api_camera_release() -> Dict[str, Any]:
        return engine.release_camera()

    # ------------------------------------------------------------------ 2. OS 遥测与双模态监控
    @app.get("/api/os/context")
    def api_os_context() -> Dict[str, Any]:
        return engine.get_os_context()

    @app.get("/api/monitor/tick")
    def api_monitor_tick(
        auto_act: int = Query(default=1, ge=0, le=1),
        vlm_enabled: Optional[int] = Query(default=None, ge=0, le=1),
        persona: Optional[str] = Query(default=None, max_length=24),
        client: str = Query(default="web", max_length=16),
    ) -> Dict[str, Any]:
        vlm_flag = None if vlm_enabled is None else bool(vlm_enabled)
        return engine.monitor_tick(
            auto_act=bool(auto_act),
            vlm_enabled=vlm_flag,
            persona=persona,
            client=client,
        )

    @app.post("/api/monitor/analyze_now")
    def api_monitor_analyze_now(req: Optional[AnalyzeNowRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or AnalyzeNowRequest()
        img_bytes = _decode_b64_image(body.image_base64) if body.image_base64 else None
        try:
            return engine.analyze_now(
                image_bytes=img_bytes,
                capture_from_board=body.capture_from_board if img_bytes is None else False,
                persona=body.persona,
                auto_act=body.auto_act,
                force_mock=body.force_mock,
            )
        except BoardCameraOfflineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Analyze failed: {exc}") from exc

    # ------------------------------------------------------------------ 3. 4 大单人动作 + 5 套场景演练
    @app.post("/api/actions/bookmark_screen")
    def api_bookmark_screen(req: Optional[BookmarkScreenRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or BookmarkScreenRequest()
        screen_bytes = _decode_b64_image(body.screen_base64) if body.screen_base64 else None
        try:
            return engine.bookmark_screen(
                screen_bytes=screen_bytes,
                note_hint=body.note_hint,
                force_mock=body.force_mock,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Bookmark screen failed: {exc}") from exc

    @app.post("/api/actions/media_toggle")
    def api_media_toggle(req: Optional[MediaToggleRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or MediaToggleRequest()
        return engine.media_toggle(dry_run=body.dry_run)

    @app.post("/api/actions/away_freeze")
    def api_away_freeze(req: Optional[AwayFreezeRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or AwayFreezeRequest()
        return engine.away_freeze(
            dry_run=body.dry_run,
            window_title=body.window_title,
            process_name=body.process_name,
            force_mock=body.force_mock,
        )

    @app.post("/api/actions/return_resume")
    def api_return_resume(_req: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return engine.return_resume()

    @app.post("/api/actions/simulate_scenario")
    def api_simulate_scenario(req: SimulateScenarioRequest) -> Dict[str, Any]:
        try:
            return engine.simulate_scenario(req.scenario, dry_run=req.dry_run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/test_notify")
    def api_test_notify(req: Optional[TestNotifyRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or TestNotifyRequest()
        try:
            return engine.test_notify(
                channel=body.channel,
                message=body.message,
                persona=body.persona,
                dry_run=body.dry_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------ 4. 看板、书签库、事件流、设置与语音
    @app.get("/api/dashboard")
    def api_dashboard() -> Dict[str, Any]:
        return engine.get_dashboard()

    @app.get("/api/bookmarks")
    def api_bookmarks(
        q: Optional[str] = Query(default=None, max_length=200),
        limit: int = Query(default=30, ge=1, le=200),
    ) -> Dict[str, Any]:
        items = engine.store.list_bookmarks(query=q, limit=limit)
        return {"ok": True, "bookmarks": items, "total": len(items)}

    @app.get("/api/bookmarks/{bookmark_id}/image")
    def api_bookmark_image(bookmark_id: str) -> FileResponse:
        if not SAFE_BOOKMARK_ID_RE.match(bookmark_id):
            raise HTTPException(status_code=400, detail="Invalid bookmark_id")
        img_path = engine.store.get_bookmark_image_path(bookmark_id)
        if img_path is None:
            raise HTTPException(status_code=404, detail="Bookmark image not found")
        return FileResponse(path=img_path, media_type="image/jpeg")

    @app.delete("/api/bookmarks/{bookmark_id}")
    def api_delete_bookmark(bookmark_id: str) -> Dict[str, Any]:
        if not SAFE_BOOKMARK_ID_RE.match(bookmark_id):
            raise HTTPException(status_code=400, detail="Invalid bookmark_id")
        deleted = engine.store.delete_bookmark(bookmark_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Bookmark not found")
        return {"ok": True, "deleted": True, "bookmark_id": bookmark_id}

    @app.get("/api/events")
    def api_events(limit: int = Query(default=50, ge=1, le=500)) -> Dict[str, Any]:
        items = engine.store.list_events(limit=limit)
        return {"ok": True, "events": items, "total": len(items)}

    @app.get("/api/settings")
    def api_get_settings() -> Dict[str, Any]:
        return {
            "ok": True,
            "settings": engine.get_settings(),
            "notify_status": engine.get_notify_status(),
            "false_positive_guard": engine.get_false_positive_guard_status(),
        }

    @app.post("/api/settings")
    def api_update_settings(req: SettingsUpdateRequest) -> Dict[str, Any]:
        try:
            patch = req.model_dump(exclude_none=True)
            updated = engine.update_settings(patch)
            return {
                "ok": True,
                "settings": updated,
                "notify_status": engine.get_notify_status(),
                "false_positive_guard": engine.get_false_positive_guard_status(),
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/voice/speak")
    def api_voice_speak(req: VoiceSpeakRequest) -> Dict[str, Any]:
        try:
            return engine.speak_text(req.text, timeout_s=req.timeout_s)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Voice synthesis failed: {exc}") from exc

    @app.get("/api/audio/{filename}")
    def api_get_audio(filename: str) -> FileResponse:
        if not SAFE_AUDIO_RE.match(filename):
            raise HTTPException(status_code=400, detail="Invalid audio filename")
        audio_root = engine.audio_dir.resolve()
        candidate = (audio_root / filename).resolve()
        if candidate.parent != audio_root or not candidate.is_file():
            raise HTTPException(status_code=404, detail="Audio not found")
        return FileResponse(path=candidate, media_type="audio/wav")

    # ------------------------------------------------------------------ 4B. 戴镜松果小瑞桌宠管控接口
    @app.get("/api/mascot/status")
    def api_mascot_status() -> Dict[str, Any]:
        return engine.get_mascot_status()

    @app.post("/api/mascot/launch")
    def api_mascot_launch(req: Optional[MascotLaunchRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or MascotLaunchRequest()
        return engine.launch_mascot(port=body.port, dry_run=body.dry_run)

    @app.post("/api/mascot/stop")
    def api_mascot_stop(_req: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return engine.stop_mascot()

    @app.post("/api/mascot/demo_expression")
    def api_mascot_demo_expression(req: MascotDemoExpressionRequest) -> Dict[str, Any]:
        try:
            return engine.trigger_mascot_demo_expression(
                visual_state=req.visual_state,
                bubble_text=req.bubble_text,
                duration_s=req.duration_s,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------ 4C. 三屏无感跨屏鼠标桥（PC ⇄ 松果 CAM）
    @app.get("/api/cross_mouse/status")
    def api_cross_mouse_status() -> Dict[str, Any]:
        bridge = getattr(app.state, "cross_mouse", None)
        if bridge is None:
            return {"ok": True, "running": False, "enabled": False, "captured": False}
        st = bridge.get_status()
        st["ok"] = True
        return st

    @app.post("/api/cross_mouse/config")
    def api_cross_mouse_config(req: Optional[CrossMouseConfigRequest] = Body(default=None)) -> Dict[str, Any]:
        bridge = getattr(app.state, "cross_mouse", None)
        if bridge is None:
            return {"ok": True, "running": False, "enabled": False, "captured": False}
        body = req or CrossMouseConfigRequest()
        st = bridge.configure(
            enabled=body.enabled,
            portal_edge=body.portal_edge,
            sensitivity=body.sensitivity,
        )
        st["ok"] = True
        return st

    @app.post("/api/mascot/minicpm_peek")
    def api_mascot_minicpm_peek(req: Optional[MiniCPMPeekRequest] = Body(default=None)) -> Dict[str, Any]:
        body = req or MiniCPMPeekRequest()
        screen_bytes = _decode_b64_image(body.screen_base64) if body.screen_base64 else None
        try:
            return engine.minicpm_peek(
                screen_bytes=screen_bytes,
                include_board_cam=body.include_board_cam,
                persona=body.persona,
                speak=body.speak,
                force_mock=body.force_mock,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"MiniCPM peek failed: {exc}") from exc

    @app.post("/api/pet/portal")
    def api_pet_portal(req: PetPortalTransferRequest) -> Dict[str, Any]:
        return engine.transfer_pet_portal(
            req.target,
            entry_y_ratio=req.entry_y_ratio,
            reason=req.reason,
            vx=req.vx,
            vy=req.vy,
        )

    # ------------------------------------------------------------------ 5. 静态托管 web/ (no-store)
    @app.get("/")
    def serve_index() -> FileResponse:
        index_file = WEB_DIR / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="Frontend index.html missing")
        return FileResponse(
            path=index_file,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/favicon.ico")
    def serve_favicon() -> Response:
        return Response(status_code=204)

    @app.get("/{asset_name}")
    def serve_web_asset(asset_name: str) -> FileResponse:
        if "/" in asset_name or "\\" in asset_name or ".." in asset_name:
            raise HTTPException(status_code=400, detail="Invalid asset path")
        if not SAFE_WEB_ASSET_RE.match(asset_name):
            raise HTTPException(status_code=404, detail="Asset not found")
        web_root = WEB_DIR.resolve()
        target = (web_root / asset_name).resolve()
        if target.parent != web_root or not target.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")
        return FileResponse(path=target, headers={"Cache-Control": "no-store"})

    return app


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="松果心流副驾 FlowSentinel FastAPI 服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8795)
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    ap.add_argument("--mock", action="store_true", help="强制离线 Mock 模式（不调用线上模型 API）")
    ap.add_argument("--no-cross-mouse", action="store_true", help="禁用三屏无感跨屏鼠标桥")
    ap.add_argument("--portal-edge", default="right", choices=("right", "left"), help="松果跨屏穿越边缘（默认 right=PC 主屏右边缘）")
    ap.add_argument("--verbose-access-log", action="store_true", help="关闭高频探针静默过滤，记录全部 uvicorn.access 日志")
    args = ap.parse_args()

    cfg = VLMConfig.from_env()
    if args.mock:
        cfg.force_mock = True
    app = create_app(data_dir=Path(args.data_dir), vlm_config=cfg, server_port=args.port)
    if not args.no_cross_mouse:
        def _resolve_board_host() -> str:
            st = app.state.engine.get_camera_status()
            return str(st.get("host") or "") if st.get("online") else ""

        bridge = CrossScreenMouseBridge(
            board_host_fn=_resolve_board_host,
            portal_edge=args.portal_edge,
        )
        bridge.start()
        app.state.cross_mouse = bridge

        def _on_board_portal_exit(reason: str, exit_y_ratio: float) -> None:
            if reason in ("drag_back", "pinball_fling") and bridge.state.captured:
                res = bridge.state.force_release()
                bridge._send_udp_packet(res["packet"], force=True)
                try:
                    import ctypes
                    b = bridge.state
                    ry = int(round(b.screen_top + exit_y_ratio * max(1, b.screen_bottom - b.screen_top)))
                    rx = (b.screen_right - 18) if b.portal_edge == "right" else (b.screen_left + 18)
                    ctypes.windll.user32.SetCursorPos(rx, ry)
                except Exception as exc:  # fallback(reason=best_effort_cursor_return_on_portal_exit)
                    logging.getLogger("flow_sentinel.server").debug("SetCursorPos on portal exit skipped: %s", exc)

        app.state.engine._on_board_portal_exit_cb = _on_board_portal_exit
    quiet_polling = not args.verbose_access_log
    log_config = build_uvicorn_log_config(quiet_polling=quiet_polling)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", log_config=log_config)


if __name__ == "__main__":
    main()
