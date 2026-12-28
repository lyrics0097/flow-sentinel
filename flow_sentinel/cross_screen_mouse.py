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

import ctypes
from ctypes import wintypes
import json
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("flow_sentinel.cross_mouse")

DEFAULT_BOARD_UDP_PORT = 8777
DEFAULT_BOARD_HOSTS: Tuple[str, ...] = ("10.136.161.1",)
BOARD_W = 640
BOARD_H = 480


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


class CrossScreenMouseBridge:
    """后台运行 Win32 跨屏鼠标桥，零侵入、支持热开关与自动安全释放。"""

    def __init__(
        self,
        *,
        board_host_fn: Optional[Callable[[], str]] = None,
        udp_port: int = DEFAULT_BOARD_UDP_PORT,
        portal_edge: str = "right",
        sensitivity: float = 0.65,
    ) -> None:
        self._board_host_fn = board_host_fn
        self._udp_port = int(udp_port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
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
        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._running: bool = False
        self._last_host: str = DEFAULT_BOARD_HOSTS[0]
        self._last_host_check_mono: float = 0.0
        self._board_online: bool = False
        self._last_send_mono: float = 0.0
        self._last_sent_pkt: Optional[Tuple[int, int, int, int, int]] = None

    def _resolve_target_host(self, now_mono: float) -> Tuple[str, bool]:
        if (now_mono - self._last_host_check_mono) >= 1.5:
            self._last_host_check_mono = now_mono
            if self._board_host_fn is not None:
                try:
                    h = str(self._board_host_fn() or "").strip()
                    if h:
                        self._last_host = h
                        self._board_online = True
                    else:
                        self._board_online = False
                except Exception as exc:  # fallback(reason=board_host_probe_failure_marks_offline)
                    log.debug("Board host probe failed in cross-screen bridge: %s", exc)
                    self._board_online = False
            else:
                self._board_online = True
        return self._last_host, self._board_online

    def _send_udp_packet(self, pkt: Dict[str, int], *, force: bool = False) -> None:
        now = time.monotonic()
        sig = (pkt["a"], pkt["x"], pkt["y"], pkt["l"], pkt["r"])
        if not force and sig == self._last_sent_pkt and (now - self._last_send_mono) < 0.08:
            return
        if not force and (now - self._last_send_mono) < 0.015 and pkt["l"] == (self._last_sent_pkt[3] if self._last_sent_pkt else 0) and pkt["r"] == (self._last_sent_pkt[4] if self._last_sent_pkt else 0):
            return
        host = self._last_host or DEFAULT_BOARD_HOSTS[0]
        try:
            raw = json.dumps(pkt, separators=(",", ":")).encode("ascii")
            self._sock.sendto(raw, (host, self._udp_port))
            self._last_send_mono = now
            self._last_sent_pkt = sig
        except OSError:
            pass

    def start(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return True
            self._stop_evt.clear()
            t = threading.Thread(target=self._win32_loop, name="flow-cross-mouse", daemon=True)
            self._thread = t
            t.start()
            return True

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            tid = self._thread_id
            if self.state.captured:
                res = self.state.force_release()
                self._send_udp_packet(res["packet"], force=True)
        if os.name == "nt" and tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception as exc:  # fallback(reason=hook_thread_already_stopped_on_wm_quit)
                log.debug("PostThreadMessageW(WM_QUIT) skipped: %s", exc)
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        try:
            self._sock.close()
        except OSError:
            pass

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        portal_edge: Optional[str] = None,
        sensitivity: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if enabled is not None:
                self.state.enabled = bool(enabled)
                if not self.state.enabled and self.state.captured:
                    res = self.state.force_release()
                    self._send_udp_packet(res["packet"], force=True)
            if portal_edge is not None:
                edge = "left" if str(portal_edge).lower() == "left" else "right"
                self.state.portal_edge = edge
                b = query_windows_portal_bounds(edge)
                self.state.update_screen_bounds(*b)
            if sensitivity is not None:
                self.state.sensitivity = max(0.15, min(3.0, float(sensitivity)))
            return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            st = self.state.get_status()
            st["running"] = bool(self._running)
            st["board_host"] = self._last_host
            st["board_online"] = bool(self._board_online)
            st["udp_port"] = self._udp_port
            return st

    def _win32_loop(self) -> None:
        """Win32 专用消息泵线程：注册 RIDEV_INPUTSINK 原始鼠标 + WH_MOUSE_LL 钩子 + Esc 逃生兜底。"""
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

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
        RIDEV_INPUTSINK = 0x00000100
        RIM_TYPEMOUSE = 0
        HWND_MESSAGE = wintypes.HWND(-3)

        LRESULT = ctypes.c_ssize_t

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", POINT),
                ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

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

        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
        user32.RegisterRawInputDevices.restype = wintypes.BOOL
        user32.GetRawInputData.argtypes = [
            wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID, ctypes.POINTER(wintypes.UINT), wintypes.UINT
        ]
        user32.GetRawInputData.restype = wintypes.UINT
        user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
        user32.KillTimer.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        user32.SetCursorPos.restype = wintypes.BOOL
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        self._thread_id = int(kernel32.GetCurrentThreadId())
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"FlowSentinelCrossMouse_{self._thread_id}"

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_INPUT:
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
                        _host, online = self._resolve_target_host(now)
                        pt = POINT()
                        user32.GetCursorPos(ctypes.byref(pt))
                        with self._lock:
                            res = self.state.process_raw_delta(
                                dx,
                                dy,
                                cursor_x=int(pt.x),
                                cursor_y=int(pt.y),
                                board_online=online,
                                now_mono=now,
                            )
                        ev = res.get("event")
                        if ev == "enter":
                            ax, ay = res["anchor"]
                            user32.SetCursorPos(int(ax), int(ay))
                            self._send_udp_packet(res["packet"], force=True)
                        elif ev == "move":
                            self._send_udp_packet(res["packet"])
                        elif ev == "exit":
                            rx, ry = res["restore_pos"]
                            self._send_udp_packet(res["packet"], force=True)
                            user32.SetCursorPos(int(rx), int(ry))
                return 0
            if msg == WM_TIMER:
                now = time.monotonic()
                _host, online = self._resolve_target_host(now)
                esc_pressed = bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)
                with self._lock:
                    if self.state.captured:
                        if esc_pressed or not online or not self.state.enabled:
                            res = self.state.force_release(now_mono=now)
                        else:
                            res = self.state.check_idle_timeout(now_mono=now)
                        if res is not None:
                            rx, ry = res["restore_pos"]
                            self._send_udp_packet(res["packet"], force=True)
                            user32.SetCursorPos(int(rx), int(ry))
                        else:
                            # 定时保活心跳，防止松果端超时隐藏光标
                            self._send_udp_packet(self.state.build_packet(), force=False)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        def _hook_proc(nCode, wParam, lParam):
            if nCode >= 0:
                with self._lock:
                    cap = self.state.captured
                if cap:
                    if wParam == WM_MOUSEMOVE or wParam == WM_MOUSEWHEEL:
                        return 1
                    if wParam in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP):
                        btn = "left" if wParam in (WM_LBUTTONDOWN, WM_LBUTTONUP) else "right"
                        down = wParam in (WM_LBUTTONDOWN, WM_RBUTTONDOWN)
                        with self._lock:
                            res = self.state.process_button(btn, down)
                        if res.get("event") == "button":
                            self._send_udp_packet(res["packet"], force=True)
                        return 1
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        wnd_cb = WNDPROC(_wnd_proc)
        hook_cb = HOOKPROC(_hook_proc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = wnd_cb
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        hwnd = None
        hhook = None
        try:
            hwnd = user32.CreateWindowExW(0, cls_name, "", 0, 0, 0, 0, 0, HWND_MESSAGE, None, hinst, None)
            if not hwnd:
                log.warning("CrossScreenMouse failed to create message window")
                return
            rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)
            if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)):
                log.warning("CrossScreenMouse RegisterRawInputDevices failed")
                return
            hhook = user32.SetWindowsHookExW(WH_MOUSE_LL, hook_cb, None, 0)
            if not hhook:
                log.warning("CrossScreenMouse SetWindowsHookExW failed")
                return
            user32.SetTimer(hwnd, 1, 80, None)
            self._running = True
            log.info(
                "CrossScreenMouse bridge live: edge=%s bounds=%s -> UDP :%d",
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
            if hhook:
                try:
                    user32.UnhookWindowsHookEx(hhook)
                except Exception as exc:  # fallback(reason=best_effort_win32_hook_cleanup)
                    log.debug("UnhookWindowsHookEx cleanup skipped: %s", exc)
            if hwnd:
                try:
                    user32.KillTimer(hwnd, 1)
                    user32.DestroyWindow(hwnd)
                except Exception as exc:  # fallback(reason=best_effort_win32_hwnd_cleanup)
                    log.debug("DestroyWindow cleanup skipped: %s", exc)
            if atom:
                try:
                    user32.UnregisterClassW(cls_name, hinst)
                except Exception as exc:  # fallback(reason=best_effort_win32_class_cleanup)
                    log.debug("UnregisterClassW cleanup skipped: %s", exc)
