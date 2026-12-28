# -*- coding: utf-8 -*-
"""Regression & hardening tests for flow_sentinel.cross_screen_mouse (v1.0.1).

Verifies:
1. HookLatencyCircuitBreaker single-hit (>=50ms) and sliding-window (>=15ms x2 / 5s) rules.
2. Offline board / disabled bridge installs ZERO WH_MOUSE_LL hooks and ZERO RIDEV_INPUTSINK.
3. Blocking network board probe runs 100% off the Win32 message-pump thread and never stalls it.
4. On-demand hook lifecycle: online+uncaptured has ZERO WH_MOUSE_LL; captured installs hook;
   release/offline/disable immediately uninstalls WH_MOUSE_LL.
5. Live slow-callback circuit breaker trips and auto-unhooks WH_MOUSE_LL on real Win32 SendInput.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
import time
from pathlib import Path
from typing import Dict

import pytest

from flow_sentinel.cross_screen_mouse import (
    CrossScreenMouseBridge,
    HookLatencyCircuitBreaker,
    WM_APP_SYNC_STATE,
)


def _wait_until(predicate, *, timeout_s: float = 2.0, step_s: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step_s)
    return bool(predicate())


def _send_tiny_mouse_nudge() -> None:
    """Inject a +1/-1 relative mouse move via Win32 SendInput (triggers WH_MOUSE_LL, net zero displacement)."""
    INPUT_MOUSE = 0
    MOUSEEVENTF_MOVE = 0x0001

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    u32.SendInput.restype = wintypes.UINT
    for dx in (1, -1):
        inp = INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(dx=dx, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_MOVE, time=0, dwExtraInfo=0),
        )
        u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def test_hook_latency_circuit_breaker_rules() -> None:
    cb = HookLatencyCircuitBreaker(
        slow_threshold_ms=15.0,
        hard_slow_ms=50.0,
        window_s=5.0,
        max_slow_hits=2,
    )
    # Normal fast callbacks never trip
    assert cb.record(0.4, now_mono=1.0) == (False, "")
    assert cb.record(14.9, now_mono=1.5) == (False, "")
    assert cb.tripped is False

    # First slow hit (>=15ms) does not trip yet
    tripped, reason = cb.record(16.2, now_mono=2.0)
    assert tripped is False and reason == ""
    assert cb.tripped is False

    # Second slow hit OUTSIDE 5s window expires first hit -> still no trip
    tripped, reason = cb.record(18.0, now_mono=7.5)
    assert tripped is False and reason == ""
    assert cb.tripped is False

    # Another slow hit WITHIN 5s window -> trips immediately
    tripped, reason = cb.record(17.5, now_mono=9.0)
    assert tripped is True
    assert "window_slow_hits" in reason
    assert cb.tripped is True
    assert cb.trip_count == 1

    # Reset clears tripped state while retaining trip_count
    cb.reset()
    assert cb.tripped is False
    assert cb.reason == ""
    assert cb.trip_count == 1

    # Single hard-slow callback (>=50ms) trips immediately
    tripped, reason = cb.record(52.3, now_mono=20.0)
    assert tripped is True
    assert "single_callback_slow" in reason
    assert cb.tripped is True
    assert cb.trip_count == 2


@pytest.mark.skipif(os.name != "nt", reason="Win32 bridge test requires Windows")
def test_offline_board_zero_hooks_and_zero_raw_input() -> None:
    bridge = CrossScreenMouseBridge(
        board_host_fn=lambda: "",
        probe_interval_s=0.08,
    )
    try:
        assert bridge.start() is True
        assert _wait_until(lambda: bridge.get_status()["probe_count"] >= 1, timeout_s=1.5)
        st = bridge.get_status()
        assert st["running"] is True
        assert st["board_online"] is False
        assert st["hook_installed"] is False
        assert st["raw_input_registered"] is False
        assert st["captured"] is False
    finally:
        bridge.stop()


@pytest.mark.skipif(os.name != "nt", reason="Win32 bridge test requires Windows")
def test_slow_probe_never_blocks_win32_message_pump() -> None:
    probe_started = threading.Event()
    release_probe = threading.Event()
    probe_tids = []

    def _blocking_probe() -> str:
        probe_tids.append(threading.get_ident())
        probe_started.set()
        release_probe.wait(timeout=2.0)
        return ""

    bridge = CrossScreenMouseBridge(
        board_host_fn=_blocking_probe,
        probe_interval_s=0.1,
    )
    try:
        assert bridge.start() is True
        assert probe_started.wait(timeout=1.5), "Background probe thread did not start"

        # Verify probe runs on a different thread from the Win32 message-pump thread
        assert bridge._thread is not None
        assert probe_tids[0] != bridge._thread.ident

        # While the network probe is actively blocked, ping the Win32 message-pump HWND synchronously
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        res_out = ctypes.c_size_t(0)
        t0 = time.perf_counter()
        ok = u32.SendMessageTimeoutW(bridge._hwnd, 0x0000, 0, 0, 0x0002, 200, ctypes.byref(res_out))
        ping_ms = (time.perf_counter() - t0) * 1000.0
        assert ok != 0, "Win32 message pump timed out while probe thread was blocked!"
        assert ping_ms < 50.0, f"Win32 message pump stalled ({ping_ms:.2f}ms) during network probe"
        assert bridge.get_status()["hook_installed"] is False
    finally:
        release_probe.set()
        bridge.stop()


@pytest.mark.skipif(os.name != "nt", reason="Win32 bridge test requires Windows")
def test_on_demand_hook_lifecycle_online_uncaptured_vs_captured_vs_offline() -> None:
    state_flag: Dict[str, str] = {"host": ""}

    bridge = CrossScreenMouseBridge(
        board_host_fn=lambda: state_flag["host"],
        probe_interval_s=0.05,
    )
    try:
        assert bridge.start() is True
        assert _wait_until(lambda: bridge.get_status()["probe_count"] >= 1, timeout_s=1.5)
        # 1) Offline -> zero hook, zero raw input
        st = bridge.get_status()
        assert st["board_online"] is False
        assert st["raw_input_registered"] is False
        assert st["hook_installed"] is False

        # 2) Online + uncaptured -> raw input registered, STILL ZERO WH_MOUSE_LL!
        state_flag["host"] = "127.0.0.1"
        assert _wait_until(
            lambda: bridge.get_status()["board_online"] is True
            and bridge.get_status()["raw_input_registered"] is True,
            timeout_s=1.5,
        )
        st = bridge.get_status()
        assert st["hook_installed"] is False
        assert st["captured"] is False

        # 3) Enter captured state -> WH_MOUSE_LL dynamically installed
        with bridge._lock:
            bridge.state.captured = True
            bridge.state._last_activity_mono = time.monotonic()
        bridge._post_window_msg(WM_APP_SYNC_STATE)
        assert _wait_until(lambda: bridge.get_status()["hook_installed"] is True, timeout_s=1.5)
        assert bridge._captured_fast is True

        # 4) External release_capture -> WH_MOUSE_LL immediately uninstalled while raw input stays ready
        bridge.release_capture()
        assert _wait_until(lambda: bridge.get_status()["hook_installed"] is False, timeout_s=1.5)
        st = bridge.get_status()
        assert st["captured"] is False
        assert st["raw_input_registered"] is True

        # 5) Re-capture then board goes offline -> auto-release + zero hook + zero raw input
        with bridge._lock:
            bridge.state.captured = True
            bridge.state._last_activity_mono = time.monotonic()
        bridge._post_window_msg(WM_APP_SYNC_STATE)
        assert _wait_until(lambda: bridge.get_status()["hook_installed"] is True, timeout_s=1.5)

        state_flag["host"] = ""
        assert _wait_until(
            lambda: bridge.get_status()["board_online"] is False
            and bridge.get_status()["hook_installed"] is False
            and bridge.get_status()["raw_input_registered"] is False
            and bridge.get_status()["captured"] is False,
            timeout_s=1.5,
        )

        # 6) Come back online then disable via configure(enabled=False) -> zero hooks & raw input
        state_flag["host"] = "127.0.0.1"
        assert _wait_until(lambda: bridge.get_status()["raw_input_registered"] is True, timeout_s=1.5)
        bridge.configure(enabled=False)
        assert _wait_until(
            lambda: bridge.get_status()["raw_input_registered"] is False
            and bridge.get_status()["hook_installed"] is False,
            timeout_s=1.5,
        )
    finally:
        bridge.stop()


@pytest.mark.skipif(os.name != "nt", reason="Win32 bridge test requires Windows")
def test_slow_callback_circuit_breaker_auto_unhooks_live_wh_mouse_ll() -> None:
    # Simulate a 65ms slow callback inside _hook_proc without actually sleeping 65ms on the real mouse!
    tick = {"n": 0}

    def _fake_perf_counter() -> float:
        tick["n"] += 1
        # Odd call = t0 (0.0s), Even call = t1 (0.065s -> 65ms >= 50ms hard threshold)
        return 0.0 if (tick["n"] % 2 == 1) else 0.065

    bridge = CrossScreenMouseBridge(
        board_host_fn=lambda: "127.0.0.1",
        probe_interval_s=0.05,
        slow_hook_ms=15.0,
        hard_slow_hook_ms=50.0,
        hook_perf_counter_fn=_fake_perf_counter,
    )
    try:
        assert bridge.start() is True
        assert _wait_until(lambda: bridge.get_status()["raw_input_registered"] is True, timeout_s=1.5)

        # Force-enter captured state so real WH_MOUSE_LL is installed
        with bridge._lock:
            bridge.state.captured = True
            bridge.state._last_activity_mono = time.monotonic()
        bridge._post_window_msg(WM_APP_SYNC_STATE)
        # Wait until hook is installed (or already tripped by a concurrent OS mouse event)
        assert _wait_until(
            lambda: bridge.get_status()["hook_installed"] is True
            or bridge.get_status()["circuit_breaker"]["tripped"] is True,
            timeout_s=1.5,
        )

        # Trigger real WH_MOUSE_LL callback via +1/-1 SendInput if not already tripped
        if not bridge.get_status()["circuit_breaker"]["tripped"]:
            _send_tiny_mouse_nudge()

        # Circuit breaker MUST trip immediately, pass through, and unhook WH_MOUSE_LL + raw input
        assert _wait_until(
            lambda: bridge.get_status()["circuit_breaker"]["tripped"] is True
            and bridge.get_status()["hook_installed"] is False
            and bridge.get_status()["raw_input_registered"] is False
            and bridge.get_status()["captured"] is False,
            timeout_s=1.5,
        )
        cb_st = bridge.get_status()["circuit_breaker"]
        assert "single_callback_slow" in cb_st["reason"]
        assert cb_st["trip_count"] == 1

        # Re-enabling via configure(enabled=True) cleanly resets the circuit breaker
        bridge.configure(enabled=True)
        assert _wait_until(
            lambda: bridge.get_status()["circuit_breaker"]["tripped"] is False
            and bridge.get_status()["raw_input_registered"] is True
            and bridge.get_status()["hook_installed"] is False,
            timeout_s=1.5,
        )
    finally:
        bridge.stop()


def test_cross_mouse_api_status_exposes_hardening_telemetry(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from flow_sentinel.server import create_app
    from flow_sentinel.vlm_client import VLMConfig

    app = create_app(data_dir=tmp_path, vlm_config=VLMConfig(force_mock=True))
    bridge = CrossScreenMouseBridge(board_host_fn=lambda: "", probe_interval_s=0.1)
    app.state.cross_mouse = bridge
    try:
        with TestClient(app) as client:
            r = client.get("/api/cross_mouse/status")
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is True
            assert data["hook_installed"] is False
            assert data["raw_input_registered"] is False
            assert data["circuit_breaker"]["tripped"] is False
    finally:
        bridge.stop()
