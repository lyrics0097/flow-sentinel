# -*- coding: utf-8 -*-
"""松果心流副驾 FlowSentinel 全栈单元测试（24 条独立门禁，0 公网外发、0 静音宿主、0 强锁屏）。"""
from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from flow_sentinel.board_camera import (
    BoardCameraClient,
    BoardCameraOfflineError,
    resolve_camera_candidate_urls,
)
from flow_sentinel.engine import FlowSentinelEngine
from flow_sentinel.gate import LocalCloudGate
from flow_sentinel.os_context import (
    VK_MEDIA_PLAY_PAUSE,
    VK_VOLUME_MUTE,
    OSController,
    classify_app_category,
    is_study_video_title,
)
from flow_sentinel.server import create_app
from flow_sentinel.store import FlowStore
from flow_sentinel.vlm_client import (
    DEFAULT_FAST_MODEL,
    DEFAULT_MAP_BASE_URL,
    DEFAULT_VISION_MODEL,
    FlowVLMClient,
    VLMConfig,
    apply_dual_modal_arbiter,
    compose_persona_voice,
    parse_voxcpm_sse_stream,
    synthesize_offline_chime_wav,
)


def _make_frame_rgb(seed_val: int = 30, *, block_offset: int = 0) -> np.ndarray:
    arr = np.full((240, 320, 3), seed_val, dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    dr = ImageDraw.Draw(img)
    x0 = 60 + block_offset
    dr.rectangle([x0, 50, x0 + 120, 170], fill=(220, 224, 232), outline=(40, 50, 70), width=3)
    dr.line([x0 + 10, 80, x0 + 110, 80], fill=(20, 24, 32), width=3)
    dr.line([x0 + 10, 110, x0 + 110, 110], fill=(20, 24, 32), width=3)
    return np.asarray(img, dtype=np.uint8)


def _rgb_to_jpeg(arr: np.ndarray, quality: int = 86) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _rgb_to_b64(arr: np.ndarray) -> str:
    return base64.b64encode(_rgb_to_jpeg(arr)).decode("ascii")


def _make_fake_screen_jpeg() -> bytes:
    img = Image.new("RGB", (800, 480), (20, 26, 36))
    dr = ImageDraw.Draw(img)
    dr.rectangle([40, 40, 760, 440], fill=(245, 245, 242), outline=(80, 90, 110), width=2)
    dr.text((70, 80), "Faraday Effect & Verdet Constant V = theta / (B * L)", fill=(20, 25, 35))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


# ------------------------------------------------------------------ 1~3. Windows OS 上下文与动作控制
def test_os_category_classification_and_study_video() -> None:
    assert classify_app_category("server.py - flow_sentinel - Visual Studio Code", "Code.exe") == "coding"
    assert classify_app_category("实验报告.docx - Word", "WINWORD.EXE") == "study"
    assert classify_app_category("【高数强化】拉普拉斯变换网课 - 哔哩哔哩", "msedge.exe") == "video"
    assert is_study_video_title("【高数强化】拉普拉斯变换网课 - 哔哩哔哩") is True
    assert is_study_video_title("搞笑猫咪合集 - 哔哩哔哩") is False
    assert classify_app_category("arXiv:2601.12345 PDF", "msedge.exe") == "study"
    assert classify_app_category("微信", "WeChat.exe") == "chat"
    assert classify_app_category("新标签页 - Microsoft Edge", "msedge.exe") == "browser"
    assert classify_app_category("任务管理器", "Taskmgr.exe") == "other"


def test_os_controller_media_toggle_dry_run_and_debounce() -> None:
    tapped: List[int] = []
    now = {"t": 100.0}
    ctrl = OSController(
        media_cooldown_s=4.0,
        key_tap_fn=lambda vk: (tapped.append(vk) or True),
        clock_fn=lambda: now["t"],
    )

    # 1) dry_run=True 绝不触碰底层键盘事件（保护宿主）
    r_dry = ctrl.trigger_media_mute_pause(dry_run=True)
    assert r_dry["ok"] is True
    assert r_dry["dry_run"] is True
    assert r_dry["debounced"] is False
    assert r_dry["is_muted"] is True
    assert tapped == []

    # 2) 4s 冷却期内连击必须防抖拦截
    now["t"] = 101.5
    r_deb = ctrl.trigger_media_mute_pause(dry_run=False)
    assert r_deb["debounced"] is True
    assert r_deb["cooldown_remaining_s"] > 0
    assert tapped == []

    # 3) 冷却过后非 dry_run 发送暂停+静音双键
    now["t"] = 105.0
    r_real = ctrl.trigger_media_mute_pause(dry_run=False)
    assert r_real["debounced"] is False
    assert r_real["is_muted"] is False
    assert tapped == [VK_MEDIA_PLAY_PAUSE, VK_VOLUME_MUTE]


def test_os_controller_custom_context_and_real_probe() -> None:
    ctrl = OSController(
        context_fn=lambda: {
            "window_title": "main.py - Visual Studio Code",
            "process_name": "Code.exe",
            "idle_seconds": 4.2,
        }
    )
    ctx = ctrl.get_os_context()
    assert ctx["ok"] is True
    assert ctx["app_category"] == "coding"
    assert ctx["idle_seconds"] == 4.2
    assert "timestamp" in ctx

    # 真实只读探测也必须返回合规结构（不抛错、不弹窗）
    live_ctx = OSController().get_os_context()
    assert live_ctx["ok"] is True
    assert live_ctx["app_category"] in ("coding", "study", "browser", "video", "chat", "other")
    assert live_ctx["idle_seconds"] >= 0.0


# ------------------------------------------------------------------ 4~6. 端云省 Token 门控 & 双模态交叉仲裁
def test_local_cloud_gate_saves_over_90_percent_tokens() -> None:
    gate = LocalCloudGate(heartbeat_vlm_interval_s=60.0)
    steady_frame = _make_frame_rgb(32, block_offset=0)
    jumped_frame = _make_frame_rgb(120, block_offset=110)
    active_os = {"window_title": "app.py - VS Code", "process_name": "Code.exe", "app_category": "coding", "idle_seconds": 1.0}

    # 第 1 帧冷启动调 1 次 VLM，随后 24 帧稳态全部 LOCAL_PASS -> 省 Token 率 > 95%
    first = gate.evaluate(steady_frame, active_os, now_ts=100.0)
    assert first["should_call_vlm"] is True
    assert first["decision"] == "CLOUD_VLM"

    for i in range(1, 25):
        out = gate.evaluate(steady_frame, active_os, now_ts=100.0 + i * 0.5)
        assert out["should_call_vlm"] is False
        assert out["decision"] == "LOCAL_PASS"

    stats = gate.get_stats()
    assert stats["vlm_calls"] == 1
    assert stats["token_saved_pct"] >= 90.0

    # 画面大幅跳变（抬手/离座）且超过 min_vlm_interval_s -> 放行 VLM
    jump_out = gate.evaluate(jumped_frame, active_os, now_ts=116.0)
    assert jump_out["should_call_vlm"] is True
    assert jump_out["reason"] == "visual-motion-or-posture-jump"

    # 键鼠长时间空闲进入异常检查 -> 放行 VLM
    idle_os = dict(active_os, idle_seconds=14.0)
    idle_out = gate.evaluate(jumped_frame, idle_os, now_ts=124.0)
    assert idle_out["should_call_vlm"] is True
    assert idle_out["reason"] == "os-idle-anomaly-check"


def test_dual_modal_arbiter_never_false_alarms_bilibili_study() -> None:
    bili_study_os = {
        "window_title": "【高数强化】微积分网课第3讲 - 哔哩哔哩",
        "process_name": "msedge.exe",
        "app_category": "video",
        "idle_seconds": 25.0,
    }
    # 即使视觉误报 PHONE_ALERT 但 holding_phone=False 且拿笔 -> 护栏放行为 PAPER_STUDY
    st, conf, ev = apply_dual_modal_arbiter(
        raw_state="PHONE_ALERT",
        confidence=0.72,
        evidence_zh="",
        holding_phone=False,
        holding_pen_or_paper=True,
        os_context=bili_study_os,
    )
    assert st == "PAPER_STUDY"
    assert conf >= 0.85
    assert "不打扰" in ev or "学习" in ev

    # 不拿笔但未拿手机，也降级放行为 FOCUSING 绝不误杀
    st2, _, _ = apply_dual_modal_arbiter(
        raw_state="PHONE_ALERT",
        confidence=0.70,
        evidence_zh="",
        holding_phone=False,
        holding_pen_or_paper=False,
        os_context=bili_study_os,
    )
    assert st2 == "FOCUSING"


def test_dual_modal_arbiter_catches_phone_on_vscode_idle() -> None:
    vscode_os = {
        "window_title": "engine.py - flow_sentinel - Visual Studio Code",
        "process_name": "Code.exe",
        "app_category": "coding",
        "idle_seconds": 20.0,
    }
    st, conf, ev = apply_dual_modal_arbiter(
        raw_state="FOCUSING",
        confidence=0.80,
        evidence_zh="",
        holding_phone=True,
        holding_pen_or_paper=False,
        os_context=vscode_os,
    )
    assert st == "PHONE_ALERT"
    assert conf >= 0.84
    assert "手机" in ev

    # 三人设话术均须结合窗口名且各具特色
    v_sharp = compose_persona_voice("PHONE_ALERT", "sharp", window_title=vscode_os["window_title"])
    v_gentle = compose_persona_voice("PHONE_ALERT", "gentle", window_title=vscode_os["window_title"])
    v_mentor = compose_persona_voice("PHONE_ALERT", "mentor", window_title=vscode_os["window_title"])
    assert "engine.py" in v_sharp and "别刷手机" in v_sharp
    assert "engine.py" in v_gentle and v_gentle != v_sharp
    assert "engine.py" in v_mentor and v_mentor != v_gentle


# ------------------------------------------------------------------ 7~10. VLM 配置、双级仲裁、书签与 VoxCPM2
def test_vlm_config_zero_secret_leak_and_isolated_env() -> None:
    cfg_empty = VLMConfig.from_env({})
    assert cfg_empty.is_live is False
    assert cfg_empty.is_live_tts is False

    secret = "unit-test-only-flow-sentinel-key-777"
    cfg_live = VLMConfig.from_env({"MODELBEST_API_KEY": secret})
    assert cfg_live.is_live is True
    assert cfg_live.base_url == DEFAULT_MAP_BASE_URL
    assert secret not in repr(cfg_live)
    assert secret not in str(cfg_live)
    assert secret not in json.dumps(cfg_live.public_dict())
    assert cfg_live.public_dict()["has_api_key"] is True


def test_vlm_two_stage_1b_to_35b_secondary_arbitration() -> None:
    called_models: List[str] = []

    def fake_transport(url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
        called_models.append(payload["model"])
        if payload["model"] == DEFAULT_FAST_MODEL:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "state": "PHONE_ALERT",
                                    "confidence": 0.81,
                                    "holding_phone": True,
                                    "holding_pen_or_paper": False,
                                    "evidence_zh": "1B 疑似看到低头刷手机",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "state": "PHONE_ALERT",
                                "confidence": 0.94,
                                "holding_phone": True,
                                "holding_pen_or_paper": False,
                                "evidence_zh": "35B 复核确认双手持手机分心",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }

    cfg = VLMConfig.from_env({"MODELBEST_API_KEY": "unit-test-2stage"})
    vlm = FlowVLMClient(config=cfg, transport=fake_transport)
    res = vlm.analyze_focus_frame(
        _rgb_to_jpeg(_make_frame_rgb()),
        {"window_title": "main.py - VS Code", "process_name": "Code.exe", "app_category": "coding", "idle_seconds": 18.0},
        persona="sharp",
        use_deep_model=False,
    )
    assert called_models == [DEFAULT_FAST_MODEL, DEFAULT_VISION_MODEL]
    assert res["state"] == "PHONE_ALERT"
    assert res["model"] == DEFAULT_VISION_MODEL
    assert "35B" in res["evidence_zh"]


def test_vlm_screen_bookmark_live_contract_and_1b_fallback() -> None:
    attempts: List[str] = []

    def fallback_transport(url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
        attempts.append(payload["model"])
        if payload["model"] == DEFAULT_VISION_MODEL:
            raise RuntimeError("simulated 35B transient error")
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "title": "法拉第效应维尔德常数公式",
                                "summary": "记录偏振面旋转角与磁感应强度及光程的线性关系。",
                                "key_points": ["theta = V * B * L", "注意单位换算"],
                                "tags": ["物理实验", "法拉第效应"],
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }

    cfg = VLMConfig.from_env({"MODELBEST_API_KEY": "unit-test-bm-fallback"})
    vlm = FlowVLMClient(config=cfg, transport=fallback_transport)
    out = vlm.summarize_screen_bookmark(
        _make_fake_screen_jpeg(),
        {"window_title": "物理实验.pdf", "process_name": "msedge.exe", "app_category": "study"},
    )
    assert attempts == [DEFAULT_VISION_MODEL, DEFAULT_FAST_MODEL]
    assert out["engine"] == "live"
    assert out["model"] == DEFAULT_FAST_MODEL
    assert "维尔德常数" in out["title"]
    assert len(out["key_points"]) == 2


def test_voxcpm_sse_stream_parsing_and_hard_timeout() -> None:
    wav = synthesize_offline_chime_wav()
    mid = len(wav) // 2
    lines = [
        f'data: {json.dumps({"type": "speech.audio.delta", "audio": base64.b64encode(wav[:mid]).decode("ascii")})}\n'.encode("utf-8"),
        f'data: {json.dumps({"type": "speech.audio.delta", "audio": base64.b64encode(wav[mid:]).decode("ascii")})}\n'.encode("utf-8"),
        b'data: {"type": "speech.audio.done"}\n',
    ]
    merged, count = parse_voxcpm_sse_stream(lines)
    assert count == 2
    assert merged[:4] == b"RIFF"

    # 验证硬超时拦截
    def slow_tts(url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout_s: float):
        time.sleep(0.6)
        yield b'data: {"type": "speech.audio.done"}\n'

    cfg = VLMConfig.from_env({"MODELBEST_API_KEY": "unit-test-tts-to"})
    vlm = FlowVLMClient(config=cfg, tts_transport=slow_tts)
    raised = False
    try:
        vlm.synthesize_voice_wav("语音超时测试", timeout_s=0.5)
    except TimeoutError:
        raised = True
    assert raised is True


# ------------------------------------------------------------------ 11~13. SQLite WAL/FTS5、设置持久化与松果相机
def test_sqlite_wal_fts5_bookmarks_crud_and_chinese_search(tmp_path: Path) -> None:
    store = FlowStore(db_path=tmp_path / "flow.db", bookmarks_dir=tmp_path / "bookmarks")
    try:
        assert store.get_journal_mode() == "wal"
        bm1 = store.save_bookmark(
            title="拉普拉斯变换传递函数推导",
            summary="二阶 RLC 串联谐振电路频域分析",
            key_points=["H(s) = 1/(LCs^2+RCs+1)"],
            tags=["电路", "拉普拉斯"],
            window_title="电路原理.pdf",
            process_name="msedge.exe",
            app_category="study",
            image_bytes=_make_fake_screen_jpeg(),
        )
        bm2 = store.save_bookmark(
            title="FastAPI 异步路由并发设计",
            summary="后台线程池避免阻塞心跳接口",
            key_points=["ThreadPoolExecutor max_workers=1"],
            tags=["Python", "后端"],
            window_title="server.py - VS Code",
            process_name="Code.exe",
            app_category="coding",
            image_bytes=_make_fake_screen_jpeg(),
        )

        hits_zh = store.list_bookmarks(query="拉普拉斯")
        assert len(hits_zh) == 1 and hits_zh[0]["bookmark_id"] == bm1["bookmark_id"]

        hits_en = store.list_bookmarks(query="FastAPI")
        assert len(hits_en) == 1 and hits_en[0]["bookmark_id"] == bm2["bookmark_id"]

        img_file = store.get_bookmark_image_path(bm1["bookmark_id"])
        assert img_file is not None and img_file.is_file()

        assert store.delete_bookmark(bm1["bookmark_id"]) is True
        assert not img_file.exists()
        assert store.list_bookmarks(query="拉普拉斯") == []
    finally:
        store.close()


def test_store_settings_persistence_and_validation(tmp_path: Path) -> None:
    store = FlowStore(db_path=tmp_path / "s.db", bookmarks_dir=tmp_path / "bm")
    try:
        updated = store.update_settings(
            {
                "persona": "gentle",
                "phone_alert_s": 18,
                "away_freeze_s": 25,
                "ephemeral_frames": True,
                "auto_os_actions": False,
                "vlm_enabled": True,
            }
        )
        assert updated["persona"] == "gentle"
        assert updated["phone_alert_s"] == 18
        assert updated["auto_os_actions"] is False

        reloaded = store.get_settings()
        assert reloaded == updated

        bad_raised = False
        try:
            store.update_settings({"persona": "invalid_persona"})
        except ValueError:
            bad_raised = True
        assert bad_raised is True
    finally:
        store.close()


def test_board_camera_candidate_urls_and_mjpeg_sniff() -> None:
    urls = resolve_camera_candidate_urls(env={"PINEACAM_HOST": "192.0.2.10"})
    assert urls[0] == "http://192.0.2.10:8776"
    assert "http://10.136.161.1:8776" in urls
    assert len(urls) == 2

    jpg1 = _rgb_to_jpeg(_make_frame_rgb(40))
    jpg2 = _rgb_to_jpeg(_make_frame_rgb(90))
    mjpeg = (
        b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
        + jpg1
        + b"\r\n--frame\r\nContent-Type: image/jpeg\r\n\r\n"
        + jpg2
        + b"\r\n"
    )
    cam = BoardCameraClient(stream_fn=lambda: iter([mjpeg[:400], mjpeg[400:]]))
    consumed = b"".join(cam.open_mjpeg_stream())
    assert consumed == mjpeg
    assert cam.get_cached_frame() == jpg2


# ------------------------------------------------------------------ 14. /api/monitor/tick <150ms 非阻塞 + 帧阅后即焚
def test_monitor_tick_fast_nonblocking_under_150ms(tmp_path: Path) -> None:
    vlm_started = threading.Event()
    vlm_release = threading.Event()
    vlm_call_count = {"n": 0}

    def slow_transport(url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
        vlm_call_count["n"] += 1
        vlm_started.set()
        vlm_release.wait(timeout=2.0)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "state": "FOCUSING",
                                "confidence": 0.93,
                                "holding_phone": False,
                                "holding_pen_or_paper": False,
                                "evidence_zh": "后台异步研判专注编码中",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }

    jpg = _rgb_to_jpeg(_make_frame_rgb(48))
    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": True, "streaming": True, "fps": 15.0},
        watch_frame_fn=lambda: jpg,
    )
    os_ctrl = OSController(
        context_fn=lambda: {"window_title": "engine.py - VS Code", "process_name": "Code.exe", "idle_seconds": 1.2}
    )
    vlm = FlowVLMClient(config=VLMConfig.from_env({"MODELBEST_API_KEY": "unit-test-async-tick"}), transport=slow_transport)

    app = create_app(
        data_dir=tmp_path / "async_tick",
        vlm_client=vlm,
        board_camera=cam,
        os_controller=os_ctrl,
    )
    with TestClient(app) as client:
        t0 = time.perf_counter()
        r1 = client.get("/api/monitor/tick?auto_act=1&vlm_enabled=1&persona=sharp")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert r1.status_code == 200
        assert elapsed_ms < 150.0, f"/api/monitor/tick took {elapsed_ms:.1f}ms, expected <150ms"
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["online"] is True
        assert b1["vlm_pending"] is True

        # 确保后台任务启动且二次 tick 不会重复开新线程、且仍 <150ms
        assert vlm_started.wait(timeout=1.0)
        r2 = client.get("/api/monitor/tick?auto_act=1&vlm_enabled=1")
        assert r2.status_code == 200
        assert vlm_call_count["n"] == 1

        # 放行后台 VLM 并等待状态落地
        vlm_release.set()
        for _ in range(30):
            r3 = client.get("/api/monitor/tick?auto_act=1&vlm_enabled=1")
            if not r3.json()["vlm_pending"] and r3.json()["state"] == "FOCUSING":
                break
            time.sleep(0.03)
        assert r3.json()["state"] == "FOCUSING"
        # 阅后即焚验证：实时巡检绝不在 data_dir 下落盘任意巡检 jpg/png
        assert list((tmp_path / "async_tick").rglob("*.jpg")) == []
        assert list((tmp_path / "async_tick").rglob("*.png")) == []


# ------------------------------------------------------------------ 15~22. FastAPI 全契约路由与安全门禁
def _build_offline_test_app(tmp_path: Path) -> Tuple[Any, List[int]]:
    tapped: List[int] = []

    def _raise_offline(*a: Any, **kw: Any) -> Any:
        raise BoardCameraOfflineError("offline")

    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": False, "streaming": False, "cam_open": False, "fps": 0.0},
        stream_fn=_raise_offline,
        snapshot_fn=_raise_offline,
        watch_frame_fn=lambda: None,
    )
    os_ctrl = OSController(
        context_fn=lambda: {
            "window_title": "flow_sentinel/server.py - Visual Studio Code",
            "process_name": "Code.exe",
            "idle_seconds": 2.5,
        },
        screen_capture_fn=_make_fake_screen_jpeg,
        key_tap_fn=lambda vk: (tapped.append(vk) or True),
    )
    app = create_app(
        data_dir=tmp_path / "api_e2e",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
    )
    return app, tapped


def test_api_health_os_context_and_camera_offline_503(tmp_path: Path) -> None:
    app, _ = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["ok"] is True
        assert h["service"] == "flow_sentinel"
        assert h["product"] == "FlowSentinel"
        assert h["mode"] == "MOCK"
        assert h["sqlite_journal_mode"] == "wal"
        assert h["fts5_enabled"] is True
        assert h["camera_online"] is False
        assert set(h["counts"].keys()) == {"events", "bookmarks", "breakpoints"}

        os_c = client.get("/api/os/context").json()
        assert os_c["ok"] is True and os_c["app_category"] == "coding"

        st = client.get("/api/camera/status").json()
        assert st["ok"] is True and st["online"] is False
        assert client.get("/api/camera/stream").status_code == 503
        assert client.post("/api/monitor/analyze_now", json={"capture_from_board": True}).status_code == 503
        assert client.post("/api/camera/release").status_code == 200


def test_api_analyze_now_with_uploaded_image(tmp_path: Path) -> None:
    app, _ = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        r = client.post(
            "/api/monitor/analyze_now",
            json={"image_base64": _rgb_to_b64(_make_frame_rgb()), "persona": "mentor", "auto_act": False},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["state"] == "FOCUSING"
        assert body["os_context"]["app_category"] == "coding"
        assert body["latency_ms"] >= 0.0


def test_api_bookmark_screen_image_fts_and_delete(tmp_path: Path) -> None:
    app, _ = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        b64_screen = base64.b64encode(_make_fake_screen_jpeg()).decode("ascii")
        r = client.post(
            "/api/actions/bookmark_screen",
            json={"screen_base64": b64_screen, "note_hint": "维尔德常数与法拉第偏振公式"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        bm = body["bookmark"]
        bid = bm["bookmark_id"]
        assert "维尔德常数" in bm["title"]
        assert bm["image_url"] == f"/api/bookmarks/{bid}/image"

        # FTS5 全文搜索
        r_search = client.get("/api/bookmarks", params={"q": "维尔德常数"})
        assert r_search.status_code == 200
        assert r_search.json()["total"] == 1

        # 读取原屏 JPEG 图
        r_img = client.get(bm["image_url"])
        assert r_img.status_code == 200
        assert r_img.headers["content-type"].startswith("image/jpeg")
        assert r_img.content[:2] == b"\xff\xd8"

        # 删除书签 + 二次删除 404 + 原图不可再读
        r_del = client.delete(f"/api/bookmarks/{bid}")
        assert r_del.status_code == 200 and r_del.json()["deleted"] is True
        assert client.delete(f"/api/bookmarks/{bid}").status_code == 404
        assert client.get(bm["image_url"]).status_code == 404


def test_api_media_toggle_dry_run_endpoint(tmp_path: Path) -> None:
    app, tapped = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        r1 = client.post("/api/actions/media_toggle", json={"dry_run": True})
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True and b1["action"] == "mute_pause" and b1["dry_run"] is True
        assert b1["is_muted"] is True
        assert tapped == []


def test_api_away_freeze_and_return_resume_lifecycle(tmp_path: Path) -> None:
    app, tapped = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        r_away = client.post(
            "/api/actions/away_freeze",
            json={"dry_run": True, "window_title": "毕业论文终稿.docx", "process_name": "WINWORD.EXE"},
        )
        assert r_away.status_code == 200
        ba = r_away.json()
        assert ba["ok"] is True
        assert ba["privacy_shield_active"] is True
        assert "毕业论文终稿" in ba["breakpoint"]["summary"]
        assert tapped == []

        dash = client.get("/api/dashboard").json()
        assert dash["privacy_shield_active"] is True
        assert dash["active_breakpoint"]["breakpoint_id"] == ba["breakpoint"]["breakpoint_id"]

        r_back = client.post("/api/actions/return_resume", json={})
        assert r_back.status_code == 200
        bb = r_back.json()
        assert bb["ok"] is True
        assert bb["privacy_shield_active"] is False
        assert bb["breakpoint"]["breakpoint_id"] == ba["breakpoint"]["breakpoint_id"]
        assert "欢迎" in bb["voice_prompt"]


def test_api_simulate_all_five_scenarios(tmp_path: Path) -> None:
    app, tapped = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        # 1. B 站网课不误杀
        r1 = client.post("/api/actions/simulate_scenario", json={"scenario": "study_bilibili", "dry_run": True})
        assert r1.status_code == 200 and r1.json()["state"] == "PAPER_STUDY" and r1.json()["intervention_level"] == 0

        # 2. VS Code 抓包刷手机
        r2 = client.post("/api/actions/simulate_scenario", json={"scenario": "phone_caught", "dry_run": True})
        assert r2.status_code == 200 and r2.json()["state"] == "PHONE_ALERT" and r2.json()["intervention_level"] >= 2

        # 3. 竖大拇指瞬存原屏书签
        r3 = client.post("/api/actions/simulate_scenario", json={"scenario": "thumb_bookmark", "dry_run": True})
        assert r3.status_code == 200 and r3.json()["state"] == "GESTURE_THUMB" and r3.json()["bookmark"] is not None

        # 4. 张掌一键静音暂停（dry_run=True 不静音宿主）
        r4 = client.post("/api/actions/simulate_scenario", json={"scenario": "palm_mute", "dry_run": True})
        assert r4.status_code == 200 and r4.json()["state"] == "GESTURE_PALM" and tapped == []

        # 5. 离座护屏记断点 + 回座解除
        r5 = client.post("/api/actions/simulate_scenario", json={"scenario": "away_and_return", "dry_run": True})
        assert r5.status_code == 200 and r5.json()["privacy_shield_active"] is True and r5.json()["breakpoint"] is not None
        r_res = client.post("/api/actions/return_resume", json={})
        assert r_res.status_code == 200 and r_res.json()["privacy_shield_active"] is False

        # 非法 scenario -> 400
        assert client.post("/api/actions/simulate_scenario", json={"scenario": "unknown_scene"}).status_code == 400


def test_api_dashboard_events_settings_and_voice_speak(tmp_path: Path) -> None:
    app, _ = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        client.post("/api/actions/simulate_scenario", json={"scenario": "phone_caught", "dry_run": True})
        client.post("/api/actions/simulate_scenario", json={"scenario": "thumb_bookmark", "dry_run": True})

        dash = client.get("/api/dashboard").json()
        assert dash["ok"] is True
        assert dash["summary"]["phone_alerts"] >= 1
        assert dash["summary"]["bookmarks_count"] >= 1
        assert dash["summary"]["gesture_triggers"] >= 1
        assert len(dash["recent_events"]) >= 2

        evs = client.get("/api/events?limit=10").json()
        assert evs["ok"] is True and evs["total"] >= 2

        s_post = client.post("/api/settings", json={"persona": "mentor", "phone_alert_s": 20}).json()
        assert s_post["ok"] is True and s_post["settings"]["persona"] == "mentor"
        assert client.get("/api/settings").json()["settings"]["phone_alert_s"] == 20
        assert client.post("/api/settings", json={"persona": "bad"}).status_code == 400

        v = client.post("/api/voice/speak", json={"text": "测试心流语音播报"}).json()
        assert v["ok"] is True and v["audio_url"].startswith("/api/audio/")
        wav = client.get(v["audio_url"])
        assert wav.status_code == 200 and wav.content[:4] == b"RIFF"


def test_security_path_traversal_blocked(tmp_path: Path) -> None:
    app, _ = _build_offline_test_app(tmp_path)
    with TestClient(app) as client:
        for bad in ("..%2Fsecret.wav", "../flow_sentinel.db", "sub/a.wav", "evil.py"):
            assert client.get(f"/api/audio/{bad}").status_code in (400, 404)
        for bad_bm in ("..%2Fdb", "a/b", "x"):
            assert client.get(f"/api/bookmarks/{bad_bm}/image").status_code in (400, 404)
            assert client.delete(f"/api/bookmarks/{bad_bm}").status_code in (400, 404)
        assert client.get("/pyproject.toml").status_code in (400, 404)


def test_security_zero_hardcoded_secrets_and_zero_lockworkstation() -> None:
    pkg_dir = Path(__file__).resolve().parent.parent / "flow_sentinel"
    secret_re = re.compile(r"\b(?:sk-[A-Za-z0-9]{20,}|mb_[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,})\b")
    for py_file in pkg_dir.glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert not secret_re.search(src), f"Hardcoded secret detected in {py_file.name}"
        assert "LockWorkStation" not in src, f"Forbidden LockWorkStation detected in {py_file.name}"


def test_static_web_mount_no_store_when_present(tmp_path: Path, monkeypatch: Any) -> None:
    import flow_sentinel.server as srv_mod

    fake_web = tmp_path / "fake_web"
    fake_web.mkdir()
    (fake_web / "index.html").write_text("<!doctype html><title>FlowSentinel</title>", encoding="utf-8")
    (fake_web / "app.js").write_text("console.log('ok');", encoding="utf-8")
    monkeypatch.setattr(srv_mod, "WEB_DIR", fake_web)

    app = create_app(data_dir=tmp_path / "web_data", vlm_config=VLMConfig(force_mock=True))
    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "no-store" in r_idx.headers.get("cache-control", "")
        r_js = client.get("/app.js")
        assert r_js.status_code == 200
        assert "no-store" in r_js.headers.get("cache-control", "")
