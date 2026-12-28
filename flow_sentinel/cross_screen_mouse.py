# -*- coding: utf-8 -*-
"""三屏无感跨屏键鼠桥（PC 主屏 + 副屏 ⇄ 松果 CAM 640×480 实体屏）。

核心原理（类似 Apple Universal Control / Barrier，纯 Win32 零第三方驱动）：
1. 监听 Windows `WM_INPUT`（`RIDEV_INPUTSINK` 原始硬件相对位移 `lLastX / lLastY`）与 `WH_MOUSE_LL` 低级鼠标钩子；
2. 当鼠标移到最右侧屏幕（PC 主屏 `x >= max_x - 1`）中下部安全穿越带（避开右上角 `y < 120` 窗口关闭按钮）并向右轻推，
   且检测到松果实体屏在线时：
   - 无感锁定 Windows 光标于最右 1px 边缘（箭头主体自然隐于屏外，零修改系统光标句柄、永不丢光标）；
   - 通过 USB-C 局域网 UDP `:8777`（<0.5ms 延迟，60Hz）将鼠标坐标与左右键实时送到松果实体屏；
3. 在松果小屏上出现清晰的白色鼠标箭头，可直接逗弄小瑞眼神追踪、按住左键拖拽把玩松手 Q 弹回弹、右键花式切表情、点击顶部按钮；
4. 鼠标往左滑出松果左边界（`bx < 0`）、按 `Esc` 键、松果离线或空闲 20s 均 100% 自动瞬时滑回 Windows 桌面。
"""
from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import json
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

log = logging.getLogger("flow_sentinel.cross_mouse")

DEFAULT_BOARD_UDP_PORT = 8777
DEFAULT_BOARD_HOSTS: Tuple[str, ...] = ("10.136.161.1",)
BOARD_W = 640
BOARD_H = 480

DEFAULT_PROBE_INTERVAL_S = 2.5
DEFAULT_SLOW_HOOK_MS = 15.0
DEFAULT_HARD_SLOW_HOOK_MS = 50.0
DEFAULT_SLOW_HOOK_WINDOW_S = 5.0
DEFAULT_SLOW_HOOK_MAX_HITS = 2

WM_APP = 0x8000
WM_APP_SYNC_STATE = WM_APP + 1
WM_APP_BUTTON = WM_APP + 2
WM_APP_TRIP_CIRCUIT = WM_APP + 3

THREAD_PRIORITY_NORMAL = 0
THREAD_PRIORITY_ABOVE_NORMAL = 1


class HookLatencyCircuitBreaker:
    """WH_MOUSE_LL 慢回调自熔断器：防止钩子阻塞拖死 Windows 系统指针。

    默认阈值：
    - 单次回调耗时 >= 50ms -> 立即熔断；
    - 5s 滑动窗口内回调耗时 >= 15ms 累计 >= 2 次 -> 立即熔断。
    """

    def __init__(
        self,
        *,
        slow_threshold_ms: float = DEFAULT_SLOW_HOOK_MS,
        hard_slow_ms: float = DEFAULT_HARD_SLOW_HOOK_MS,
        window_s: float = DEFAULT_SLOW_HOOK_WINDOW_S,
        max_slow_hits: int = DEFAULT_SLOW_HOOK_MAX_HITS,
    ) -> None:
        self.slow_threshold_ms = max(1.0, float(slow_threshold_ms))
        self.hard_slow_ms = max(self.slow_threshold_ms, float(hard_slow_ms))
        self.window_s = max(0.5, float(window_s))
        self.max_slow_hits = max(1, int(max_slow_hits))
        self._hits: Deque[float] = deque()
        self.tripped: bool = False
        self.reason: str = ""
        self.trip_count: int = 0
        self.last_trip_mono: float = 0.0
        self.max_elapsed_ms: float = 0.0
        self.slow_event_count: int = 0

    def record(self, elapsed_ms: float, now_mono: Optional[float] = None) -> Tuple[bool, str]:
        ms = max(0.0, float(elapsed_ms))
        if ms > self.max_elapsed_ms:
            self.max_elapsed_ms = ms
        if self.tripped:
            return True, self.reason
        if ms < self.slow_threshold_ms:
            return False, ""

        now = time.monotonic() if now_mono is None else float(now_mono)
        self.slow_event_count += 1

        if ms >= self.hard_slow_ms:
            self.tripped = True
            self.reason = f"single_callback_slow:{ms:.1f}ms>={self.hard_slow_ms:.0f}ms"
            self.trip_count += 1
            self.last_trip_mono = now
            return True, self.reason

        cutoff = now - self.window_s
        while self._hits and self._hits[0] < cutoff:
            self._hits.popleft()
        self._hits.append(now)

        if len(self._hits) >= self.max_slow_hits:
            self.tripped = True
            self.reason = (
                f"window_slow_hits:{len(self._hits)}x>={self.slow_threshold_ms:.0f}ms"
                f"/{self.window_s:.1f}s(last={ms:.1f}ms)"
            )
            self.trip_count += 1
            self.last_trip_mono = now
            return True, self.reason

        return False, ""

    def reset(self) -> None:
        self._hits.clear()
        self.tripped = False
        self.reason = ""

    def get_status(self) -> Dict[str, Any]:
        return {
            "tripped": bool(self.tripped),
            "reason": self.reason,
            "trip_count": int(self.trip_count),
            "slow_event_count": int(self.slow_event_count),
            "max_elapsed_ms": round(self.max_elapsed_ms, 3),
            "slow_threshold_ms": self.slow_threshold_ms,
            "hard_slow_ms": self.hard_slow_ms,
            "window_s": self.window_s,
            "max_slow_hits": self.max_slow_hits,
        }


class CrossScreenMouseState:
    """纯 Python 无 Win32 依赖的跨屏穿越状态机（便于 100% 单元测试与平滑手感调优）。"""

    def __init__(
        self,
        *,
        screen_left: int = 0,
        screen_top: int = 0,
        screen_right: int = 2880,
        screen_bottom: int = 1920,
        portal_edge: str = "right",
        board_w: int = BOARD_W,
        board_h: int = BOARD_H,
        sensitivity: float = 0.65,
        push_threshold: int = 14,
        top_safe_margin_px: int = 120,
        idle_release_s: float = 20.0,
    ) -> None:
        self.screen_left = int(screen_left)
        self.screen_top = int(screen_top)
        self.screen_right = int(screen_right)
        self.screen_bottom = int(screen_bottom)
        self.portal_edge = "left" if str(portal_edge).lower() == "left" else "right"
        self.board_w = int(board_w)
        self.board_h = int(board_h)
        self.sensitivity = max(0.15, min(3.0, float(sensitivity)))
        self.push_threshold = max(2, int(push_threshold))
        self.top_safe_margin_px = max(0, int(top_safe_margin_px))
        self.idle_release_s = max(3.0, float(idle_release_s))

        self.enabled: bool = True
        self.captured: bool = False
        self.bx: float = 0.0
        self.by: float = board_h * 0.5
        self.left_down: bool = False
        self.right_down: bool = False
        self.anchor_x: int = self.screen_right - 1
        self.anchor_y: int = (self.screen_top + self.screen_bottom) // 2
        self._push_accum: float = 0.0
        self._last_activity_mono: float = 0.0
        self._cooldown_until_mono: float = 0.0
        self.enter_count: int = 0

    def update_screen_bounds(self, left: int, top: int, right: int, bottom: int) -> None:
        self.screen_left = int(left)
        self.screen_top = int(top)
        self.screen_right = int(right)
        self.screen_bottom = int(bottom)

    def _map_win_y_to_board_y(self, win_y: int) -> float:
        h = max(1, self.screen_bottom - self.screen_top)
        ratio = max(0.0, min(1.0, (win_y - self.screen_top) / float(h)))
        return max(12.0, min(float(self.board_h - 12), ratio * self.board_h))

    def _map_board_y_to_win_y(self, board_y: float) -> int:
        h = max(1, self.screen_bottom - self.screen_top)
        ratio = max(0.0, min(1.0, float(board_y) / float(max(1, self.board_h))))
        return int(round(self.screen_top + ratio * h))

    def process_raw_delta(
        self,
        dx: int,
        dy: int,
        *,
        cursor_x: int,
        cursor_y: int,
        board_online: bool = True,
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        """处理原始硬件鼠标相对位移，返回是否触发进入/退出及最新松果坐标包。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if not self.enabled or not board_online:
            if self.captured:
                return self.force_release(now_mono=now)
            self._push_accum = 0.0
            return {"event": "noop", "captured": False}

        if not self.captured:
            if now < self._cooldown_until_mono:
                return {"event": "noop", "captured": False}
            if self.portal_edge == "right":
                at_edge = cursor_x >= (self.screen_right - 2)
                in_safe_y = cursor_y >= (self.screen_top + self.top_safe_margin_px)
                pushing_out = dx > 0
            else:
                at_edge = cursor_x <= (self.screen_left + 1)
                in_safe_y = cursor_y >= (self.screen_top + self.top_safe_margin_px)
                pushing_out = dx < 0

            if at_edge and in_safe_y and pushing_out:
                self._push_accum += abs(dx)
                if self._push_accum >= self.push_threshold:
                    self.captured = True
                    self._push_accum = 0.0
                    self.left_down = False
                    self.right_down = False
                    self.anchor_x = (self.screen_right - 1) if self.portal_edge == "right" else self.screen_left
                    self.anchor_y = max(self.screen_top + 10, min(self.screen_bottom - 10, int(cursor_y)))
                    self.bx = 8.0 if self.portal_edge == "right" else float(self.board_w - 8)
                    self.by = self._map_win_y_to_board_y(cursor_y)
                    self._last_activity_mono = now
                    self.enter_count += 1
                    return {
                        "event": "enter",
                        "captured": True,
                        "anchor": (self.anchor_x, self.anchor_y),
                        "packet": self.build_packet(),
                    }
            else:
                self._push_accum = 0.0
            return {"event": "noop", "captured": False}

        # 已在松果屏内移动
        self._last_activity_mono = now
        self.bx += float(dx) * self.sensitivity
        self.by = max(0.0, min(float(self.board_h - 1), self.by + float(dy) * self.sensitivity))

        # 滑回 PC 边缘自动退出
        if self.portal_edge == "right" and self.bx < -4.0:
            return self._exit_to_pc(now)
        if self.portal_edge == "left" and self.bx > (self.board_w + 4.0):
            return self._exit_to_pc(now)

        self.bx = max(0.0, min(float(self.board_w - 1), self.bx))
        return {"event": "move", "captured": True, "packet": self.build_packet()}

    def process_button(self, button: str, down: bool, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        if not self.captured:
            return {"event": "noop", "captured": False}
        now = time.monotonic() if now_mono is None else float(now_mono)
        self._last_activity_mono = now
        if button == "left":
            self.left_down = bool(down)
        elif button == "right":
            self.right_down = bool(down)
        return {"event": "button", "captured": True, "packet": self.build_packet()}

    def check_idle_timeout(self, *, now_mono: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not self.captured:
            return None
        now = time.monotonic() if now_mono is None else float(now_mono)
        if self._last_activity_mono > 0.0 and (now - self._last_activity_mono) >= self.idle_release_s:
            return self._exit_to_pc(now)
        return None

    def _exit_to_pc(self, now: float) -> Dict[str, Any]:
        exit_y = self._map_board_y_to_win_y(self.by)
        exit_x = (self.screen_right - 12) if self.portal_edge == "right" else (self.screen_left + 12)
        self.captured = False
        self.left_down = False
        self.right_down = False
        self._push_accum = 0.0
        self._cooldown_until_mono = now + 0.18
        return {
            "event": "exit",
            "captured": False,
            "restore_pos": (exit_x, exit_y),
            "packet": {"a": 0, "x": 0, "y": 0, "l": 0, "r": 0},
        }

    def force_release(self, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        return self._exit_to_pc(now)

    def build_packet(self) -> Dict[str, int]:
        return {
            "a": 1 if self.captured else 0,
            "x": int(round(max(0.0, min(float(self.board_w - 1), self.bx)))),
            "y": int(round(max(0.0, min(float(self.board_h - 1), self.by)))),
            "l": 1 if self.left_down else 0,
            "r": 1 if self.right_down else 0,
        }

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "captured": self.captured,
            "portal_edge": self.portal_edge,
            "screen_bounds": {
                "left": self.screen_left,
                "top": self.screen_top,
                "right": self.screen_right,
                "bottom": self.screen_bottom,
            },
            "board_cursor": {"x": int(round(self.bx)), "y": int(round(self.by))},
            "enter_count": self.enter_count,
        }


# ---------------------------------------------------------------------------
# Windows Real-Time Bridge (WM_INPUT + WH_MOUSE_LL + UDP :8777)
# ---------------------------------------------------------------------------

def query_windows_portal_bounds(portal_edge: str = "right") -> Tuple[int, int, int, int]:
    """查询 Windows 多屏外沿坐标（如副屏在左、PC 主屏在右 -> 取最右侧屏边界）。"""
    if os.name != "nt":
        return (0, 0, 1920, 1080)
    try:
        user32 = ctypes.windll.user32
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception as exc:  # fallback(reason=dpi_awareness_already_set_or_unsupported)
            log.debug("SetProcessDpiAwareness skipped: %s", exc)
        monitors: List[Tuple[int, int, int, int]] = []
        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )

        def _cb(_hmon, _hdc, lprc, _data):
            r = lprc.contents
            monitors.append((int(r.left), int(r.top), int(r.right), int(r.bottom)))
            return 1

        user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
        if not monitors:
            return (0, 0, int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1)))
        if str(portal_edge).lower() == "left":
            return min(monitors, key=lambda m: m[0])
        return max(monitors, key=lambda m: m[2])
    except Exception as exc:  # fallback(reason=win32_monitor_enum_fallback_1080p)
        log.debug("Monitor bounds enum fallback to 1920x1080: %s", exc)
        return (0, 0, 1920, 1080)


def _create_win32_libs() -> Tuple[Any, Any]:
    """创建独立 ctypes WinDLL 实例并显式声明 64 位安全签名，避免污染全局 ctypes.windll。"""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t

    u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.DefWindowProcW.restype = LRESULT
    u32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    u32.CallNextHookEx.restype = LRESULT
    u32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    u32.UnhookWindowsHookEx.restype = wintypes.BOOL
    u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    u32.UnregisterClassW.restype = wintypes.BOOL
    u32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    u32.CreateWindowExW.restype = wintypes.HWND
    u32.DestroyWindow.argtypes = [wintypes.HWND]
    u32.DestroyWindow.restype = wintypes.BOOL
    u32.GetRawInputData.argtypes = [
        wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID, ctypes.POINTER(wintypes.UINT), wintypes.UINT
    ]
    u32.GetRawInputData.restype = wintypes.UINT
    u32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    u32.SetTimer.restype = ctypes.c_size_t
    u32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    u32.KillTimer.restype = wintypes.BOOL
    u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    u32.GetMessageW.restype = wintypes.BOOL
    u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.DispatchMessageW.restype = LRESULT
    u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    u32.SetCursorPos.restype = wintypes.BOOL
    u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    u32.GetAsyncKeyState.restype = ctypes.c_short
    u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostThreadMessageW.restype = wintypes.BOOL
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostMessageW.restype = wintypes.BOOL

    k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k32.GetModuleHandleW.restype = wintypes.HINSTANCE
    k32.GetCurrentThreadId.restype = wintypes.DWORD
    k32.GetCurrentThread.restype = wintypes.HANDLE
    k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    k32.SetThreadPriority.restype = wintypes.BOOL
    return u32, k32


class CrossScreenMouseBridge:
    """后台运行 Win32 跨屏鼠标桥，按需挂钩、零阻塞探测、无锁快路径与慢回调自熔断。

    关键防卡顿架构约束：
    1. 网络/在线探测 100% 运行在独立后台线程 `_probe_loop`，严禁在 `_wnd_proc`/`_hook_proc` 阻塞；
    2. 松果板离线、桥被禁用或熔断器触发时：零 `WH_MOUSE_LL`、零 `RIDEV_INPUTSINK`、零 `WM_TIMER`；
    3. 即使板端在线，常规桌面使用（未捕获态）亦不安装 `WH_MOUSE_LL`，仅在真正穿越进入板端时动态挂钩、
       离开瞬间立刻 `UnhookWindowsHookEx` 摘钩；
    4. `_hook_proc` 零锁、零 `ctypes.cast`、零 I/O，内置慢回调自熔断（>=50ms 单次或 5s 内 >=15ms×2 即刻自摘）。
    """

    def __init__(
        self,
        *,
        board_host_fn: Optional[Callable[[], str]] = None,
        udp_port: int = DEFAULT_BOARD_UDP_PORT,
        portal_edge: str = "right",
        sensitivity: float = 0.65,
        probe_interval_s: float = DEFAULT_PROBE_INTERVAL_S,
        slow_hook_ms: float = DEFAULT_SLOW_HOOK_MS,
        hard_slow_hook_ms: float = DEFAULT_HARD_SLOW_HOOK_MS,
        slow_hook_window_s: float = DEFAULT_SLOW_HOOK_WINDOW_S,
        slow_hook_max_hits: int = DEFAULT_SLOW_HOOK_MAX_HITS,
        hook_perf_counter_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self._board_host_fn = board_host_fn
        self._udp_port = int(udp_port)
        self._probe_interval_s = max(0.05, float(probe_interval_s))
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._sock.setblocking(False)
        except OSError:
            pass
        bounds = query_windows_portal_bounds(portal_edge)
        self.state = CrossScreenMouseState(
            screen_left=bounds[0],
            screen_top=bounds[1],
            screen_right=bounds[2],
            screen_bottom=bounds[3],
            portal_edge=portal_edge,
            sensitivity=sensitivity,
        )
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._hwnd_ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._probe_thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._hwnd: int = 0
        self._running: bool = False
        self._probe_running: bool = False
        self._probe_count: int = 0

        # Lockless atomic fast-path flags (single-reference reads/writes; never require RLock in _hook_proc)
        self._enabled_fast: bool = True
        self._captured_fast: bool = False
        self._board_online: bool = board_host_fn is None
        self._last_host: str = DEFAULT_BOARD_HOSTS[0]
        self._hook_installed: bool = False
        self._raw_input_registered: bool = False
        self._timer_active: bool = False
        self._pending_buttons: Deque[Tuple[str, bool]] = deque(maxlen=64)

        self._circuit_breaker = HookLatencyCircuitBreaker(
            slow_threshold_ms=slow_hook_ms,
            hard_slow_ms=hard_slow_hook_ms,
            window_s=slow_hook_window_s,
            max_slow_hits=slow_hook_max_hits,
        )
        self._hook_perf_counter = hook_perf_counter_fn or time.perf_counter

        self._last_send_mono: float = 0.0
        self._last_sent_pkt: Optional[Tuple[int, int, int, int, int]] = None
        self._u32: Optional[Any] = None
        self._k32: Optional[Any] = None
        if os.name == "nt":
            try:
                self._u32, self._k32 = _create_win32_libs()
            except Exception as exc:  # fallback(reason=win32_lib_init_deferred_or_non_nt)
                log.debug("Win32 lib init deferred: %s", exc)

    def _post_window_msg(self, msg_id: int, wparam: int = 0, lparam: int = 0) -> bool:
        hwnd = self._hwnd
        u32 = self._u32
        if os.name != "nt" or not hwnd or u32 is None:
            return False
        try:
            return bool(u32.PostMessageW(hwnd, int(msg_id), int(wparam), int(lparam)))
        except Exception as exc:  # fallback(reason=best_effort_post_message_during_shutdown)
            log.debug("PostMessageW(%#x) skipped: %s", msg_id, exc)
            return False

    def _run_single_probe(self) -> bool:
        """执行一次松果板在线探测（严禁在 Win32 消息泵线程内调用）。"""
        if self._board_host_fn is None:
            self._board_online = True
            return True
        try:
            h = str(self._board_host_fn() or "").strip()
            if h:
                self._last_host = h
                online = True
            else:
                online = False
        except Exception as exc:  # fallback(reason=board_host_probe_failure_marks_offline)
            log.debug("Board host probe failed in cross-screen bridge: %s", exc)
            online = False
        prev = self._board_online
        self._board_online = online
        self._probe_count += 1
        if (
            online != prev
            or (not online and (self._captured_fast or self._hook_installed or self._raw_input_registered))
            or (online and self._enabled_fast and not self._circuit_breaker.tripped and not self._raw_input_registered)
        ):
            self._post_window_msg(WM_APP_SYNC_STATE)
        return online

    def _probe_loop(self) -> None:
        """独立后台探测线程：与 Win32 消息泵 100% 物理隔离，绝不阻塞鼠标钩子或系统光标。"""
        self._probe_running = True
        try:
            self._hwnd_ready.wait(timeout=1.0)
            while not self._stop_evt.is_set():
                if self._enabled_fast and not self._circuit_breaker.tripped:
                    self._run_single_probe()
                if self._stop_evt.wait(self._probe_interval_s):
                    break
        finally:
            self._probe_running = False

    def _send_udp_packet(self, pkt: Dict[str, int], *, force: bool = False) -> None:
        now = time.monotonic()
        sig = (pkt["a"], pkt["x"], pkt["y"], pkt["l"], pkt["r"])
        if not force and sig == self._last_sent_pkt and (now - self._last_send_mono) < 0.08:
            return
        if (
            not force
            and (now - self._last_send_mono) < 0.015
            and pkt["l"] == (self._last_sent_pkt[3] if self._last_sent_pkt else 0)
            and pkt["r"] == (self._last_sent_pkt[4] if self._last_sent_pkt else 0)
        ):
            return
        host = self._last_host or DEFAULT_BOARD_HOSTS[0]
        try:
            raw = json.dumps(pkt, separators=(",", ":")).encode("ascii")
            self._sock.sendto(raw, (host, self._udp_port))
            self._last_send_mono = now
            self._last_sent_pkt = sig
        except (BlockingIOError, OSError):
            pass

    def start(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return True
            self._stop_evt.clear()
            self._hwnd_ready.clear()
            t = threading.Thread(target=self._win32_loop, name="flow-cross-mouse", daemon=True)
            self._thread = t
            t.start()
            if self._board_host_fn is not None:
                pt = threading.Thread(target=self._probe_loop, name="flow-cross-mouse-probe", daemon=True)
                self._probe_thread = pt
                pt.start()
        self._hwnd_ready.wait(timeout=1.0)
        return bool(self._running)

    def stop(self) -> None:
        self._stop_evt.set()
        self._captured_fast = False
        with self._lock:
            tid = self._thread_id
            if self.state.captured:
                res = self.state.force_release()
                self._send_udp_packet(res["packet"], force=True)
        if os.name == "nt" and tid and self._u32 is not None:
            try:
                self._u32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception as exc:  # fallback(reason=hook_thread_already_stopped_on_wm_quit)
                log.debug("PostThreadMessageW(WM_QUIT) skipped: %s", exc)
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        pt = self._probe_thread
        if pt is not None and pt.is_alive():
            pt.join(timeout=0.5)
        try:
            self._sock.close()
        except OSError:
            pass

    def release_capture(self, *, exit_y_ratio: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """外部安全释放跨屏捕获（如板端回弹/召回），立即无锁放行并异步摘除 WH_MOUSE_LL。"""
        self._captured_fast = False
        with self._lock:
            if not self.state.captured:
                self._post_window_msg(WM_APP_SYNC_STATE)
                return None
            res = self.state.force_release()
            b = self.state
            if exit_y_ratio is not None:
                ry = int(round(b.screen_top + float(exit_y_ratio) * max(1, b.screen_bottom - b.screen_top)))
                rx = (b.screen_right - 18) if b.portal_edge == "right" else (b.screen_left + 18)
            else:
                rx, ry = res["restore_pos"]
        self._send_udp_packet(res["packet"], force=True)
        self._post_window_msg(WM_APP_SYNC_STATE)
        if os.name == "nt" and self._u32 is not None:
            try:
                self._u32.SetCursorPos(int(rx), int(ry))
            except Exception as exc:  # fallback(reason=best_effort_cursor_restore_on_release)
                log.debug("SetCursorPos on release_capture skipped: %s", exc)
        return res

    def reset_circuit_breaker(self) -> Dict[str, Any]:
        with self._lock:
            self._circuit_breaker.reset()
        self._post_window_msg(WM_APP_SYNC_STATE)
        return self.get_status()

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        portal_edge: Optional[str] = None,
        sensitivity: Optional[float] = None,
    ) -> Dict[str, Any]:
        need_sync = False
        with self._lock:
            if enabled is not None:
                en = bool(enabled)
                self.state.enabled = en
                self._enabled_fast = en
                if en and self._circuit_breaker.tripped:
                    self._circuit_breaker.reset()
                if not en:
                    self._captured_fast = False
                    if self.state.captured:
                        res = self.state.force_release()
                        self._send_udp_packet(res["packet"], force=True)
                need_sync = True
            if portal_edge is not None:
                edge = "left" if str(portal_edge).lower() == "left" else "right"
                self.state.portal_edge = edge
                b = query_windows_portal_bounds(edge)
                self.state.update_screen_bounds(*b)
            if sensitivity is not None:
                self.state.sensitivity = max(0.15, min(3.0, float(sensitivity)))
            st = self._build_status_locked()
        if need_sync:
            self._post_window_msg(WM_APP_SYNC_STATE)
        return st

    def _build_status_locked(self) -> Dict[str, Any]:
        st = self.state.get_status()
        st["running"] = bool(self._running)
        st["board_host"] = self._last_host
        st["board_online"] = bool(self._board_online)
        st["udp_port"] = self._udp_port
        st["hook_installed"] = bool(self._hook_installed)
        st["raw_input_registered"] = bool(self._raw_input_registered)
        st["probe_running"] = bool(self._probe_running)
        st["probe_count"] = int(self._probe_count)
        st["circuit_breaker"] = self._circuit_breaker.get_status()
        return st

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return self._build_status_locked()

    def _win32_loop(self) -> None:
        """Win32 专用消息泵线程：零阻塞探测、按需挂钩（离线/未捕获=零 WH_MOUSE_LL）+ 慢回调自熔断。"""
        user32, kernel32 = self._u32, self._k32
        if user32 is None or kernel32 is None:
            user32, kernel32 = _create_win32_libs()
            self._u32, self._k32 = user32, kernel32

        WH_MOUSE_LL = 14
        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONDOWN = 0x0201
        WM_LBUTTONUP = 0x0202
        WM_RBUTTONDOWN = 0x0204
        WM_RBUTTONUP = 0x0205
        WM_MOUSEWHEEL = 0x020A
        WM_INPUT = 0x00FF
        WM_TIMER = 0x0113
        VK_ESCAPE = 0x1B
        RID_INPUT = 0x10000003
        RIDEV_REMOVE = 0x00000001
        RIDEV_INPUTSINK = 0x00000100
        RIM_TYPEMOUSE = 0
        HWND_MESSAGE = wintypes.HWND(-3)

        BUTTON_WM_MAP: Dict[int, Tuple[str, bool]] = {
            WM_LBUTTONDOWN: ("left", True),
            WM_LBUTTONUP: ("left", False),
            WM_RBUTTONDOWN: ("right", True),
            WM_RBUTTONUP: ("right", False),
        }

        LRESULT = ctypes.c_ssize_t

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class RAWINPUTDEVICE(ctypes.Structure):
            _fields_ = [
                ("usUsagePage", wintypes.USHORT),
                ("usUsage", wintypes.USHORT),
                ("dwFlags", wintypes.DWORD),
                ("hwndTarget", wintypes.HWND),
            ]

        class RAWINPUTHEADER(ctypes.Structure):
            _fields_ = [
                ("dwType", wintypes.DWORD),
                ("dwSize", wintypes.DWORD),
                ("hDevice", wintypes.HANDLE),
                ("wParam", wintypes.WPARAM),
            ]

        class RAWMOUSE_BTN(ctypes.Structure):
            _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]

        class RAWMOUSE_UNION(ctypes.Union):
            _fields_ = [("ulButtons", wintypes.ULONG), ("btn", RAWMOUSE_BTN)]

        class RAWMOUSE(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [
                ("usFlags", wintypes.USHORT),
                ("u", RAWMOUSE_UNION),
                ("ulRawButtons", wintypes.ULONG),
                ("lLastX", wintypes.LONG),
                ("lLastY", wintypes.LONG),
                ("ulExtraInformation", wintypes.ULONG),
            ]

        class RAWINPUT(ctypes.Structure):
            _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]

        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HICON),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wintypes.ATOM
        user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
        user32.RegisterRawInputDevices.restype = wintypes.BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL

        self._thread_id = int(kernel32.GetCurrentThreadId())
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"FlowSentinelCrossMouse_{self._thread_id}"

        hwnd: Any = None
        hhook: Any = None
        hook_cb: Any = None
        cb = self._circuit_breaker
        perf_counter = self._hook_perf_counter

        def _ensure_hook_installed() -> bool:
            nonlocal hhook
            if hhook:
                self._hook_installed = True
                return True
            h = user32.SetWindowsHookExW(WH_MOUSE_LL, hook_cb, None, 0)
            if not h:
                h = user32.SetWindowsHookExW(WH_MOUSE_LL, hook_cb, hinst, 0)
            if not h:
                log.warning("CrossScreenMouse SetWindowsHookExW failed err=%d", ctypes.get_last_error())
                self._hook_installed = False
                return False
            hhook = h
            self._hook_installed = True
            try:
                kernel32.SetThreadPriority(kernel32.GetCurrentThread(), THREAD_PRIORITY_ABOVE_NORMAL)
            except Exception as exc:  # fallback(reason=best_effort_hook_thread_priority_boost)
                log.debug("SetThreadPriority(ABOVE_NORMAL) skipped: %s", exc)
            return True

        def _ensure_hook_uninstalled() -> None:
            nonlocal hhook
            if hhook:
                try:
                    user32.UnhookWindowsHookEx(hhook)
                except Exception as exc:  # fallback(reason=best_effort_win32_hook_cleanup)
                    log.debug("UnhookWindowsHookEx skipped: %s", exc)
                hhook = None
            self._hook_installed = False
            try:
                kernel32.SetThreadPriority(kernel32.GetCurrentThread(), THREAD_PRIORITY_NORMAL)
            except Exception as exc:  # fallback(reason=best_effort_hook_thread_priority_restore)
                log.debug("SetThreadPriority(NORMAL) skipped: %s", exc)

        def _ensure_raw_input_registered() -> bool:
            if self._raw_input_registered:
                return True
            if not hwnd:
                return False
            rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)
            ok = bool(user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)))
            self._raw_input_registered = ok
            if not ok:
                log.warning("CrossScreenMouse RegisterRawInputDevices(INPUTSINK) failed err=%d", ctypes.get_last_error())
            return ok

        def _ensure_raw_input_unregistered() -> None:
            if not self._raw_input_registered:
                return
            rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_REMOVE, None)
            try:
                user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE))
            except Exception as exc:  # fallback(reason=best_effort_raw_input_unregister)
                log.debug("RegisterRawInputDevices(REMOVE) skipped: %s", exc)
            self._raw_input_registered = False

        def _ensure_timer_running() -> None:
            if self._timer_active or not hwnd:
                return
            user32.SetTimer(hwnd, 1, 80, None)
            self._timer_active = True

        def _ensure_timer_stopped() -> None:
            if not self._timer_active:
                return
            if hwnd:
                try:
                    user32.KillTimer(hwnd, 1)
                except Exception as exc:  # fallback(reason=best_effort_timer_kill)
                    log.debug("KillTimer skipped: %s", exc)
            self._timer_active = False

        def _exit_capture_cleanup(res: Optional[Dict[str, Any]]) -> None:
            self._captured_fast = False
            _ensure_hook_uninstalled()
            _ensure_timer_stopped()
            self._pending_buttons.clear()
            if res is not None:
                self._send_udp_packet(res["packet"], force=True)
                rx, ry = res["restore_pos"]
                user32.SetCursorPos(int(rx), int(ry))

        def _sync_win32_resources() -> None:
            should_listen = bool(self._enabled_fast and self._board_online and not cb.tripped)
            if not should_listen:
                self._captured_fast = False
                _ensure_hook_uninstalled()
                _ensure_timer_stopped()
                _ensure_raw_input_unregistered()
                self._pending_buttons.clear()
                res: Optional[Dict[str, Any]] = None
                with self._lock:
                    if self.state.captured:
                        res = self.state.force_release()
                if res is not None:
                    self._send_udp_packet(res["packet"], force=True)
                    rx, ry = res["restore_pos"]
                    user32.SetCursorPos(int(rx), int(ry))
                return

            _ensure_raw_input_registered()
            with self._lock:
                is_cap = self.state.captured
            if is_cap:
                if _ensure_hook_installed():
                    self._captured_fast = True
                    _ensure_timer_running()
                else:
                    self._captured_fast = False
                    with self._lock:
                        res_fail = self.state.force_release()
                    self._send_udp_packet(res_fail["packet"], force=True)
                    _ensure_timer_stopped()
            else:
                self._captured_fast = False
                _ensure_hook_uninstalled()
                _ensure_timer_stopped()

        def _hook_proc(nCode, wParam, lParam):
            # 极速零锁快路径：未捕获/非 HC_ACTION 直接透传，零 RLock、零 ctypes.cast、零 I/O
            if nCode < 0 or not self._captured_fast:
                return user32.CallNextHookEx(None, nCode, wParam, lParam)
            try:
                t0 = perf_counter()
                swallow = False
                if wParam == WM_MOUSEMOVE or wParam == WM_MOUSEWHEEL:
                    swallow = True
                else:
                    btn_spec = BUTTON_WM_MAP.get(wParam)
                    if btn_spec is not None:
                        self._pending_buttons.append(btn_spec)
                        if hwnd:
                            user32.PostMessageW(hwnd, WM_APP_BUTTON, 0, 0)
                        swallow = True
                elapsed_ms = (perf_counter() - t0) * 1000.0
                if elapsed_ms >= cb.slow_threshold_ms:
                    tripped, _reason = cb.record(elapsed_ms, time.monotonic())
                    if tripped:
                        self._captured_fast = False
                        if hwnd:
                            user32.PostMessageW(hwnd, WM_APP_TRIP_CIRCUIT, 0, 0)
                        return user32.CallNextHookEx(None, nCode, wParam, lParam)
                if swallow:
                    return 1
            except Exception:  # fallback(reason=ll_mouse_hook_must_never_crash_or_stall)
                self._captured_fast = False
                if hwnd:
                    user32.PostMessageW(hwnd, WM_APP_TRIP_CIRCUIT, 0, 0)
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        def _wnd_proc(cur_hwnd, msg, wparam, lparam):
            if msg == WM_INPUT:
                if not self._enabled_fast or not self._board_online or cb.tripped:
                    return 0
                size = wintypes.UINT(ctypes.sizeof(RAWINPUT))
                ri = RAWINPUT()
                got = user32.GetRawInputData(
                    wintypes.HANDLE(lparam),
                    RID_INPUT,
                    ctypes.byref(ri),
                    ctypes.byref(size),
                    ctypes.sizeof(RAWINPUTHEADER),
                )
                if got != 0xFFFFFFFF and ri.header.dwType == RIM_TYPEMOUSE and not (ri.mouse.usFlags & 1):
                    dx = int(ri.mouse.lLastX)
                    dy = int(ri.mouse.lLastY)
                    if dx != 0 or dy != 0:
                        now = time.monotonic()
                        pt = POINT()
                        user32.GetCursorPos(ctypes.byref(pt))
                        with self._lock:
                            res = self.state.process_raw_delta(
                                dx,
                                dy,
                                cursor_x=int(pt.x),
                                cursor_y=int(pt.y),
                                board_online=bool(self._board_online),
                                now_mono=now,
                            )
                        ev = res.get("event")
                        if ev == "enter":
                            if _ensure_hook_installed():
                                self._captured_fast = True
                                _ensure_timer_running()
                                ax, ay = res["anchor"]
                                user32.SetCursorPos(int(ax), int(ay))
                                self._send_udp_packet(res["packet"], force=True)
                            else:
                                with self._lock:
                                    rel = self.state.force_release(now_mono=now)
                                _exit_capture_cleanup(rel)
                        elif ev == "move":
                            self._send_udp_packet(res["packet"])
                        elif ev == "exit":
                            _exit_capture_cleanup(res)
                return 0
            if msg == WM_APP_BUTTON:
                while self._pending_buttons:
                    try:
                        btn, down = self._pending_buttons.popleft()
                    except IndexError:
                        break
                    with self._lock:
                        res = self.state.process_button(btn, down)
                    if res.get("event") == "button":
                        self._send_udp_packet(res["packet"], force=True)
                return 0
            if msg == WM_APP_TRIP_CIRCUIT:
                log.warning(
                    "CrossScreenMouse WH_MOUSE_LL circuit breaker TRIPPED (%s); auto-unhooking to protect desktop cursor",
                    cb.reason or "hook_exception",
                )
                _sync_win32_resources()
                return 0
            if msg == WM_APP_SYNC_STATE:
                _sync_win32_resources()
                return 0
            if msg == WM_TIMER:
                now = time.monotonic()
                esc_pressed = bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)
                online = bool(self._board_online)
                enabled = bool(self._enabled_fast)
                res = None
                keepalive_pkt: Optional[Dict[str, int]] = None
                with self._lock:
                    if self.state.captured:
                        if esc_pressed or not online or not enabled or cb.tripped:
                            res = self.state.force_release(now_mono=now)
                        else:
                            res = self.state.check_idle_timeout(now_mono=now)
                            if res is None:
                                keepalive_pkt = self.state.build_packet()
                if res is not None:
                    _exit_capture_cleanup(res)
                    if not online or not enabled or cb.tripped:
                        _sync_win32_resources()
                elif keepalive_pkt is not None:
                    self._send_udp_packet(keepalive_pkt, force=False)
                else:
                    _ensure_timer_stopped()
                return 0
            return user32.DefWindowProcW(cur_hwnd, msg, wparam, lparam)

        wnd_cb = WNDPROC(_wnd_proc)
        hook_cb = HOOKPROC(_hook_proc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = wnd_cb
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        try:
            hwnd = user32.CreateWindowExW(0, cls_name, "", 0, 0, 0, 0, 0, HWND_MESSAGE, None, hinst, None)
            if not hwnd:
                log.warning("CrossScreenMouse failed to create message window")
                return
            self._hwnd = int(hwnd)
            self._running = True
            self._hwnd_ready.set()
            _sync_win32_resources()
            log.info(
                "CrossScreenMouse bridge ready (on-demand hook, zero-hook when offline/uncaptured): edge=%s bounds=%s -> UDP :%d",
                self.state.portal_edge,
                (self.state.screen_left, self.state.screen_top, self.state.screen_right, self.state.screen_bottom),
                self._udp_port,
            )
            msg = wintypes.MSG()
            while not self._stop_evt.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            log.warning("CrossScreenMouse loop error: %s", exc)
        finally:
            self._running = False
            self._captured_fast = False
            self._hwnd_ready.set()
            _ensure_hook_uninstalled()
            _ensure_timer_stopped()
            _ensure_raw_input_unregistered()
            self._hwnd = 0
            if hwnd:
                try:
                    user32.DestroyWindow(hwnd)
                except Exception as exc:  # fallback(reason=best_effort_win32_hwnd_cleanup)
                    log.debug("DestroyWindow cleanup skipped: %s", exc)
            if atom:
                try:
                    user32.UnregisterClassW(cls_name, hinst)
                except Exception as exc:  # fallback(reason=best_effort_win32_class_cleanup)
                    log.debug("UnregisterClassW cleanup skipped: %s", exc)
