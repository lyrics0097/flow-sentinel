# -*- coding: utf-8 -*-
"""松果心流副驾 FlowSentinel V1.3 · 走神静音多端弹窗与四重防误判铁护栏专项单测（11 条独立门禁）。

严格遵守零副作用红线：
- 0 真实系统弹窗、0 真实手机消息外发（全用 mock sender 或 `dry_run=True`）；
- 0 公网请求、0 硬编码密钥。
"""
from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from flow_sentinel.board_camera import BoardCameraClient, BoardCameraOfflineError
from flow_sentinel.engine import FlowSentinelEngine
from flow_sentinel.gate import (
    MIN_DISTRACTION_CLARITY_PCT,
    MIN_DISTRACTION_CONFIDENCE,
    AntiFalsePositiveGuard,
    LocalCloudGate,
)
from flow_sentinel.notifier import (
    CREATE_NO_WINDOW,
    DEFAULT_TOAST_TITLE,
    SilentNotifier,
    build_winrt_toast_ps_script,
    build_winrt_toast_xml,
    compose_distraction_message,
    detect_phone_push_channel,
    encode_powershell_command,
)
from flow_sentinel.os_context import OSController
from flow_sentinel.server import create_app
from flow_sentinel.vlm_client import FlowVLMClient, VLMConfig, apply_dual_modal_arbiter


def _make_clear_jpeg() -> bytes:
    """生成高对比度清晰图像（clarity_pct >> 28）。"""
    arr = np.zeros((240, 320, 3), dtype=np.uint8)
    arr[::8, :, :] = 220
    arr[:, ::8, :] = 200
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _make_dark_blur_jpeg() -> bytes:
    """生成极暗纯黑模糊图像（clarity_pct < 28）。"""
    arr = np.full((240, 320, 3), 8, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="JPEG", quality=75)
    return buf.getvalue()


# ------------------------------------------------------------------ 1. 护栏 ①：单帧低头不误判 + 连续 2 帧相隔>=5s且持续>=阈值才实锤
def test_guard_1_single_frame_suspected_only_and_2of2_temporal_confirmation() -> None:
    guard = AntiFalsePositiveGuard()
    idle_vscode = {
        "window_title": "engine.py - Visual Studio Code",
        "process_name": "Code.exe",
        "app_category": "coding",
        "idle_seconds": 25.0,
    }

    # 1) 单帧看到刷手机 -> 仅进入 SUSPECTED 观察期，绝不确认、绝不弹窗
    r1 = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.92,
        os_context=idle_vscode,
        clarity_pct=65,
        holding_phone=True,
        phone_alert_s=20.0,
        now_ts=100.0,
    )
    assert r1["confirmed"] is False
    assert r1["suppressed"] is True
    assert r1["status"] == "SUSPECTED"
    assert r1["effective_state"] == "FOCUSING"
    assert r1["guard"]["confirmed_hits"] == 1
    assert r1["guard"]["required_hits"] == 2
    assert r1["guard"]["suppressed_count"] == 1

    # 2) 相隔仅 3s (< 5s) 的第 2 帧 -> 不计为独立确认，仍停在 hits=1
    r2 = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.93,
        os_context=idle_vscode,
        clarity_pct=65,
        holding_phone=True,
        phone_alert_s=20.0,
        now_ts=103.0,
    )
    assert r2["confirmed"] is False
    assert r2["status"] == "SUSPECTED"
    assert r2["guard"]["confirmed_hits"] == 1

    # 3) 相隔 8s (>= 5s) 但总持续仅 8s (< 20s，短时查验证码/回短讯) -> hits=2 但仍在观察期，绝不弹窗！
    r3 = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.94,
        os_context=idle_vscode,
        clarity_pct=65,
        holding_phone=True,
        phone_alert_s=20.0,
        now_ts=108.0,
    )
    assert r3["confirmed"] is False
    assert r3["status"] == "SUSPECTED"
    assert r3["guard"]["confirmed_hits"] == 2
    assert r3["suspected_duration_s"] == 8.0

    # 4) 持续达到 21s (>= 20s) 且连续独立确认 >= 2 -> 正式实锤走神！
    r4 = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.95,
        os_context=idle_vscode,
        clarity_pct=65,
        holding_phone=True,
        phone_alert_s=20.0,
        now_ts=121.0,
    )
    assert r4["confirmed"] is True
    assert r4["suppressed"] is False
    assert r4["status"] == "CONFIRMED"
    assert r4["effective_state"] == "PHONE_ALERT"
    assert r4["guard"]["confirmed_hits"] >= 2

    # 5) 同样覆盖 DROWSY 与 DISTRACTED 状态
    guard.reset()
    d1 = guard.evaluate(raw_state="DROWSY", confidence=0.88, os_context=idle_vscode, clarity_pct=60, phone_alert_s=20.0, now_ts=200.0)
    assert d1["confirmed"] is False and d1["status"] == "SUSPECTED"
    d2 = guard.evaluate(raw_state="DROWSY", confidence=0.90, os_context=idle_vscode, clarity_pct=60, phone_alert_s=20.0, now_ts=222.0)
    assert d2["confirmed"] is True and d2["effective_state"] == "DROWSY"

    guard.reset()
    x1 = guard.evaluate(raw_state="DISTRACTED", confidence=0.86, os_context=idle_vscode, clarity_pct=60, phone_alert_s=20.0, now_ts=300.0)
    assert x1["confirmed"] is False and x1["status"] == "SUSPECTED"
    x2 = guard.evaluate(raw_state="DISTRACTED", confidence=0.89, os_context=idle_vscode, clarity_pct=60, phone_alert_s=20.0, now_ts=325.0)
    assert x2["confirmed"] is True and x2["effective_state"] == "PHONE_ALERT"


# ------------------------------------------------------------------ 2. 护栏 ②：低置信度 (<0.78) 与过暗/过糊 (<28) 保守放行
def test_guard_2_low_confidence_and_low_clarity_conservative_pass() -> None:
    guard = AntiFalsePositiveGuard()
    idle_vscode = {
        "window_title": "server.py - Visual Studio Code",
        "process_name": "Code.exe",
        "app_category": "coding",
        "idle_seconds": 30.0,
    }

    # 1) 置信度 0.72 < 0.78 -> 强制保守放行，不推进 confirmed_hits
    r_low_conf = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.72,
        os_context=idle_vscode,
        clarity_pct=70,
        holding_phone=True,
        now_ts=100.0,
    )
    assert r_low_conf["confirmed"] is False
    assert r_low_conf["suppressed"] is True
    assert r_low_conf["effective_state"] == "FOCUSING"
    assert r_low_conf["guard_reason"] == "低置信度保守放行，防误判"
    assert r_low_conf["guard"]["confirmed_hits"] == 0
    assert r_low_conf["guard"]["min_confidence"] == MIN_DISTRACTION_CONFIDENCE == 0.78

    # 2) apply_dual_modal_arbiter 严禁把 <0.78 的低置信度人为抬高到 0.84 绕过门禁
    st, conf_out, _ev = apply_dual_modal_arbiter(
        raw_state="PHONE_ALERT",
        confidence=0.62,
        evidence_zh="",
        holding_phone=True,
        holding_pen_or_paper=False,
        os_context=idle_vscode,
    )
    assert st == "PHONE_ALERT"
    assert conf_out < MIN_DISTRACTION_CONFIDENCE

    # 3) 画面过暗/过糊 clarity_pct=15 < 28 -> 强制保守放行
    r_blur = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.95,
        os_context=idle_vscode,
        clarity_pct=MIN_DISTRACTION_CLARITY_PCT - 10,
        holding_phone=True,
        now_ts=130.0,
    )
    assert r_blur["confirmed"] is False
    assert r_blur["suppressed"] is True
    assert r_blur["effective_state"] == "FOCUSING"
    assert "过暗" in r_blur["guard_reason"] or "模糊" in r_blur["guard_reason"]
    assert r_blur["guard"]["confirmed_hits"] == 0
    assert r_blur["guard"]["suppressed_count"] == 2


# ------------------------------------------------------------------ 3. 护栏 ③：活跃键鼠写代码/学习免疫 + 回手清零 + 看网课拿笔豁免
def test_guard_3_active_input_immunity_streak_reset_and_study_video_exempt() -> None:
    guard = AntiFalsePositiveGuard()

    # 1) idle_seconds < 8s 且前台为 coding -> 直接免疫走神判定（0 误报）
    active_code = {
        "window_title": "gate.py - Visual Studio Code",
        "process_name": "Code.exe",
        "app_category": "coding",
        "idle_seconds": 3.2,
    }
    r_code = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.96,
        os_context=active_code,
        clarity_pct=80,
        holding_phone=True,
        now_ts=100.0,
    )
    assert r_code["confirmed"] is False
    assert r_code["suppressed"] is True
    assert r_code["effective_state"] == "FOCUSING"
    assert r_code["guard"]["confirmed_hits"] == 0

    # 2) idle_seconds < 8s 且前台为 study（写文档/读论文）-> 同样强制免疫
    active_doc = {
        "window_title": "毕业论文.docx - Word",
        "process_name": "WINWORD.EXE",
        "app_category": "study",
        "idle_seconds": 5.5,
    }
    r_doc = guard.evaluate(
        raw_state="DROWSY",
        confidence=0.92,
        os_context=active_doc,
        clarity_pct=75,
        now_ts=120.0,
    )
    assert r_doc["confirmed"] is False
    assert r_doc["suppressed"] is True
    assert r_doc["guard"]["confirmed_hits"] == 0

    # 3) 短时看手机进入 SUSPECTED (hits=1)，一旦手回键盘 (observe_os_activity) 立即清零计数！
    idle_code = dict(active_code, idle_seconds=22.0)
    r_sus = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.93,
        os_context=idle_code,
        clarity_pct=80,
        holding_phone=True,
        now_ts=200.0,
    )
    assert r_sus["status"] == "SUSPECTED" and r_sus["guard"]["confirmed_hits"] == 1
    assert guard.observe_os_activity(active_code) is True
    assert guard.get_status()["confirmed_hits"] == 0

    # 4) 看网课视频 / 文档阅读 + 拿笔/正视屏幕思考（即使长时间不动鼠标 idle=35s）-> 豁免误判
    bili_course = {
        "window_title": "【电路原理】二阶RLC串联谐振网课 - 哔哩哔哩",
        "process_name": "msedge.exe",
        "app_category": "video",
        "idle_seconds": 35.0,
    }
    r_course_pen = guard.evaluate(
        raw_state="PHONE_ALERT",
        confidence=0.88,
        os_context=bili_course,
        clarity_pct=75,
        holding_phone=False,
        holding_pen_or_paper=True,
        evidence_zh="正视屏幕并拿笔记录网课公式",
        now_ts=250.0,
    )
    assert r_course_pen["confirmed"] is False
    assert r_course_pen["suppressed"] is True
    assert r_course_pen["effective_state"] == "PAPER_STUDY"

    r_course_think = guard.evaluate(
        raw_state="DISTRACTED",
        confidence=0.85,
        os_context=bili_course,
        clarity_pct=75,
        holding_phone=False,
        holding_pen_or_paper=False,
        evidence_zh="正视屏幕看书思考推导步骤",
        now_ts=280.0,
    )
    assert r_course_think["confirmed"] is False
    assert r_course_think["suppressed"] is True
    assert r_course_think["effective_state"] == "FOCUSING"


# ------------------------------------------------------------------ 4. 护栏 ④：分级无轰炸冷却（桌面 45s / 手机 180s）与 dry_run 0 真发
def test_guard_4_tiered_cooldown_and_dry_run_zero_real_send() -> None:
    now = {"t": 1000.0}
    desktop_calls: List[Dict[str, str]] = []
    phone_calls: List[Dict[str, str]] = []

    notifier = SilentNotifier(
        env={"FLOWSENTINEL_BARK_URL": "https://api.day.app/unit-test-token"},
        allow_local_wxpusher=False,
        desktop_sender=lambda t, b: (desktop_calls.append({"title": t, "body": b}) or {"sent": True, "detail": "ok"}),
        phone_sender=lambda ch, t, m: (phone_calls.append({"ch": ch, "title": t, "msg": m}) or {"sent": True, "detail": "ok"}),
        clock_fn=lambda: now["t"],
    )
    os_ctx = {"window_title": "server.py - Visual Studio Code", "process_name": "Code.exe", "app_category": "coding"}

    # 1) dry_run=True 绝对 0 真发
    r_dry = notifier.notify_distraction(
        state="PHONE_ALERT",
        os_context=os_ctx,
        distraction_seconds=25.0,
        dry_run=True,
    )
    assert r_dry["dry_run"] is True
    assert r_dry["desktop"]["attempted"] is True and r_dry["desktop"]["sent"] is False
    assert r_dry["phone"]["attempted"] is True and r_dry["phone"]["sent"] is False
    assert desktop_calls == [] and phone_calls == []

    # 重置时钟后测试真实（mock sender）分级冷却
    now["t"] = 2000.0
    r1 = notifier.notify_distraction(
        state="PHONE_ALERT",
        os_context=os_ctx,
        distraction_seconds=25.0,
        desktop_cooldown_s=45.0,
        phone_cooldown_s=180.0,
        dry_run=False,
    )
    assert r1["desktop"]["sent"] is True
    assert r1["phone"]["sent"] is True
    assert "VS Code" in r1["message"] and "25 秒" in r1["message"]
    assert len(desktop_calls) == 1 and len(phone_calls) == 1

    # 20s 后再次触发 -> 桌面(<45s)与手机(<180s)双双被冷却拦截
    now["t"] = 2020.0
    r2 = notifier.notify_distraction(
        state="PHONE_ALERT",
        os_context=os_ctx,
        distraction_seconds=45.0,
        desktop_cooldown_s=45.0,
        phone_cooldown_s=180.0,
        dry_run=False,
    )
    assert r2["desktop"]["cooldown_suppressed"] is True and r2["desktop"]["sent"] is False
    assert r2["phone"]["cooldown_suppressed"] is True and r2["phone"]["sent"] is False
    assert len(desktop_calls) == 1 and len(phone_calls) == 1

    # 50s 后 -> 桌面已过 45s 冷却再次发出，但手机仍在 180s 冷却期内不骚扰！
    now["t"] = 2050.0
    r3 = notifier.notify_distraction(
        state="PHONE_ALERT",
        os_context=os_ctx,
        distraction_seconds=75.0,
        desktop_cooldown_s=45.0,
        phone_cooldown_s=180.0,
        dry_run=False,
    )
    assert r3["desktop"]["sent"] is True
    assert r3["phone"]["cooldown_suppressed"] is True and r3["phone"]["sent"] is False
    assert len(desktop_calls) == 2 and len(phone_calls) == 1

    # 185s 后 -> 手机冷却解除，可再次发送
    now["t"] = 2185.0
    r4 = notifier.notify_distraction(
        state="PHONE_ALERT",
        os_context=os_ctx,
        distraction_seconds=210.0,
        desktop_cooldown_s=45.0,
        phone_cooldown_s=180.0,
        dry_run=False,
    )
    assert r4["desktop"]["sent"] is True
    assert r4["phone"]["sent"] is True
    assert len(desktop_calls) == 3 and len(phone_calls) == 2

    st = notifier.get_status()
    assert st["desktop_sent_count"] == 3
    assert st["phone_sent_count"] == 2
    assert st["last_notified_at"] != ""


# ------------------------------------------------------------------ 5. WinRT 无声 Toast XML / PowerShell Base64 编码 & 非 Windows 降级
def test_winrt_silent_toast_xml_encoding_and_non_windows_degrade(monkeypatch: Any) -> None:
    xml = build_winrt_toast_xml(DEFAULT_TOAST_TITLE, '测试 <VS Code> & "学习" $var `backtick`')
    assert '<audio silent="true"/>' in xml
    assert "&lt;VS Code&gt;" in xml
    assert "&amp;" in xml
    assert DEFAULT_TOAST_TITLE in xml

    ps_script, raw_xml = build_winrt_toast_ps_script(DEFAULT_TOAST_TITLE, "该回到学习啦")
    assert raw_xml.endswith("</toast>")
    assert "ToastNotificationManager" in ps_script
    assert "FromBase64String" in ps_script
    enc = encode_powershell_command(ps_script)
    decoded = base64.b64decode(enc.encode("ascii")).decode("utf-16-le")
    assert decoded == ps_script

    # 模拟非 Windows 平台优雅降级不抛错
    import flow_sentinel.notifier as notif_mod

    monkeypatch.setattr(notif_mod.os, "name", "posix", raising=False)
    res = notif_mod._send_windows_silent_toast(DEFAULT_TOAST_TITLE, "hello")
    assert res["sent"] is False
    assert "非 Windows" in res["detail"]


# ------------------------------------------------------------------ 6. 手机推送通道优先级、零硬编码脱敏与 wxpusher_local 子进程参数校验
def test_phone_push_channel_priority_desensitization_and_wxpusher_cmd(tmp_path: Path, monkeypatch: Any) -> None:
    fake_script = tmp_path / "local_push.py"
    fake_script.write_text("print('ok')\n", encoding="utf-8")
    fake_vault = tmp_path / "wxpusher.dpapi"
    fake_vault.write_bytes(b"encrypted-dpapi-blob")

    # 1) 优先级：bark > ntfy > webhook > wxpusher_local > unconfigured
    c_bark = detect_phone_push_channel(
        env={
            "FLOWSENTINEL_BARK_URL": "https://api.day.app/SECRET_BARK_TOKEN_123",
            "FLOWSENTINEL_NTFY_URL": "https://ntfy.sh/topic",
        },
        wx_script_path=fake_script,
        wx_vault_path=fake_vault,
    )
    assert c_bark["channel"] == "bark" and c_bark["ready"] is True
    assert "SECRET_BARK_TOKEN_123" not in c_bark["target_masked"]

    c_ntfy = detect_phone_push_channel(
        env={"FLOWSENTINEL_NTFY_URL": "https://ntfy.sh/flowsentinel"},
        wx_script_path=fake_script,
        wx_vault_path=fake_vault,
    )
    assert c_ntfy["channel"] == "ntfy" and c_ntfy["ready"] is True

    c_hook = detect_phone_push_channel(
        env={"FLOWSENTINEL_WEBHOOK_URL": "https://hooks.example.com/notify/secret999"},
        wx_script_path=fake_script,
        wx_vault_path=fake_vault,
    )
    assert c_hook["channel"] == "webhook" and c_hook["ready"] is True
    assert "secret999" not in c_hook["target_masked"]

    c_wx = detect_phone_push_channel(env={}, wx_script_path=fake_script, wx_vault_path=fake_vault)
    assert c_wx["channel"] == "wxpusher_local" and c_wx["ready"] is True

    c_none = detect_phone_push_channel(
        env={},
        wx_script_path=tmp_path / "missing.py",
        wx_vault_path=tmp_path / "missing.dpapi",
    )
    assert c_none["channel"] == "unconfigured" and c_none["ready"] is False

    # 2) 验证 wxpusher_local 子进程参数严格带 --channel wxpusher --no-fallback-desktop --json 与 timeout=10s
    import flow_sentinel.notifier as notif_mod

    captured: Dict[str, Any] = {}

    def fake_run(cmd: List[str], **kwargs: Any):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"ok": True, "text_sent": True, "channel_used": "wxpusher"}),
            stderr="",
        )

    monkeypatch.setattr(notif_mod.subprocess, "run", fake_run)
    res = notif_mod._send_phone_via_wxpusher_local(fake_script, "回到学习啦")
    assert res["sent"] is True
    assert "--channel" in captured["cmd"] and "wxpusher" in captured["cmd"]
    assert "--no-fallback-desktop" in captured["cmd"]
    assert "--json" in captured["cmd"]
    assert captured["kwargs"]["timeout"] == 10.0
    if os.name == "nt":
        assert captured["kwargs"]["creationflags"] == CREATE_NO_WINDOW


# ------------------------------------------------------------------ 7. 静音自习模式 silent_mode=True 屏蔽一切语音仅走无声弹窗与气泡
def test_silent_mode_blocks_voice_keeps_bubble_and_dispatches_popups(tmp_path: Path) -> None:
    desktop_calls: List[str] = []
    phone_calls: List[str] = []
    now = {"t": 500.0}

    notifier = SilentNotifier(
        env={"FLOWSENTINEL_WEBHOOK_URL": "https://hooks.example.com/silent-test"},
        allow_local_wxpusher=False,
        desktop_sender=lambda t, b: (desktop_calls.append(b) or {"sent": True, "detail": "desktop-ok"}),
        phone_sender=lambda ch, t, m: (phone_calls.append(m) or {"sent": True, "detail": "phone-ok"}),
        clock_fn=lambda: now["t"],
    )
    cam = BoardCameraClient(watch_frame_fn=lambda: None)
    os_ctrl = OSController(
        context_fn=lambda: {
            "window_title": "engine.py - Visual Studio Code",
            "process_name": "Code.exe",
            "idle_seconds": 30.0,
        },
        key_tap_fn=lambda _vk: True,
    )
    engine = FlowSentinelEngine(
        data_dir=tmp_path / "silent_mode_test",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        notifier=notifier,
        mascot_mutex_probe=lambda: False,
    )
    try:
        # 开启静音自习模式
        st = engine.update_settings({"silent_mode": True, "desktop_popup_enabled": True, "phone_push_enabled": True})
        assert st["silent_mode"] is True

        # 无浏览器在线时，普通模式 mascot_should_speak=True，但在 silent_mode=True 下必须强制 False！
        tick_before = engine.monitor_tick(client="mascot", now_ts=500.0)
        assert tick_before["silent_mode"] is True
        assert tick_before["should_speak"] is False
        assert tick_before["mascot_should_speak"] is False

        # 触发 2-of-2 实锤走神（第 1 帧观察期 -> 第 2 帧 22s 后实锤）
        os_ctx = os_ctrl.get_os_context()
        fake_analysis = {
            "state": "PHONE_ALERT",
            "confidence": 0.94,
            "raw_confidence": 0.94,
            "holding_phone": True,
            "holding_pen_or_paper": False,
            "evidence_zh": "松果检测到低头持续刷手机",
            "voice_prompt": "别刷手机了，回到 engine.py 吧",
            "engine": "live",
        }
        r1 = engine._apply_analysis_result(
            fake_analysis, os_ctx, persona="sharp", auto_act=False, clarity_pct=75, now_ts=500.0, notify_dry_run=False
        )
        assert r1["state"] == "FOCUSING"
        assert desktop_calls == [] and phone_calls == []

        now["t"] = 522.0
        r2 = engine._apply_analysis_result(
            fake_analysis, os_ctx, persona="sharp", auto_act=False, clarity_pct=75, now_ts=522.0, notify_dry_run=False
        )
        assert r2["state"] == "PHONE_ALERT"
        assert r2["should_speak"] is False
        assert r2["voice_prompt"] != ""  # 文案仍保留供气泡与弹窗展示
        assert len(desktop_calls) == 1
        assert len(phone_calls) == 1

        # 桌宠与网页 tick 收到气泡文案，但 should_speak 与 mascot_should_speak 全部为 False！
        tick_after = engine.monitor_tick(client="mascot", now_ts=523.0)
        assert tick_after["should_speak"] is False
        assert tick_after["mascot_should_speak"] is False
        assert tick_after["voice_prompt"] != ""
        assert tick_after["mascot"]["bubble_text"] != ""
        assert tick_after["mascot"]["visual_state"] == "phone_alert"
    finally:
        engine.close()


# ------------------------------------------------------------------ 8. simulate_scenario("phone_caught") 默认 dry_run=True 绝不乱推用户手机
def test_simulate_scenario_phone_caught_defaults_dry_run_zero_spam(tmp_path: Path) -> None:
    desktop_calls: List[str] = []
    phone_calls: List[str] = []

    notifier = SilentNotifier(
        env={"FLOWSENTINEL_BARK_URL": "https://api.day.app/unit-test-token"},
        allow_local_wxpusher=False,
        desktop_sender=lambda t, b: (desktop_calls.append(b) or {"sent": True, "detail": "ok"}),
        phone_sender=lambda ch, t, m: (phone_calls.append(m) or {"sent": True, "detail": "ok"}),
    )
    app = create_app(
        data_dir=tmp_path / "sim_no_spam",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=BoardCameraClient(watch_frame_fn=lambda: None),
        notifier=notifier,
        mascot_mutex_probe=lambda: False,
    )
    with TestClient(app) as client:
        r = client.post("/api/actions/simulate_scenario", json={"scenario": "phone_caught"})
        assert r.status_code == 200
        body = r.json()
        assert body["state"] == "PHONE_ALERT"
        assert body["notification"]["dry_run"] is True
        assert desktop_calls == []
        assert phone_calls == []


# ------------------------------------------------------------------ 9. API 契约闭环：/api/settings、/api/health、/api/dashboard、/api/monitor/tick、/api/actions/test_notify
def test_api_v13_contracts_and_test_notify_roundtrip(tmp_path: Path) -> None:
    desktop_calls: List[str] = []
    phone_calls: List[str] = []

    notifier = SilentNotifier(
        env={"FLOWSENTINEL_NTFY_URL": "https://ntfy.sh/flowsentinel-unit"},
        allow_local_wxpusher=False,
        desktop_sender=lambda t, b: (desktop_calls.append(b) or {"sent": True, "detail": "桌面无声弹窗已弹出"}),
        phone_sender=lambda ch, t, m: (phone_calls.append(m) or {"sent": True, "detail": f"手机({ch})已推送"}),
    )
    app = create_app(
        data_dir=tmp_path / "api_v13",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=BoardCameraClient(
            status_fn=lambda: {"ok": True, "online": False, "streaming": False},
            watch_frame_fn=lambda: None,
        ),
        os_controller=OSController(
            context_fn=lambda: {"window_title": "app.py - Visual Studio Code", "process_name": "Code.exe", "idle_seconds": 2.0}
        ),
        notifier=notifier,
        mascot_mutex_probe=lambda: False,
    )
    with TestClient(app) as client:
        # 1) 默认设置契约
        s0 = client.get("/api/settings").json()
        assert s0["ok"] is True
        assert s0["settings"]["phone_alert_s"] == 20
        assert s0["settings"]["silent_mode"] is False
        assert s0["settings"]["desktop_popup_enabled"] is True
        assert s0["settings"]["phone_push_enabled"] is True
        assert s0["settings"]["phone_notify_cooldown_s"] == 180

        # 2) 更新设置并验证持久化
        s1 = client.post(
            "/api/settings",
            json={
                "silent_mode": True,
                "desktop_popup_enabled": True,
                "phone_push_enabled": True,
                "phone_notify_cooldown_s": 240,
                "phone_alert_s": 25,
            },
        ).json()
        assert s1["ok"] is True
        assert s1["settings"]["silent_mode"] is True
        assert s1["settings"]["phone_notify_cooldown_s"] == 240
        assert s1["settings"]["phone_alert_s"] == 25

        # 3) /api/health、/api/dashboard、/api/monitor/tick 均包含完整 notify_status 与 false_positive_guard
        for ep in ("/api/health", "/api/dashboard", "/api/monitor/tick?client=web"):
            data = client.get(ep).json()
            assert data["ok"] is True
            ns = data["notify_status"]
            assert ns["silent_mode"] is True
            assert ns["desktop_popup_enabled"] is True
            assert ns["phone_push_enabled"] is True
            assert ns["phone_push_channel"] == "ntfy"
            assert ns["phone_push_ready"] is True
            assert "desktop_sent_count" in ns and "phone_sent_count" in ns and "last_notified_at" in ns

            fp = data["false_positive_guard"]
            assert fp["required_hits"] == 2
            assert fp["min_confidence"] == 0.78
            assert "confirmed_hits" in fp and "suppressed_count" in fp and "last_guard_reason" in fp

        # 4) /api/actions/test_notify dry_run=True -> 0 真发
        r_dry = client.post(
            "/api/actions/test_notify",
            json={"channel": "both", "message": "干跑验收测试", "dry_run": True},
        )
        assert r_dry.status_code == 200
        bd = r_dry.json()
        assert bd["ok"] is True
        assert bd["desktop"]["attempted"] is True and bd["desktop"]["sent"] is False
        assert bd["phone"]["attempted"] is True and bd["phone"]["sent"] is False and bd["phone"]["channel"] == "ntfy"
        assert desktop_calls == [] and phone_calls == []

        # 5) /api/actions/test_notify 真实通道（mock sender）支持 desktop / phone / both 与 persona 兼容
        r_live = client.post(
            "/api/actions/test_notify",
            json={"channel": "both", "message": "手动测试弹窗", "persona": "gentle", "dry_run": False},
        )
        assert r_live.status_code == 200
        bl = r_live.json()
        assert bl["ok"] is True and bl["sent"] is True
        assert bl["desktop"]["attempted"] is True and bl["desktop"]["sent"] is True
        assert bl["phone"]["attempted"] is True and bl["phone"]["sent"] is True and bl["phone"]["channel"] == "ntfy"
        assert "timestamp" in bl
        assert len(desktop_calls) == 1 and len(phone_calls) == 1

        # 6) 非法 channel -> 400
        assert client.post("/api/actions/test_notify", json={"channel": "sms"}).status_code == 400


# ------------------------------------------------------------------ 10. LocalCloudGate 在观察期自动加速二次复核 + 暗帧清晰度拦截端到端
def test_gate_suspected_recheck_and_dark_frame_suppressed_e2e(tmp_path: Path) -> None:
    gate = LocalCloudGate(heartbeat_vlm_interval_s=60.0)
    frame = np.asarray(Image.open(io.BytesIO(_make_clear_jpeg())).convert("RGB"), dtype=np.uint8)
    os_ctx = {"window_title": "notes.md - VS Code", "process_name": "Code.exe", "app_category": "coding", "idle_seconds": 3.0}

    assert gate.evaluate(frame, os_ctx, now_ts=10.0)["should_call_vlm"] is True
    # 非观察期 6s 后静帧直接 LOCAL_PASS
    assert gate.evaluate(frame, os_ctx, suspected_active=False, now_ts=16.0)["should_call_vlm"] is False
    # 进入观察期后 >=5s 立即触发 suspected-distraction-recheck 完成 2-of-2 核验
    recheck = gate.evaluate(frame, os_ctx, suspected_active=True, now_ts=16.0)
    assert recheck["should_call_vlm"] is True
    assert recheck["reason"] == "suspected-distraction-recheck"

    # 暗帧经 analyze_now 传入时 clarity_pct < 28，必须被护栏 ② 保守放行
    dark_b64 = base64.b64encode(_make_dark_blur_jpeg()).decode("ascii")
    app = create_app(
        data_dir=tmp_path / "dark_frame_e2e",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=BoardCameraClient(watch_frame_fn=lambda: None),
        os_controller=OSController(
            context_fn=lambda: {"window_title": "notes.md - VS Code", "process_name": "Code.exe", "idle_seconds": 30.0}
        ),
        notifier=SilentNotifier(env={}, allow_local_wxpusher=False, force_dry_run=True),
        mascot_mutex_probe=lambda: False,
    )
    with TestClient(app) as client:
        r = client.post(
            "/api/monitor/analyze_now",
            json={"image_base64": dark_b64, "capture_from_board": False, "force_mock": True},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["state"] == "FOCUSING"
        assert body["false_positive_guard"]["suppressed_count"] >= 1
        assert "过暗" in body["false_positive_guard"]["last_guard_reason"] or "模糊" in body["false_positive_guard"]["last_guard_reason"]


# ------------------------------------------------------------------ 11. 手机未配置通道安全降级 + 本机 wxpusher_local 通道只读自检（0 真发）
def test_unconfigured_phone_channel_safe_degrade_and_host_wxpusher_dry_check(tmp_path: Path) -> None:
    n_none = SilentNotifier(env={}, allow_local_wxpusher=False, force_dry_run=True)
    st_none = n_none.get_status()
    assert st_none["phone_push_channel"] == "unconfigured"
    assert st_none["phone_push_ready"] is False
    r_none = n_none.test_notify(channel="phone", dry_run=False)
    assert r_none["ok"] is True
    assert r_none["phone"]["attempted"] is False
    assert r_none["phone"]["sent"] is False
    assert r_none["phone"]["channel"] == "unconfigured"

    # Optional env-configured local push hook (never hardcodes user-private paths)
    custom_script = tmp_path / "custom_push.py"
    custom_script.write_text("print('ok')\n", encoding="utf-8")
    custom_vault = tmp_path / "custom_vault.bin"
    custom_vault.write_bytes(b"placeholder-vault")
    env_notifier = SilentNotifier(
        env={
            "FLOWSENTINEL_LOCAL_PUSH_SCRIPT": str(custom_script),
            "FLOWSENTINEL_LOCAL_PUSH_VAULT": str(custom_vault),
        },
        allow_local_wxpusher=True,
    )
    env_ch = env_notifier.get_channel_info()
    assert env_ch["channel"] == "wxpusher_local"
    assert env_ch["ready"] is True
    dry_res = env_notifier.test_notify(channel="both", dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["phone"]["channel"] == "wxpusher_local"
    assert dry_res["phone"]["sent"] is False
    assert '<audio silent="true"/>' in dry_res["desktop"]["toast_xml"]
