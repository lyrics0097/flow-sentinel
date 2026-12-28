# -*- coding: utf-8 -*-
"""松果小瑞 · 可爱破壁与弹球交互纯代码合成音效引擎 (`flow_sentinel/sfx.py`)。

100% Python 标准库（`math` / `struct` / `wave` / `io` / `random`）实时合成 24kHz 16-bit PCM WAV：
  - `breach_in`  : 破壁进入屏幕——糖果水晶轻碎（3 枚错落高音脆片）+ 软萌上扬气泡咻声 + C6-E6-G6 星光小风铃；
  - `breach_out` : 破壁穿出屏幕——清脆玻璃裂响 + 灵动穿界滑音 + 亮晶晶双叮铃收尾；
  - `fling`      : 鼠标高速甩出弹球——轻快弹弓“咻~”上扬泛音；
  - `bounce`     : 弹球撞边 Q 弹回弹——软糯果冻“啵嘤~”（支持按撞击速度调节音高与力度）；
  - `dizzy`      : 弹晕转蚊香眼——俏皮卡通微颤双音；
  - `poke`       : 轻戳/开心回应——软萌水滴波噗叮；
  - `scan_ping`  : MiniCPM 视觉读屏/推理触发——极轻盈晶莹科技提示音。

零外部素材依赖、零版权风险、内存缓存毫秒级触发（Windows 通过 `winsound.SND_MEMORY | SND_ASYNC` 零磁盘 IO）。
"""
from __future__ import annotations

import io
import math
import os
import random
import struct
import threading
import time
import wave
from typing import Dict, List, Optional, Tuple

DEFAULT_SAMPLE_RATE = 24000
VALID_SFX_KINDS: Tuple[str, ...] = (
    "breach_in",
    "breach_out",
    "fling",
    "bounce",
    "bounce_high",
    "bounce_low",
    "dizzy",
    "poke",
    "scan_ping",
)


def _encode_pcm16_wav(samples: List[float], sample_rate: int = DEFAULT_SAMPLE_RATE) -> bytes:
    """将 [-1.0, 1.0] 浮点采样规范化并封装为标准单声道 16-bit RIFF/WAVE 字节流。"""
    pcm = bytearray(len(samples) * 2)
    pack_into = struct.pack_into
    for idx, val in enumerate(samples):
        # 柔和软限幅（tanh 轻度饱和，杜绝数字削波爆音）
        clamped = math.tanh(val * 1.15)
        iv = int(max(-32767, min(32767, round(clamped * 28000.0))))
        pack_into("<h", pcm, idx * 2, iv)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(bytes(pcm))
    return buf.getvalue()


def _mix_tone_burst(
    buf: List[float],
    sr: int,
    *,
    start_s: float,
    dur_s: float,
    f0: float,
    f1: float,
    amp: float,
    attack_s: float = 0.006,
    harmonic2: float = 0.22,
    harmonic3: float = 0.06,
    vibrato_hz: float = 0.0,
    vibrato_depth: float = 0.0,
) -> None:
    """向混合缓冲区叠加一段带平滑频率滑变与谐波泛音的软萌合成音。"""
    n_start = max(0, int(round(start_s * sr)))
    n_len = max(1, int(round(dur_s * sr)))
    n_end = min(len(buf), n_start + n_len)
    if n_end <= n_start:
        return
    phase = 0.0
    two_pi_over_sr = (2.0 * math.pi) / float(sr)
    att_n = max(1.0, attack_s * sr)
    for k in range(n_end - n_start):
        u = k / float(max(1, n_len - 1))
        t_local = k / float(sr)
        # 指数频率插值更贴合人耳听觉滑音
        freq = f0 * ((f1 / max(1.0, f0)) ** u)
        if vibrato_hz > 0.0 and vibrato_depth > 0.0:
            freq *= 1.0 + vibrato_depth * math.sin(2.0 * math.pi * vibrato_hz * t_local)
        phase += freq * two_pi_over_sr
        # 柔和包络：快速柔和起音 + 指数自然余韵
        att = min(1.0, k / att_n)
        dec = math.exp(-4.2 * u) * (1.0 - (u ** 4))
        env = att * max(0.0, dec)
        sig = math.sin(phase)
        if harmonic2 > 0.0:
            sig += harmonic2 * math.sin(2.0 * phase)
        if harmonic3 > 0.0:
            sig += harmonic3 * math.sin(3.0 * phase)
        buf[n_start + k] += sig * env * amp


def _mix_crystal_shatter(
    buf: List[float],
    sr: int,
    *,
    start_s: float,
    amp: float = 0.34,
    seed: int = 42,
) -> None:
    """合成可爱的「迷你水晶糖玻璃轻碎」声：短促高频气泡脆响 + 4 枚错落晶莹玻璃叮片。"""
    rng = random.Random(seed)
    # 1) 极短促 28ms 高通差分噪声（模拟玻璃脆裂瞬态，过滤低频浑浊感）
    n0 = max(0, int(round(start_s * sr)))
    n_noise = min(len(buf) - n0, int(round(0.032 * sr)))
    prev_n = 0.0
    for k in range(max(0, n_noise)):
        u = k / float(max(1, n_noise - 1))
        raw = rng.uniform(-1.0, 1.0)
        hp = raw - 0.82 * prev_n
        prev_n = raw
        env = math.exp(-9.5 * u) * min(1.0, k / 24.0)
        buf[n0 + k] += hp * env * amp * 0.55

    # 2) 4 枚错落高音水晶叮片（非谐波轻偏移，呈现真实玻璃晶莹感且可爱不尖锐）
    shards = (
        (0.000, 2349.3, 0.075, 0.34),  # D7
        (0.014, 3135.9, 0.085, 0.28),  # G7
        (0.029, 2793.8, 0.090, 0.24),  # F7
        (0.044, 3520.0, 0.105, 0.22),  # A7
    )
    for dt_s, freq, dur_s, w in shards:
        _mix_tone_burst(
            buf,
            sr,
            start_s=start_s + dt_s,
            dur_s=dur_s,
            f0=freq,
            f1=freq * 1.015,
            amp=amp * w,
            attack_s=0.002,
            harmonic2=0.14,
            harmonic3=0.0,
        )


def synthesize_cute_sfx_wav(
    kind: str,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    intensity: float = 1.0,
) -> bytes:
    """合成指定类型的可爱交互音效 WAV（确定性纯函数，支持单元测试）。"""
    k = str(kind or "breach_in").strip().lower()
    if k not in VALID_SFX_KINDS:
        raise ValueError(f"Unsupported sfx kind: {kind!r}")
    sr = max(8000, int(sample_rate))
    gain = max(0.35, min(1.35, float(intensity)))

    if k == "breach_in":
        dur = 0.36
        buf = [0.0] * int(round(sr * dur))
        # 清脆糖果玻璃碎裂
        _mix_crystal_shatter(buf, sr, start_s=0.0, amp=0.38 * gain, seed=101)
        # 软萌 Q 弹“咻啵~”破壁穿入气泡音
        _mix_tone_burst(buf, sr, start_s=0.022, dur_s=0.155, f0=360.0, f1=1080.0, amp=0.36 * gain, harmonic2=0.25)
        # 星光三连小风铃 C6 -> E6 -> G6（瞬间可爱拉满！）
        _mix_tone_burst(buf, sr, start_s=0.115, dur_s=0.14, f0=1046.5, f1=1052.0, amp=0.22 * gain, harmonic2=0.18)
        _mix_tone_burst(buf, sr, start_s=0.160, dur_s=0.15, f0=1318.5, f1=1324.0, amp=0.24 * gain, harmonic2=0.16)
        _mix_tone_burst(buf, sr, start_s=0.205, dur_s=0.15, f0=1568.0, f1=1576.0, amp=0.22 * gain, harmonic2=0.12)
        return _encode_pcm16_wav(buf, sr)

    if k == "breach_out":
        dur = 0.33
        buf = [0.0] * int(round(sr * dur))
        _mix_crystal_shatter(buf, sr, start_s=0.0, amp=0.36 * gain, seed=202)
        # 穿界瞬移上扬噗咻声
        _mix_tone_burst(buf, sr, start_s=0.016, dur_s=0.145, f0=520.0, f1=1420.0, amp=0.34 * gain, harmonic2=0.20)
        # 双星铃叮咚 G6 -> C7
        _mix_tone_burst(buf, sr, start_s=0.115, dur_s=0.14, f0=1568.0, f1=1580.0, amp=0.21 * gain, harmonic2=0.15)
        _mix_tone_burst(buf, sr, start_s=0.165, dur_s=0.15, f0=2093.0, f1=2100.0, amp=0.18 * gain, harmonic2=0.10)
        return _encode_pcm16_wav(buf, sr)

    if k == "fling":
        dur = 0.17
        buf = [0.0] * int(round(sr * dur))
        _mix_tone_burst(buf, sr, start_s=0.0, dur_s=0.14, f0=310.0, f1=1040.0, amp=0.34 * gain, harmonic2=0.24)
        _mix_tone_burst(buf, sr, start_s=0.045, dur_s=0.11, f0=880.0, f1=1360.0, amp=0.16 * gain, harmonic2=0.12)
        return _encode_pcm16_wav(buf, sr)

    if k in ("bounce", "bounce_high", "bounce_low"):
        dur = 0.15
        buf = [0.0] * int(round(sr * dur))
        scale = 1.24 if k == "bounce_high" else (0.82 if k == "bounce_low" else 1.0)
        # 经典果冻弹球“啵嘤~”：先下压再上弹
        _mix_tone_burst(
            buf,
            sr,
            start_s=0.0,
            dur_s=0.045,
            f0=340.0 * scale,
            f1=210.0 * scale,
            amp=0.32 * gain,
            attack_s=0.002,
            harmonic2=0.20,
        )
        _mix_tone_burst(
            buf,
            sr,
            start_s=0.024,
            dur_s=0.12,
            f0=240.0 * scale,
            f1=620.0 * scale,
            amp=0.38 * gain,
            attack_s=0.004,
            harmonic2=0.28,
            vibrato_hz=26.0,
            vibrato_depth=0.035,
        )
        return _encode_pcm16_wav(buf, sr)

    if k == "dizzy":
        dur = 0.34
        buf = [0.0] * int(round(sr * dur))
        _mix_tone_burst(
            buf,
            sr,
            start_s=0.0,
            dur_s=0.30,
            f0=660.0,
            f1=440.0,
            amp=0.26 * gain,
            harmonic2=0.18,
            vibrato_hz=15.0,
            vibrato_depth=0.09,
        )
        return _encode_pcm16_wav(buf, sr)

    if k == "poke":
        dur = 0.16
        buf = [0.0] * int(round(sr * dur))
        _mix_tone_burst(buf, sr, start_s=0.0, dur_s=0.085, f0=523.25, f1=783.99, amp=0.30 * gain, harmonic2=0.18)
        _mix_tone_burst(buf, sr, start_s=0.055, dur_s=0.095, f0=1046.5, f1=1174.7, amp=0.20 * gain, harmonic2=0.12)
        return _encode_pcm16_wav(buf, sr)

    # scan_ping: MiniCPM 读屏/推理轻盈晶莹提示
    dur = 0.22
    buf = [0.0] * int(round(sr * dur))
    _mix_tone_burst(buf, sr, start_s=0.0, dur_s=0.11, f0=880.0, f1=1174.66, amp=0.22 * gain, harmonic2=0.16)
    _mix_tone_burst(buf, sr, start_s=0.075, dur_s=0.135, f0=1318.5, f1=1760.0, amp=0.20 * gain, harmonic2=0.12)
    return _encode_pcm16_wav(buf, sr)


class CuteSfxPlayer:
    """线程安全内存缓存音效播放器（Windows `winsound.SND_MEMORY` 零落盘毫秒级播放，带防刷屏冷却）。"""

    def __init__(self, *, sample_rate: int = DEFAULT_SAMPLE_RATE, enabled: bool = True) -> None:
        self.sample_rate = int(sample_rate)
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self._cache: Dict[str, bytes] = {}
        self._last_play_mono: Dict[str, float] = {}

    def get_wav(self, kind: str) -> bytes:
        k = str(kind or "breach_in").strip().lower()
        with self._lock:
            cached = self._cache.get(k)
        if cached is not None:
            return cached
        wav = synthesize_cute_sfx_wav(k, sample_rate=self.sample_rate)
        with self._lock:
            self._cache[k] = wav
        return wav

    def preload_all(self) -> None:
        for k in VALID_SFX_KINDS:
            self.get_wav(k)

    def play(
        self,
        kind: str,
        *,
        muted: bool = False,
        speaking_active: bool = False,
        min_gap_s: float = 0.065,
    ) -> bool:
        """非阻塞播放可爱音效；若静音或正在播报 VoxCPM2 语音则自动礼让不打断语音。"""
        if not self.enabled or muted or speaking_active:
            return False
        k = str(kind or "breach_in").strip().lower()
        if k not in VALID_SFX_KINDS:
            return False
        now = time.monotonic()
        with self._lock:
            last = self._last_play_mono.get(k, -1e9)
            if (now - last) < max(0.02, float(min_gap_s)):
                return False
            self._last_play_mono[k] = now
        wav = self.get_wav(k)
        if os.name == "nt":
            try:
                import winsound

                winsound.PlaySound(wav, winsound.SND_MEMORY | winsound.SND_ASYNC)
                return True
            except Exception:  # fallback(reason=sfx_playback_must_never_crash_ui)
                return False
        return False
