# -*- coding: utf-8 -*-
"""松果心流副驾 FlowSentinel · 戴镜松果小瑞桌宠与管控接口专项单测（10 条独立门禁，0 弹窗、0 静音宿主）。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from flow_sentinel.board_camera import BoardCameraClient, BoardCameraOfflineError
from flow_sentinel.engine import FlowSentinelEngine
from flow_sentinel.mascot_overlay import (
    ACTIVE_FPS,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    IDLE_FPS,
    MASCOT_MUTEX_NAME,
    VALID_VISUAL_STATES,
    compute_anchor_position,
    compute_flow_orb_visual_spec,
    compute_relative_offsets,
    compute_target_fps,
    format_bubble_lines,
    load_mascot_config,
    main as mascot_cli_main,
    map_engine_to_visual_state,
    render_mascot_sheet,
    save_mascot_config,
    select_target_screen_info,
    should_mascot_speak_event,
)
from flow_sentinel.os_context import OSController
from flow_sentinel.server import create_app
from flow_sentinel.vlm_client import VLMConfig


class _FakeMascotProc:
    def __init__(self, pid: int = 42424) -> None:
        self.pid = pid
        self._alive = True
        self.terminated = False

    def poll(self):
        return None if self._alive else 0

    def terminate(self) -> None:
        self.terminated = True
        self._alive = False

    def wait(self, timeout: float = 1.0) -> int:
        self._alive = False
        return 0

    def kill(self) -> None:
        self._alive = False


def _build_isolated_app(
    tmp_path: Path,
    *,
    mascot_launcher=None,
    mascot_stopper=None,
):
    def _raise_offline(*_a: Any, **_kw: Any) -> Any:
        raise BoardCameraOfflineError("offline")

    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": False, "streaming": False, "cam_open": False, "fps": 0.0},
        stream_fn=_raise_offline,
        snapshot_fn=_raise_offline,
        watch_frame_fn=lambda: None,
    )
    os_ctrl = OSController(
        context_fn=lambda: {
            "window_title": "mascot_overlay.py - Visual Studio Code",
            "process_name": "Code.exe",
            "idle_seconds": 1.5,
        },
        key_tap_fn=lambda _vk: True,
    )
    return create_app(
        data_dir=tmp_path / "mascot_e2e",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        server_port=8795,
        mascot_mutex_probe=lambda: False,
        mascot_launcher=mascot_launcher,
        mascot_stopper=mascot_stopper,
    )


# ------------------------------------------------------------------ 1. 独立互斥锁隔离
def test_mascot_independent_mutex_name_isolated_from_legacy_xiaorui() -> None:
    assert MASCOT_MUTEX_NAME == r"Local\FlowSentinel_XiaoRui_Eye_Mascot"
    assert MASCOT_MUTEX_NAME != r"Local\AGY_XiaoRui_Mascot_Overlay"


# ------------------------------------------------------------------ 2. 8 态视觉映射、眼型与帧率规格
def test_mascot_eight_visual_states_mapping_and_specs() -> None:
    assert len(VALID_VISUAL_STATES) == 8
    assert map_engine_to_visual_state("FOCUSING") == "focusing"
    assert map_engine_to_visual_state("PAPER_STUDY") == "focusing"
    assert map_engine_to_visual_state("PHONE_ALERT") == "phone_alert"
    # 抓包刷手机期间即使在播报吐槽，也应保持 phone_alert 压眉严肃盯梢态
    assert map_engine_to_visual_state("PHONE_ALERT", speaking=True) == "phone_alert"
    assert map_engine_to_visual_state("GESTURE_THUMB") == "thumb_bookmark"
    assert map_engine_to_visual_state("GESTURE_PALM") == "palm_mute"
    assert map_engine_to_visual_state("AWAY") == "away_shield"
    assert map_engine_to_visual_state("FOCUSING", privacy_shield_active=True) == "away_shield"
    assert map_engine_to_visual_state("FOCUSING", speaking=True) == "speaking"
    assert map_engine_to_visual_state("DROWSY") == "drowsy"
    assert map_engine_to_visual_state("IDLE") == "idle"
    assert map_engine_to_visual_state("IDLE", demo_state="thumb_bookmark") == "thumb_bookmark"

    seen_eye_modes = set()
    for vs in VALID_VISUAL_STATES:
        spec = compute_flow_orb_visual_spec(vs)
        assert spec["visual_state"] == vs
        assert 60.0 <= float(spec["diameter"]) <= 112.0
        assert 0.4 <= float(spec["alpha"]) <= 1.0
        assert len(spec["blush_color"]) == 3
        assert float(spec["blush_alpha"]) > 0.3
        assert bool(spec["mouth_mode"])
        assert len(spec["bubble_border"]) == 3
        assert "goggle_accent" not in spec
        seen_eye_modes.add(spec["eye_mode"])
    assert len(seen_eye_modes) == 8
    assert compute_flow_orb_visual_spec("palm_mute")["eye_mode"] == "wink"
    assert compute_flow_orb_visual_spec("thumb_bookmark")["mouth_mode"] == "cat_happy"
    assert compute_flow_orb_visual_spec("drowsy")["show_sleep_bubble"] is True

    # 省电帧率切换校验
    assert compute_target_fps("idle", animating_transition=False) == IDLE_FPS == 14
    assert compute_target_fps("idle", animating_transition=True) == ACTIVE_FPS
    assert compute_target_fps("phone_alert") == ACTIVE_FPS


# ------------------------------------------------------------------ 3. 头顶气泡换行与截断
def test_mascot_bubble_wrapping_and_truncation() -> None:
    assert format_bubble_lines("") == []
    assert format_bubble_lines("   \n  ") == []

    short = format_bubble_lines("已静音暂停")
    assert short == ["已静音暂停"]

    mixed = format_bubble_lines("别刷手机了！server.py 还等着你写完呢")
    assert 1 <= len(mixed) <= 2
    assert "server.py" in "".join(mixed)

    very_long = "检测到你已经连续低头刷手机超过二十五秒啦，桌面上正在编写的毕业论文与实验报告都在等你立刻回到专注状态继续冲刺！"
    wrapped = format_bubble_lines(very_long)
    assert len(wrapped) == 2
    assert wrapped[-1].endswith("…")
    assert len("".join(wrapped)) <= 26


# ------------------------------------------------------------------ 4. 主屏右下角锚定与拖拽偏移持久化
def test_mascot_primary_screen_anchor_and_offset_persistence(tmp_path: Path) -> None:
    screens = [
        {"name": "DISPLAY5", "device": r"\\.\DISPLAY5", "is_primary": False, "avail_x": 1920, "avail_y": 0, "avail_w": 1280, "avail_h": 752},
        {"name": "DISPLAY1", "device": r"\\.\DISPLAY1", "is_primary": True, "avail_x": 0, "avail_y": 0, "avail_w": 1920, "avail_h": 1040},
    ]

    # 默认必须锚定主屏，绝不落到副屏
    chosen_default = select_target_screen_info(screens)
    assert chosen_default is not None and chosen_default["is_primary"] is True
    assert chosen_default["name"] == "DISPLAY1"

    # 若用户手动拖到副屏并持久化，则恢复到副屏；副屏拔掉后优雅回落主屏
    chosen_saved = select_target_screen_info(screens, preferred_screen_name="DISPLAY5")
    assert chosen_saved is not None and chosen_saved["name"] == "DISPLAY5"
    chosen_fallback = select_target_screen_info([screens[1]], preferred_screen_name="DISPLAY5")
    assert chosen_fallback is not None and chosen_fallback["name"] == "DISPLAY1"

    # 右下角锚定 + 越界夹紧 + 相对偏移往返
    avail = (0, 0, 1920, 1040)
    x, y = compute_anchor_position(avail, CANVAS_WIDTH, CANVAS_HEIGHT, offset_from_right=20, offset_from_bottom=16)
    assert x == 1920 - CANVAS_WIDTH - 20
    assert y == 1040 - CANVAS_HEIGHT - 16
    off_r, off_b = compute_relative_offsets(avail, x, y, CANVAS_WIDTH, CANVAS_HEIGHT)
    assert (off_r, off_b) == (20, 16)

    cx, cy = compute_anchor_position(avail, CANVAS_WIDTH, CANVAS_HEIGHT, offset_from_right=9999, offset_from_bottom=-500)
    assert cx == 0 and cy == 1040 - CANVAS_HEIGHT

    # 配置持久化读写
    cfg_path = tmp_path / "runtime_data" / "mascot_config.json"
    save_mascot_config(
        {"offset_from_right": 48, "offset_from_bottom": 36, "screen_name": "DISPLAY1", "local_muted": True},
        cfg_path,
    )
    reloaded = load_mascot_config(cfg_path)
    assert reloaded["offset_from_right"] == 48
    assert reloaded["offset_from_bottom"] == 36
    assert reloaded["screen_name"] == "DISPLAY1"
    assert reloaded["local_muted"] is True


# ------------------------------------------------------------------ 5. 浏览器/桌宠防双声道重音仲裁 & 分槽不互相抢消费
def test_audio_arbitration_zero_echo_between_web_and_mascot(tmp_path: Path) -> None:
    cam = BoardCameraClient(watch_frame_fn=lambda: None)
    os_ctrl = OSController(
        context_fn=lambda: {"window_title": "server.py - VS Code", "process_name": "Code.exe", "idle_seconds": 1.0},
        key_tap_fn=lambda _vk: True,
    )
    engine = FlowSentinelEngine(
        data_dir=tmp_path / "arb",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        mascot_mutex_probe=lambda: False,
    )
    try:
        # 1) 无浏览器在线时，桌宠直接接管播音
        t_standalone = engine.monitor_tick(client="mascot", now_ts=100.0)
        assert t_standalone["mascot_should_speak"] is True

        # 2) 浏览器活跃心跳后 <=3.5s 内，桌宠严格静音让位（0 双声道重音）
        t_web = engine.monitor_tick(client="web", now_ts=101.0)
        assert t_web["mascot_should_speak"] is False
        t_mascot_suppressed = engine.monitor_tick(client="mascot", now_ts=103.5)
        assert t_mascot_suppressed["mascot_should_speak"] is False

        # 3) 浏览器离线 >3.5s 后，桌宠自动无缝接管语音
        t_mascot_takeover = engine.monitor_tick(client="mascot", now_ts=105.0)
        assert t_mascot_takeover["mascot_should_speak"] is True

        # 4) Web 与 Mascot 各自独立消费通知队列，绝不互相抢走 voice_prompt
        engine._queue_client_notifications(voice_prompt="双通道不互抢测试")
        m_pop = engine.monitor_tick(client="mascot", now_ts=106.0)
        w_pop = engine.monitor_tick(client="web", now_ts=106.2)
        assert m_pop["voice_prompt"] == "双通道不互抢测试"
        assert m_pop["voice_seq"] >= 1
        assert w_pop["voice_prompt"] == "双通道不互抢测试"
        assert w_pop["voice_seq"] == m_pop["voice_seq"]
    finally:
        engine.close()

    # 纯函数去重防复读验证
    assert should_mascot_speak_event(
        mascot_should_speak=True,
        local_muted=False,
        voice_prompt="放下手机",
        voice_seq=3,
        last_spoken_seq=2,
        last_spoken_text="",
        last_spoken_ts=0.0,
        now_ts=10.0,
    ) is True
    assert should_mascot_speak_event(
        mascot_should_speak=False,
        local_muted=False,
        voice_prompt="放下手机",
        voice_seq=4,
        last_spoken_seq=2,
        last_spoken_text="",
        last_spoken_ts=0.0,
        now_ts=10.0,
    ) is False
    assert should_mascot_speak_event(
        mascot_should_speak=True,
        local_muted=True,
        voice_prompt="放下手机",
        voice_seq=4,
        last_spoken_seq=2,
        last_spoken_text="",
        last_spoken_ts=0.0,
        now_ts=10.0,
    ) is False
    assert should_mascot_speak_event(
        mascot_should_speak=True,
        local_muted=False,
        voice_prompt="放下手机",
        voice_seq=3,
        last_spoken_seq=3,
        last_spoken_text="放下手机",
        last_spoken_ts=9.0,
        now_ts=10.0,
    ) is False


# ------------------------------------------------------------------ 6. /api/mascot/status|launch(dry_run + idempotent)|stop
def test_api_mascot_status_launch_dry_run_idempotent_and_stop(tmp_path: Path) -> None:
    spawned: List[Dict[str, Any]] = []
    fake_proc = _FakeMascotProc(pid=42424)

    def _fake_launcher(cmd: List[str], kwargs: Dict[str, Any]):
        spawned.append({"cmd": cmd, "kwargs": kwargs})
        return fake_proc

    app = _build_isolated_app(tmp_path, mascot_launcher=_fake_launcher)
    with TestClient(app) as client:
        st0 = client.get("/api/mascot/status").json()
        assert st0["ok"] is True
        assert st0["running"] is False
        assert st0["pid"] is None
        assert st0["visual_state"] == "idle"
        assert st0["persona"] == "sharp"
        assert st0["server_url"] == "http://127.0.0.1:8795"

        # 1) dry_run=True 不真实拉起进程
        dry = client.post("/api/mascot/launch", json={"port": 8795, "dry_run": True}).json()
        assert dry["ok"] is True
        assert dry["dry_run"] is True
        assert dry["running"] is False
        assert "flow_sentinel.mascot_overlay" in dry["command"]
        assert "http://127.0.0.1:8795" in dry["command"]
        assert len(spawned) == 0

        # 2) 真实路径（mock launcher）首次拉起 + 二次幂等防重复
        r1 = client.post("/api/mascot/launch", json={"port": 8795, "dry_run": False}).json()
        assert r1["ok"] is True
        assert r1["running"] is True
        assert r1["already_running"] is False
        assert r1["pid"] == 42424
        assert len(spawned) == 1

        r2 = client.post("/api/mascot/launch", json={"port": 8795, "dry_run": False}).json()
        assert r2["ok"] is True
        assert r2["running"] is True
        assert r2["already_running"] is True
        assert r2["pid"] == 42424
        assert len(spawned) == 1  # 严禁重复拉起

        # 3) stop 优雅终止并返回 stopped_pid
        r_stop = client.post("/api/mascot/stop").json()
        assert r_stop["ok"] is True
        assert r_stop["running"] is False
        assert r_stop["stopped_pid"] == 42424
        assert fake_proc.terminated is True
        assert client.get("/api/mascot/status").json()["running"] is False


# ------------------------------------------------------------------ 7. /api/mascot/demo_expression 与 tick/dashboard 零延迟同步
def test_api_mascot_demo_expression_and_dashboard_tick_sync(tmp_path: Path) -> None:
    app = _build_isolated_app(tmp_path)
    with TestClient(app) as client:
        r_bad = client.post("/api/mascot/demo_expression", json={"visual_state": "nonexistent_mood"})
        assert r_bad.status_code == 400

        r_demo = client.post(
            "/api/mascot/demo_expression",
            json={"visual_state": "phone_alert", "bubble_text": "演示吐槽：放下手机写代码！", "duration_s": 5.0},
        )
        assert r_demo.status_code == 200
        body = r_demo.json()
        assert body["ok"] is True
        assert body["visual_state"] == "phone_alert"
        assert body["bubble_text"] == "演示吐槽：放下手机写代码！"

        # status / tick / dashboard 三处零延迟 100% 同步
        st = client.get("/api/mascot/status").json()
        tick = client.get("/api/monitor/tick?client=web").json()
        dash = client.get("/api/dashboard").json()
        for snap in (st, tick["mascot"], dash["mascot"]):
            assert snap["visual_state"] == "phone_alert"
            assert snap["bubble_text"] == "演示吐槽：放下手机写代码！"
            assert snap["label"] == "别玩手机"

        # 过期后自然恢复实时状态
        engine: FlowSentinelEngine = app.state.engine
        vis_after = engine.compute_mascot_visual(now_mono=time.monotonic() + 30.0)
        assert vis_after["visual_state"] == "idle"


# ------------------------------------------------------------------ 8. 5 套演示剧本驱动桌宠状态实时联动
def test_mascot_live_scenarios_sync_visual_states(tmp_path: Path) -> None:
    app = _build_isolated_app(tmp_path)
    with TestClient(app) as client:
        client.post("/api/actions/simulate_scenario", json={"scenario": "study_bilibili", "dry_run": True})
        assert client.get("/api/mascot/status").json()["visual_state"] == "focusing"

        client.post("/api/actions/simulate_scenario", json={"scenario": "phone_caught", "dry_run": True})
        st_phone = client.get("/api/mascot/status").json()
        assert st_phone["visual_state"] == "phone_alert"
        assert "server.py" in st_phone["bubble_text"]

        client.post("/api/actions/simulate_scenario", json={"scenario": "thumb_bookmark", "dry_run": True})
        st_thumb = client.get("/api/mascot/status").json()
        assert st_thumb["visual_state"] == "thumb_bookmark"
        assert "重点" in st_thumb["bubble_text"]

        client.post("/api/actions/simulate_scenario", json={"scenario": "palm_mute", "dry_run": True})
        st_palm = client.get("/api/mascot/status").json()
        assert st_palm["visual_state"] == "palm_mute"
        assert "静音" in st_palm["bubble_text"]

        client.post("/api/actions/simulate_scenario", json={"scenario": "away_and_return", "dry_run": True})
        st_away = client.get("/api/mascot/status").json()
        assert st_away["visual_state"] == "away_shield"
        assert "屏幕" in st_away["bubble_text"]

        client.post("/api/actions/return_resume", json={})
        st_back = client.get("/api/mascot/status").json()
        assert st_back["visual_state"] == "speaking"
        assert "欢迎" in st_back["bubble_text"]


# ------------------------------------------------------------------ 9. --render-sheet 无头矢量渲染高分辨率校验
def test_mascot_render_sheet_cli_produces_high_res_png(tmp_path: Path) -> None:
    out_file = tmp_path / "preview_sheet.png"
    rc = mascot_cli_main(["--render-sheet", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    assert out_file.stat().st_size > 20_000

    with Image.open(out_file) as img:
        w, h = img.size
        assert w >= 1100 and h >= 520
        arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
        # 确保画面包含丰富明亮矢量发光像素而非纯黑空图
        bright_ratio = float((arr.max(axis=2) > 150).mean())
        assert bright_ratio > 0.02

    # 直接函数调用同样产出非空图
    out_file2 = render_mascot_sheet(tmp_path / "preview_sheet_direct.png")
    assert out_file2.is_file() and out_file2.stat().st_size > 20_000


# ------------------------------------------------------------------ 10. 安全与跨模块零污染自检
def test_mascot_overlay_security_and_isolation_contract() -> None:
    src = (Path(__file__).resolve().parent.parent / "flow_sentinel" / "mascot_overlay.py").read_text(encoding="utf-8")
    assert "xiaorui_mascot_overlay" not in src
    assert "xiaorui_voice_daemon" not in src
    assert "_draw_optical_goggles" not in src
    assert "护目镜" not in src
    assert "Local\\FlowSentinel_XiaoRui_Eye_Mascot" in src
    assert "WS_EX_NOACTIVATE" in src
    assert "MA_NOACTIVATE" in src
