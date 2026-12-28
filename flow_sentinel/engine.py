# -*- coding: utf-8 -*-
"""FlowSentinel 双模态桌面心流闭环编排引擎。

核心保障：
1. `/api/monitor/tick` 严格 <150ms 极速返回：所有 MiniCPM 推理提交至单一去重后台工作线程，绝不阻塞 HTTP 请求；
2. 隐私默认 `ephemeral_frames=True`：实时巡检帧仅驻留内存，阅后即焚绝不写盘；
3. 严禁强制锁屏：离座自动护屏通过 `privacy_shield_active=True` 软控全屏磨砂幕布 + 暂停媒体 + 落盘心流断点卡，回座自动秒解；
4. 完整支持 4 大单人动作 + 5 套确定性演示剧本（`study_bilibili`/`phone_caught`/`thumb_bookmark`/`palm_mute`/`away_and_return`）。
"""
from __future__ import annotations

import ctypes
import hashlib
import io
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from PIL import Image, ImageDraw

from .board_camera import BoardCameraClient, BoardCameraOfflineError
from .gate import (
    AntiFalsePositiveGuard,
    LocalCloudGate,
    decode_image_to_rgb,
    extract_fast_frame_features,
)
from .notifier import SilentNotifier
from .os_context import OSController, classify_app_category
from .pc_webcam import PCWebcamClient
from .store import FlowStore
from .vlm_client import (
    STATE_LABELS,
    FlowVLMClient,
    VLMConfig,
    compose_persona_voice,
    compose_return_resume_voice,
)


def _mascot_mod():
    """延迟加载 mascot_overlay，避免 `python -m flow_sentinel.mascot_overlay` 触发 runpy 重复导入警告。"""
    from . import mascot_overlay

    return mascot_overlay

log = logging.getLogger("flow_sentinel.engine")
BJT = timezone(timedelta(hours=8))
PKG_ROOT = Path(__file__).resolve().parent.parent
WEB_AUDIO_OWNERSHIP_WINDOW_S = 3.5
CREATE_NO_WINDOW = 0x08000000


def _now_iso() -> str:
    return datetime.now(tz=BJT).isoformat(timespec="seconds")


def _render_demo_screen_jpeg(title: str, subtitle: str, lines: list[str]) -> bytes:
    """为离线 `simulate_scenario("thumb_bookmark")` 生成清晰高清模拟屏幕截图（零 Emoji）。"""
    img = Image.new("RGB", (960, 540), (18, 22, 30))
    dr = ImageDraw.Draw(img)
    dr.rectangle([0, 0, 960, 44], fill=(28, 34, 46))
    dr.text((22, 14), f"FlowSentinel Screen Capture  |  {title}", fill=(224, 232, 244))
    dr.rectangle([36, 72, 924, 504], fill=(24, 30, 42), outline=(64, 82, 108), width=2)
    dr.text((60, 96), subtitle, fill=(96, 198, 168))
    y = 148
    for ln in lines:
        dr.text((64, y), ln, fill=(216, 224, 236))
        y += 42
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


class FlowSentinelEngine:
    """松果心流副驾全栈状态机与异步编排核心。"""

    def __init__(
        self,
        data_dir: Path,
        *,
        vlm_config: Optional[VLMConfig] = None,
        vlm_client: Optional[FlowVLMClient] = None,
        board_camera: Optional[BoardCameraClient] = None,
        os_controller: Optional[OSController] = None,
        gate: Optional[LocalCloudGate] = None,
        fp_guard: Optional[AntiFalsePositiveGuard] = None,
        notifier: Optional[SilentNotifier] = None,
        pc_webcam: Optional[PCWebcamClient] = None,
        server_port: int = 8795,
        mascot_mutex_probe: Optional[Callable[[], bool]] = None,
        mascot_launcher: Optional[Callable[[List[str], Dict[str, Any]], Any]] = None,
        mascot_stopper: Optional[Callable[[int], bool]] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.bookmarks_dir = self.data_dir / "bookmarks"
        self.audio_dir = self.data_dir / "audio"
        self.db_path = self.data_dir / "flow_sentinel.db"

        self.bookmarks_dir.mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)

        self.store = FlowStore(db_path=self.db_path, bookmarks_dir=self.bookmarks_dir)
        self.vlm = vlm_client or FlowVLMClient(config=vlm_config or VLMConfig.from_env())
        self.camera = board_camera or BoardCameraClient()
        self.os_ctrl = os_controller or OSController()
        self.gate = gate or LocalCloudGate()
        self.fp_guard = fp_guard or AntiFalsePositiveGuard()
        self.notifier = notifier or SilentNotifier()
        self.pc_webcam = pc_webcam or PCWebcamClient()

        self._state_lock = threading.RLock()
        self._vlm_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flow_vlm")
        self._pet_sync_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flow_pet_sync")
        self._vlm_in_flight: bool = False
        self._board_pet_synced: bool = False
        self._board_poll_in_flight: bool = False
        self._last_board_poll_mono: float = -1e9
        self._board_presence_synced_init: bool = False
        self._last_board_presence: Optional[bool] = None
        self._last_board_dark_sleep: bool = False
        self._last_board_poke_seq: Optional[int] = None
        self._last_board_visual_state: str = ""
        self._last_board_portal_exit_seq: Optional[int] = None
        self._pet_owner: str = "pc"  # "pc" | "board"（三屏唯一小瑞归属）
        self._portal_fx_seq: int = 0
        self._portal_fx_dir: str = "from_right"
        self._portal_fx_y_ratio: float = 0.5
        self._portal_fx_reason: str = ""
        self._portal_fx_vx: float = 0.0
        self._portal_fx_vy: float = 0.0
        self._on_board_portal_exit_cb: Optional[Callable[[str, float], None]] = None
        self._last_pc_fallback_mono: float = -1e9
        self._last_board_sense_vlm_mono: float = -1e9
        self._active_model_badge: str = ""
        self._active_model_name: str = ""
        self._active_model_latency_ms: float = 0.0
        self._active_model_scene: str = ""
        self._model_badge_until_mono: float = -1e9
        self._minicpm_call_count: int = 0
        self._closed: bool = False

        # 运行态心流状态机字段
        self._state: str = "IDLE"
        self._state_label: str = STATE_LABELS["IDLE"]
        self._confidence: float = 1.0
        self._evidence_zh: str = "等待松果镜头在线或启动单人场景演练"
        self._distraction_seconds: float = 0.0
        self._away_seconds: float = 0.0
        self._focus_seconds_runtime: float = 0.0
        self._intervention_level: int = 0
        self._privacy_shield_active: bool = self.store.get_active_breakpoint() is not None
        self._last_voice_prompt: str = ""
        self._pending_voice_prompt: str = ""
        self._pending_triggered_action: Optional[Dict[str, Any]] = None
        self._last_tick_mono: float = time.monotonic()
        self._last_gesture_mono: Dict[str, float] = {}
        self._last_phone_voice_mono: float = -1e9
        self._last_notification: Optional[Dict[str, Any]] = None
        self._last_non_away_os: Dict[str, Any] = {
            "window_title": "",
            "process_name": "",
            "app_category": "other",
        }

        # 桌宠协同、双声道防重音仲裁与演示表情状态
        self._server_port: int = int(server_port)
        self._mascot_mutex_probe: Callable[[], bool] = mascot_mutex_probe or (
            lambda: _mascot_mod().is_mascot_running(_mascot_mod().MASCOT_MUTEX_NAME)
        )
        self._mascot_launcher = mascot_launcher
        self._mascot_stopper = mascot_stopper
        self._mascot_proc: Optional[Any] = None
        self._mascot_pid: Optional[int] = None
        self._mascot_pid_path: Path = self.data_dir / "mascot.pid"

        self._last_web_tick_ref: Optional[float] = None
        self._last_web_tick_ts: Optional[float] = None
        self._voice_seq: int = 0
        self._pending_voice_by_client: Dict[str, Tuple[str, int, float]] = {}
        self._pending_action_by_client: Dict[str, Tuple[Dict[str, Any], float]] = {}
        self._speaking_until_mono: float = -1e9
        self._speaking_bubble: str = ""
        self._last_bubble_text: str = ""
        self._last_bubble_mono: float = -1e9
        self._demo_visual_state: Optional[str] = None
        self._demo_bubble_text: Optional[str] = None
        self._demo_until_mono: float = -1e9

    def close(self) -> None:
        self._closed = True
        self._vlm_pool.shutdown(wait=False, cancel_futures=True)
        self._pet_sync_pool.shutdown(wait=False, cancel_futures=True)
        self.store.close()

    # ------------------------------------------------------------------ 相机代理
    def get_camera_status(self) -> Dict[str, Any]:
        return self.camera.get_camera_status()

    def open_camera_stream(self) -> Iterator[bytes]:
        return self.camera.open_mjpeg_stream()

    def release_camera(self) -> Dict[str, Any]:
        return self.camera.release_camera()

    # ------------------------------------------------------------------ OS 上下文与设置
    def get_os_context(self) -> Dict[str, Any]:
        ctx = self.os_ctrl.get_os_context()
        if ctx.get("window_title") or ctx.get("process_name"):
            with self._state_lock:
                if not self._privacy_shield_active:
                    self._last_non_away_os = {
                        "window_title": ctx.get("window_title", ""),
                        "process_name": ctx.get("process_name", ""),
                        "app_category": ctx.get("app_category", "other"),
                    }
        return ctx

    def get_settings(self) -> Dict[str, Any]:
        return self.store.get_settings()

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        return self.store.update_settings(patch)

    def get_notify_status(self) -> Dict[str, Any]:
        settings = self.store.get_settings()
        return self.notifier.get_status(
            silent_mode=bool(settings.get("silent_mode", False)),
            desktop_popup_enabled=bool(settings.get("desktop_popup_enabled", True)),
            phone_push_enabled=bool(settings.get("phone_push_enabled", True)),
            desktop_notify_cooldown_s=int(settings.get("desktop_notify_cooldown_s", 45)),
            phone_notify_cooldown_s=int(settings.get("phone_notify_cooldown_s", 180)),
        )

    def get_false_positive_guard_status(self) -> Dict[str, Any]:
        return self.fp_guard.get_status()

    def test_notify(
        self,
        *,
        channel: str = "both",
        message: Optional[str] = None,
        persona: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        settings = self.store.get_settings()
        eff_persona = (persona or settings.get("persona") or "sharp").strip().lower()
        os_ctx = self.get_os_context()
        res = self.notifier.test_notify(
            channel=channel,
            message=message,
            persona=eff_persona,
            os_context=os_ctx,
            dry_run=dry_run,
        )
        if not dry_run and res["channel"] in ("desktop", "both"):
            bubble_msg = (message or "松果小瑞无声弹窗已送达，保持专注学习啦！").strip()[:120]
            self._queue_client_notifications(voice_prompt="", bubble_text=bubble_msg)
            self._sync_board_pet_async(force=True)
        res["notify_status"] = self.get_notify_status()
        return res

    # ------------------------------------------------------------------ 状态应用与动作编排（单线程/锁内安全）
    def _compute_intervention_level(self, state: str, distraction_s: float, phone_alert_s: float) -> int:
        if state == "PHONE_ALERT":
            if distraction_s >= phone_alert_s * 2.5:
                return 3
            if distraction_s >= phone_alert_s:
                return 2
            return 1
        if state == "DROWSY":
            return 2 if distraction_s >= phone_alert_s else 1
        if state == "AWAY":
            return 1
        return 0

    def _apply_analysis_result(
        self,
        analysis: Dict[str, Any],
        os_ctx: Dict[str, Any],
        *,
        persona: str,
        auto_act: bool,
        elapsed_s: float = 0.0,
        dry_run_os: bool = False,
        clarity_pct: Optional[int] = None,
        now_ts: Optional[float] = None,
        bypass_guard: bool = False,
        notify_dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        settings = self.store.get_settings()
        phone_alert_s = float(settings.get("phone_alert_s", 20))
        away_freeze_s = float(settings.get("away_freeze_s", 15))
        silent_mode = bool(settings.get("silent_mode", False))
        desktop_popup_enabled = bool(settings.get("desktop_popup_enabled", True))
        phone_push_enabled = bool(settings.get("phone_push_enabled", True))
        desktop_cd_s = float(settings.get("desktop_notify_cooldown_s", 45))
        phone_cd_s = float(settings.get("phone_notify_cooldown_s", 180))
        allow_auto_os = bool(auto_act and settings.get("auto_os_actions", True))

        raw_state = str(analysis.get("state") or "FOCUSING")
        conf = float(analysis.get("confidence", 0.9))
        raw_conf = float(analysis.get("raw_confidence", conf))
        ev = str(analysis.get("evidence_zh") or "")
        voice = str(analysis.get("voice_prompt") or "")
        now_m = time.monotonic() if now_ts is None else float(now_ts)

        guard_res: Optional[Dict[str, Any]] = None
        confirmed_distraction = False
        if bypass_guard:
            new_state = raw_state
            confirmed_distraction = raw_state in ("PHONE_ALERT", "DROWSY", "DISTRACTED")
        else:
            guard_res = self.fp_guard.evaluate(
                raw_state=raw_state,
                confidence=raw_conf,
                os_context=os_ctx,
                clarity_pct=clarity_pct,
                holding_phone=bool(analysis.get("holding_phone", False)),
                holding_pen_or_paper=bool(analysis.get("holding_pen_or_paper", False)),
                evidence_zh=ev,
                phone_alert_s=phone_alert_s,
                now_ts=now_m,
            )
            new_state = str(guard_res["effective_state"])
            confirmed_distraction = bool(guard_res["confirmed"])
            if guard_res["suppressed"]:
                ev = str(guard_res["guard_reason"] or ev)
                voice = ""

        state_label = STATE_LABELS.get(new_state, "深度专注")
        triggered_action: Optional[Dict[str, Any]] = None
        action_to_run: Optional[str] = None
        notification_res: Optional[Dict[str, Any]] = None

        with self._state_lock:
            prev_state = self._state
            was_shielded = self._privacy_shield_active

            if guard_res is not None and guard_res["status"] == "SUSPECTED":
                self._distraction_seconds = float(guard_res.get("suspected_duration_s", 0.0))
                self._away_seconds = 0.0
            elif new_state in ("FOCUSING", "PAPER_STUDY"):
                self._distraction_seconds = 0.0
                self._away_seconds = 0.0
                self._focus_seconds_runtime += max(0.0, elapsed_s)
            elif new_state in ("PHONE_ALERT", "DROWSY"):
                min_dur = float((guard_res or {}).get("suspected_duration_s", 0.0))
                self._distraction_seconds = max(
                    self._distraction_seconds + max(elapsed_s, 3.0),
                    min_dur,
                    phone_alert_s if confirmed_distraction else 0.0,
                )
                self._away_seconds = 0.0
            elif new_state == "AWAY":
                self._away_seconds += max(elapsed_s, 3.0)
            else:
                self._away_seconds = 0.0

            level = self._compute_intervention_level(new_state, self._distraction_seconds, phone_alert_s)
            if guard_res is not None and guard_res["suppressed"]:
                level = 0
            self._state = new_state
            self._state_label = state_label
            self._confidence = conf
            self._evidence_zh = ev
            self._intervention_level = level
            eff_dist_s = self._distraction_seconds

            # 判断需要触发的自动动作（具体 IO/OS 操作放到锁外执行）
            if allow_auto_os:
                if new_state == "GESTURE_THUMB" and (now_m - self._last_gesture_mono.get("thumb", -1e9)) >= 8.0:
                    self._last_gesture_mono["thumb"] = now_m
                    action_to_run = "bookmark_screen"
                    # 秒级视觉锁定：不等 35B 写书签完，0.45s 内立刻点亮星星眼 + 气泡 + 清脆短音效
                    self._demo_visual_state = "thumb_bookmark"
                    self._demo_bubble_text = "收到点赞！正在无损存重点..."
                    self._demo_until_mono = now_m + 5.0
                    self._last_bubble_text = "收到点赞！正在无损存重点..."
                    self._last_bubble_mono = now_m
                elif new_state == "GESTURE_PALM" and (now_m - self._last_gesture_mono.get("palm", -1e9)) >= 10.0:
                    # 默认关闭自动手掌静音动作（避免误静音系统），仅保留枚举/手动 API 向后兼容
                    self._last_gesture_mono["palm"] = now_m
                    new_state = "FOCUSING"
                    state_label = STATE_LABELS["FOCUSING"]
                elif new_state == "AWAY" and self._away_seconds >= away_freeze_s and not was_shielded:
                    action_to_run = "away_freeze"
                elif was_shielded and new_state in ("FOCUSING", "PAPER_STUDY", "PHONE_ALERT", "DROWSY", "GESTURE_THUMB", "GESTURE_PALM"):
                    action_to_run = "return_resume"

            # 节流刷手机语音防刷屏（静音模式下保留文案给弹窗与气泡，但前端/桌宠严格不发声）
            if new_state == "PHONE_ALERT" and not silent_mode:
                if (now_m - self._last_phone_voice_mono) >= max(8.0, phone_alert_s):
                    self._last_phone_voice_mono = now_m
                else:
                    voice = ""

        # 实锤走神：派发静音多端弹窗（电脑无声 Toast + 手机横幅推送，严格遵守分级冷却与 dry_run）
        if confirmed_distraction and new_state in ("PHONE_ALERT", "DROWSY"):
            eff_notify_dry = (
                bool(dry_run_os or analysis.get("engine") == "mock")
                if notify_dry_run is None
                else bool(notify_dry_run)
            )
            notification_res = self.notifier.notify_distraction(
                state=new_state,
                os_context=os_ctx,
                distraction_seconds=eff_dist_s,
                persona=persona,
                desktop_popup_enabled=desktop_popup_enabled,
                phone_push_enabled=phone_push_enabled,
                desktop_cooldown_s=desktop_cd_s,
                phone_cooldown_s=phone_cd_s,
                dry_run=eff_notify_dry,
            )
            with self._state_lock:
                self._last_notification = notification_res
            if not voice:
                voice = str(notification_res.get("message") or "")

        # 锁外执行实际 OS/截屏/断点动作
        if action_to_run == "bookmark_screen":
            self._sync_board_pet_async(force=True)
            try:
                bm_res = self.bookmark_screen(force_mock=(analysis.get("engine") == "mock"))
                bm = bm_res["bookmark"]
                triggered_action = {
                    "action_type": "bookmark_screen",
                    "label": "AI 重点瞬存书签",
                    "detail": bm["title"],
                    "bookmark_id": bm["bookmark_id"],
                    "timestamp": _now_iso(),
                }
                done_bubble = f"已存重点：{bm['title']}"[:42]
                with self._state_lock:
                    self._demo_visual_state = "thumb_bookmark"
                    self._demo_bubble_text = done_bubble
                    self._demo_until_mono = time.monotonic() + 4.2
                    self._last_bubble_text = done_bubble
                    self._last_bubble_mono = time.monotonic()
                voice = bm_res.get("voice_prompt") or voice
            except Exception as exc:
                log.warning("Auto bookmark_screen degraded: %s", exc)
        elif action_to_run == "mute_pause":
            m_res = self.media_toggle(dry_run=dry_run_os)
            if not m_res.get("debounced"):
                palm_bubble = "已静音暂停" if m_res.get("is_muted") else "已恢复声音"
                with self._state_lock:
                    self._demo_visual_state = "palm_mute"
                    self._demo_bubble_text = palm_bubble
                    self._demo_until_mono = time.monotonic() + 4.0
                    self._last_bubble_text = palm_bubble
                    self._last_bubble_mono = time.monotonic()
                triggered_action = {
                    "action_type": "mute_pause",
                    "label": "一键静音并暂停播放",
                    "detail": "已静音" if m_res.get("is_muted") else "已恢复声音",
                    "timestamp": m_res["timestamp"],
                }
                voice = m_res.get("voice_prompt") or voice
        elif action_to_run == "away_freeze":
            af_res = self.away_freeze(dry_run=dry_run_os, force_mock=(analysis.get("engine") == "mock"))
            bp = af_res["breakpoint"]
            triggered_action = {
                "action_type": "away_freeze",
                "label": "离座隐私护屏与断点保存",
                "detail": bp["summary"],
                "breakpoint_id": bp["breakpoint_id"],
                "timestamp": bp["created_at"],
            }
            voice = af_res.get("voice_prompt") or voice
        elif action_to_run == "return_resume":
            rr_res = self.return_resume()
            bp = rr_res.get("breakpoint")
            triggered_action = {
                "action_type": "return_resume",
                "label": "回座秒解隐私护屏",
                "detail": bp["summary"] if bp else "欢迎回来，继续保持心流",
                "timestamp": _now_iso(),
            }
            voice = rr_res.get("voice_prompt") or voice

        # 手势（👍/✋）、离座与回座仅使用气泡+短音效静默反馈，绝不抢播长 TTS 语音（仅保留双击读屏代码纠错与分心督学语音）
        quiet_states = ("GESTURE_THUMB", "GESTURE_PALM", "AWAY")
        quiet_actions = ("bookmark_screen", "mute_pause", "away_freeze", "return_resume")
        queue_voice = "" if (new_state in quiet_states or action_to_run in quiet_actions) else voice

        if action_to_run == "bookmark_screen" and triggered_action:
            bubble_copy = f"已存重点：{triggered_action['detail']}"[:42]
        elif action_to_run == "mute_pause" and triggered_action:
            bubble_copy = "已静音暂停" if "已静音" in str(triggered_action.get("detail", "")) else "已恢复声音"
        elif new_state in ("GESTURE_THUMB", "GESTURE_PALM") and action_to_run is None:
            bubble_copy = ""
        else:
            bubble_copy = voice or (triggered_action or {}).get("detail", "")
        if notification_res and not bubble_copy:
            bubble_copy = str(notification_res.get("message") or "")
        self._queue_client_notifications(
            voice_prompt=queue_voice,
            triggered_action=triggered_action,
            bubble_text=bubble_copy,
        )
        self._sync_board_pet_async()

        # 仅在状态变更、触发告警或执行动作时记录事件，且被防误判拦截的帧绝不污染告警事件表
        if not (guard_res is not None and guard_res["suppressed"]) and (
            new_state != prev_state
            or triggered_action is not None
            or new_state in ("PHONE_ALERT", "DROWSY", "GESTURE_THUMB", "GESTURE_PALM")
        ):
            self.store.record_event(
                state=new_state,
                state_label=state_label,
                confidence=conf,
                evidence_zh=ev,
                window_title=str(os_ctx.get("window_title") or ""),
                process_name=str(os_ctx.get("process_name") or ""),
                app_category=str(os_ctx.get("app_category") or "other"),
                intervention_level=level,
                action_type=(triggered_action or {}).get("action_type", ""),
                voice_prompt=voice,
                source=str(analysis.get("engine") or "live"),
            )

        return {
            "state": new_state,
            "state_label": state_label,
            "confidence": conf,
            "evidence_zh": ev,
            "intervention_level": level,
            "voice_prompt": voice,
            "should_speak": False if silent_mode else bool(voice),
            "triggered_action": triggered_action,
            "notification": notification_res,
            "false_positive_guard": self.fp_guard.get_status(),
        }

    # ------------------------------------------------------------------ 桌宠协同、通知分槽与进程生命周期
    def _queue_client_notifications(
        self,
        *,
        voice_prompt: str = "",
        triggered_action: Optional[Dict[str, Any]] = None,
        bubble_text: Optional[str] = None,
    ) -> None:
        """为 Web 前端与桌面小瑞分别写入待消费通知，彻底杜绝互相抢消费丢播报。"""
        now_m = time.monotonic()
        with self._state_lock:
            vp = (voice_prompt or "").strip()
            if vp:
                self._last_voice_prompt = vp
                self._pending_voice_prompt = vp
                self._voice_seq += 1
                self._pending_voice_by_client["web"] = (vp, self._voice_seq, now_m)
                self._pending_voice_by_client["mascot"] = (vp, self._voice_seq, now_m)
            if triggered_action is not None:
                self._pending_triggered_action = dict(triggered_action)
                self._pending_action_by_client["web"] = (dict(triggered_action), now_m)
                self._pending_action_by_client["mascot"] = (dict(triggered_action), now_m)
            eff_bubble = vp if bubble_text is None else str(bubble_text).strip()
            if eff_bubble:
                self._last_bubble_text = eff_bubble[:120]
                self._last_bubble_mono = now_m

    def _read_pid_file(self) -> Optional[int]:
        try:
            if self._mascot_pid_path.is_file():
                raw = self._mascot_pid_path.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    return int(raw)
        except OSError:  # fallback(reason=pid_file_read_optional)
            pass
        return None

    def _probe_mascot_process(self) -> Tuple[bool, Optional[int]]:
        with self._state_lock:
            proc = self._mascot_proc
            if proc is not None:
                if proc.poll() is None:
                    pid = int(getattr(proc, "pid", 0) or 0) or self._mascot_pid
                    return True, pid
                self._mascot_proc = None
                self._mascot_pid = None

            mutex_alive = False
            try:
                mutex_alive = bool(self._mascot_mutex_probe())
            except Exception:  # fallback(reason=mutex_probe_error_treated_as_not_running)
                mutex_alive = False

            if mutex_alive:
                pid = self._read_pid_file() or self._mascot_pid
                return True, pid
            return False, None

    def compute_mascot_visual(self, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        mm = _mascot_mod()
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._state_lock:
            if self._demo_visual_state and now < self._demo_until_mono:
                vs = self._demo_visual_state
                bubble = (
                    self._demo_bubble_text
                    if self._demo_bubble_text is not None
                    else mm.VISUAL_STATE_DEFAULT_BUBBLES.get(vs, "")
                )
                return {
                    "visual_state": vs,
                    "label": mm.VISUAL_STATE_LABELS.get(vs, "省电守门"),
                    "bubble_text": bubble,
                }
            if self._demo_visual_state and now >= self._demo_until_mono:
                self._demo_visual_state = None
                self._demo_bubble_text = None

            silent_mode = bool(self.store.get_settings().get("silent_mode", False))
            speaking_now = (not silent_mode) and (now < self._speaking_until_mono)
            vs = mm.map_engine_to_visual_state(
                self._state,
                privacy_shield_active=self._privacy_shield_active,
                speaking=speaking_now,
            )
            recent_age = now - self._last_bubble_mono
            recent_bubble = self._last_bubble_text if recent_age <= 12.0 else ""

            if vs == "speaking":
                bubble = self._speaking_bubble or recent_bubble or mm.VISUAL_STATE_DEFAULT_BUBBLES["speaking"]
            elif vs == "away_shield":
                bubble = mm.VISUAL_STATE_DEFAULT_BUBBLES["away_shield"]
            elif vs == "phone_alert":
                bubble = recent_bubble or self._last_voice_prompt or mm.VISUAL_STATE_DEFAULT_BUBBLES["phone_alert"]
            elif vs == "thumb_bookmark":
                bubble = recent_bubble or mm.VISUAL_STATE_DEFAULT_BUBBLES["thumb_bookmark"]
            elif vs == "palm_mute":
                bubble = recent_bubble or mm.VISUAL_STATE_DEFAULT_BUBBLES["palm_mute"]
            elif vs == "drowsy":
                bubble = recent_bubble or mm.VISUAL_STATE_DEFAULT_BUBBLES["drowsy"]
            elif vs == "focusing":
                bubble = self._last_bubble_text if recent_age <= 5.5 else ""
            elif vs == "idle":
                bubble = self._last_bubble_text if recent_age <= 5.0 else ""
            else:
                bubble = ""

            return {
                "visual_state": vs,
                "label": mm.VISUAL_STATE_LABELS.get(vs, "省电守门"),
                "bubble_text": bubble[:120],
            }

    def _record_model_pulse(
        self,
        model_name: str,
        *,
        latency_ms: float = 0.0,
        scene_tag: str = "",
        hold_s: float = 8.5,
    ) -> None:
        m = str(model_name or "").strip()
        if not m:
            return
        short = m
        if "35B" in m.upper():
            short = "MiniCPM-V 35B"
        elif "1B" in m.upper():
            short = "MiniCPM-V 1B"
        elif "VOXCPM" in m.upper():
            short = "VoxCPM2 语音"
        dur_tag = f" · {latency_ms / 1000.0:.1f}s" if latency_ms >= 100.0 else ""
        badge = f"{short}{dur_tag}"
        with self._state_lock:
            self._active_model_name = m
            self._active_model_badge = badge
            self._active_model_latency_ms = round(float(latency_ms or 0.0), 1)
            self._active_model_scene = str(scene_tag or "")[:20]
            self._model_badge_until_mono = time.monotonic() + max(2.0, float(hold_s))
            self._minicpm_call_count += 1

    def get_active_model_pulse(self, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._state_lock:
            active = bool(self._active_model_badge and now < self._model_badge_until_mono)
            badge = self._active_model_badge if active else ""
            return {
                "active": active,
                "badge": badge,
                "model": self._active_model_name if active else "",
                "latency_ms": self._active_model_latency_ms if active else 0.0,
                "scene_tag": self._active_model_scene if active else "",
                "total_calls": self._minicpm_call_count,
            }

    def get_mascot_summary(self, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        running, _pid = self._probe_mascot_process()
        vis = self.compute_mascot_visual(now_mono=now_mono)
        pulse = self.get_active_model_pulse(now_mono=now_mono)
        with self._state_lock:
            owner = self._pet_owner
            fx_seq = self._portal_fx_seq
            fx_dir = self._portal_fx_dir
            fx_y = self._portal_fx_y_ratio
            fx_reason = self._portal_fx_reason
            fx_vx = self._portal_fx_vx
            fx_vy = self._portal_fx_vy
            board_synced = self._board_pet_synced
        return {
            "running": running,
            "visual_state": vis["visual_state"],
            "label": vis["label"],
            "bubble_text": vis["bubble_text"],
            "pet_owner": owner,
            "board_pet_online": bool(board_synced),
            "portal_fx_seq": fx_seq,
            "portal_fx_dir": fx_dir,
            "portal_fx_y_ratio": round(fx_y, 3),
            "portal_fx_reason": fx_reason,
            "portal_fx_vx": round(fx_vx, 1),
            "portal_fx_vy": round(fx_vy, 1),
            "model_badge": pulse["badge"],
            "minicpm_pulse": pulse,
        }

    def transfer_pet_portal(
        self,
        target: str,
        *,
        entry_y_ratio: float = 0.5,
        reason: str = "manual_drag",
        vx: float = 0.0,
        vy: float = 0.0,
    ) -> Dict[str, Any]:
        """三屏唯一小瑞破壁传送（target='board' 移入松果 | target='pc' 跃迁回主屏，支持弹球甩入速度透传）。"""
        tgt = "board" if str(target or "").strip().lower() == "board" else "pc"
        y_ratio = max(0.08, min(0.92, float(entry_y_ratio)))
        now = time.monotonic()
        vis = self.compute_mascot_visual(now_mono=now)
        with self._state_lock:
            self._pet_owner = tgt
            self._portal_fx_seq += 1
            self._portal_fx_dir = "to_right" if tgt == "board" else "from_right"
            self._portal_fx_y_ratio = y_ratio
            self._portal_fx_reason = str(reason or "manual_drag")
            self._portal_fx_vx = float(vx)
            self._portal_fx_vy = float(vy)
            if tgt == "pc":
                self._last_bubble_text = (
                    "开始专注啦，我先回主屏陪你~"
                    if reason == "camera_person_jump"
                    else ("哇呀，弹回大屏啦~" if reason == "pinball_fling" else "咻~ 回来啦！")
                )
                self._last_bubble_mono = now

        if tgt == "board":
            entry_y_px = int(round(y_ratio * 480))

            def _send_enter() -> None:
                self.camera.send_pet_portal(
                    "enter",
                    entry_y=entry_y_px,
                    visual_state=vis["visual_state"],
                    vx=vx,
                    vy=vy,
                )

            try:
                self._pet_sync_pool.submit(_send_enter)
            except RuntimeError:
                pass
        else:
            exit_y_px = int(round(y_ratio * 480))

            def _send_leave() -> None:
                self.camera.send_pet_portal("leave", entry_y=exit_y_px)

            try:
                self._pet_sync_pool.submit(_send_leave)
            except RuntimeError:
                pass

        return {
            "ok": True,
            "pet_owner": tgt,
            "portal_fx_seq": self._portal_fx_seq,
            "entry_y_ratio": round(y_ratio, 3),
            "reason": reason,
            "vx": round(float(vx), 1),
            "vy": round(float(vy), 1),
        }

    def get_mascot_status(self, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        running, pid = self._probe_mascot_process()
        vis = self.compute_mascot_visual(now_mono=now_mono)
        persona = str(self.store.get_settings().get("persona") or "sharp")
        return {
            "ok": True,
            "running": running,
            "pid": pid,
            "visual_state": vis["visual_state"],
            "bubble_text": vis["bubble_text"],
            "label": vis["label"],
            "persona": persona,
            "server_url": f"http://127.0.0.1:{self._server_port}",
        }

    def _resolve_pythonw_executable(self) -> str:
        cur = Path(sys.executable)
        if os.name == "nt":
            cand = cur.with_name("pythonw.exe")
            if cand.is_file():
                return str(cand)
        return str(cur)

    def launch_mascot(self, *, port: Optional[int] = None, dry_run: bool = False) -> Dict[str, Any]:
        target_port = int(port) if port is not None else self._server_port
        self._server_port = target_port
        server_url = f"http://127.0.0.1:{target_port}"
        exe = self._resolve_pythonw_executable()
        cmd = [
            exe,
            "-m",
            "flow_sentinel.mascot_overlay",
            "--server-url",
            server_url,
            "--data-dir",
            str(self.data_dir),
        ]

        running, pid = self._probe_mascot_process()
        if running:
            status = self.get_mascot_status()
            status.update({"already_running": True, "dry_run": bool(dry_run), "command": cmd, "pid": pid})
            return status

        if dry_run:
            status = self.get_mascot_status()
            status.update({"already_running": False, "dry_run": True, "command": cmd, "server_url": server_url})
            return status

        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        pkg_str = str(PKG_ROOT)
        env["PYTHONPATH"] = f"{pkg_str}{os.pathsep}{existing_pp}" if existing_pp else pkg_str

        spawn_kwargs: Dict[str, Any] = {
            "cwd": pkg_str,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            spawn_kwargs["creationflags"] = CREATE_NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)

        with self._state_lock:
            if self._mascot_launcher is not None:
                proc = self._mascot_launcher(cmd, spawn_kwargs)
            else:
                proc = subprocess.Popen(cmd, **spawn_kwargs)
            self._mascot_proc = proc
            self._mascot_pid = int(getattr(proc, "pid", 0) or 0) or None

        status = self.get_mascot_status()
        status.update({"already_running": False, "dry_run": False, "command": cmd})
        return status

    def _terminate_pid_safe(self, pid: int) -> bool:
        if pid <= 0:
            return False
        if self._mascot_stopper is not None:
            return bool(self._mascot_stopper(pid))
        if os.name == "nt":
            try:
                PROCESS_TERMINATE = 0x0001
                kernel32 = ctypes.windll.kernel32
                h = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
                if h:
                    try:
                        return bool(kernel32.TerminateProcess(h, 0))
                    finally:
                        kernel32.CloseHandle(h)
            except Exception as exc:
                log.warning("Win32 TerminateProcess mascot pid=%s failed: %s", pid, exc)
            return False
        try:
            os.kill(int(pid), 15)
            return True
        except OSError:
            return False

    def stop_mascot(self) -> Dict[str, Any]:
        stopped_pid: Optional[int] = None
        with self._state_lock:
            proc = self._mascot_proc
            if proc is not None:
                pid = int(getattr(proc, "pid", 0) or 0) or self._mascot_pid
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception as exc:  # fallback(reason=force_kill_mascot_after_graceful_terminate_timeout)
                        log.debug("Mascot terminate fallback to kill (pid=%s): %s", pid, exc)
                        try:
                            proc.kill()
                        except Exception as kexc:  # fallback(reason=mascot_process_already_exited)
                            log.debug("Mascot kill ignored (pid=%s): %s", pid, kexc)
                    stopped_pid = pid
                self._mascot_proc = None
                self._mascot_pid = None

        if stopped_pid is None:
            running, pid = self._probe_mascot_process()
            if running and pid:
                if self._terminate_pid_safe(pid):
                    stopped_pid = pid

        try:
            if self._mascot_pid_path.is_file():
                self._mascot_pid_path.unlink()
        except OSError:  # fallback(reason=pid_file_cleanup_optional)
            pass

        return {
            "ok": True,
            "running": False,
            "stopped_pid": stopped_pid,
        }

    def trigger_mascot_demo_expression(
        self,
        *,
        visual_state: str,
        bubble_text: Optional[str] = None,
        duration_s: float = 6.0,
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        mm = _mascot_mod()
        vs = (visual_state or "").strip().lower()
        if vs not in mm.VALID_VISUAL_STATES:
            raise ValueError(f"不支持的 visual_state: {visual_state!r}，必须为 {', '.join(mm.VALID_VISUAL_STATES)}")
        dur = max(0.5, min(60.0, float(duration_s)))
        now = time.monotonic() if now_mono is None else float(now_mono)
        eff_bubble = (
            mm.VISUAL_STATE_DEFAULT_BUBBLES.get(vs, "")
            if bubble_text is None
            else str(bubble_text).strip()[:120]
        )
        with self._state_lock:
            self._demo_visual_state = vs
            self._demo_bubble_text = eff_bubble
            self._demo_until_mono = now + dur
        self._sync_board_pet_async(force=True)
        return {
            "ok": True,
            "visual_state": vs,
            "bubble_text": eff_bubble,
            "label": mm.VISUAL_STATE_LABELS.get(vs, ""),
            "duration_s": dur,
            "mascot": self.get_mascot_summary(now_mono=now),
        }

    def _sync_board_pet_async(self, *, force: bool = False) -> None:
        """非阻塞推送当前小瑞表情、专注时长与 MiniCPM 模型脉搏至松果实体屏（离线/关闭时静默降级）。"""
        if self._closed:
            return
        settings = self.store.get_settings()
        if not bool(settings.get("board_pet_screen_enabled", True)):
            with self._state_lock:
                self._board_pet_synced = False
            return
        vis = self.compute_mascot_visual()
        pulse = self.get_active_model_pulse()
        with self._state_lock:
            focus_mins = round(self._focus_seconds_runtime / 60.0, 1)

        def _push_job() -> None:
            ok = self.camera.push_pet_state(
                visual_state=vis["visual_state"],
                label=vis["label"],
                bubble_text=vis["bubble_text"],
                focus_minutes=focus_mins,
                mode="pc_sync",
                model_badge=pulse["badge"],
                force=force,
            )
            with self._state_lock:
                self._board_pet_synced = bool(ok)

        try:
            self._pet_sync_pool.submit(_push_job)
        except RuntimeError:
            pass

    def _apply_board_pet_status(self, st: Dict[str, Any], *, stream_online: bool = False, now_mono: Optional[float] = None) -> bool:
        """将松果板端实时的「翻转即专注 / 纯电子宠物待机 / 关灯睡觉 / 轻戳互动」双向同步至 PC 端与透明桌宠。"""
        if not isinstance(st, dict) or not st.get("online"):
            return False
        if not bool(st.get("auto_presence", False)):
            return False

        now = time.monotonic() if now_mono is None else float(now_mono)
        presence_active = bool(st.get("presence_active", False))
        dark_sleep = bool(st.get("dark_sleep_active", False))
        board_vs = str(st.get("visual_state") or "idle").strip().lower()
        poke_seq = int(st.get("poke_seq") or 0)
        standalone_mode = bool(st.get("standalone_mode", False))
        board_pet_present = bool(st.get("pet_present", True))
        exit_seq = int(st.get("portal_exit_seq") or 0)
        exit_reason = str(st.get("portal_exit_reason") or "")
        exit_y = int(st.get("portal_exit_y") or 240)
        exit_vx = float(st.get("portal_exit_vx") or 0.0)
        exit_vy = float(st.get("portal_exit_vy") or 0.0)
        exit_y_ratio = max(0.08, min(0.92, exit_y / float(max(1, int(st.get("screen_h") or 480)))))
        board_phone_conf = float(st.get("phone_conf") or 0.0)

        need_sync_owner_false = False
        trigger_cb_args: Optional[Tuple[str, float]] = None
        trigger_sense_vlm = False

        with self._state_lock:
            self._board_pet_synced = True
            prev_init = self._board_presence_synced_init
            prev_presence = self._last_board_presence
            prev_dark = self._last_board_dark_sleep
            prev_poke = self._last_board_poke_seq
            prev_vs = self._last_board_visual_state
            prev_exit_seq = self._last_board_portal_exit_seq

            self._board_presence_synced_init = True
            self._last_board_presence = presence_active
            self._last_board_dark_sleep = dark_sleep
            self._last_board_poke_seq = poke_seq
            self._last_board_visual_state = board_vs
            self._last_board_portal_exit_seq = exit_seq

            # 0) 首次建连且小瑞归属在主屏 -> 通知松果隐藏第二只小瑞（三屏严格唯一真身！）
            if (not prev_init) and self._pet_owner == "pc" and board_pet_present and (not dark_sleep) and (not standalone_mode):
                need_sync_owner_false = True

            # 0B) 板端触发破壁跳回主屏（镜头开始对人自动跳回 OR 跨屏鼠标左拖/弹球甩出松果）
            if prev_exit_seq is not None and exit_seq > prev_exit_seq:
                self._pet_owner = "pc"
                self._portal_fx_seq += 1
                self._portal_fx_dir = "from_right"
                self._portal_fx_y_ratio = exit_y_ratio
                self._portal_fx_reason = exit_reason or "camera_person_jump"
                self._portal_fx_vx = exit_vx
                self._portal_fx_vy = exit_vy
                if exit_reason == "camera_person_jump":
                    self._state = "FOCUSING"
                    self._state_label = STATE_LABELS["FOCUSING"]
                    self._evidence_zh = "镜头对人，小瑞已自动跳回主屏"
                    self._last_bubble_text = "开始专注啦，我先回主屏陪你~"
                elif exit_reason == "pinball_fling":
                    self._last_bubble_text = "哇呀，弹回大屏啦~"
                else:
                    self._last_bubble_text = "咻~ 回来啦！"
                self._last_bubble_mono = now
                trigger_cb_args = (exit_reason, exit_y_ratio)

            # 0C) 端云按需复核：仅在板端 NPU 明确检到疑似持手机时才自动热拍复核，平时安静陪伴绝不乱打扰！
            if (
                presence_active
                and (not dark_sleep)
                and (not stream_online)
                and (not standalone_mode)
                and (not self._vlm_in_flight)
                and self.vlm.config.is_live
                and board_phone_conf >= 0.38
            ):
                if (now - self._last_board_sense_vlm_mono) >= 8.0:
                    self._last_board_sense_vlm_mono = now
                    trigger_sense_vlm = True

            # 1) 轻戳松果实体屏 -> 纯萌宠轻互动，绝不偷偷截屏乱说话
            if prev_poke is not None and poke_seq > prev_poke and not dark_sleep:
                self._demo_visual_state = "speaking"
                self._demo_bubble_text = ""
                self._demo_until_mono = now + 1.8
                return True

            # 2) 关灯暗房睡觉 <-> 开灯醒来（关灯时保证唯一小瑞留在松果微光屏上吹泡泡睡觉！）
            if dark_sleep and (not prev_dark or not prev_init):
                self._demo_visual_state = None
                self._pet_owner = "board"
                self._state = "DROWSY"
                self._state_label = "暗房休眠"
                self._evidence_zh = "松果物理光感检测到环境关灯，唯一小瑞在桌角微光屏闭眼吹泡泡睡觉"
                self._last_bubble_text = "关灯啦，小瑞吹泡泡睡会儿 zZ"
                self._last_bubble_mono = now
                return True
            if (not dark_sleep) and prev_dark:
                if presence_active:
                    self._pet_owner = "pc"
                    self._portal_fx_seq += 1
                    self._portal_fx_dir = "from_right"
                    self._portal_fx_reason = "wake_return"
                    self._state = "FOCUSING"
                    self._state_label = STATE_LABELS["FOCUSING"]
                    self._last_bubble_text = "开灯啦，小瑞醒来继续陪你专注！"
                else:
                    self._state = "IDLE"
                    self._state_label = STATE_LABELS["IDLE"]
                    self._last_bubble_text = "早安呀，回到纯电子宠物待机模式~"
                self._last_bubble_mono = now
                return True
            if dark_sleep:
                return False

            # 3) 翻转即专注 <-> 纯电子宠物待机（镜头对人 vs 没对人）
            demo_active = bool(self._demo_visual_state and now < self._demo_until_mono)
            if not demo_active and not self._privacy_shield_active:
                if presence_active and (prev_presence is not True or (not prev_init and self._state == "IDLE")):
                    self._state = "FOCUSING"
                    self._state_label = STATE_LABELS["FOCUSING"]
                    self._evidence_zh = "检测到人在镜头前，开启专注计时"
                    if not trigger_cb_args:
                        self._last_bubble_text = "看到你啦，专注开始！"
                        self._last_bubble_mono = now
                    changed_any = True
                elif (
                    (not presence_active)
                    and (not stream_online or self._state != "AWAY")
                    and (prev_presence is not False or (not prev_init and not stream_online))
                ):
                    if not stream_online:
                        self._state = "IDLE"
                        self._state_label = STATE_LABELS["IDLE"]
                        self._evidence_zh = "屏幕朝向主人，切回小助手模式"
                        self._last_bubble_text = "休息一下，戳我可以看看屏幕哦~"
                        self._last_bubble_mono = now
                        changed_any = True
                    else:
                        # 实时视觉监控流在线时，不在座由 VLM 精准判定离座护屏(AWAY)，避免抢先覆写成待机清零离座计时
                        changed_any = bool(trigger_cb_args)
                else:
                    changed_any = bool(trigger_cb_args)
            else:
                changed_any = bool(trigger_cb_args)

            # 4) 脱机态或板端自主抓包红脸时同步反映到桌面小瑞
            if standalone_mode and presence_active and board_vs == "phone_alert" and prev_vs != "phone_alert":
                self._state = "PHONE_ALERT"
                self._state_label = STATE_LABELS["PHONE_ALERT"]
                self._last_bubble_text = str(st.get("bubble_text") or "松果抓包刷手机啦！")[:80]
                self._last_bubble_mono = now
                changed_any = True

        if need_sync_owner_false:
            try:
                self._pet_sync_pool.submit(lambda: self.camera.send_pet_portal("sync_owner", pet_present=False))
            except RuntimeError:
                pass
        if trigger_cb_args is not None and self._on_board_portal_exit_cb is not None:
            try:
                self._on_board_portal_exit_cb(trigger_cb_args[0], trigger_cb_args[1])
            except Exception as exc:  # fallback(reason=portal_exit_callback_must_not_crash_tick)
                log.warning("Board portal exit callback failed: %s", exc)
        if trigger_sense_vlm and not self._closed:
            settings_now = self.store.get_settings()
            if bool(settings_now.get("vlm_enabled", True)):
                with self._state_lock:
                    can_start = not self._vlm_in_flight
                    if can_start:
                        self._vlm_in_flight = True
                if can_start:
                    eff_persona = str(settings_now.get("persona") or "sharp")
                    os_copy = self.get_os_context()

                    def _sense_vlm_job() -> None:
                        try:
                            jpg, _meta = self.camera.capture_snapshot(quality=74, width=640, height=480, timeout_s=1.2)
                            rgb = decode_image_to_rgb(jpg)
                            clarity_p = int(extract_fast_frame_features(rgb)["clarity_pct"])
                            self.gate.record_direct_vlm_call(rgb)
                            res = self.vlm.analyze_focus_frame(
                                jpg,
                                os_copy,
                                persona=eff_persona,
                                use_deep_model=(board_phone_conf >= 0.38),
                            )
                            self._record_model_pulse(
                                str(res.get("model") or self.vlm.config.fast_model),
                                latency_ms=float(res.get("latency_ms") or 0.0),
                                scene_tag=str(res.get("state_label") or ""),
                            )
                            self._apply_analysis_result(
                                res,
                                os_copy,
                                persona=eff_persona,
                                auto_act=bool(settings_now.get("auto_os_actions", True)),
                                elapsed_s=4.0,
                                clarity_pct=clarity_p,
                            )
                        except Exception as exc:
                            log.debug("Sense-triggered MiniCPM check skipped: %s", exc)
                        finally:
                            with self._state_lock:
                                self._vlm_in_flight = False

                    try:
                        self._vlm_pool.submit(_sense_vlm_job)
                    except RuntimeError:
                        with self._state_lock:
                            self._vlm_in_flight = False

        return changed_any

    def _pull_board_pet_async(self, *, stream_online: bool = False) -> None:
        """非阻塞轮询松果 `/pet/status`（每 0.45s 一次），把板端翻转/跳屏/关灯实时同步给 PC 桌宠。"""
        if self._closed:
            return
        settings = self.store.get_settings()
        if not bool(settings.get("board_pet_screen_enabled", True)):
            return
        now = time.monotonic()
        with self._state_lock:
            if self._board_poll_in_flight or (now - self._last_board_poll_mono) < 0.45:
                return
            self._board_poll_in_flight = True
            self._last_board_poll_mono = now

        def _poll_job() -> None:
            try:
                st = self.camera.get_pet_status(timeout_s=0.4)
                self._apply_board_pet_status(st, stream_online=stream_online)
            except Exception as exc:
                log.debug("Board pet pull skipped: %s", exc)
            finally:
                with self._state_lock:
                    self._board_poll_in_flight = False

        try:
            self._pet_sync_pool.submit(_poll_job)
        except RuntimeError:
            with self._state_lock:
                self._board_poll_in_flight = False

    # ------------------------------------------------------------------ 1. 极速心跳巡检 (<150ms 绝不阻塞)
    def monitor_tick(
        self,
        *,
        auto_act: bool = True,
        vlm_enabled: Optional[bool] = None,
        persona: Optional[str] = None,
        client: str = "web",
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        eff_client = "mascot" if (client or "").strip().lower() == "mascot" else "web"
        settings = self.store.get_settings()
        eff_persona = (persona or settings.get("persona") or "sharp").strip().lower()
        eff_vlm = bool(settings.get("vlm_enabled", True)) if vlm_enabled is None else bool(vlm_enabled)

        os_ctx = self.get_os_context()
        # 护栏 ③ 实时清零：一旦手回键盘/鼠标继续编码或学习，立刻清零观察期计数
        self.fp_guard.observe_os_activity(os_ctx)

        # 帧仅驻留内存局部变量（ephemeral_frames=True 绝不写盘）
        frame_bytes = self.camera.get_latest_frame_fast(snapshot_quality=68)
        online = frame_bytes is not None

        pc_cam_enabled = bool(settings.get("pc_webcam_enabled", False))
        pc_cam_avail = self.pc_webcam.probe_available() if pc_cam_enabled else False
        dual_cam_active = bool(pc_cam_enabled and pc_cam_avail and online)

        frame_rgb = None
        if frame_bytes:
            try:
                frame_rgb = decode_image_to_rgb(frame_bytes)
            except Exception as exc:
                log.warning("Tick frame decode skipped: %s", exc)
                frame_rgb = None
                online = False
                dual_cam_active = False

        gate_out = self.gate.evaluate(
            frame_rgb,
            os_ctx,
            vlm_enabled=eff_vlm,
            phone_alert_s=float(settings.get("phone_alert_s", 20)),
            away_freeze_s=float(settings.get("away_freeze_s", 15)),
            suspected_active=self.fp_guard.is_suspected,
            now_ts=now_ts,
        )

        silent_mode = bool(settings.get("silent_mode", False))
        mono_now = time.monotonic()
        tick_clock = float(now_ts) if now_ts is not None else mono_now
        with self._state_lock:
            if eff_client == "web":
                self._last_web_tick_ref = tick_clock
                self._last_web_tick_ts = time.time() if now_ts is None else float(now_ts)
            web_age_s = (
                (tick_clock - self._last_web_tick_ref)
                if self._last_web_tick_ref is not None
                else 9999.0
            )
            mascot_should_speak = False if silent_mode else bool(web_age_s > WEB_AUDIO_OWNERSHIP_WINDOW_S)

            dt = max(0.0, min(5.0, mono_now - self._last_tick_mono))
            self._last_tick_mono = mono_now

            if online and self._state in ("FOCUSING", "PAPER_STUDY"):
                self._focus_seconds_runtime += dt
            elif online and self._state == "AWAY":
                self._away_seconds += dt
            elif online and self._state in ("PHONE_ALERT", "DROWSY"):
                self._distraction_seconds += dt

            # 离座时间到达阈值时，即使在本地稳态门控下也要及时自动拉起护屏
            need_away_freeze = (
                bool(auto_act and settings.get("auto_os_actions", True))
                and self._state == "AWAY"
                and self._away_seconds >= float(settings.get("away_freeze_s", 15))
                and not self._privacy_shield_active
            )

        if need_away_freeze:
            try:
                af = self.away_freeze(dry_run=False, force_mock=(not self.vlm.config.is_live))
                bp = af["breakpoint"]
                self._queue_client_notifications(
                    voice_prompt="",
                    triggered_action={
                        "action_type": "away_freeze",
                        "label": "离座隐私护屏与断点保存",
                        "detail": bp["summary"],
                        "breakpoint_id": bp["breakpoint_id"],
                        "timestamp": bp["created_at"],
                    },
                    bubble_text=_mascot_mod().VISUAL_STATE_DEFAULT_BUBBLES["away_shield"],
                )
            except Exception as exc:
                log.warning("Tick auto away_freeze warning: %s", exc)

        # 单一去重后台线程异步跑 VLM，绝不阻塞 `/api/monitor/tick`
        should_pc_fallback = (
            (not online)
            and eff_vlm
            and pc_cam_enabled
            and pc_cam_avail
            and ((mono_now - self._last_pc_fallback_mono) >= 8.0)
        )
        if ((online and frame_bytes and gate_out["should_call_vlm"]) or should_pc_fallback) and not self._closed:
            with self._state_lock:
                already_running = self._vlm_in_flight
                if not already_running:
                    self._vlm_in_flight = True
                    if should_pc_fallback:
                        self._last_pc_fallback_mono = mono_now
            if not already_running:
                frame_copy = bytes(frame_bytes) if frame_bytes else None
                os_copy = dict(os_ctx)
                want_pc_front = bool(pc_cam_enabled and pc_cam_avail)
                tick_clarity: Optional[int] = int(gate_out["clarity_pct"]) if frame_copy is not None else None

                def _bg_job() -> None:
                    try:
                        pc_front = self.pc_webcam.capture_single_frame() if want_pc_front else None
                        if frame_copy is None and pc_front is None:
                            return
                        eff_clarity = tick_clarity
                        if eff_clarity is None and pc_front is not None:
                            try:
                                eff_clarity = int(extract_fast_frame_features(decode_image_to_rgb(pc_front))["clarity_pct"])
                            except Exception as exc:  # fallback(reason=optional_pc_front_clarity_feature_extract)
                                log.debug("PC front clarity extract skipped: %s", exc)
                                eff_clarity = None
                        res = self.vlm.analyze_focus_frame(
                            frame_copy,
                            os_copy,
                            persona=eff_persona,
                            use_deep_model=False,
                            pc_front_bytes=pc_front,
                        )
                        self._record_model_pulse(
                            str(res.get("model") or self.vlm.config.fast_model),
                            latency_ms=float(res.get("latency_ms") or 0.0),
                            scene_tag=str(res.get("state_label") or ""),
                        )
                        self._apply_analysis_result(
                            res,
                            os_copy,
                            persona=eff_persona,
                            auto_act=auto_act,
                            elapsed_s=max(dt, 1.0),
                            clarity_pct=eff_clarity,
                        )
                    except Exception as exc:
                        log.warning("Async VLM tick worker failed gracefully: %s", exc)
                    finally:
                        with self._state_lock:
                            self._vlm_in_flight = False

                self._vlm_pool.submit(_bg_job)

        if bool(settings.get("board_pet_screen_enabled", True)):
            self._pull_board_pet_async(stream_online=online)
            if online:
                self._sync_board_pet_async()

        with self._state_lock:
            cur_state = self._state if online or self._state != "IDLE" else "IDLE"
            cur_label = STATE_LABELS.get(cur_state, "待机巡检")
            vlm_pending = self._vlm_in_flight

            triggered_action: Optional[Dict[str, Any]] = None
            act_entry = self._pending_action_by_client.pop(eff_client, None)
            if act_entry is not None and (mono_now - act_entry[1]) <= 10.0:
                triggered_action = act_entry[0]
            if eff_client == "web":
                self._pending_triggered_action = None

            voice_prompt = ""
            voice_seq = 0
            v_entry = self._pending_voice_by_client.pop(eff_client, None)
            if v_entry is not None and (mono_now - v_entry[2]) <= 10.0:
                voice_prompt, voice_seq = v_entry[0], v_entry[1]
            if eff_client == "web":
                self._pending_voice_prompt = ""

            shield = self._privacy_shield_active
            dist_s = round(self._distraction_seconds, 1)
            away_s = round(self._away_seconds, 1)
            level = self._intervention_level
            conf = round(self._confidence, 3)
            ev = self._evidence_zh
            last_web_ts = self._last_web_tick_ts

        active_bp = self.store.get_active_breakpoint() if shield else None
        return {
            "ok": True,
            "online": online,
            "state": cur_state,
            "state_label": cur_label,
            "confidence": conf,
            "evidence_zh": ev,
            "distraction_seconds": dist_s,
            "away_seconds": away_s,
            "intervention_level": level,
            "privacy_shield_active": shield,
            "active_breakpoint": active_bp,
            "os_context": os_ctx,
            "gate_stats": gate_out["gate_stats"],
            "vlm_pending": vlm_pending,
            "triggered_action": triggered_action,
            "voice_prompt": voice_prompt,
            "voice_seq": voice_seq,
            "silent_mode": silent_mode,
            "should_speak": False if silent_mode else bool(voice_prompt),
            "mascot_should_speak": mascot_should_speak,
            "last_web_tick_ts": last_web_ts,
            "mascot": self.get_mascot_summary(),
            "board_pet_synced": bool(self._board_pet_synced),
            "dual_cam_active": bool(dual_cam_active),
            "notify_status": self.get_notify_status(),
            "false_positive_guard": self.fp_guard.get_status(),
            "clarity_pct": int(gate_out["clarity_pct"]),
            "motion_delta": float(gate_out["motion_delta"]),
            "timestamp": _now_iso(),
        }

    # ------------------------------------------------------------------ 2. 同步深度研判
    def analyze_now(
        self,
        *,
        image_bytes: Optional[bytes] = None,
        capture_from_board: bool = True,
        persona: Optional[str] = None,
        auto_act: bool = False,
        force_mock: bool = False,
        hint: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        settings = self.store.get_settings()
        eff_persona = (persona or settings.get("persona") or "sharp").strip().lower()
        os_ctx = self.get_os_context()

        raw_bytes = image_bytes
        pc_cam_enabled = bool(settings.get("pc_webcam_enabled", False))
        pc_front_bytes: Optional[bytes] = None

        if raw_bytes is None and capture_from_board:
            try:
                raw_bytes, _meta = self.camera.capture_snapshot(quality=84)
            except BoardCameraOfflineError:
                # 若松果临时离线但用户开启了 PC Webcam，优雅降级用电脑前置摄像头继续护航
                if pc_cam_enabled and self.pc_webcam.probe_available():
                    pc_front_bytes = self.pc_webcam.capture_single_frame()
                if pc_front_bytes is None:
                    raise

        if raw_bytes is not None and pc_cam_enabled and self.pc_webcam.probe_available():
            pc_front_bytes = self.pc_webcam.capture_single_frame()

        frame_rgb = decode_image_to_rgb(raw_bytes or pc_front_bytes) if (raw_bytes or pc_front_bytes) else None
        clarity_pct: Optional[int] = (
            int(extract_fast_frame_features(frame_rgb)["clarity_pct"]) if frame_rgb is not None else None
        )
        self.gate.record_direct_vlm_call(frame_rgb)

        analysis = self.vlm.analyze_focus_frame(
            raw_bytes,
            os_ctx,
            persona=eff_persona,
            use_deep_model=True,
            force_mock=force_mock,
            hint=hint,
            pc_front_bytes=pc_front_bytes,
        )
        self._record_model_pulse(
            str(analysis.get("model") or self.vlm.config.vision_model),
            latency_ms=float(analysis.get("latency_ms") or 0.0),
            scene_tag=str(analysis.get("state_label") or ""),
        )
        applied = self._apply_analysis_result(
            analysis,
            os_ctx,
            persona=eff_persona,
            auto_act=auto_act,
            elapsed_s=3.0,
            dry_run_os=force_mock,
            clarity_pct=clarity_pct,
            notify_dry_run=True if force_mock else None,
        )
        with self._state_lock:
            shield = self._privacy_shield_active
        active_bp = self.store.get_active_breakpoint() if shield else None
        silent_mode = bool(settings.get("silent_mode", False))

        return {
            "ok": True,
            "state": applied["state"],
            "state_label": applied["state_label"],
            "confidence": applied["confidence"],
            "evidence_zh": applied["evidence_zh"],
            "intervention_level": applied["intervention_level"],
            "os_context": os_ctx,
            "voice_prompt": applied["voice_prompt"],
            "silent_mode": silent_mode,
            "should_speak": applied["should_speak"],
            "model": analysis["model"],
            "engine": analysis["engine"],
            "dual_cam": bool(analysis.get("dual_cam", False)),
            "camera_source": str(analysis.get("camera_source", "pineacam")),
            "latency_ms": analysis["latency_ms"],
            "triggered_action": applied["triggered_action"],
            "notification": applied["notification"],
            "privacy_shield_active": shield,
            "active_breakpoint": active_bp,
            "gate_stats": self.gate.get_stats(),
            "notify_status": self.get_notify_status(),
            "false_positive_guard": applied["false_positive_guard"],
            "timestamp": _now_iso(),
        }

    # ------------------------------------------------------------------ 3. 4 大单人动作
    def bookmark_screen(
        self,
        *,
        screen_bytes: Optional[bytes] = None,
        note_hint: str = "",
        force_mock: bool = False,
        os_context_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        os_ctx = dict(os_context_override) if os_context_override else self.get_os_context()
        settings = self.store.get_settings()
        persona = str(settings.get("persona") or "sharp")

        raw_screen = screen_bytes
        if raw_screen is None:
            raw_screen = self.os_ctrl.capture_screen()

        # 统一规范保存 JPEG 原屏图
        with Image.open(io.BytesIO(raw_screen)) as img:
            rgb = img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=88, optimize=True)
            norm_jpeg = buf.getvalue()

        summarized = self.vlm.summarize_screen_bookmark(
            norm_jpeg,
            os_ctx,
            note_hint=note_hint,
            force_mock=force_mock,
        )
        self._record_model_pulse(
            str(summarized.get("model") or self.vlm.config.vision_model),
            latency_ms=float(summarized.get("latency_ms") or 0.0),
            scene_tag="AI重点书签",
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        bm = self.store.save_bookmark(
            title=summarized["title"],
            summary=summarized["summary"],
            key_points=summarized["key_points"],
            tags=summarized["tags"],
            window_title=str(os_ctx.get("window_title") or ""),
            process_name=str(os_ctx.get("process_name") or ""),
            app_category=str(os_ctx.get("app_category") or "other"),
            image_bytes=norm_jpeg,
            source=summarized["engine"],
            model=summarized["model"],
            latency_ms=total_ms,
        )
        voice = compose_persona_voice(
            "GESTURE_THUMB",
            persona,
            window_title=bm["window_title"],
            process_name=bm["process_name"],
        )
        self.store.record_event(
            state="GESTURE_THUMB",
            state_label=STATE_LABELS["GESTURE_THUMB"],
            confidence=0.96,
            evidence_zh=f"AI 重点瞬存：{bm['title']}",
            window_title=bm["window_title"],
            process_name=bm["process_name"],
            app_category=bm["app_category"],
            intervention_level=0,
            action_type="bookmark_screen",
            voice_prompt=voice,
            source=summarized["engine"],
        )
        return {
            "ok": True,
            "bookmark": bm,
            "voice_prompt": voice,
            "latency_ms": total_ms,
        }

    def media_toggle(self, *, dry_run: bool = False) -> Dict[str, Any]:
        res = self.os_ctrl.trigger_media_mute_pause(dry_run=dry_run)
        if not res.get("debounced"):
            os_ctx = self.get_os_context()
            self.store.record_event(
                state="GESTURE_PALM",
                state_label=STATE_LABELS["GESTURE_PALM"],
                confidence=0.95,
                evidence_zh="已执行一键暂停播放并静音" if res["is_muted"] else "已恢复声音状态",
                window_title=str(os_ctx.get("window_title") or ""),
                process_name=str(os_ctx.get("process_name") or ""),
                app_category=str(os_ctx.get("app_category") or "other"),
                intervention_level=0,
                action_type="mute_pause",
                voice_prompt=res["voice_prompt"],
                source="dry_run" if dry_run else "win32",
            )
        return res

    def away_freeze(
        self,
        *,
        dry_run: bool = False,
        window_title: Optional[str] = None,
        process_name: Optional[str] = None,
        force_mock: bool = False,
    ) -> Dict[str, Any]:
        """离座自动护屏并保存心流断点（严禁调用强锁系统接口，纯前端全屏磨砂幕布软控）。"""
        settings = self.store.get_settings()
        persona = str(settings.get("persona") or "sharp")
        os_ctx = self.get_os_context()

        with self._state_lock:
            fallback_os = dict(self._last_non_away_os)
            recent_ev = self._evidence_zh

        wt = (window_title if window_title is not None else (os_ctx.get("window_title") or fallback_os.get("window_title") or "桌面任务")).strip()
        pn = (process_name if process_name is not None else (os_ctx.get("process_name") or fallback_os.get("process_name") or "")).strip()
        cat = classify_app_category(wt, pn)

        self.os_ctrl.trigger_media_pause_only(dry_run=dry_run)
        composed = self.vlm.compose_away_breakpoint(
            window_title=wt,
            process_name=pn,
            app_category=cat,
            persona=persona,
            recent_summary=recent_ev if self._state in ("FOCUSING", "PAPER_STUDY") else "",
            force_mock=force_mock,
        )
        bp = self.store.create_breakpoint(
            summary=composed["summary"],
            window_title=wt,
            process_name=pn,
            app_category=cat,
            voice_resume=composed["voice_resume"],
        )
        with self._state_lock:
            self._privacy_shield_active = True
            self._state = "AWAY"
            self._state_label = STATE_LABELS["AWAY"]
            self._evidence_zh = f"已离座并开启隐私护屏，心流断点：{bp['summary']}"
            self._intervention_level = 1
            self._last_voice_prompt = composed["voice_away"]
        self._queue_client_notifications(
            voice_prompt="",
            bubble_text=_mascot_mod().VISUAL_STATE_DEFAULT_BUBBLES["away_shield"],
        )
        self._sync_board_pet_async(force=True)

        self.store.record_event(
            state="AWAY",
            state_label=STATE_LABELS["AWAY"],
            confidence=0.96,
            evidence_zh=bp["summary"],
            window_title=wt,
            process_name=pn,
            app_category=cat,
            intervention_level=1,
            action_type="away_freeze",
            voice_prompt=composed["voice_away"],
            source="mock" if force_mock else "live",
        )
        return {
            "ok": True,
            "privacy_shield_active": True,
            "breakpoint": bp,
            "voice_prompt": composed["voice_away"],
        }

    def return_resume(self) -> Dict[str, Any]:
        """回座秒解隐私护屏，返回离座前心流断点卡与温柔接续语音。"""
        settings = self.store.get_settings()
        persona = str(settings.get("persona") or "sharp")
        bp = self.store.mark_breakpoint_resumed()
        if bp is not None:
            voice = bp.get("voice_resume") or compose_return_resume_voice(persona, bp.get("summary", ""))
            detail = f"已回座解除护屏，接续断点：{bp['summary']}"
        else:
            voice = compose_return_resume_voice(persona, "刚才的桌面专注任务")
            detail = "已回座解除隐私护屏，随时继续保持心流"

        with self._state_lock:
            self._privacy_shield_active = False
            self._away_seconds = 0.0
            self._distraction_seconds = 0.0
            self._state = "FOCUSING"
            self._state_label = STATE_LABELS["FOCUSING"]
            self._intervention_level = 0
            self._evidence_zh = detail
            self._last_voice_prompt = voice
            self._speaking_until_mono = time.monotonic() + 5.0
            self._speaking_bubble = voice[:120]
        self._queue_client_notifications(voice_prompt="", bubble_text=voice)
        self._sync_board_pet_async(force=True)

        os_ctx = self.get_os_context()
        self.store.record_event(
            state="FOCUSING",
            state_label=STATE_LABELS["FOCUSING"],
            confidence=0.95,
            evidence_zh=detail,
            window_title=(bp or {}).get("window_title") or str(os_ctx.get("window_title") or ""),
            process_name=(bp or {}).get("process_name") or str(os_ctx.get("process_name") or ""),
            app_category=(bp or {}).get("app_category") or str(os_ctx.get("app_category") or "other"),
            intervention_level=0,
            action_type="return_resume",
            voice_prompt=voice,
            source="system",
        )
        return {
            "ok": True,
            "privacy_shield_active": False,
            "breakpoint": bp,
            "voice_prompt": voice,
        }

    # ------------------------------------------------------------------ 4. 5 套离线/演示场景确定性模拟
    def simulate_scenario(self, scenario: str, *, dry_run: bool = True) -> Dict[str, Any]:
        sc = (scenario or "").strip().lower()
        settings = self.store.get_settings()
        persona = str(settings.get("persona") or "sharp")

        if sc == "study_bilibili":
            sim_os = {
                "ok": True,
                "window_title": "【高数强化】微积分与拉普拉斯变换网课 - 哔哩哔哩",
                "process_name": "msedge.exe",
                "app_category": "video",
                "idle_seconds": 18.0,
                "is_muted": self.os_ctrl.is_muted,
                "timestamp": _now_iso(),
            }
            analysis = self.vlm.analyze_focus_frame(
                None,
                sim_os,
                persona=persona,
                force_mock=True,
                hint={
                    "state": "PAPER_STUDY",
                    "confidence": 0.94,
                    "holding_phone": False,
                    "holding_pen_or_paper": True,
                    "evidence_zh": "前台为 B 站高数网课，松果识别到手持圆珠笔在草稿纸演算，双模态判定学习放行",
                },
            )
            applied = self._apply_analysis_result(analysis, sim_os, persona=persona, auto_act=False, elapsed_s=30.0)
            with self._state_lock:
                self._privacy_shield_active = False
            return {
                "ok": True,
                "scenario": sc,
                "state": applied["state"],
                "state_label": applied["state_label"],
                "confidence": applied["confidence"],
                "evidence_zh": applied["evidence_zh"],
                "intervention_level": applied["intervention_level"],
                "privacy_shield_active": False,
                "active_breakpoint": None,
                "breakpoint": None,
                "bookmark": None,
                "triggered_action": None,
                "os_context": sim_os,
                "voice_prompt": "网课纸笔学习中，保持心流不打扰",
                "gate_stats": self.gate.get_stats(),
                "timestamp": _now_iso(),
            }

        if sc == "phone_caught":
            sim_os = {
                "ok": True,
                "window_title": "server.py - flow_sentinel - Visual Studio Code",
                "process_name": "Code.exe",
                "app_category": "coding",
                "idle_seconds": 26.0,
                "is_muted": self.os_ctrl.is_muted,
                "timestamp": _now_iso(),
            }
            with self._state_lock:
                self._distraction_seconds = max(self._distraction_seconds, float(settings.get("phone_alert_s", 20)))
                self._last_phone_voice_mono = -1e9
            analysis = self.vlm.analyze_focus_frame(
                None,
                sim_os,
                persona=persona,
                force_mock=True,
                hint={
                    "state": "PHONE_ALERT",
                    "confidence": 0.95,
                    "holding_phone": True,
                    "holding_pen_or_paper": False,
                    "evidence_zh": "VS Code 已空闲 26 秒，松果捕获低头双手持手机分心画面",
                },
            )
            applied = self._apply_analysis_result(
                analysis,
                sim_os,
                persona=persona,
                auto_act=False,
                elapsed_s=6.0,
                dry_run_os=dry_run,
                bypass_guard=True,
                notify_dry_run=dry_run,
            )
            voice = applied["voice_prompt"] or compose_persona_voice(
                "PHONE_ALERT", persona, window_title=sim_os["window_title"], process_name=sim_os["process_name"]
            )
            silent_mode = bool(settings.get("silent_mode", False))
            return {
                "ok": True,
                "scenario": sc,
                "state": applied["state"],
                "state_label": applied["state_label"],
                "confidence": applied["confidence"],
                "evidence_zh": applied["evidence_zh"],
                "intervention_level": max(2, applied["intervention_level"]),
                "privacy_shield_active": False,
                "active_breakpoint": None,
                "breakpoint": None,
                "bookmark": None,
                "triggered_action": {
                    "action_type": "phone_alert",
                    "label": "双模态人设无声弹窗与督学提醒" if silent_mode else "双模态人设语音督学提醒",
                    "detail": voice,
                    "timestamp": _now_iso(),
                },
                "notification": applied["notification"],
                "os_context": sim_os,
                "voice_prompt": voice,
                "silent_mode": silent_mode,
                "should_speak": False if silent_mode else bool(voice),
                "gate_stats": self.gate.get_stats(),
                "notify_status": self.get_notify_status(),
                "false_positive_guard": self.fp_guard.get_status(),
                "timestamp": _now_iso(),
            }

        if sc == "thumb_bookmark":
            sim_os = {
                "ok": True,
                "window_title": "RLC 串联谐振与传递函数推导 - 哔哩哔哩",
                "process_name": "msedge.exe",
                "app_category": "study",
                "idle_seconds": 3.0,
                "is_muted": self.os_ctrl.is_muted,
                "timestamp": _now_iso(),
            }
            demo_jpg = _render_demo_screen_jpeg(
                "RLC Series Resonance Notes",
                "Key Formula & Transfer Function",
                [
                    "H(s) = 1 / (L*C*s^2 + R*C*s + 1)",
                    "Resonant Angular Frequency: w0 = 1 / sqrt(L*C)",
                    "Quality Factor: Q = (1/R) * sqrt(L/C)",
                    "Measured Peak: f0 = 5.03 kHz, I_max = 28.6 mA",
                ],
            )
            bm_res = self.bookmark_screen(
                screen_bytes=demo_jpg,
                note_hint="RLC 串联谐振核心公式与品质因数推导",
                force_mock=True,
                os_context_override=sim_os,
            )
            bm = bm_res["bookmark"]
            with self._state_lock:
                self._state = "GESTURE_THUMB"
                self._state_label = STATE_LABELS["GESTURE_THUMB"]
                self._evidence_zh = f"检测到隔空竖大拇指，已免切屏瞬存「{bm['title']}」"
                self._intervention_level = 0
                self._privacy_shield_active = False
            action = {
                "action_type": "bookmark_screen",
                "label": "AI 重点瞬存书签",
                "detail": bm["title"],
                "bookmark_id": bm["bookmark_id"],
                "timestamp": bm["created_at"],
            }
            self._queue_client_notifications(
                voice_prompt=bm_res["voice_prompt"],
                triggered_action=action,
                bubble_text="已截屏记下重点！",
            )
            return {
                "ok": True,
                "scenario": sc,
                "state": "GESTURE_THUMB",
                "state_label": STATE_LABELS["GESTURE_THUMB"],
                "confidence": 0.96,
                "evidence_zh": f"检测到隔空竖大拇指，已免切屏瞬存「{bm['title']}」",
                "intervention_level": 0,
                "privacy_shield_active": False,
                "active_breakpoint": None,
                "breakpoint": None,
                "bookmark": bm,
                "triggered_action": action,
                "os_context": sim_os,
                "voice_prompt": bm_res["voice_prompt"],
                "gate_stats": self.gate.get_stats(),
                "timestamp": _now_iso(),
            }

        if sc == "palm_mute":
            sim_os = self.get_os_context()
            m_res = self.os_ctrl.trigger_media_mute_pause(dry_run=dry_run, respect_cooldown=False)
            self.store.record_event(
                state="GESTURE_PALM",
                state_label=STATE_LABELS["GESTURE_PALM"],
                confidence=0.95,
                evidence_zh="检测到隔空张掌停 1 秒，已执行一键静音与暂停播放",
                window_title=str(sim_os.get("window_title") or ""),
                process_name=str(sim_os.get("process_name") or ""),
                app_category=str(sim_os.get("app_category") or "other"),
                intervention_level=0,
                action_type="mute_pause",
                voice_prompt=m_res["voice_prompt"],
                source="dry_run" if dry_run else "win32",
            )
            with self._state_lock:
                self._state = "GESTURE_PALM"
                self._state_label = STATE_LABELS["GESTURE_PALM"]
                self._evidence_zh = "检测到隔空张掌停 1 秒，已一键暂停播放并静音"
                self._intervention_level = 0
            action = {
                "action_type": "mute_pause",
                "label": "一键静音并暂停播放",
                "detail": "已静音（模拟）" if dry_run else ("已静音" if m_res["is_muted"] else "已恢复声音"),
                "dry_run": dry_run,
                "is_muted": m_res["is_muted"],
                "timestamp": m_res["timestamp"],
            }
            self._queue_client_notifications(
                voice_prompt=m_res["voice_prompt"],
                triggered_action=action,
                bubble_text="已静音暂停",
            )
            return {
                "ok": True,
                "scenario": sc,
                "state": "GESTURE_PALM",
                "state_label": STATE_LABELS["GESTURE_PALM"],
                "confidence": 0.95,
                "evidence_zh": "检测到隔空张掌停 1 秒，已一键暂停播放并静音",
                "intervention_level": 0,
                "privacy_shield_active": self._privacy_shield_active,
                "active_breakpoint": self.store.get_active_breakpoint() if self._privacy_shield_active else None,
                "breakpoint": None,
                "bookmark": None,
                "triggered_action": action,
                "os_context": sim_os,
                "voice_prompt": m_res["voice_prompt"],
                "gate_stats": self.gate.get_stats(),
                "timestamp": _now_iso(),
            }

        if sc == "away_and_return":
            af_res = self.away_freeze(
                dry_run=dry_run,
                window_title="法拉第效应实验报告.docx - Word",
                process_name="WINWORD.EXE",
                force_mock=True,
            )
            bp = af_res["breakpoint"]
            sim_os = {
                "ok": True,
                "window_title": bp["window_title"],
                "process_name": bp["process_name"],
                "app_category": bp["app_category"],
                "idle_seconds": 18.0,
                "is_muted": self.os_ctrl.is_muted,
                "timestamp": _now_iso(),
            }
            action = {
                "action_type": "away_freeze",
                "label": "离座隐私护屏与心流断点保存",
                "detail": bp["summary"],
                "breakpoint_id": bp["breakpoint_id"],
                "timestamp": bp["created_at"],
            }
            return {
                "ok": True,
                "scenario": sc,
                "state": "AWAY",
                "state_label": STATE_LABELS["AWAY"],
                "confidence": 0.96,
                "evidence_zh": f"检测到离座超 15 秒，已激活隐私护屏并保存断点：{bp['summary']}",
                "intervention_level": 1,
                "privacy_shield_active": True,
                "active_breakpoint": bp,
                "breakpoint": bp,
                "bookmark": None,
                "triggered_action": action,
                "os_context": sim_os,
                "voice_prompt": af_res["voice_prompt"],
                "resume_voice_prompt": bp.get("voice_resume", ""),
                "gate_stats": self.gate.get_stats(),
                "timestamp": _now_iso(),
            }

        raise ValueError(
            "不支持的 scenario，必须为 study_bilibili | phone_caught | thumb_bookmark | palm_mute | away_and_return"
        )

    # ------------------------------------------------------------------ 3B. 丢到哪看哪：MiniCPM-V-4.7 读屏/看桌吐槽
    def minicpm_peek(
        self,
        *,
        screen_bytes: Optional[bytes] = None,
        include_board_cam: bool = True,
        persona: Optional[str] = None,
        speak: bool = True,
        force_mock: bool = False,
    ) -> Dict[str, Any]:
        """实时调用 MiniCPM-V-4.7-35B-A3B 看懂主人电脑屏幕（+可选松果桌面视角），返回鲜活短评并点亮模型脉搏。"""
        settings = self.store.get_settings()
        eff_persona = (persona or settings.get("persona") or "sharp").strip().lower()
        os_ctx = self.get_os_context()

        raw_screen = screen_bytes
        if raw_screen is None and not force_mock:
            try:
                raw_screen = self.os_ctrl.capture_screen()
            except Exception as exc:
                log.warning("minicpm_peek screen capture degraded: %s", exc)
                raw_screen = None

        desk_bytes: Optional[bytes] = None
        if include_board_cam and not force_mock:
            try:
                desk_bytes = self.camera.get_cached_frame(max_age_s=3.0)
                if desk_bytes is None:
                    desk_bytes, _m = self.camera.capture_snapshot(quality=72, width=640, height=480, timeout_s=1.0)
            except Exception as exc:  # fallback(reason=optional_board_cam_snapshot_in_screen_peek)
                log.debug("Optional board camera capture skipped during screen peek: %s", exc)
                desk_bytes = None

        peek = self.vlm.peek_screen_and_desk(
            raw_screen,
            os_ctx,
            desk_bytes=desk_bytes,
            persona=eff_persona,
            force_mock=force_mock,
        )
        self._record_model_pulse(
            str(peek.get("model") or self.vlm.config.vision_model),
            latency_ms=float(peek.get("latency_ms") or 0.0),
            scene_tag=str(peek.get("scene_tag") or "实时读屏"),
            hold_s=10.0,
        )
        now_m = time.monotonic()
        vs = str(peek.get("visual_state") or "focusing")
        comment = str(peek.get("comment_zh") or "")
        with self._state_lock:
            self._demo_visual_state = vs
            self._demo_bubble_text = comment[:120]
            self._demo_until_mono = now_m + 6.5
            self._last_bubble_text = comment[:120]
            self._last_bubble_mono = now_m
        self._sync_board_pet_async(force=True)

        silent_mode = bool(settings.get("silent_mode", False))
        return {
            "ok": True,
            "mood": peek["mood"],
            "visual_state": vs,
            "scene_tag": peek["scene_tag"],
            "comment_zh": comment,
            "model": peek["model"],
            "engine": peek["engine"],
            "used_desk_cam": bool(peek.get("used_desk_cam", False)),
            "latency_ms": peek["latency_ms"],
            "should_speak": bool(speak and not silent_mode and comment),
            "minicpm_pulse": self.get_active_model_pulse(),
            "mascot": self.get_mascot_summary(),
            "timestamp": _now_iso(),
        }

    # ------------------------------------------------------------------ 5. 语音、看板与健康信息
    def speak_text(self, text: str, *, timeout_s: float = 4.0) -> Dict[str, Any]:
        res = self.vlm.synthesize_voice_wav(text, timeout_s=timeout_s)
        wav_bytes = res.pop("wav_bytes")
        digest = hashlib.sha256(wav_bytes).hexdigest()[:10]
        ts_tag = datetime.now(tz=BJT).strftime("%H%M%S")
        fname = f"tts_{ts_tag}_{digest}.wav"
        (self.audio_dir / fname).write_bytes(wav_bytes)
        est_dur = min(6.0, max(2.8, len(str(text or "")) * 0.18))
        self._record_model_pulse(
            str(res.get("model") or self.vlm.config.tts_model),
            latency_ms=float(res.get("latency_ms") or 0.0),
            scene_tag="情感语音",
            hold_s=max(5.5, est_dur + 1.5),
        )
        with self._state_lock:
            self._speaking_until_mono = time.monotonic() + est_dur
            self._speaking_bubble = str(text or "").strip()[:120]
        res["ok"] = True
        res["audio_path"] = fname
        res["audio_url"] = f"/api/audio/{fname}"
        return res

    def get_dashboard(self) -> Dict[str, Any]:
        with self._state_lock:
            shield = self._privacy_shield_active
            focus_rt = self._focus_seconds_runtime
        return {
            "ok": True,
            "summary": self.store.get_dashboard_summary(focus_seconds_runtime=focus_rt),
            "gate_stats": self.gate.get_stats(),
            "recent_events": self.store.list_events(limit=25),
            "recent_bookmarks": self.store.list_bookmarks(limit=12),
            "active_breakpoint": self.store.get_active_breakpoint() if shield else self.store.get_latest_breakpoint(),
            "privacy_shield_active": shield,
            "settings": self.store.get_settings(),
            "mascot": self.get_mascot_summary(),
            "notify_status": self.get_notify_status(),
            "false_positive_guard": self.fp_guard.get_status(),
        }

    def health_info(self) -> Dict[str, Any]:
        cam = self.get_camera_status()
        cam_online = bool(cam.get("online", False))
        settings = self.store.get_settings()
        pc_avail = self.pc_webcam.probe_available()
        board_pet_online = False
        if cam_online:
            pet_st = self.camera.get_pet_status(timeout_s=0.35)
            board_pet_online = bool(pet_st.get("online", False))
        dual_cam_active = bool(settings.get("pc_webcam_enabled", False) and pc_avail and cam_online)
        return {
            "ok": True,
            "service": "flow_sentinel",
            "version": "1.0.1",
            "product": "FlowSentinel",
            "mode": "LIVE" if self.vlm.config.is_live else "MOCK",
            "sqlite_journal_mode": self.store.get_journal_mode(),
            "fts5_enabled": True,
            "camera_online": cam_online,
            "board_pet_online": board_pet_online,
            "pc_webcam_available": pc_avail,
            "dual_cam_active": dual_cam_active,
            "counts": self.store.get_counts(),
            "gate_stats": self.gate.get_stats(),
            "settings": settings,
            "notify_status": self.get_notify_status(),
            "false_positive_guard": self.fp_guard.get_status(),
            "vlm": self.vlm.config.public_dict(),
        }
