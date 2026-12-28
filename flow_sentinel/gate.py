# -*- coding: utf-8 -*-
"""FlowSentinel 本地极速帧特征与端云两级省 Token 门控引擎（<5ms/帧，纯 PIL + NumPy）。

设计理念：
- 松果平放桌角实时看人态与大动作，每秒多次 `/api/monitor/tick` 轮询全部在本地 `<5ms` 完成；
- 稳态敲代码/看文档（`motion_delta` 平稳、`diff_from_ref` 低、无异常长空闲）直接 `LOCAL_PASS` 零调大模型，
  日常可过滤 90%+ 冗余帧；
- 仅在画面大幅跳变（起立离座、抬手竖拇指/张掌、低头掏手机）或键鼠空闲达到异常预警检查点时，
  放行触发后台异步 MiniCPM-V 研判，兼顾毫秒响应与极低 Token 成本。
"""
from __future__ import annotations

import io
import math
import threading
import time
from typing import Any, Callable, Dict, Mapping, Optional

import numpy as np
from PIL import Image

from .os_context import is_study_video_title

MOTION_JUMP_THRESHOLD = 2.2
REF_DIFF_JUMP_THRESHOLD = 0.050
PIXEL_DIFF_THRESHOLD = 16.0
MIN_VLM_INTERVAL_S = 1.4
IDLE_CHECK_INTERVAL_S = 5.0
HEARTBEAT_VLM_INTERVAL_S = 5.0

# 四重防误判护栏硬常量
MIN_DISTRACTION_CONFIDENCE = 0.78
MIN_DISTRACTION_CLARITY_PCT = 28
REQUIRED_DISTRACTION_HITS = 2
MIN_DISTRACTION_HIT_GAP_S = 5.0
ACTIVE_INPUT_IMMUNITY_IDLE_S = 8.0
DISTRACTION_CANDIDATE_STATES = frozenset({"PHONE_ALERT", "DROWSY", "DISTRACTED"})
STUDY_FOCUS_EVIDENCE_HINTS = (
    "正视屏幕",
    "看屏幕",
    "抬头看屏",
    "拿笔",
    "持笔",
    "看书",
    "思考",
    "纸笔",
    "草稿纸",
    "记笔记",
    "演算",
    "网课",
)


def decode_image_to_rgb(image_bytes: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(image_bytes)) as img:
        return np.asarray(img.convert("RGB"), dtype=np.uint8)


def _laplacian_var(gray: np.ndarray) -> float:
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    lap = (
        -4.0 * gray[1:-1, 1:-1]
        + gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
    )
    return float(np.var(lap))


def _diff_ratio(a: np.ndarray, b: np.ndarray, pixel_threshold: float = PIXEL_DIFF_THRESHOLD) -> float:
    if a.shape != b.shape or a.size == 0:
        return 1.0
    return float((np.abs(a - b) >= pixel_threshold).mean())


def extract_fast_frame_features(frame_rgb: np.ndarray) -> Dict[str, Any]:
    """提取 160×90 低分灰度图 + 前景 3×3 Top-2 清晰度百分比（<5ms）。"""
    arr = np.asarray(frame_rgb, dtype=np.uint8)
    if arr.ndim == 2:
        arr = np.stack([arr, arr, arr], axis=-1)
    elif arr.ndim == 3 and arr.shape[2] > 3:
        arr = arr[:, :, :3]

    pil_img = Image.fromarray(arr, mode="RGB")
    low_gray = np.asarray(pil_img.convert("L").resize((160, 90), Image.Resampling.BILINEAR), dtype=np.float32)
    mean_luma = float(low_gray.mean())

    ys = np.linspace(0, 90, 4, dtype=int)
    xs = np.linspace(0, 160, 4, dtype=int)
    vals = []
    for r in range(3):
        for c in range(3):
            vals.append(_laplacian_var(low_gray[ys[r] : ys[r + 1], xs[c] : xs[c + 1]]))
    vals.sort(reverse=True)
    top2 = sum(vals[:2]) / max(1, len(vals[:2]))

    if mean_luma < 20.0:
        clarity_pct = int(round(max(0.0, min(15.0, mean_luma * 0.5))))
    elif top2 <= 180.0:
        clarity_pct = int(round(45.0 * ((top2 / 180.0) ** 0.75))) if top2 > 0 else 0
    elif top2 <= 480.0:
        clarity_pct = int(round(45.0 + 35.0 * ((top2 - 180.0) / 300.0)))
    else:
        prog = min(1.0, math.log1p((top2 - 480.0) / 300.0) / math.log1p(2200.0 / 300.0))
        clarity_pct = int(round(80.0 + 20.0 * prog))

    return {
        "low_gray": low_gray,
        "mean_luma": round(mean_luma, 1),
        "fg_sharpness": round(top2, 1),
        "clarity_pct": max(0, min(100, clarity_pct)),
    }


class LocalCloudGate:
    """线程安全端云两级省 Token 门控状态机。"""

    def __init__(
        self,
        *,
        motion_jump_threshold: float = MOTION_JUMP_THRESHOLD,
        ref_diff_jump_threshold: float = REF_DIFF_JUMP_THRESHOLD,
        min_vlm_interval_s: float = MIN_VLM_INTERVAL_S,
        idle_check_interval_s: float = IDLE_CHECK_INTERVAL_S,
        heartbeat_vlm_interval_s: float = HEARTBEAT_VLM_INTERVAL_S,
    ) -> None:
        self.motion_jump_threshold = float(motion_jump_threshold)
        self.ref_diff_jump_threshold = float(ref_diff_jump_threshold)
        self.min_vlm_interval_s = max(0.5, float(min_vlm_interval_s))
        self.idle_check_interval_s = max(1.0, float(idle_check_interval_s))
        self.heartbeat_vlm_interval_s = max(5.0, float(heartbeat_vlm_interval_s))

        self._lock = threading.RLock()
        self._prev_gray: Optional[np.ndarray] = None
        self._last_vlm_gray: Optional[np.ndarray] = None
        self._last_vlm_ts: float = -1e9
        self._last_window_key: str = ""

        self._total_ticks: int = 0
        self._local_filtered_ticks: int = 0
        self._vlm_calls: int = 0

    def reset(self) -> None:
        with self._lock:
            self._prev_gray = None
            self._last_vlm_gray = None
            self._last_vlm_ts = -1e9
            self._last_window_key = ""
            self._total_ticks = 0
            self._local_filtered_ticks = 0
            self._vlm_calls = 0

    def record_direct_vlm_call(self, frame_rgb: Optional[np.ndarray] = None, *, now_ts: Optional[float] = None) -> None:
        ts = float(time.monotonic() if now_ts is None else now_ts)
        with self._lock:
            self._vlm_calls += 1
            self._last_vlm_ts = ts
            if frame_rgb is not None:
                feats = extract_fast_frame_features(frame_rgb)
                self._last_vlm_gray = feats["low_gray"].copy()
                self._prev_gray = feats["low_gray"].copy()

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            total = self._total_ticks
            filtered = self._local_filtered_ticks
            saved_pct = round((float(filtered) / float(total)) * 100.0, 1) if total > 0 else 0.0
            return {
                "total_ticks": total,
                "local_filtered_ticks": filtered,
                "vlm_calls": self._vlm_calls,
                "token_saved_pct": saved_pct,
            }

    def evaluate(
        self,
        frame_rgb: Optional[np.ndarray],
        os_context: Dict[str, Any],
        *,
        vlm_enabled: bool = True,
        phone_alert_s: float = 20.0,
        away_freeze_s: float = 15.0,
        suspected_active: bool = False,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """评估当前 tick 是本地直接放行（`LOCAL_PASS`）还是需要唤醒异步 VLM 核验。"""
        ts = float(time.monotonic() if now_ts is None else now_ts)
        idle_s = float(os_context.get("idle_seconds", 0.0) or 0.0)
        win_key = f"{os_context.get('process_name', '')}|{os_context.get('app_category', '')}"

        if frame_rgb is None:
            with self._lock:
                self._total_ticks += 1
                self._local_filtered_ticks += 1
            return {
                "decision": "LOCAL_PASS",
                "should_call_vlm": False,
                "reason": "no-camera-frame",
                "motion_delta": 0.0,
                "diff_from_ref": 0.0,
                "clarity_pct": 0,
                "gate_stats": self.get_stats(),
            }

        feats = extract_fast_frame_features(frame_rgb)
        low_gray: np.ndarray = feats["low_gray"]
        clarity_pct = int(feats["clarity_pct"])

        with self._lock:
            self._total_ticks += 1
            motion_delta = float(np.mean(np.abs(low_gray - self._prev_gray))) if self._prev_gray is not None else 0.0
            diff_from_ref = _diff_ratio(low_gray, self._last_vlm_gray) if self._last_vlm_gray is not None else 1.0
            self._prev_gray = low_gray.copy()

            since_vlm = ts - self._last_vlm_ts
            window_switched = bool(self._last_window_key and win_key != self._last_window_key)
            self._last_window_key = win_key

            if not vlm_enabled:
                self._local_filtered_ticks += 1
                return {
                    "decision": "LOCAL_PASS",
                    "should_call_vlm": False,
                    "reason": "vlm-disabled",
                    "motion_delta": round(motion_delta, 2),
                    "diff_from_ref": round(diff_from_ref, 4),
                    "clarity_pct": clarity_pct,
                    "gate_stats": self.get_stats(),
                }

            should_call = False
            reason = "steady-local-pass"

            if self._last_vlm_gray is None:
                should_call = True
                reason = "cold-start-baseline"
            elif since_vlm >= self.min_vlm_interval_s and (
                motion_delta >= self.motion_jump_threshold or diff_from_ref >= self.ref_diff_jump_threshold
            ):
                should_call = True
                reason = "visual-motion-or-posture-jump"
            elif idle_s >= min(max(6.0, phone_alert_s * 0.7), max(8.0, away_freeze_s * 0.7)) and since_vlm >= self.idle_check_interval_s:
                should_call = True
                reason = "os-idle-anomaly-check"
            elif suspected_active and since_vlm >= max(MIN_DISTRACTION_HIT_GAP_S, self.min_vlm_interval_s):
                should_call = True
                reason = "suspected-distraction-recheck"
            elif window_switched and diff_from_ref >= 0.07 and since_vlm >= self.min_vlm_interval_s:
                should_call = True
                reason = "window-switch-recheck"
            elif since_vlm >= self.heartbeat_vlm_interval_s:
                should_call = True
                reason = "periodic-heartbeat"

            if should_call:
                self._vlm_calls += 1
                self._last_vlm_ts = ts
                self._last_vlm_gray = low_gray.copy()
                decision = "CLOUD_VLM"
            else:
                self._local_filtered_ticks += 1
                decision = "LOCAL_PASS"

            return {
                "decision": decision,
                "should_call_vlm": should_call,
                "reason": reason,
                "motion_delta": round(motion_delta, 2),
                "diff_from_ref": round(diff_from_ref, 4),
                "clarity_pct": clarity_pct,
                "gate_stats": self.get_stats(),
            }


class AntiFalsePositiveGuard:
    """四重防误判铁护栏（宁可漏报、绝不误报）。

    1. 护栏 ① · 连续多帧时序二次确认（2-of-2 Confirmation）：单帧仅进入 `SUSPECTED` 观察期，
       须持续 `>= phone_alert_s` 且前后相隔 `>= 5s` 至少连续 2 次独立视觉确认才正式实锤；
    2. 护栏 ② · 置信度硬门槛（`>= 0.78`）+ 清晰度底线（`clarity_pct >= 28`）：证据不足保守放行；
    3. 护栏 ③ · 键鼠活跃（`idle_seconds < 8s` 且 `coding|study`）强制免疫 + 网课/文档学习白名单豁免 +
       回手打字瞬间清零连续计数；
    4. 护栏 ④ · 与 `SilentNotifier` 分级冷却协同，全链路透明暴露 `false_positive_guard` 状态快照。
    """

    def __init__(
        self,
        *,
        required_hits: int = REQUIRED_DISTRACTION_HITS,
        min_confidence: float = MIN_DISTRACTION_CONFIDENCE,
        min_clarity_pct: int = MIN_DISTRACTION_CLARITY_PCT,
        min_hit_gap_s: float = MIN_DISTRACTION_HIT_GAP_S,
        active_input_idle_s: float = ACTIVE_INPUT_IMMUNITY_IDLE_S,
        clock_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.required_hits = max(2, int(required_hits))
        self.min_confidence = max(0.5, min(0.99, float(min_confidence)))
        self.min_clarity_pct = max(0, min(100, int(min_clarity_pct)))
        self.min_hit_gap_s = max(1.0, float(min_hit_gap_s))
        self.active_input_idle_s = max(1.0, float(active_input_idle_s))
        self._clock_fn = clock_fn or time.monotonic

        self._lock = threading.RLock()
        self._confirmed_hits: int = 0
        self._first_suspect_ts: Optional[float] = None
        self._last_hit_ts: Optional[float] = None
        self._suspect_state: str = ""
        self._suspected_duration_s: float = 0.0
        self._suppressed_count: int = 0
        self._last_guard_reason: str = ""
        self._status: str = "CLEAR"

    @property
    def is_suspected(self) -> bool:
        with self._lock:
            return bool(self._confirmed_hits > 0 and self._status == "SUSPECTED")

    def reset(self) -> None:
        with self._lock:
            self._confirmed_hits = 0
            self._first_suspect_ts = None
            self._last_hit_ts = None
            self._suspect_state = ""
            self._suspected_duration_s = 0.0
            self._suppressed_count = 0
            self._last_guard_reason = ""
            self._status = "CLEAR"

    def _clear_streak_locked(self) -> None:
        self._confirmed_hits = 0
        self._first_suspect_ts = None
        self._last_hit_ts = None
        self._suspect_state = ""
        self._suspected_duration_s = 0.0

    def observe_os_activity(self, os_context: Mapping[str, Any]) -> bool:
        """键鼠活跃回手时立即清零观察期连续命中计数（防短时查验证码后累加误判）。"""
        idle_s = float(os_context.get("idle_seconds", 999.0) or 0.0)
        cat = str(os_context.get("app_category") or "other").strip().lower()
        with self._lock:
            if self._confirmed_hits > 0 and idle_s < self.active_input_idle_s and cat in ("coding", "study"):
                self._clear_streak_locked()
                self._status = "CLEAR"
                self._last_guard_reason = "键鼠活跃回到学习，已清零观察期计数"
                return True
            return False

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": True,
                "status": self._status,
                "confirmed_hits": self._confirmed_hits,
                "required_hits": self.required_hits,
                "min_confidence": round(self.min_confidence, 2),
                "min_clarity_pct": self.min_clarity_pct,
                "suppressed_count": self._suppressed_count,
                "suspected_duration_s": round(self._suspected_duration_s, 1),
                "last_guard_reason": self._last_guard_reason,
                "last_reason": self._last_guard_reason,
            }

    def evaluate(
        self,
        *,
        raw_state: str,
        confidence: float,
        os_context: Mapping[str, Any],
        clarity_pct: Optional[int] = None,
        holding_phone: bool = False,
        holding_pen_or_paper: bool = False,
        evidence_zh: str = "",
        phone_alert_s: float = 20.0,
        now_ts: Optional[float] = None,
        distraction_duration_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        st = (raw_state or "FOCUSING").strip().upper()
        is_distraction = (st in DISTRACTION_CANDIDATE_STATES) or bool(holding_phone)
        canonical_distraction = "DROWSY" if st == "DROWSY" else "PHONE_ALERT"

        idle_s = float(os_context.get("idle_seconds", 0.0) or 0.0)
        cat = str(os_context.get("app_category") or "other").strip().lower()
        win_title = str(os_context.get("window_title") or "")
        ev_str = str(evidence_zh or "")
        ts = float(self._clock_fn() if now_ts is None else now_ts)
        threshold_s = max(10.0, float(phone_alert_s or 20.0))

        with self._lock:
            # 非走神态（专注/纸笔/手势/离座）：立刻清零连续计数
            if not is_distraction:
                self._clear_streak_locked()
                self._status = "CLEAR"
                return {
                    "confirmed": False,
                    "suppressed": False,
                    "status": "CLEAR",
                    "effective_state": st,
                    "guard_reason": "",
                    "suspected_duration_s": 0.0,
                    "guard": self.get_status(),
                }

            # 护栏 ③-A：键鼠活跃（idle < 8s）且前台为 coding | study -> 直接免疫走神判定（0 误报）
            if idle_s < self.active_input_idle_s and cat in ("coding", "study"):
                self._clear_streak_locked()
                self._suppressed_count += 1
                self._status = "SUPPRESSED"
                self._last_guard_reason = "键鼠活跃学习中，免疫走神判定"
                return {
                    "confirmed": False,
                    "suppressed": True,
                    "status": "SUPPRESSED",
                    "effective_state": "FOCUSING",
                    "guard_reason": self._last_guard_reason,
                    "suspected_duration_s": 0.0,
                    "guard": self.get_status(),
                }

            # 护栏 ③-B：网课视频 / 文档阅读且未持手机（正视屏幕 / 拿笔 / 看书思考）-> 豁免误判
            is_study_ctx = (cat == "study") or (cat == "video" and is_study_video_title(win_title))
            has_focus_cue = any(hint in ev_str for hint in STUDY_FOCUS_EVIDENCE_HINTS)
            if is_study_ctx and (not holding_phone) and (
                holding_pen_or_paper or st in ("PHONE_ALERT", "DISTRACTED") or has_focus_cue
            ):
                self._clear_streak_locked()
                self._suppressed_count += 1
                self._status = "SUPPRESSED"
                self._last_guard_reason = "网课/文档专注学习中，豁免防误判"
                return {
                    "confirmed": False,
                    "suppressed": True,
                    "status": "SUPPRESSED",
                    "effective_state": "PAPER_STUDY" if holding_pen_or_paper else "FOCUSING",
                    "guard_reason": self._last_guard_reason,
                    "suspected_duration_s": 0.0,
                    "guard": self.get_status(),
                }

            # 护栏 ②-A：置信度硬门槛 (< 0.78 保守放行，绝不推进确认计数)
            if float(confidence) < self.min_confidence:
                self._suppressed_count += 1
                self._status = "SUPPRESSED"
                self._last_guard_reason = "低置信度保守放行，防误判"
                return {
                    "confirmed": False,
                    "suppressed": True,
                    "status": "SUPPRESSED",
                    "effective_state": "FOCUSING",
                    "guard_reason": self._last_guard_reason,
                    "suspected_duration_s": round(self._suspected_duration_s, 1),
                    "guard": self.get_status(),
                }

            # 护栏 ②-B：画面过暗或过糊 (clarity_pct < 28 保守放行)
            if clarity_pct is not None and int(clarity_pct) < self.min_clarity_pct:
                self._suppressed_count += 1
                self._status = "SUPPRESSED"
                self._last_guard_reason = "画面过暗或模糊保守放行，防误判"
                return {
                    "confirmed": False,
                    "suppressed": True,
                    "status": "SUPPRESSED",
                    "effective_state": "FOCUSING",
                    "guard_reason": self._last_guard_reason,
                    "suspected_duration_s": round(self._suspected_duration_s, 1),
                    "guard": self.get_status(),
                }

            # 护栏 ①：连续多帧时序二次确认（2-of-2 Confirmation）+ 持续时长 >= phone_alert_s
            if self._last_hit_ts is not None and (ts - self._last_hit_ts) > max(60.0, threshold_s * 3.0):
                self._clear_streak_locked()

            if self._confirmed_hits == 0:
                self._confirmed_hits = 1
                self._first_suspect_ts = ts
                self._last_hit_ts = ts
                self._suspect_state = canonical_distraction
                self._suspected_duration_s = 0.0
                self._suppressed_count += 1
                self._status = "SUSPECTED"
                self._last_guard_reason = "单帧疑似走神，进入观察期等待二次确认"
                return {
                    "confirmed": False,
                    "suppressed": True,
                    "status": "SUSPECTED",
                    "effective_state": "FOCUSING",
                    "guard_reason": self._last_guard_reason,
                    "suspected_duration_s": 0.0,
                    "guard": self.get_status(),
                }

            gap = max(0.0, ts - float(self._last_hit_ts if self._last_hit_ts is not None else ts))
            elapsed = max(0.0, ts - float(self._first_suspect_ts if self._first_suspect_ts is not None else ts))
            if distraction_duration_override is not None:
                elapsed = max(elapsed, float(distraction_duration_override))
            self._suspected_duration_s = elapsed
            self._suspect_state = canonical_distraction

            if gap >= self.min_hit_gap_s:
                self._confirmed_hits += 1
                self._last_hit_ts = ts

            if self._confirmed_hits >= self.required_hits and elapsed >= threshold_s:
                self._status = "CONFIRMED"
                self._last_guard_reason = (
                    f"连续 {self._confirmed_hits} 次视觉确认且持续 {int(round(elapsed))}s，实锤走神"
                )
                return {
                    "confirmed": True,
                    "suppressed": False,
                    "status": "CONFIRMED",
                    "effective_state": canonical_distraction,
                    "guard_reason": self._last_guard_reason,
                    "suspected_duration_s": round(elapsed, 1),
                    "guard": self.get_status(),
                }

            self._suppressed_count += 1
            self._status = "SUSPECTED"
            if self._confirmed_hits < self.required_hits:
                self._last_guard_reason = (
                    f"两次检测间隔不足 {int(self.min_hit_gap_s)}s，观察期等待第 {self.required_hits} 次独立确认"
                )
            else:
                self._last_guard_reason = (
                    f"短时看手机观察期（{int(round(elapsed))}s/{int(round(threshold_s))}s），暂不弹窗防误判"
                )
            return {
                "confirmed": False,
                "suppressed": True,
                "status": "SUSPECTED",
                "effective_state": "FOCUSING",
                "guard_reason": self._last_guard_reason,
                "suspected_duration_s": round(elapsed, 1),
                "guard": self.get_status(),
            }
