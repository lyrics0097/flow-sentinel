# -*- coding: utf-8 -*-
"""MiniCPM 双模态端云推理客户端 + VoxCPM2 SSE 语音合成（FlowSentinel）。

模型分工：
1. `MiniCPM-V-4.7-1B`：快速初筛桌前姿态 / 手持刷手机 / 犯困 / 离座 / 竖大拇指 / 张开手掌；
2. `MiniCPM-V-4.7-35B-A3B`：双模态结合 Windows 前台窗口与空闲秒数精准仲裁，以及高清截屏 AI 重点书签提炼；
3. `VoxCPM2`：`POST /v1/audio/speech` SSE 分片语音合成（4.0s 硬超时，离线 Mock 生成柔和 24kHz PCM WAV）。

安全硬红线：
- 0 硬编码密钥：支持 `FLOW_SENTINEL_VLM_*` 并安全只读回退 `MODELBEST_API_KEY`（环境变量 / Windows HKCU 注册表 / `/root/.modelbest_api_key`）；
- 传入显式 `env={}`（单测）时绝不读取宿主注册表/文件，严格走确定性离线 Mock 0 公网外发；
- `repr(cfg)` / `str(cfg)` / `public_dict()` 永不泄露任何明文密钥；
- 国内直连 `api.modelbest.cn` 强制 `ProxyHandler({})` 绕过系统代理。
"""
from __future__ import annotations

import base64
import binascii
import http.client
import ipaddress
import io
import json
import logging
import math
import os
import re
import ssl
import struct
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from PIL import Image

from .os_context import is_study_video_title
from .pc_webcam import compose_dual_view_jpeg

log = logging.getLogger("flow_sentinel.vlm_client")

ENV_BASE_URL = "FLOW_SENTINEL_VLM_BASE_URL"
ENV_API_KEY = "FLOW_SENTINEL_VLM_API_KEY"
ENV_MOCK = "FLOW_SENTINEL_VLM_MOCK"
ENV_TIMEOUT = "FLOW_SENTINEL_VLM_TIMEOUT"
ENV_FAST_MODEL = "FLOW_SENTINEL_FAST_MODEL"
ENV_VISION_MODEL = "FLOW_SENTINEL_VISION_MODEL"
ENV_TTS_MODEL = "FLOW_SENTINEL_TTS_MODEL"
ENV_MODELBEST_API_KEY = "MODELBEST_API_KEY"

DEFAULT_MAP_BASE_URL = "https://api.modelbest.cn/v1"
DEFAULT_FAST_MODEL = "MiniCPM-V-4.7-1B"
DEFAULT_VISION_MODEL = "MiniCPM-V-4.7-35B-A3B"
DEFAULT_TTS_MODEL = "VoxCPM2"

BOARD_KEY_PATH = Path("/root/.modelbest_api_key")
MAX_TTS_BYTES = 32 * 1024 * 1024

CANONICAL_STATES: Tuple[str, ...] = (
    "FOCUSING",
    "PAPER_STUDY",
    "PHONE_ALERT",
    "DROWSY",
    "AWAY",
    "GESTURE_PALM",
    "GESTURE_THUMB",
    "IDLE",
)
STATE_LABELS: Dict[str, str] = {
    "FOCUSING": "深度专注",
    "PAPER_STUDY": "纸笔学习",
    "PHONE_ALERT": "分心刷手机",
    "DROWSY": "犯困疲劳",
    "AWAY": "已离座",
    "GESTURE_PALM": "张掌静音",
    "GESTURE_THUMB": "竖拇指瞬存",
    "IDLE": "待机巡检",
}

TransportFn = Callable[[str, Dict[str, str], Dict[str, Any], float], Dict[str, Any]]
TTSStreamTransportFn = Callable[[str, Dict[str, str], Dict[str, Any], float], Iterable[bytes]]


class VoxCPMSSEError(ValueError):
    """VoxCPM2 SSE 分片流解析或 WAV 校验失败。"""


def _read_windows_user_env(name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val).strip()
    except OSError:
        return ""


def load_modelbest_api_key(
    env: Optional[Mapping[str, str]] = None,
    *,
    allow_system_fallback: bool = True,
) -> str:
    """安全加载 `MODELBEST_API_KEY`（显式传 `env` 时绝不回退读宿主注册表/文件）。"""
    source = os.environ if env is None else env
    val = (source.get(ENV_MODELBEST_API_KEY) or "").strip()
    if val:
        return val
    if not allow_system_fallback or env is not None:
        return ""
    win_val = _read_windows_user_env(ENV_MODELBEST_API_KEY)
    if win_val:
        return win_val
    try:
        if BOARD_KEY_PATH.is_file():
            return BOARD_KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _is_direct_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if h in ("api.modelbest.cn", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(ip.is_loopback or ip.is_private)
    except ValueError:
        return False


@dataclass
class VLMConfig:
    """FlowSentinel MiniCPM 配置（所有密钥字段 `repr=False`，严禁进入 `repr`/`public_dict`）。"""

    base_url: str = ""
    api_key: str = field(default="", repr=False)
    fast_model: str = DEFAULT_FAST_MODEL
    vision_model: str = DEFAULT_VISION_MODEL
    tts_model: str = DEFAULT_TTS_MODEL
    force_mock: bool = False
    timeout_s: float = 24.0
    tts_timeout_s: float = 4.0

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        allow_system_fallback: bool = True,
    ) -> "VLMConfig":
        e = os.environ if env is None else env

        def g(k: str, default: str = "") -> str:
            return (e.get(k) or default).strip()

        base_url = g(ENV_BASE_URL)
        api_key = g(ENV_API_KEY)
        force_mock = g(ENV_MOCK).lower() in ("1", "true", "yes", "on")
        try:
            timeout_s = float(g(ENV_TIMEOUT, "24"))
        except ValueError:
            timeout_s = 24.0

        if not force_mock and not base_url:
            mb_key = load_modelbest_api_key(
                env=env,
                allow_system_fallback=allow_system_fallback and (env is None),
            )
            if mb_key:
                base_url = DEFAULT_MAP_BASE_URL
                api_key = api_key or mb_key

        return cls(
            base_url=base_url,
            api_key=api_key,
            fast_model=g(ENV_FAST_MODEL, DEFAULT_FAST_MODEL),
            vision_model=g(ENV_VISION_MODEL, DEFAULT_VISION_MODEL),
            tts_model=g(ENV_TTS_MODEL, DEFAULT_TTS_MODEL),
            force_mock=force_mock,
            timeout_s=max(2.0, timeout_s),
        )

    @property
    def is_live(self) -> bool:
        return (not self.force_mock) and bool(self.base_url)

    @property
    def is_live_tts(self) -> bool:
        return self.is_live and bool(self.api_key)

    def public_dict(self) -> Dict[str, Any]:
        return {
            "base_url_configured": bool(self.base_url),
            "has_api_key": bool(self.api_key),
            "fast_model": self.fast_model,
            "vision_model": self.vision_model,
            "tts_model": self.tts_model,
            "force_mock": self.force_mock,
            "mode": "LIVE" if self.is_live else "MOCK",
            "timeout_s": self.timeout_s,
        }


def _default_http_transport(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout_s: float,
) -> Dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    host = (urlparse(url).hostname or "").lower()
    use_direct = _is_direct_host(host)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if use_direct else None

    last_exc: Optional[Exception] = None
    for attempt in range(2):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            cm = opener.open(req, timeout=timeout_s) if opener is not None else urllib.request.urlopen(req, timeout=timeout_s)
            with cm as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
        except (urllib.error.URLError, ssl.SSLError, http.client.HTTPException, ConnectionResetError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500:
                raise
            last_exc = exc
            if attempt == 0:
                time.sleep(0.2)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _default_tts_stream_transport(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout_s: float,
) -> Iterable[bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    host = (urlparse(url).hostname or "").lower()
    use_direct = _is_direct_host(host)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    if use_direct:
        resp = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout_s)
    else:
        resp = urllib.request.urlopen(req, timeout=timeout_s)
    try:
        for line in resp:
            yield line
    finally:
        resp.close()


def _extract_json_block(text: str) -> Dict[str, Any]:
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.S)
    if m:
        s = m.group(1)
    else:
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end != -1 and end > start:
            s = s[start : end + 1]
    try:
        return json.loads(s, strict=False)
    except json.JSONDecodeError:
        repaired = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", s)
        return json.loads(repaired, strict=False)


def _prepare_jpeg(image_bytes: bytes, *, max_width: int = 960, quality: int = 84) -> bytes:
    with Image.open(io.BytesIO(image_bytes)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        if w > max_width:
            new_h = max(1, int(round(h * (max_width / float(w)))))
            rgb = rgb.resize((max_width, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=max(50, min(95, int(quality))), optimize=True)
        return buf.getvalue()


def normalize_monitor_state(raw: Optional[str]) -> str:
    s = (raw or "").strip().upper()
    aliases = {
        "FOCUSING": "FOCUSING",
        "FOCUS": "FOCUSING",
        "WORKING": "FOCUSING",
        "CODING": "FOCUSING",
        "PAPER_STUDY": "PAPER_STUDY",
        "STUDY": "PAPER_STUDY",
        "WRITING": "PAPER_STUDY",
        "READING": "PAPER_STUDY",
        "PHONE_ALERT": "PHONE_ALERT",
        "PHONE": "PHONE_ALERT",
        "DISTRACTED": "PHONE_ALERT",
        "DROWSY": "DROWSY",
        "SLEEPY": "DROWSY",
        "FATIGUE": "DROWSY",
        "AWAY": "AWAY",
        "ABSENT": "AWAY",
        "EMPTY": "AWAY",
        "GESTURE_PALM": "GESTURE_PALM",
        "PALM": "GESTURE_PALM",
        "STOP_PALM": "GESTURE_PALM",
        "GESTURE_THUMB": "GESTURE_THUMB",
        "THUMB": "GESTURE_THUMB",
        "THUMBS_UP": "GESTURE_THUMB",
        "IDLE": "IDLE",
    }
    return aliases.get(s, "FOCUSING")


def _short_win_label(window_title: str, process_name: str = "") -> str:
    t = (window_title or "").strip()
    if t:
        t = re.sub(r"\s*[-—|]\s*(Visual Studio Code|Google Chrome|Microsoft Edge|Mozilla Firefox|WPS.*|Word)$", "", t, flags=re.I)
        return t[:18]
    return (process_name or "当前任务")[:16]


def compose_persona_voice(
    state: str,
    persona: str = "sharp",
    *,
    window_title: str = "",
    process_name: str = "",
    summary: str = "",
) -> str:
    """按人设（`sharp` 毒舌教官 / `gentle` 温柔学姐 / `mentor` 沉稳导师）生成自然简短中文口播（0 Emoji）。"""
    p = (persona or "sharp").strip().lower()
    if p not in ("sharp", "gentle", "mentor"):
        p = "sharp"
    st = normalize_monitor_state(state)
    win = _short_win_label(window_title, process_name)

    if st == "PHONE_ALERT":
        if p == "sharp":
            return f"别刷手机了！屏幕上的{win}还等着你写完呢，立刻放下手机。"
        if p == "gentle":
            return f"先放下手机休息一下眼睛吧，{win}已经完成大半了，我们一起冲完。"
        return f"检测到你已暂停{win}并低头看手机，建议将手机移出视野恢复心流。"
    if st == "DROWSY":
        if p == "sharp":
            return "眼皮快打架了！站起来喝口水拉个伸，别趴桌硬扛。"
        if p == "gentle":
            return "看起来有点累啦，要不要站起来喝杯温水透透气再继续？"
        return "检测到明显疲劳状态，建议短暂起身活动三分钟以恢复专注效率。"
    if st == "GESTURE_THUMB":
        if p == "sharp":
            return "重点已无损截屏入库，继续保持这节奏！"
        if p == "gentle":
            return "收到竖大拇指啦，已经帮你把这页重点存好书签了。"
        return "已捕获高清原屏并提炼核心要点存入知识书签库。"
    if st == "GESTURE_PALM":
        if p == "sharp":
            return "收到停掌手势，已一键暂停并静音。"
        if p == "gentle":
            return "好的，已经帮你一键暂停播放并静音啦。"
        return "张掌手势确认，已执行媒体暂停与静音切换。"
    if st == "AWAY":
        if p == "sharp":
            return "离座护屏已开启，当前心流断点已帮你记下。"
        if p == "gentle":
            return "你先去忙吧，我已经开启隐私护屏并记下刚才做到哪了。"
        return "检测到离座，已激活隐私护屏并自动保存当前工作断点。"
    if st == "PAPER_STUDY":
        return ""
    if st == "FOCUSING":
        return ""
    return summary[:28] if summary else ""


def compose_return_resume_voice(persona: str, breakpoint_summary: str) -> str:
    p = (persona or "sharp").strip().lower()
    brief = (breakpoint_summary or "刚才的任务").strip().rstrip("。.")
    if len(brief) > 30:
        brief = brief[:30]
    if p == "sharp":
        return f"欢迎归位！离座前你在搞{brief}，护屏已撤，直接接着干。"
    if p == "gentle":
        return f"欢迎回来呀，刚才你在做{brief}，护屏已经解开，我们慢慢继续吧。"
    return f"欢迎回座，已解除隐私护屏。离座前进度为：{brief}，可直接接续。"


def apply_dual_modal_arbiter(
    *,
    raw_state: str,
    confidence: float,
    evidence_zh: str,
    holding_phone: bool,
    holding_pen_or_paper: bool,
    os_context: Mapping[str, Any],
) -> Tuple[str, float, str]:
    """双模态确定性交叉护栏：
    1. 看 B 站网课/学习页 + 手拿笔或无手机 -> `PAPER_STUDY` / `FOCUSING` 放行绝不误杀；
    2. 挂着 coding/study/other 且低头刷手机（`holding_phone=True`）-> 实锤 `PHONE_ALERT`；
    3. 明确的竖拇指/张掌/离座高置信手势优先保真透传。
    """
    st = normalize_monitor_state(raw_state)
    conf = max(0.0, min(1.0, float(confidence)))
    ev = (evidence_zh or "").strip()

    wt = str(os_context.get("window_title") or "")
    cat = str(os_context.get("app_category") or "other")
    idle_s = float(os_context.get("idle_seconds", 0.0) or 0.0)

    # 高优手势与离座
    if st in ("GESTURE_THUMB", "GESTURE_PALM") and conf >= 0.65:
        return st, conf, ev or ("检测到隔空竖大拇指手势" if st == "GESTURE_THUMB" else "检测到隔空张掌手势")
    if st == "AWAY":
        return "AWAY", conf, ev or "镜头视野内未检测到人员在座"

    # 护栏 A：B 站网课 / 学习页面手拿笔或看课笔记 -> 绝不误杀成刷手机/摸鱼
    if (cat == "study" or (cat == "video" and is_study_video_title(wt))) and (not holding_phone):
        if holding_pen_or_paper or st == "PAPER_STUDY":
            return "PAPER_STUDY", max(conf, 0.85), ev or f"正在结合「{_short_win_label(wt)}」纸笔笔记学习，放行不打扰"
        if st == "PHONE_ALERT":
            return "FOCUSING", max(conf, 0.78), ev or f"前台为学习内容「{_short_win_label(wt)}」且未检测到手机，保持专注放行"

    # 护栏 B：实锤刷手机（松果看到持手机 + 前台挂着代码/文档/空闲；低置信度 <0.78 严禁人为拉高绕过防误判门槛）
    if holding_phone or st == "PHONE_ALERT":
        if cat in ("coding", "study", "browser", "other") or idle_s >= 5.0:
            win_tag = _short_win_label(wt, str(os_context.get("process_name") or ""))
            detail = ev or f"前台停留在「{win_tag}」（键鼠空闲 {int(idle_s)}s），画面检测到低头持手机分心"
            eff_conf = max(conf, 0.84) if conf >= 0.78 else conf
            return "PHONE_ALERT", eff_conf, detail

    if holding_pen_or_paper and not holding_phone:
        return "PAPER_STUDY", max(conf, 0.82), ev or "检测到在桌前持笔做纸质笔记或演算"

    return st, conf, ev or "双模态遥测正常，保持桌面专注状态"


# ------------------------------------------------------------------ VoxCPM2 SSE WAV 解析与离线合成
def _normalize_wav_header(wav_bytes: bytes) -> bytes:
    if len(wav_bytes) < 44 or not wav_bytes.startswith(b"RIFF") or wav_bytes[8:12] != b"WAVE":
        raise VoxCPMSSEError("VoxCPM2 输出不是有效的 RIFF/WAVE 音频文件")
    buf = bytearray(wav_bytes)
    riff_size = struct.unpack_from("<I", buf, 4)[0]
    expected_riff_size = len(buf) - 8
    if riff_size in (0, 0xFFFFFFFF) or riff_size > expected_riff_size:
        struct.pack_into("<I", buf, 4, expected_riff_size)
    pos = 12
    while pos + 8 <= len(buf):
        chunk_id = bytes(buf[pos : pos + 4])
        chunk_size = struct.unpack_from("<I", buf, pos + 4)[0]
        if chunk_id == b"data":
            actual_data = len(buf) - (pos + 8)
            if chunk_size in (0, 0xFFFFFFFF) or chunk_size > actual_data:
                struct.pack_into("<I", buf, pos + 4, actual_data)
            break
        if chunk_size == 0xFFFFFFFF or pos + 8 + chunk_size > len(buf):
            break
        pos += 8 + chunk_size + (chunk_size % 2)
    return bytes(buf)


def inspect_wav_metadata(wav_bytes: bytes) -> Tuple[int, int, int, float]:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        dur = float(nframes) / float(sr) if sr > 0 else 0.0
    if sr <= 0 or nframes <= 0 or dur <= 0.0:
        raise VoxCPMSSEError("WAV 文件无有效采样帧")
    return sr, ch, sw, dur


def parse_voxcpm_sse_stream(lines: Iterable[bytes | str]) -> Tuple[bytes, int]:
    chunks: List[bytes] = []
    total = 0
    completed = False
    saw_sse_data = False
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        if not line or line.startswith(":") or line.startswith("event:") or line.startswith("id:"):
            continue
        if not line.startswith("data:"):
            continue
        saw_sse_data = True
        payload_str = line[5:].strip()
        if not payload_str or payload_str == "[DONE]":
            if chunks:
                completed = True
            continue
        try:
            event = json.loads(payload_str)
        except json.JSONDecodeError as exc:
            raise VoxCPMSSEError(f"无法解析 VoxCPM2 SSE JSON 分片: {exc}") from exc
        ev_type = str(event.get("type") or "")
        if ev_type == "speech.audio.done":
            completed = True
            break
        if ev_type == "speech.audio.delta":
            encoded = event.get("audio") or event.get("delta")
            if not isinstance(encoded, str) or not encoded:
                raise VoxCPMSSEError("speech.audio.delta 缺少 base64 audio 字段")
            try:
                part = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise VoxCPMSSEError(f"speech.audio.delta Base64 解码失败: {exc}") from exc
            total += len(part)
            if total > MAX_TTS_BYTES:
                raise VoxCPMSSEError("VoxCPM2 音频流超过 32 MiB 安全上限")
            chunks.append(part)
        elif ev_type == "error":
            raise VoxCPMSSEError(f"VoxCPM2 错误: {event.get('error') or event.get('message') or 'unknown'}")

    if not saw_sse_data or not completed or total < 44:
        raise VoxCPMSSEError(f"VoxCPM2 SSE 流未正常完成（completed={completed}, bytes={total}）")
    fixed_wav = _normalize_wav_header(b"".join(chunks))
    inspect_wav_metadata(fixed_wav)
    return fixed_wav, len(chunks)


def synthesize_offline_chime_wav(sample_rate: int = 24000) -> bytes:
    """离线 Mock 模式生成柔和双音 sine 提示音 WAV（零刺耳锯齿波）。"""
    segments = [(587.33, 0.09), (0.0, 0.025), (880.0, 0.14)]
    pcm = bytearray()
    for freq, dur in segments:
        n = int(sample_rate * dur)
        for i in range(n):
            if freq <= 0.0:
                val = 0
            else:
                env = min(1.0, i / 180.0, (n - i) / 180.0)
                val = int(10000 * env * math.sin(2.0 * math.pi * freq * i / sample_rate))
            pcm.extend(struct.pack("<h", val))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))
    return buf.getvalue()


class FlowVLMClient:
    """FlowSentinel MiniCPM 全家桶统一推理客户端。"""

    def __init__(
        self,
        config: Optional[VLMConfig] = None,
        transport: Optional[TransportFn] = None,
        tts_transport: Optional[TTSStreamTransportFn] = None,
    ) -> None:
        self.config = config or VLMConfig.from_env()
        self._transport = transport or _default_http_transport
        self._tts_transport = tts_transport or _default_tts_stream_transport

    def _chat_completion(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: int = 420,
        timeout_s: Optional[float] = None,
    ) -> str:
        endpoint = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": int(max_tokens),
        }
        to = self.config.timeout_s if timeout_s is None else max(2.0, float(timeout_s))
        data = self._transport(endpoint, headers, payload, to)
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Empty choices in OpenAI-compat response")
        content = choices[0].get("message", {}).get("content", "")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return str(content)

    # ------------------------------------------------------------------ 1. 双模态专注度 & 手势研判（支持双视角拼图融合）
    def analyze_focus_frame(
        self,
        image_bytes: Optional[bytes],
        os_context: Mapping[str, Any],
        *,
        persona: str = "sharp",
        use_deep_model: bool = False,
        force_mock: bool = False,
        hint: Optional[Mapping[str, Any]] = None,
        pc_front_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        wt = str(os_context.get("window_title") or "")
        pn = str(os_context.get("process_name") or "")
        cat = str(os_context.get("app_category") or "other")
        idle_s = float(os_context.get("idle_seconds", 0.0) or 0.0)

        dual_cam = bool(image_bytes and pc_front_bytes)
        if dual_cam:
            camera_source = "dual_cam"
        elif pc_front_bytes and not image_bytes:
            camera_source = "pc_webcam"
        else:
            camera_source = "pineacam"

        eff_image_bytes: Optional[bytes] = None
        if dual_cam and image_bytes and pc_front_bytes:
            eff_image_bytes = compose_dual_view_jpeg(pc_front_bytes, image_bytes)
        elif image_bytes:
            eff_image_bytes = image_bytes
        elif pc_front_bytes:
            eff_image_bytes = pc_front_bytes

        if (not self.config.is_live) or force_mock or (not eff_image_bytes):
            h = dict(hint or {})
            raw_st = str(h.get("state") or "")
            holding_phone = bool(h.get("holding_phone", raw_st == "PHONE_ALERT"))
            holding_pen = bool(h.get("holding_pen_or_paper", raw_st == "PAPER_STUDY"))
            if not raw_st:
                if cat == "video" and is_study_video_title(wt):
                    raw_st = "PAPER_STUDY"
                    holding_pen = True
                elif idle_s >= 15.0 and cat in ("coding", "study"):
                    raw_st = "PHONE_ALERT"
                    holding_phone = True
                else:
                    raw_st = "FOCUSING"
            raw_conf = float(h.get("confidence", 0.91))
            final_st, conf, ev = apply_dual_modal_arbiter(
                raw_state=raw_st,
                confidence=raw_conf,
                evidence_zh=str(h.get("evidence_zh") or ""),
                holding_phone=holding_phone,
                holding_pen_or_paper=holding_pen,
                os_context=os_context,
            )
            if dual_cam and not str(h.get("evidence_zh") or "").strip():
                if final_st == "PHONE_ALERT":
                    ev = "PC 前置确认低头视线离开屏幕 + 松果桌边确认手持手机，实锤摸鱼"
                elif final_st == "PAPER_STUDY":
                    ev = "PC 前置确认正视屏幕 + 松果确认桌上手持笔，放行网课"
                elif final_st == "DROWSY":
                    ev = "PC 前置确认闭眼垂头 + 松果桌边确认伏案，判定犯困疲劳"
                else:
                    ev = "PC 前置确认正视屏幕 + 松果桌面无手机，双视角判定专注"
            elif camera_source == "pc_webcam" and not str(h.get("evidence_zh") or "").strip():
                ev = f"PC 前置 Webcam 兜底护航：{ev}"
            voice = str(h.get("voice_prompt") or "") or compose_persona_voice(
                final_st, persona, window_title=wt, process_name=pn
            )
            return {
                "state": final_st,
                "state_label": STATE_LABELS.get(final_st, "深度专注"),
                "confidence": round(conf, 3),
                "raw_confidence": round(raw_conf, 3),
                "evidence_zh": ev,
                "holding_phone": holding_phone,
                "holding_pen_or_paper": holding_pen,
                "voice_prompt": voice,
                "model": self.config.vision_model if use_deep_model else self.config.fast_model,
                "engine": "mock",
                "dual_cam": dual_cam,
                "camera_source": camera_source,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        jpeg = _prepare_jpeg(eff_image_bytes, max_width=1024 if dual_cam else 896, quality=82)
        b64 = base64.b64encode(jpeg).decode("ascii")
        img_part = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}

        if dual_cam:
            view_desc = (
                "这是一张双视角拼图：左半幅为【PC前置·正脸视线】拍摄用户正脸与眼神/犯困状态，"
                "右半幅为【松果CAM·桌面手部视角】拍摄桌面双手、手机与纸笔学习情况；请融合双视角交叉验证。"
            )
        elif camera_source == "pc_webcam":
            view_desc = "当前为电脑前置摄像头正脸视角（松果离线兜底模式），请结合正脸视线、是否低头玩手机或犯困打盹判断。"
        else:
            view_desc = "桌角摄像头拍摄桌前用户状态，"

        prompt = (
            f"你是桌面心流双模态感知引擎 FlowSentinel。{view_desc}"
            f"当前电脑前台窗口：「{wt or '未知窗口'}」（进程：{pn or '未知'}，类别：{cat}，键鼠空闲：{idle_s:.1f}秒）。\n"
            "【最高优先级规则——手势检测（压倒书本/网课/代码等一切背景）】：\n"
            "- 只要画面中出现人手竖起大拇指（点赞手势，无论左右手、近处或贴近画面边缘），必须立刻输出 state=GESTURE_THUMB（confidence>=0.92），绝对禁止输出 FOCUSING！\n"
            "- 只要画面中出现人手张开五指手掌朝向镜头（叫停/停止手势），必须立刻输出 state=GESTURE_PALM（confidence>=0.92），绝对禁止输出 FOCUSING！\n"
            "【次优先级——离座与姿态】：\n"
            "- 若座位空无一人（仅剩背景椅子/墙面/远处支架），必须立刻输出 state=AWAY（confidence>=0.92）。\n"
            "- 注意：画面远处三脚架/支架上固定不动的录像手机不是用户玩手机！只有清晰看到用户低头单手或双手拿在手中看手机，才设 holding_phone=true 并输出 PHONE_ALERT。\n"
            "- 若无手势且人在座：持笔看纸/网课笔记输出 PAPER_STUDY，趴桌闭眼打盹输出 DROWSY，正常看屏专注输出 FOCUSING。\n"
            "严格只输出一个合法 JSON：\n"
            "{\n"
            '  "state": "FOCUSING|PAPER_STUDY|PHONE_ALERT|DROWSY|AWAY|GESTURE_PALM|GESTURE_THUMB",\n'
            '  "confidence": 0.92,\n'
            '  "holding_phone": false,\n'
            '  "holding_pen_or_paper": false,\n'
            '  "evidence_zh": "24字以内客观中文视觉与窗口联合依据（不含Emoji）"\n'
            "}"
        )
        messages = [{"role": "user", "content": [{"type": "text", "text": prompt}, img_part]}]

        model_used = self.config.vision_model if use_deep_model else self.config.fast_model
        raw_reply = self._chat_completion(
            model=model_used,
            messages=messages,
            max_tokens=320,
            timeout_s=min(self.config.timeout_s, 18.0 if use_deep_model else 12.0),
        )
        parsed = _extract_json_block(raw_reply)
        raw_st = normalize_monitor_state(str(parsed.get("state") or "FOCUSING"))
        conf = float(parsed.get("confidence", 0.85) or 0.85)
        holding_phone = bool(parsed.get("holding_phone", raw_st == "PHONE_ALERT"))
        holding_pen = bool(parsed.get("holding_pen_or_paper", raw_st == "PAPER_STUDY"))
        ev = str(parsed.get("evidence_zh") or "").strip()

        # 确定性语义对齐：防止 1B 在 evidence_zh 里看清了手势却错误输出 FOCUSING
        _neg_gesture = any(neg in ev for neg in ("无手势", "没有手势", "未见手势", "无点赞", "未竖", "没有点赞", "未见大拇指", "未见手掌"))
        if raw_st in ("FOCUSING", "PAPER_STUDY", "IDLE") and not _neg_gesture:
            if any(k in ev for k in ("竖起大拇指", "竖大拇指", "点赞手势", "比赞", "拇指点赞")):
                raw_st = "GESTURE_THUMB"
                conf = max(conf, 0.91)
            elif any(k in ev for k in ("张开五指", "五指手掌", "叫停手势", "张开手掌", "举起手掌", "手掌叫停")):
                raw_st = "GESTURE_PALM"
                conf = max(conf, 0.91)

        # 端云两级复核：1B 初筛出高优争议态（刷手机/犯困/低置信手势/疑似手部动作或无人离座）时自动升级 35B 精准仲裁
        _ambiguous_gesture_or_away = (
            raw_st in ("FOCUSING", "PAPER_STUDY", "IDLE")
            and (
                (not _neg_gesture and any(k in ev for k in ("手掌", "大拇指", "点赞", "手势", "举手", "抬手", "遮挡面部")))
                or any(k in ev for k in ("空无一人", "无人", "离座", "不在座位"))
            )
        )
        if (not use_deep_model) and (
            raw_st in ("PHONE_ALERT", "DROWSY")
            or (raw_st in ("GESTURE_THUMB", "GESTURE_PALM") and conf < 0.82)
            or _ambiguous_gesture_or_away
        ):
            try:
                deep_reply = self._chat_completion(
                    model=self.config.vision_model,
                    messages=messages,
                    max_tokens=360,
                    timeout_s=min(self.config.timeout_s, 18.0),
                )
                deep_parsed = _extract_json_block(deep_reply)
                raw_st = normalize_monitor_state(str(deep_parsed.get("state") or raw_st))
                conf = float(deep_parsed.get("confidence", conf) or conf)
                holding_phone = bool(deep_parsed.get("holding_phone", raw_st == "PHONE_ALERT"))
                holding_pen = bool(deep_parsed.get("holding_pen_or_paper", raw_st == "PAPER_STUDY"))
                ev = str(deep_parsed.get("evidence_zh") or ev).strip()
                model_used = self.config.vision_model
            except Exception as exc:
                log.warning("35B secondary arbitration degraded to 1B result: %s", exc)

        final_st, final_conf, final_ev = apply_dual_modal_arbiter(
            raw_state=raw_st,
            confidence=conf,
            evidence_zh=ev,
            holding_phone=holding_phone,
            holding_pen_or_paper=holding_pen,
            os_context=os_context,
        )
        voice = compose_persona_voice(final_st, persona, window_title=wt, process_name=pn)
        return {
            "state": final_st,
            "state_label": STATE_LABELS.get(final_st, "深度专注"),
            "confidence": round(final_conf, 3),
            "raw_confidence": round(conf, 3),
            "evidence_zh": final_ev,
            "holding_phone": holding_phone,
            "holding_pen_or_paper": holding_pen,
            "voice_prompt": voice,
            "model": model_used,
            "engine": "live",
            "dual_cam": dual_cam,
            "camera_source": camera_source,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # ------------------------------------------------------------------ 2. 高清原屏 AI 重点瞬存书签
    def summarize_screen_bookmark(
        self,
        screen_bytes: bytes,
        os_context: Mapping[str, Any],
        *,
        note_hint: str = "",
        force_mock: bool = False,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        wt = str(os_context.get("window_title") or "")
        pn = str(os_context.get("process_name") or "")
        cat = str(os_context.get("app_category") or "other")
        short_win = _short_win_label(wt, pn)

        if (not self.config.is_live) or force_mock:
            hint_clean = (note_hint or "").strip()
            title = hint_clean[:24] if hint_clean else f"{short_win} 核心重点瞬存"
            summary = (
                f"已无损归档「{short_win}」当前高清屏幕内容。"
                + (f"重点备注：{hint_clean}。" if hint_clean else "包含关键知识点、代码/图表上下文，可随时全文检索。")
            )
            tags = [cat, short_win[:10]] if short_win else [cat]
            if hint_clean:
                tags.append("手动重点")
            return {
                "title": title,
                "summary": summary,
                "key_points": [
                    f"来源窗口：{wt or pn or '桌面主屏'}",
                    hint_clean or "已保留原始高清屏幕截图供回看复盘",
                ],
                "tags": [t for t in tags if t][:4],
                "model": self.config.vision_model,
                "engine": "mock",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        jpeg = _prepare_jpeg(screen_bytes, max_width=1440, quality=86)
        b64 = base64.b64encode(jpeg).decode("ascii")
        img_part = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}

        prompt = (
            "你是 AI 屏幕重点瞬存书签提炼引擎。用户刚刚比出竖大拇指手势希望收藏当前电脑屏幕上的重要知识点/代码/公式/图表。\n"
            f"所属窗口：「{wt or '未知窗口'}」（进程：{pn or '未知'}）。"
            + (f"用户补充提示：{note_hint}\n" if note_hint else "\n")
            + "请精准读取屏幕核心内容，严格只输出一个合法 JSON（禁止 Emoji，禁止臆造屏幕中不存在的文字）：\n"
            "{\n"
            '  "title": "简明知识点标题（20字以内）",\n'
            '  "summary": "一句话高度凝练的知识点总结（60字以内）",\n'
            '  "key_points": ["要点1", "要点2", "要点3"],\n'
            '  "tags": ["标签1", "标签2", "标签3"]\n'
            "}"
        )
        messages = [{"role": "user", "content": [{"type": "text", "text": prompt}, img_part]}]

        model_used = self.config.vision_model
        try:
            raw_reply = self._chat_completion(
                model=model_used,
                messages=messages,
                max_tokens=500,
                timeout_s=min(self.config.timeout_s, 22.0),
            )
            parsed = _extract_json_block(raw_reply)
        except Exception as exc:
            log.warning("35B screen bookmark failed (%s), falling back to 1B", exc)
            model_used = self.config.fast_model
            raw_reply = self._chat_completion(
                model=model_used,
                messages=messages,
                max_tokens=420,
                timeout_s=min(self.config.timeout_s, 15.0),
            )
            parsed = _extract_json_block(raw_reply)

        title = str(parsed.get("title") or "").strip()[:32] or f"{short_win} 屏幕重点"
        summary = str(parsed.get("summary") or "").strip()[:160] or f"已提炼「{short_win}」当前屏幕核心内容。"
        kps = [str(x).strip() for x in (parsed.get("key_points") or []) if str(x).strip()][:5]
        tags = [str(x).strip() for x in (parsed.get("tags") or []) if str(x).strip()][:5]
        if not tags:
            tags = [cat or "重点"]

        return {
            "title": title,
            "summary": summary,
            "key_points": kps,
            "tags": tags,
            "model": model_used,
            "engine": "live",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # ------------------------------------------------------------------ 3. 离座心流断点卡生成
    def compose_away_breakpoint(
        self,
        *,
        window_title: str,
        process_name: str,
        app_category: str,
        persona: str = "sharp",
        recent_summary: str = "",
        force_mock: bool = False,
    ) -> Dict[str, str]:
        short_win = _short_win_label(window_title, process_name)
        fallback_summary = f"离座前正在「{short_win}」（{process_name or app_category}）推进当前工作，回座后可直接接续"
        if recent_summary:
            fallback_summary = f"离座前正在「{short_win}」处理：{recent_summary[:40]}"

        summary = fallback_summary
        if self.config.is_live and not force_mock and (window_title or process_name):
            try:
                prompt = (
                    "请把用户离座前的电脑上下文压缩为一句干练的中文「心流断点卡」摘要（32字以内，0 Emoji，直接输出纯文本）：\n"
                    f"窗口标题：{window_title or '未知'}\n进程：{process_name or '未知'}\n分类：{app_category}\n"
                    f"近期状态：{recent_summary or '专注推进中'}"
                )
                reply = self._chat_completion(
                    model=self.config.fast_model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=96,
                    timeout_s=6.0,
                ).strip()
                reply = re.sub(r"^[\"'「【\s]+|[\"'」】\s]+$", "", reply)
                if 6 <= len(reply) <= 72 and "{" not in reply:
                    summary = reply
            except Exception as exc:
                log.warning("Away breakpoint LLM summary degraded to template: %s", exc)

        return {
            "summary": summary,
            "voice_away": compose_persona_voice("AWAY", persona, window_title=window_title, process_name=process_name),
            "voice_resume": compose_return_resume_voice(persona, summary),
        }

    # ------------------------------------------------------------------ 3B. 丢到哪看哪：MiniCPM-V-4.7 实时读屏/看桌吐槽
    def peek_screen_and_desk(
        self,
        screen_bytes: Optional[bytes],
        os_context: Mapping[str, Any],
        *,
        desk_bytes: Optional[bytes] = None,
        persona: str = "sharp",
        force_mock: bool = False,
    ) -> Dict[str, Any]:
        """用 MiniCPM-V-4.7-35B-A3B 看懂用户当前屏幕（+ 可选松果桌前视角），输出鲜活中文短评与对应情绪。"""
        t0 = time.perf_counter()
        wt = str(os_context.get("window_title") or "")
        pn = str(os_context.get("process_name") or "")
        cat = str(os_context.get("app_category") or "other")
        short_win = _short_win_label(wt, pn)
        p = (persona or "sharp").strip().lower()
        if p not in ("sharp", "gentle", "mentor"):
            p = "sharp"

        mood_to_visual = {
            "delighted": "thumb_bookmark",
            "curious": "focusing",
            "pout_stare": "phone_alert",
            "focusing": "focusing",
            "thumb_bookmark": "thumb_bookmark",
            "drowsy": "drowsy",
        }

        if (not self.config.is_live) or force_mock or (not screen_bytes and not desk_bytes):
            if cat == "coding":
                mood = "delighted"
                scene_tag = "代码开发"
                comment = (
                    f"正在攻坚「{short_win}」代码呢，逻辑很清晰，继续冲！"
                    if p != "sharp"
                    else f"盯着「{short_win}」敲得挺稳嘛，记得写完跑一遍测试！"
                )
            elif cat in ("study", "video") and is_study_video_title(wt):
                mood = "thumb_bookmark"
                scene_tag = "网课精学"
                comment = f"这页「{short_win}」干货满满，比个大拇指我帮你秒存重点！"
            else:
                mood = "curious"
                scene_tag = "桌面陪伴"
                comment = f"看到你在看「{short_win}」呢，有重点随时叫我记下来哦！"
            return {
                "mood": mood,
                "visual_state": mood_to_visual.get(mood, "focusing"),
                "scene_tag": scene_tag,
                "comment_zh": comment,
                "model": self.config.vision_model,
                "engine": "mock",
                "used_desk_cam": bool(desk_bytes),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        content_parts: List[Dict[str, Any]] = []
        persona_hint = {
            "sharp": "语气自然简洁、有分寸，像靠谱的小助手，绝不毒舌说教",
            "gentle": "语气温和简短，像安静陪伴的小伙伴",
            "mentor": "语气沉稳精炼，点到为止",
        }[p]
        dual_hint = (
            "你会看到两张图：第1张是用户当前电脑屏幕截图，第2张是桌上摄像头拍到的桌面画面。"
            if (screen_bytes and desk_bytes)
            else ("你会看到用户当前的电脑屏幕截图。" if screen_bytes else "你会看到桌上摄像头拍到的桌面画面。")
        )
        prompt = (
            f"你是专业、干练、说话直击要点的编程与学习搭档。{dual_hint}\n"
            f"当前前台窗口：「{wt or '未知'}」（进程：{pn or '未知'}，类别：{cat}）。\n"
            "任务要求：\n"
            "1. 如果屏幕里是代码编辑器或源码：仔细阅读屏幕上能看清的代码行号、函数名和逻辑，直接指出其中最具体的 1 处代码错误、边界隐患、超时/空指针风险或可改进点，并说明具体怎么改（例如：'第xx行这里……容易……建议改成……'）。若当前屏只有 import 或没有明显错误，就指出最关键的逻辑要点或潜在边界坑。\n"
            "2. 如果屏幕里是网课、公式、PPT 或技术文档：直接说出画面里最核心的 1 个具体结论、公式要点或易错点。\n"
            "3. 说话风格：25~45 字平实自然的中文口语，像靠谱的工科同学直接讲干货；绝不肉麻、绝不寒暄夸夸（禁用'加油/陪你/喝口水/小瑞/摆烂/摸鱼'等废话）、绝不用 Emoji、绝不提模型名字、绝不复述聊天窗口或密钥。\n"
            "严格只输出一个合法 JSON：\n"
            "{\n"
            '  "scene_tag": "6字以内简洁场景词，如代码纠错/代码审查/公式提炼/文档要点",\n'
            '  "mood": "curious|focusing|delighted",\n'
            '  "comment_zh": "25~45字干练具体的中文纠错或核心要点（直接说行号/代码问题与改法，0肉麻，0 Emoji）"\n'
            "}"
        )
        content_parts.append({"type": "text", "text": prompt})
        if screen_bytes:
            sc_jpg = _prepare_jpeg(screen_bytes, max_width=1920, quality=88)
            content_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(sc_jpg).decode('ascii')}"}}
            )
        if desk_bytes:
            dk_jpg = _prepare_jpeg(desk_bytes, max_width=640, quality=76)
            content_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(dk_jpg).decode('ascii')}"}}
            )

        messages = [{"role": "user", "content": content_parts}]
        model_used = self.config.vision_model
        try:
            raw_reply = self._chat_completion(
                model=model_used,
                messages=messages,
                max_tokens=220,
                timeout_s=min(self.config.timeout_s, 16.0),
            )
            parsed = _extract_json_block(raw_reply)
        except Exception as exc:
            log.warning("35B minicpm_peek degraded to 1B: %s", exc)
            model_used = self.config.fast_model
            raw_reply = self._chat_completion(
                model=model_used,
                messages=messages,
                max_tokens=180,
                timeout_s=min(self.config.timeout_s, 12.0),
            )
            parsed = _extract_json_block(raw_reply)

        mood = str(parsed.get("mood") or "curious").strip().lower()
        if mood not in mood_to_visual:
            mood = "curious"
        scene_tag = str(parsed.get("scene_tag") or "").strip()[:12] or "代码审查"
        comment = str(parsed.get("comment_zh") or "").strip()[:96] or f"当前文件「{short_win}」逻辑清晰，注意检查边界与超时处理。"
        return {
            "mood": mood,
            "visual_state": mood_to_visual[mood],
            "scene_tag": scene_tag,
            "comment_zh": comment,
            "model": model_used,
            "engine": "live",
            "used_desk_cam": bool(desk_bytes),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # ------------------------------------------------------------------ 4. VoxCPM2 4.0s 硬超时语音合成
    def synthesize_voice_wav(
        self,
        text: str,
        *,
        timeout_s: float = 4.0,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        clean = (text or "").strip()
        if not clean:
            raise ValueError("TTS text cannot be empty")

        if not self.config.is_live_tts:
            wav = synthesize_offline_chime_wav()
            sr, ch, sw, dur = inspect_wav_metadata(wav)
            return {
                "wav_bytes": wav,
                "sample_rate": sr,
                "channels": ch,
                "duration_s": round(dur, 3),
                "text": clean,
                "model": self.config.tts_model,
                "engine": "mock",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "chunk_count": 1,
            }

        eff_timeout = max(0.5, float(timeout_s))
        url = f"{self.config.base_url.rstrip('/')}/audio/speech"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        # Dynamically apply configured normal voice style prefix (zero restart to switch timbre)
        tts_input = clean
        if not tts_input.startswith("(") and not tts_input.startswith("（"):
            try:
                style_fp = Path(__file__).resolve().parent.parent / "runtime_data" / "voice_style.json"
                if style_fp.is_file():
                    style_cfg = json.loads(style_fp.read_text(encoding="utf-8"))
                    prefix = str(style_cfg.get("style_prefix") or "").strip()
                    if prefix:
                        tts_input = f"({prefix}){tts_input}"
            except Exception:
                pass
        payload = {
            "model": self.config.tts_model,
            "input": tts_input,
            "response_format": "wav",
        }
        deadline = time.monotonic() + eff_timeout
        stream = self._tts_transport(url, headers, payload, eff_timeout)

        def _bounded() -> Iterable[bytes]:
            try:
                for chunk in stream:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"VoxCPM2 TTS exceeded {eff_timeout:.1f}s hard timeout")
                    yield chunk
            finally:
                close_fn = getattr(stream, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception as exc:  # fallback(reason=best_effort_sse_stream_close)
                        log.debug("VoxCPM2 SSE stream close skipped: %s", exc)

        wav_bytes, chunk_count = parse_voxcpm_sse_stream(_bounded())
        sr, ch, _sw, dur = inspect_wav_metadata(wav_bytes)
        return {
            "wav_bytes": wav_bytes,
            "sample_rate": sr,
            "channels": ch,
            "duration_s": round(dur, 3),
            "text": clean,
            "model": self.config.tts_model,
            "engine": "live",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "chunk_count": chunk_count,
        }
