# -*- coding: utf-8 -*-
"""松果心流副驾 FlowSentinel V1.2 · 松果实体屏小瑞 + 脱机 App + PC Webcam 双视角协同专项单测（10 条独立门禁）。"""
from __future__ import annotations

import io
import json
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from board.make_icon import generate_icon
from board.pet_cam_daemon import CameraStreamManager, PetStateStore, create_pet_daemon_server
from board.pet_renderer import (
    VALID_PET_STATES,
    get_board_pet_spec,
    render_board_pet_frame,
    render_board_pet_sheet,
)
from flow_sentinel.board_camera import BoardCameraClient, BoardCameraOfflineError
from flow_sentinel.os_context import OSController
from flow_sentinel.pc_webcam import PCWebcamClient, compose_dual_view_jpeg
from flow_sentinel.server import create_app
from flow_sentinel.vlm_client import FlowVLMClient, VLMConfig


def _make_jpeg(rgb: tuple[int, int, int], size: tuple[int, int] = (320, 240)) -> bytes:
    img = Image.new("RGB", size, rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


# ------------------------------------------------------------------ 1. 双视角拼图融合（纯内存 0 落盘）
def test_dual_view_compose_and_vlm_fusion() -> None:
    pc_jpg = _make_jpeg((30, 80, 140), (640, 360))
    desk_jpg = _make_jpeg((40, 120, 80), (640, 360))
    stitched = compose_dual_view_jpeg(pc_jpg, desk_jpg, panel_w=400, panel_h=240)
    assert stitched.startswith(b"\xff\xd8") and stitched.endswith(b"\xff\xd9")

    with Image.open(io.BytesIO(stitched)) as im:
        assert im.size == (804, 274)  # 400*2 + 4 gap, 240 + 34 banner

    # Live transport 收到的是双视角拼图 + 双视角联合提示词
    captured_payloads: List[Dict[str, Any]] = []

    def fake_transport(_url: str, _hdr: Dict[str, str], payload: Dict[str, Any], _to: float) -> Dict[str, Any]:
        captured_payloads.append(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "state": "PHONE_ALERT",
                                "confidence": 0.96,
                                "holding_phone": True,
                                "holding_pen_or_paper": False,
                                "evidence_zh": "PC 前置确认低头视线离开屏幕 + 松果桌边确认手持手机，实锤摸鱼",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }

    vlm = FlowVLMClient(
        config=VLMConfig.from_env({"MODELBEST_API_KEY": "unit-test-dual-view-key"}),
        transport=fake_transport,
    )
    res = vlm.analyze_focus_frame(
        desk_jpg,
        {"window_title": "server.py - VS Code", "process_name": "Code.exe", "app_category": "coding", "idle_seconds": 18.0},
        use_deep_model=True,
        pc_front_bytes=pc_jpg,
    )
    assert res["dual_cam"] is True
    assert res["camera_source"] == "dual_cam"
    assert res["state"] == "PHONE_ALERT"
    assert "PC 前置" in res["evidence_zh"] and "松果" in res["evidence_zh"]
    prompt_txt = captured_payloads[0]["messages"][0]["content"][0]["text"]
    assert "PC前置·正脸视线" in prompt_txt and "松果CAM·桌面手部视角" in prompt_txt


# ------------------------------------------------------------------ 2. PC Webcam 零抢占 release() 硬保证 & 无设备优雅降级
def test_pc_webcam_strict_release_in_finally_and_no_device_fallback() -> None:
    release_calls = {"count": 0}

    class _FakeCap:
        def __init__(self, *, fail_read: bool = False) -> None:
            self._fail_read = fail_read

        def isOpened(self) -> bool:
            return True

        def set(self, _prop: int, _val: Any) -> bool:
            return True

        def read(self):
            if self._fail_read:
                raise RuntimeError("simulated camera read glitch")
            return True, np.full((240, 320, 3), 120, dtype=np.uint8)

        def release(self) -> None:
            release_calls["count"] += 1

    class _FakeCV2:
        CAP_DSHOW = 700
        CAP_PROP_FRAME_WIDTH = 3
        CAP_PROP_FRAME_HEIGHT = 4

        def __init__(self, fail_read: bool = False) -> None:
            self._fail_read = fail_read

        def VideoCapture(self, _idx: int, *_args: Any) -> _FakeCap:
            return _FakeCap(fail_read=self._fail_read)

    # 正常采帧后 100% 立即 release()
    cam_ok = PCWebcamClient(cv2_module=_FakeCV2(fail_read=False))
    jpg = cam_ok.capture_single_frame()
    assert jpg is not None and jpg.startswith(b"\xff\xd8")
    assert release_calls["count"] == 1

    # 即使读取中途抛异常，finally 中依然 100% 调用 release() 且返回 None 绝不崩溃
    cam_err = PCWebcamClient(cv2_module=_FakeCV2(fail_read=True))
    assert cam_err.capture_single_frame() is None
    assert release_calls["count"] == 2

    # 无 cv2 / 无设备时优雅降级
    cam_none = PCWebcamClient(probe_fn=lambda: False, capture_fn=lambda: None)
    assert cam_none.probe_available() is False
    assert cam_none.capture_single_frame() is None


# ------------------------------------------------------------------ 3. 松果离线时 PC Webcam 兜底护航
def test_pc_webcam_fallback_when_pineacam_offline(tmp_path: Path) -> None:
    def _raise_offline(*_a: Any, **_kw: Any) -> Any:
        raise BoardCameraOfflineError("offline")

    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": False, "streaming": False},
        snapshot_fn=_raise_offline,
        watch_frame_fn=lambda: None,
    )
    pc_jpg = _make_jpeg((60, 100, 150))
    pc_cam = PCWebcamClient(probe_fn=lambda: True, capture_fn=lambda: pc_jpg)
    os_ctrl = OSController(
        context_fn=lambda: {"window_title": "main.py - VS Code", "process_name": "Code.exe", "idle_seconds": 2.0}
    )

    app = create_app(
        data_dir=tmp_path / "pc_fallback",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        pc_webcam=pc_cam,
        mascot_mutex_probe=lambda: False,
    )
    with TestClient(app) as client:
        # 默认 pc_webcam_enabled=False -> 松果离线返回 503
        assert client.get("/api/settings").json()["settings"]["pc_webcam_enabled"] is False
        assert client.post("/api/monitor/analyze_now", json={"capture_from_board": True}).status_code == 503

        # 一键开启 pc_webcam_enabled=True -> 松果离线时自动由 PC 前置 Webcam 接管，返回 200！
        s_upd = client.post("/api/settings", json={"pc_webcam_enabled": True}).json()
        assert s_upd["ok"] is True and s_upd["settings"]["pc_webcam_enabled"] is True

        r = client.post("/api/monitor/analyze_now", json={"capture_from_board": True})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["camera_source"] == "pc_webcam"
        assert body["dual_cam"] is False
        assert "PC 前置 Webcam 兜底护航" in body["evidence_zh"]


# ------------------------------------------------------------------ 4. push_pet_state 节流、去重与离线静默降级
def test_board_camera_push_pet_state_throttle_dedup_and_offline_degrade() -> None:
    pushed: List[Dict[str, Any]] = []
    now = {"t": 100.0}

    cam = BoardCameraClient(
        pet_push_fn=lambda payload: (pushed.append(payload) or True),
        clock_fn=lambda: now["t"],
    )
    # 1) 首次推送成功
    assert cam.push_pet_state(visual_state="focusing", label="专注陪学", bubble_text="稳住") is True
    assert len(pushed) == 1

    # 2) 2.5s 内完全相同 payload 去重拦截
    now["t"] = 101.0
    assert cam.push_pet_state(visual_state="focusing", label="专注陪学", bubble_text="稳住") is True
    assert len(pushed) == 1

    # 3) 视觉态变化（phone_alert）无视节流立即直推！
    now["t"] = 101.1
    assert cam.push_pet_state(visual_state="phone_alert", label="抓包刷手机", bubble_text="别刷手机") is True
    assert len(pushed) == 2 and pushed[-1]["visual_state"] == "phone_alert"

    # 4) 离线静默降级返回 False 绝不抛错
    offline_cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": False},
        clock_fn=lambda: now["t"],
    )
    assert offline_cam.push_pet_state(visual_state="focusing") is False


# ------------------------------------------------------------------ 5. /api/health、/api/settings、/api/monitor/tick 新字段契约
def test_api_v12_health_settings_and_tick_dual_cam_contract(tmp_path: Path) -> None:
    pushed: List[Dict[str, Any]] = []
    desk_jpg = _make_jpeg((45, 90, 60))
    pc_jpg = _make_jpeg((90, 60, 120))

    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": True, "streaming": True, "fps": 12.0},
        watch_frame_fn=lambda: desk_jpg,
        snapshot_fn=lambda **_kw: (desk_jpg, {"width": 320, "height": 240}),
        pet_push_fn=lambda payload: (pushed.append(payload) or True),
        pet_status_fn=lambda: {"ok": True, "online": True, "screen_enabled": True, "visual_state": "focusing"},
    )
    pc_cam = PCWebcamClient(probe_fn=lambda: True, capture_fn=lambda: pc_jpg)
    os_ctrl = OSController(
        context_fn=lambda: {"window_title": "engine.py - VS Code", "process_name": "Code.exe", "idle_seconds": 1.0}
    )

    app = create_app(
        data_dir=tmp_path / "v12_contract",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        pc_webcam=pc_cam,
        mascot_mutex_probe=lambda: False,
    )
    with TestClient(app) as client:
        # 1) 默认设置校验
        s0 = client.get("/api/settings").json()["settings"]
        assert s0["pc_webcam_enabled"] is False
        assert s0["board_pet_screen_enabled"] is True

        # 2) /api/health 新字段
        h0 = client.get("/api/health").json()
        assert h0["board_pet_online"] is True
        assert h0["pc_webcam_available"] is True
        assert h0["dual_cam_active"] is False

        # 3) 开启双视角 + 关闭/开启板端屏联动
        s1 = client.post(
            "/api/settings",
            json={"pc_webcam_enabled": True, "board_pet_screen_enabled": True},
        ).json()["settings"]
        assert s1["pc_webcam_enabled"] is True
        assert s1["board_pet_screen_enabled"] is True

        h1 = client.get("/api/health").json()
        assert h1["dual_cam_active"] is True

        # 4) demo_expression 触发异步推屏 + /api/monitor/tick 返回 board_pet_synced & dual_cam_active
        client.post("/api/mascot/demo_expression", json={"visual_state": "thumb_bookmark", "bubble_text": "已存重点！"})
        time.sleep(0.15)
        tick = client.get("/api/monitor/tick?client=web").json()
        assert tick["dual_cam_active"] is True
        assert tick["board_pet_synced"] is True
        assert any(p["visual_state"] == "thumb_bookmark" for p in pushed)


# ------------------------------------------------------------------ 6. 板端小瑞无眼镜 8 态离线渲染自检 + 图标生成
def test_board_pet_eight_states_glasses_free_render_and_icon(tmp_path: Path) -> None:
    assert len(VALID_PET_STATES) == 8
    seen_eyes = set()
    for st in VALID_PET_STATES:
        spec = get_board_pet_spec(st)
        assert "goggle" not in json.dumps(spec, ensure_ascii=False).lower()
        seen_eyes.add(spec["eye_mode"])
        im = render_board_pet_frame(320, 240, visual_state=st, focus_seconds=95, phase=1.3)
        assert im.size == (320, 240) and im.mode == "RGB"
        arr = np.asarray(im, dtype=np.uint8)
        assert float((arr.max(axis=2) > 150).mean()) > 0.03
    assert len(seen_eyes) == 8
    assert get_board_pet_spec("palm_mute")["eye_mode"] == "wink"

    sheet_p = render_board_pet_sheet(tmp_path / "board_sheet.png")
    assert sheet_p.is_file() and sheet_p.stat().st_size > 20_000

    icon_p = generate_icon(tmp_path / "icon.png", size=128)
    assert icon_p.is_file()
    with Image.open(icon_p) as ico:
        assert ico.size == (128, 128) and ico.mode == "RGBA"


# ------------------------------------------------------------------ 7. 板端 :8776 统一 HTTP 守护协议完整回环（/health /pet/status /pet/state /release）
def test_board_pet_cam_daemon_http_protocol_roundtrip(tmp_path: Path) -> None:
    mgr = CameraStreamManager(busy_file=tmp_path / "busy")
    store = PetStateStore()
    store.set_screen_info(True, 640, 480)
    srv = create_pet_daemon_server(mgr, store, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=2.0) as r:
            h = json.loads(r.read().decode("utf-8"))
        assert h["ok"] is True and h["pet_screen_enabled"] is True

        with opener.open(f"http://127.0.0.1:{port}/pet/status", timeout=2.0) as r:
            st0 = json.loads(r.read().decode("utf-8"))
        assert st0["ok"] is True and st0["screen_w"] == 640 and st0["screen_h"] == 480

        for vs in ("focusing", "phone_alert", "thumb_bookmark"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/pet/state",
                data=json.dumps({"visual_state": vs, "bubble_text": f"test-{vs}", "focus_minutes": 12.5}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=2.0) as r:
                upd = json.loads(r.read().decode("utf-8"))
            assert upd["ok"] is True and upd["visual_state"] == vs and upd["bubble_text"] == f"test-{vs}"

        req_rel = urllib.request.Request(f"http://127.0.0.1:{port}/release", data=b"", method="POST")
        with opener.open(req_rel, timeout=2.0) as r:
            rel = json.loads(r.read().decode("utf-8"))
        assert rel["ok"] is True and rel["released"] is True
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------ 8. 板端渲染器 0 眼镜硬门禁校验
def test_board_renderer_zero_glasses_contract() -> None:
    src = (ROOT_DIR / "board" / "pet_renderer.py").read_text(encoding="utf-8")
    assert "护目镜" not in src
    assert "goggle" not in src.lower()
    assert "glasses" not in src.lower()


# ------------------------------------------------------------------ 9. 翻转即专注 / 没对人即纯电子宠物待机 + 关灯纯净睡眠
def test_board_flip_to_focus_presence_and_dark_sleep() -> None:
    from board.pet_renderer import BoardFastCompositor

    store = PetStateStore(auto_presence=True)
    # 1) 启动默认无人在前 -> 纯电子宠物静默待机，计时器不走
    st0 = store.get_status()
    assert st0["pet_standby"] is True
    assert st0["presence_active"] is False
    assert st0["visual_state"] == "idle"
    assert store.get_focus_seconds(now_mono=100.0) == 0

    # 2) 翻转镜头对人：连续 2 次检到 person -> 自动激活专注计时！
    store.observe_person_presence(True, person_conf=0.82, now_mono=100.0)
    assert store.get_status()["presence_active"] is False
    r_act = store.observe_person_presence(True, person_conf=0.85, now_mono=101.0)
    assert r_act["changed"] is True and r_act["presence_active"] is True
    assert store.get_status()["visual_state"] == "focusing"
    assert store.get_focus_seconds(now_mono=116.0) == 15

    # 3) 翻回屏幕朝自己（没对人）：连续 5 次未检到 person -> 自动退回纯电子宠物待机并暂停保活已学秒数
    for idx in range(4):
        store.observe_person_presence(False, now_mono=120.0 + idx)
        assert store.get_status()["presence_active"] is True
    r_idle = store.observe_person_presence(False, now_mono=126.0)
    assert r_idle["changed"] is True and r_idle["presence_active"] is False
    assert store.get_status()["visual_state"] == "idle"
    # 计时已冻结在 126 - 101 = 25s，不会继续增长
    assert store.get_focus_seconds(now_mono=200.0) == 25

    # 4) 关灯骤暗 (<26 连续 2 次) -> 自动隐藏文字切纯净吹泡泡睡眠
    assert store.observe_ambient_luma(12.0) is False
    assert store.observe_ambient_luma(10.0) is True
    st_sleep = store.get_status()
    assert st_sleep["dark_sleep_active"] is True
    assert st_sleep["show_chrome"] is False
    assert st_sleep["visual_state"] == "drowsy"
    assert store.wake_from_dark_sleep() is True
    assert store.get_status()["visual_state"] == "idle"

    # 5) 脏矩形快速合成器校验（待机态 & 专注态 & 暗房态均输出 640x480 RGB）
    comp = BoardFastCompositor(640, 480)
    for vs, pa, sc in (("idle", False, True), ("focusing", True, True), ("drowsy", False, False)):
        im = comp.render_pil_frame(visual_state=vs, presence_active=pa, show_chrome=sc, focus_seconds=25, phase=0.8)
        assert im.size == (640, 480) and im.mode == "RGB"


# ------------------------------------------------------------------ 10. 板端翻转/关灯/轻戳 -> PC 桌面透明小瑞双向实时同步
def test_board_to_pc_mascot_bidirectional_flip_sync(tmp_path: Path) -> None:
    board_state: Dict[str, Any] = {
        "ok": True,
        "online": True,
        "screen_enabled": True,
        "auto_presence": True,
        "presence_active": False,
        "pet_standby": True,
        "dark_sleep_active": False,
        "visual_state": "idle",
        "poke_seq": 0,
    }
    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": True, "streaming": False},
        watch_frame_fn=lambda: None,
        pet_status_fn=lambda: dict(board_state),
    )
    os_ctrl = OSController(
        context_fn=lambda: {"window_title": "main.py - VS Code", "process_name": "Code.exe", "idle_seconds": 1.0}
    )
    app = create_app(
        data_dir=tmp_path / "bidir_sync",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        mascot_mutex_probe=lambda: True,
    )
    engine = app.state.engine
    with TestClient(app) as client:
        # 1) 板端镜头未对人 -> PC 桌宠同步切入待机小助手模式 (idle)
        assert engine._apply_board_pet_status(dict(board_state)) is True
        m0 = client.get("/api/mascot/status").json()
        assert m0["visual_state"] == "idle"
        assert "休息一下" in m0["bubble_text"] and "MiniCPM" not in m0["bubble_text"]

        # 2) 翻转板子镜头对人 -> PC 桌宠同步切入专注 (focusing)
        board_state.update({"presence_active": True, "pet_standby": False, "visual_state": "focusing"})
        assert engine._apply_board_pet_status(dict(board_state)) is True
        m1 = client.get("/api/mascot/status").json()
        assert m1["visual_state"] == "focusing"
        assert "专注" in m1["bubble_text"]

        # 3) 关灯暗房睡觉 -> PC 桌宠同步切入犯困吹泡泡 (drowsy)
        board_state.update({"dark_sleep_active": True, "visual_state": "drowsy"})
        assert engine._apply_board_pet_status(dict(board_state)) is True
        m2 = client.get("/api/mascot/status").json()
        assert m2["visual_state"] == "drowsy"
        assert "关灯啦" in m2["bubble_text"]

        # 4) 开灯醒来 -> PC 桌宠同步恢复专注
        board_state.update({"dark_sleep_active": False, "visual_state": "focusing"})
        assert engine._apply_board_pet_status(dict(board_state)) is True
        m3 = client.get("/api/mascot/status").json()
        assert m3["visual_state"] == "focusing"

        # 5) 轻戳板子小瑞 -> PC 桌宠同步开心回应（纯萌宠互动，不乱读屏乱说话）
        board_state["poke_seq"] = 1
        assert engine._apply_board_pet_status(dict(board_state)) is True
        m4 = client.get("/api/mascot/status").json()
        assert m4["visual_state"] == "speaking"
        assert "MiniCPM" not in m4["bubble_text"]


# ------------------------------------------------------------------ 11. 三屏无感跨屏鼠标状态机 + 松果端拖拽把玩物理
def test_cross_screen_mouse_portal_and_board_drag_physics() -> None:
    from board.pet_renderer import BoardFastCompositor, compute_board_touch_layout
    from flow_sentinel.cross_screen_mouse import CrossScreenMouseState

    st = CrossScreenMouseState(
        screen_left=0,
        screen_top=0,
        screen_right=2880,
        screen_bottom=1920,
        portal_edge="right",
        push_threshold=12,
        top_safe_margin_px=120,
    )
    # 1) 右上角窗口关闭按钮区域 (y < 120) 绝对禁止误穿越！
    r_top = st.process_raw_delta(30, 0, cursor_x=2879, cursor_y=40, board_online=True, now_mono=1.0)
    assert r_top["event"] == "noop" and st.captured is False

    # 2) 中下部安全带向右推满阈值 -> 无感穿越进入松果实体屏！
    r_enter = st.process_raw_delta(16, 0, cursor_x=2879, cursor_y=960, board_online=True, now_mono=2.0)
    assert r_enter["event"] == "enter" and st.captured is True
    assert r_enter["packet"]["a"] == 1 and r_enter["packet"]["x"] == 8

    # 3) 在松果屏内移动 + 左键按下拖拽
    r_move = st.process_raw_delta(120, 40, cursor_x=2879, cursor_y=960, board_online=True, now_mono=2.1)
    assert r_move["event"] == "move" and r_move["packet"]["x"] > 50
    r_btn = st.process_button("left", True, now_mono=2.2)
    assert r_btn["packet"]["l"] == 1

    # 4) 往左滑出松果左边界 -> 瞬间丝滑滑回 PC 主屏！
    r_exit = st.process_raw_delta(-500, 0, cursor_x=2879, cursor_y=960, board_online=True, now_mono=2.3)
    assert r_exit["event"] == "exit" and st.captured is False
    assert r_exit["packet"]["a"] == 0 and r_exit["restore_pos"][0] < 2880

    # 5) 板端拖拽物理 + Q 弹回位 + 鼠标箭头渲染验证
    ps = PetStateStore()
    ps.set_screen_info(True, 640, 480)
    layout = compute_board_touch_layout(640, 480)
    ps.update_remote_mouse(active=True, x=320, y=235, left_down=True, now_mono=10.0)
    p1 = ps.step_remote_mouse_physics(0.033, 640, 480, layout, now_mono=10.0)
    assert p1["is_dragging"] is True and p1["cursor_xy"] == (320, 235)
    ps.update_remote_mouse(active=True, x=440, y=260, left_down=True, now_mono=10.05)
    p2 = ps.step_remote_mouse_physics(0.033, 640, 480, layout, now_mono=10.05)
    assert p2["drag_offset"][0] > 80.0
    ps.update_remote_mouse(active=True, x=440, y=260, left_down=False, now_mono=10.1)
    p3 = ps.step_remote_mouse_physics(0.033, 640, 480, layout, now_mono=10.1)
    assert p3["is_dragging"] is False
    comp = BoardFastCompositor(640, 480)
    im = comp.render_pil_frame(
        visual_state="focusing",
        cursor_xy=p2["cursor_xy"],
        drag_offset=p2["drag_offset"],
        eye_look=p2["eye_look"],
        is_dragging=True,
    )
    assert im.size == (640, 480) and im.mode == "RGB"


# ------------------------------------------------------------------ 12. 三屏唯一小瑞破壁传送 + 镜头对人自动跳回主屏
def test_single_entity_portal_and_auto_jump_to_pc(tmp_path: Path) -> None:
    from board.pet_renderer import BoardFastCompositor, compute_board_touch_layout

    # 1) 板端：初始小瑞被拖入松果 -> 粒子生成 + pet_present=True
    ps = PetStateStore(auto_presence=True)
    ps.set_screen_info(True, 640, 480)
    ps.handle_portal_action("sync_owner", pet_present=False)
    assert ps.get_status()["pet_present"] is False
    ps.handle_portal_action("enter", entry_y=240, visual_state="idle")
    assert ps.get_status()["pet_present"] is True

    layout = compute_board_touch_layout(640, 480)
    phys_enter = ps.step_remote_mouse_physics(0.033, 640, 480, layout)
    assert phys_enter["pet_present"] is True
    assert len(phys_enter["particles"]) > 10 and phys_enter["portal_flash"] > 0.5

    # 2) 相机开始对人（NPU 检到 person 2 次）-> 小瑞自动破壁跳离松果回主屏！
    ps.observe_person_presence(True, person_conf=0.88, now_mono=50.0)
    ps.observe_person_presence(True, person_conf=0.90, now_mono=51.0)
    st_after = ps.get_status()
    assert st_after["presence_active"] is True
    assert st_after["pet_present"] is False
    assert st_after["portal_exit_seq"] == 1
    assert st_after["portal_exit_reason"] == "camera_person_jump"

    # 3) 空巢雷达 + 破壁粒子合成渲染验证
    phys_radar = ps.step_remote_mouse_physics(0.033, 640, 480, layout)
    comp = BoardFastCompositor(640, 480)
    im_radar = comp.render_pil_frame(
        visual_state="focusing",
        presence_active=True,
        pet_present=False,
        particles=phys_radar["particles"],
        portal_flash=phys_radar["portal_flash"],
    )
    assert im_radar.size == (640, 480) and im_radar.mode == "RGB"

    # 4) PC 端引擎双向同步：接收到板端 portal_exit_seq=1 -> 自动切回 pet_owner='pc' 且递增 portal_fx_seq
    board_dict = dict(st_after)
    board_dict["online"] = True
    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": True, "streaming": False},
        watch_frame_fn=lambda: None,
        pet_status_fn=lambda: dict(board_dict),
    )
    app = create_app(
        data_dir=tmp_path / "single_portal",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        mascot_mutex_probe=lambda: True,
    )
    eng = app.state.engine
    with TestClient(app) as client:
        # 先把归属移到 board，模拟之前拖进了松果
        res_tx = client.post("/api/pet/portal", json={"target": "board", "entry_y_ratio": 0.5})
        assert res_tx.status_code == 200 and res_tx.json()["pet_owner"] == "board"
        eng._last_board_portal_exit_seq = 0
        eng._board_presence_synced_init = True
        assert eng._apply_board_pet_status(board_dict) is True
        m = eng.get_mascot_summary()
        assert m["pet_owner"] == "pc"
        assert m["portal_fx_reason"] == "camera_person_jump"
        assert "回主屏" in m["bubble_text"]


# ------------------------------------------------------------------ 13. 可爱破壁/弹球音效合成 + 三屏弹球物理与速度透传
def test_cute_sfx_synthesis_and_three_screen_pinball_physics() -> None:
    import wave as _wave

    from board.pet_renderer import BoardFastCompositor, compute_board_touch_layout
    from flow_sentinel.mascot_overlay import PinballPhysics
    from flow_sentinel.sfx import VALID_SFX_KINDS, synthesize_cute_sfx_wav

    # 1) 全套可爱音效合成有效 RIFF/WAVE PCM16
    for kind in VALID_SFX_KINDS:
        wav = synthesize_cute_sfx_wav(kind)
        assert wav.startswith(b"RIFF") and wav[8:12] == b"WAVE"
        with _wave.open(io.BytesIO(wav), "rb") as wf:
            assert wf.getnchannels() == 1 and wf.getsampwidth() == 2
            assert wf.getframerate() == 24000 and wf.getnframes() > 2000

    # 2) PC 端多屏弹球物理：跨接缝不反弹、撞外墙反弹、右甩高速破壁进松果
    screens = [
        {"name": "AUX", "phys_geom_x": -1920, "phys_geom_y": 720, "phys_geom_w": 1920, "phys_geom_h": 1200,
         "phys_avail_x": -1920, "phys_avail_y": 720, "phys_avail_w": 1920, "phys_avail_h": 1128},
        {"name": "MAIN", "phys_geom_x": 0, "phys_geom_y": 0, "phys_geom_w": 2880, "phys_geom_h": 1920,
         "phys_avail_x": 0, "phys_avail_y": 0, "phys_avail_w": 2880, "phys_avail_h": 1824},
    ]
    pb = PinballPhysics()
    pb.record_drag_sample(1.00, 100.0, 900.0)
    pb.record_drag_sample(1.05, 220.0, 860.0)
    vx, vy = pb.compute_release_velocity(now_mono=1.06)
    assert vx > 2000.0 and vy < -500.0

    # 2A) 从副屏右缘向主屏甩 -> 触发 crossed_seam 而不反向弹回
    assert pb.launch(-140.0, 960.0, 1800.0, 0.0, screen_name="AUX") is True
    saw_seam = False
    for _ in range(15):
        step_r = pb.step(0.02, screens, 264.0, 224.0, board_online=True)
        if step_r.get("crossed_seam"):
            saw_seam = True
            break
    assert saw_seam is True and pb.vx > 0.0

    # 2B) 向 PC 主屏 最右缘高速甩且松果在线 -> 触发 portal_to_board 并透传速度
    assert pb.launch(2640.0, 900.0, 2200.0, 150.0, screen_name="MAIN") is True
    got_portal = None
    for _ in range(15):
        r = pb.step(0.02, screens, 264.0, 224.0, board_online=True)
        if r.get("portal_to_board"):
            got_portal = r
            break
    assert got_portal is not None and got_portal["board_vx"] >= 320.0

    # 2C) 向顶部外墙甩 -> 弹性反弹且 bounce_count 递增
    assert pb.launch(1200.0, 40.0, 200.0, -1600.0, screen_name="MAIN") is True
    saw_bounce = False
    for _ in range(12):
        r = pb.step(0.02, screens, 264.0, 224.0, board_online=True)
        if r.get("bounced_edge") == "top":
            saw_bounce = True
            break
    assert saw_bounce is True and pb.bounce_count >= 1 and pb.vy > 0.0

    # 2D) 向副屏最左边界高速暴力左甩 (-3600 px/s) -> 严格反弹绝不穿墙飞出屏幕外！
    assert pb.launch(-1860.0, 960.0, -3600.0, -120.0, screen_name="AUX") is True
    saw_left_bounce = False
    for _ in range(30):
        r = pb.step(0.025, screens, 396.0, 336.0, board_online=True)
        orb_cx = r["x"] + 396.0 * 0.5
        assert orb_cx >= -1920.0 + 336.0 * 0.23, f"Escaped left edge! orb_cx={orb_cx}"
        if r.get("bounced_edge") == "left":
            saw_left_bounce = True
    assert saw_left_bounce is True and pb.vx > 0.0

    # 2E) 主屏左上阶梯缺口 (y=300 < 副屏 top=720) 暴力左甩 -> 在 x=0 外墙反弹绝不掉进空虚区！
    assert pb.launch(40.0, 200.0, -3000.0, 0.0, screen_name="MAIN") is True
    saw_notch_bounce = False
    for _ in range(15):
        r = pb.step(0.025, screens, 528.0, 448.0, board_online=True)
        orb_cx = r["x"] + 528.0 * 0.5
        assert orb_cx >= 0.0 + 448.0 * 0.23, f"Fell into notch void! orb_cx={orb_cx}"
        if r.get("bounced_edge") == "left":
            saw_notch_bounce = True
    assert saw_notch_bounce is True and pb.vx > 0.0

    # 3) 松果端弹球接收高速入屏速度 -> 屏内反弹 -> 左甩高速破壁飞回主屏
    ps = PetStateStore(auto_presence=True)
    ps.set_screen_info(True, 640, 480)
    layout = compute_board_touch_layout(640, 480)
    ps.handle_portal_action("enter", entry_y=240, visual_state="focusing", vx=780.0, vy=220.0)
    saw_board_flying = False
    for _ in range(25):
        p = ps.step_remote_mouse_physics(0.033, 640, 480, layout)
        if p.get("micro_expr") in ("flying", "bonk"):
            saw_board_flying = True
    assert saw_board_flying is True

    # 板端高速向左甩出 -> 触发 pinball_fling 破壁返回主屏并透传负速度
    ps._pet_present = True
    ps._pinball_active = True
    ps._drag_ox = -210.0
    ps._drag_vx = -620.0
    ps._drag_vy = 80.0
    ps.step_remote_mouse_physics(0.05, 640, 480, layout)
    st_exit = ps.get_status()
    assert st_exit["pet_present"] is False
    assert st_exit["portal_exit_reason"] == "pinball_fling"
    assert st_exit["portal_exit_vx"] < -240.0

    # 板端 5 种新微表情与模型徽章渲染无异常
    comp = BoardFastCompositor(640, 480)
    for mx in ("dizzy", "flying", "grabbed", "curious", "delighted"):
        im = comp.render_pil_frame(
            visual_state="focusing",
            micro_expr=mx,
            squash_xy=(1.15, 0.86),
            model_badge="MiniCPM-V 35B · 1.2s",
            phase=1.1,
        )
        assert im.size == (640, 480) and im.mode == "RGB"


# ------------------------------------------------------------------ 14. MiniCPM 丢到哪看哪读屏接口与模型脉搏透传
def test_minicpm_peek_endpoint_and_model_pulse(tmp_path: Path) -> None:
    pushed: List[Dict[str, Any]] = []
    cam = BoardCameraClient(
        status_fn=lambda: {"ok": True, "online": True, "streaming": False},
        watch_frame_fn=lambda: None,
        pet_push_fn=lambda payload: (pushed.append(payload) or True),
        pet_status_fn=lambda: {"ok": True, "online": True, "screen_enabled": True, "visual_state": "focusing"},
    )
    os_ctrl = OSController(
        context_fn=lambda: {
            "window_title": "mascot_overlay.py - Visual Studio Code",
            "process_name": "Code.exe",
            "idle_seconds": 1.2,
        }
    )
    app = create_app(
        data_dir=tmp_path / "minicpm_peek",
        vlm_config=VLMConfig(force_mock=True),
        board_camera=cam,
        os_controller=os_ctrl,
        mascot_mutex_probe=lambda: True,
    )
    with TestClient(app) as client:
        r = client.post("/api/mascot/minicpm_peek", json={"force_mock": True, "include_board_cam": False})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["model"] == "MiniCPM-V-4.7-35B-A3B"
        assert body["mood"] in ("delighted", "curious", "pout_stare", "focusing", "thumb_bookmark", "drowsy")
        assert "mascot_overlay.py" in body["comment_zh"]
        assert body["minicpm_pulse"]["active"] is True
        assert "MiniCPM-V 35B" in body["minicpm_pulse"]["badge"]

        tick = client.get("/api/monitor/tick?client=mascot").json()
        assert "MiniCPM-V 35B" in tick["mascot"]["model_badge"]
        time.sleep(0.15)
        assert any("MiniCPM-V 35B" in str(p.get("model_badge") or "") for p in pushed)

