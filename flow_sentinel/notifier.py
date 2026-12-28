# -*- coding: utf-8 -*-
"""FlowSentinel 静音多端消息提醒模块（💻 Windows 无声 Toast 弹窗 + 📱 手机横幅推送）。

设计铁律：
1. **0 硬编码密钥、0 外泄凭证**：手机推送优先级自动适配
   `FLOWSENTINEL_BARK_URL` -> `FLOWSENTINEL_NTFY_URL` -> `FLOWSENTINEL_WEBHOOK_URL` ->
   可选本机脚本 Hook（`FLOWSENTINEL_LOCAL_PUSH_SCRIPT` + `FLOWSENTINEL_LOCAL_PUSH_VAULT`）-> `unconfigured`；
2. **0 黑框、0 声音、0 抢焦点**：Windows 桌面弹窗通过 `powershell.exe -EncodedCommand`
   + `CREATE_NO_WINDOW=0x08000000` 调用 WinRT `ToastNotificationManager` 并强制 `<audio silent="true"/>`；
3. **分级防轰炸冷却**：桌面弹窗默认冷却 `>= 45s`，手机推送默认冷却 `>= 180s`；
4. **严格 `dry_run` 隔离**：单测与 `simulate_scenario` 默认 `dry_run=True`，绝不向用户手机乱发测试消息。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

log = logging.getLogger("flow_sentinel.notifier")
BJT = timezone(timedelta(hours=8))

CREATE_NO_WINDOW = 0x08000000
DEFAULT_DESKTOP_COOLDOWN_S = 45.0
DEFAULT_PHONE_COOLDOWN_S = 180.0
DEFAULT_TOAST_TITLE = "松果小瑞 · 该回到学习啦"
POWERSHELL_TOAST_APP_ID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)

ENV_BARK_URL = "FLOWSENTINEL_BARK_URL"
ENV_NTFY_URL = "FLOWSENTINEL_NTFY_URL"
ENV_WEBHOOK_URL = "FLOWSENTINEL_WEBHOOK_URL"
ENV_LOCAL_PUSH_SCRIPT = "FLOWSENTINEL_LOCAL_PUSH_SCRIPT"
ENV_LOCAL_PUSH_VAULT = "FLOWSENTINEL_LOCAL_PUSH_VAULT"

CHANNEL_LABELS: Dict[str, str] = {
    "wxpusher_local": "微信推送就绪",
    "bark": "Bark 推送就绪",
    "ntfy": "ntfy 推送就绪",
    "webhook": "Webhook 推送就绪",
    "unconfigured": "待配置",
}

DesktopSenderFn = Callable[[str, str], Dict[str, Any]]
PhoneSenderFn = Callable[[str, str, str], Dict[str, Any]]


def _now_iso() -> str:
    return datetime.now(tz=BJT).isoformat(timespec="seconds")


def _clean_single_line(text: str, *, max_len: int = 240) -> str:
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]+", " ", str(text or ""))
    cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split()).strip()
    return cleaned[:max_len]


def _friendly_window_name(os_context: Optional[Mapping[str, Any]]) -> str:
    if not os_context:
        return "当前学习窗口"
    wt = _clean_single_line(str(os_context.get("window_title") or ""), max_len=80)
    pn = _clean_single_line(str(os_context.get("process_name") or ""), max_len=48)
    low_pn = pn.lower()
    if low_pn == "code.exe" or "visual studio code" in wt.lower():
        return "VS Code"
    if low_pn in ("winword.exe", "wps.exe"):
        return "文档编辑"
    if wt:
        short = re.sub(
            r"\s*[-—|]\s*(Visual Studio Code|Google Chrome|Microsoft Edge|Mozilla Firefox|WPS.*|Word)$",
            "",
            wt,
            flags=re.I,
        ).strip()
        if short:
            return short[:20]
    if pn:
        return re.sub(r"\.exe$", "", pn, flags=re.I)[:18]
    return "当前学习窗口"


def compose_distraction_message(
    state: str,
    os_context: Optional[Mapping[str, Any]] = None,
    *,
    distraction_seconds: float = 20.0,
    persona: str = "sharp",
) -> Tuple[str, str]:
    """构造结合前台窗口名与实锤持续秒数的无声弹窗 / 手机推送文案。"""
    st = (state or "PHONE_ALERT").strip().upper()
    win_name = _friendly_window_name(os_context)
    secs = max(1, int(round(float(distraction_seconds or 20.0))))
    p = (persona or "sharp").strip().lower()

    if st == "DROWSY":
        if p == "gentle":
            msg = f"【松果小瑞提醒】{win_name} 还在等你呢，已连续确认犯困打盹 {secs} 秒，起来喝口温水透透气吧！"
        elif p == "mentor":
            msg = f"【松果小瑞提醒】{win_name} 仍在进行中，已连续确认疲劳打盹 {secs} 秒，建议起身活动三分钟恢复专注。"
        else:
            msg = f"【松果小瑞提醒】{win_name} 还开着呢，已连续确认犯困打盹 {secs} 秒，快起身拉伸一下回到学习吧！"
        return DEFAULT_TOAST_TITLE, msg

    if p == "gentle":
        msg = f"【松果小瑞提醒】{win_name} 还开着呢，已连续确认走神刷手机 {secs} 秒，先放下手机一起回到学习吧！"
    elif p == "mentor":
        msg = f"【松果小瑞提醒】{win_name} 处于挂起状态，已连续确认走神刷手机 {secs} 秒，建议放下手机恢复心流。"
    else:
        msg = f"【松果小瑞提醒】{win_name} 还开着呢，已连续确认走神刷手机 {secs} 秒，放下手机回到学习吧！"
    return DEFAULT_TOAST_TITLE, msg


def build_winrt_toast_xml(title: str, body: str) -> str:
    """生成严格无声（`<audio silent="true"/>`）的 Windows WinRT Toast XML。"""
    safe_title = xml_escape(_clean_single_line(title or DEFAULT_TOAST_TITLE, max_len=80))
    safe_body = xml_escape(_clean_single_line(body or "确认持续走神，回到学习吧！", max_len=240))
    return (
        '<toast duration="short">'
        "<visual>"
        '<binding template="ToastGeneric">'
        f"<text>{safe_title}</text>"
        f"<text>{safe_body}</text>"
        "</binding>"
        "</visual>"
        '<audio silent="true"/>'
        "</toast>"
    )


def build_winrt_toast_ps_script(
    title: str,
    body: str,
    *,
    app_id: str = POWERSHELL_TOAST_APP_ID,
) -> Tuple[str, str]:
    """生成零注入风险的静默 PowerShell WinRT Toast 脚本（XML 经 Base64 UTF-8 安全透传）。"""
    toast_xml = build_winrt_toast_xml(title, body)
    xml_b64 = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")
    app_b64 = base64.b64encode((app_id or POWERSHELL_TOAST_APP_ID).encode("utf-8")).decode("ascii")
    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        f"$xmlText = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))\n"
        f"$appId = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{app_b64}'))\n"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        "$xml.LoadXml($xmlText)\n"
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml\n"
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)\n"
        "$notifier.Show($toast)\n"
    )
    return ps_script, toast_xml


def encode_powershell_command(ps_script: str) -> str:
    """将 PowerShell 脚本文本编码为 `-EncodedCommand` 所需的 UTF-16LE Base64。"""
    return base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")


def _mask_url_host(url: str) -> str:
    try:
        parsed = urlparse(url)
        if parsed.scheme and parsed.hostname:
            return f"{parsed.scheme}://{parsed.hostname}"
    except ValueError:
        pass
    return "configured-url"


def _is_http_url(raw: str) -> bool:
    s = (raw or "").strip()
    if not s:
        return False
    try:
        parsed = urlparse(s)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


def _resolve_python_console_exe() -> str:
    cur = Path(sys.executable)
    if os.name == "nt" and cur.name.lower() == "pythonw.exe":
        cand = cur.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def default_wx_send_script_path() -> Path:
    raw = str(os.environ.get(ENV_LOCAL_PUSH_SCRIPT) or "").strip()
    return Path(raw) if raw else Path()


def default_wxpusher_vault_path() -> Path:
    raw = str(os.environ.get(ENV_LOCAL_PUSH_VAULT) or "").strip()
    return Path(raw) if raw else Path()


def detect_phone_push_channel(
    env: Optional[Mapping[str, str]] = None,
    *,
    wx_script_path: Optional[Path] = None,
    wx_vault_path: Optional[Path] = None,
    allow_local_wxpusher: bool = True,
) -> Dict[str, Any]:
    """按优先级只读探测可用手机推送通道（`<0.5ms`，绝不外泄密钥/完整 URL）。"""
    src = os.environ if env is None else env
    for env_key, ch_name in (
        (ENV_BARK_URL, "bark"),
        (ENV_NTFY_URL, "ntfy"),
        (ENV_WEBHOOK_URL, "webhook"),
    ):
        val = str(src.get(env_key) or "").strip()
        if _is_http_url(val):
            return {
                "channel": ch_name,
                "label": CHANNEL_LABELS[ch_name],
                "ready": True,
                "target_masked": _mask_url_host(val),
                "_endpoint": val,
            }

    if allow_local_wxpusher:
        raw_script = str(src.get(ENV_LOCAL_PUSH_SCRIPT) or "").strip()
        raw_vault = str(src.get(ENV_LOCAL_PUSH_VAULT) or "").strip()
        script_p = Path(wx_script_path) if wx_script_path is not None else (Path(raw_script) if raw_script else None)
        vault_p = Path(wx_vault_path) if wx_vault_path is not None else (Path(raw_vault) if raw_vault else None)
        try:
            script_ok = bool(script_p and script_p.is_file())
            vault_ok = bool(vault_p and vault_p.is_file() and vault_p.stat().st_size > 0)
        except OSError:
            script_ok = False
            vault_ok = False
        if script_ok and vault_ok:
            return {
                "channel": "wxpusher_local",
                "label": CHANNEL_LABELS["wxpusher_local"],
                "ready": True,
                "target_masked": "local_push:wxpusher",
                "_script_path": str(script_p),
            }

    return {
        "channel": "unconfigured",
        "label": CHANNEL_LABELS["unconfigured"],
        "ready": False,
        "target_masked": "",
    }


def _send_windows_silent_toast(title: str, body: str, *, timeout_s: float = 8.0) -> Dict[str, Any]:
    if os.name != "nt":
        return {
            "sent": False,
            "detail": "非 Windows 环境，已优雅降级跳过桌面 Toast",
        }
    ps_script, _toast_xml = build_winrt_toast_ps_script(title, body)
    encoded = encode_powershell_command(ps_script)
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        encoded,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0:
            return {"sent": True, "detail": "已静默弹出 Windows 桌面无声通知"}
        err_brief = _clean_single_line(proc.stderr or proc.stdout or f"rc={proc.returncode}", max_len=120)
        return {"sent": False, "detail": f"Windows Toast 执行失败: {err_brief}"}
    except subprocess.TimeoutExpired:
        return {"sent": False, "detail": "Windows Toast 执行超时，已跳过"}
    except Exception as exc:
        log.warning("Windows silent toast failed gracefully: %s", exc)
        return {"sent": False, "detail": f"Windows Toast 不可用: {type(exc).__name__}"}


def _send_phone_via_wxpusher_local(
    script_path: Path,
    message: str,
    *,
    timeout_s: float = 10.0,
) -> Dict[str, Any]:
    py_exe = _resolve_python_console_exe()
    cmd = [
        py_exe,
        str(script_path),
        "--channel",
        "wxpusher",
        "--no-fallback-desktop",
        "--json",
        "--text",
        _clean_single_line(message, max_len=280),
    ]
    run_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_s,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        proc = subprocess.run(cmd, **run_kwargs)
        raw_out = (proc.stdout or "").strip()
        parsed: Dict[str, Any] = {}
        if raw_out:
            try:
                parsed = json.loads(raw_out.splitlines()[-1])
            except json.JSONDecodeError:
                parsed = {}
        if proc.returncode == 0 and parsed.get("ok", True):
            return {"sent": True, "detail": "已通过本机 WxPusher 静默送达手机提醒"}
        err_code = str(parsed.get("error_code") or "")
        err_msg = _clean_single_line(str(parsed.get("error") or f"rc={proc.returncode}"), max_len=120)
        detail = f"本机 WxPusher 发送未成功({err_code or err_msg})"
        return {"sent": False, "detail": detail}
    except subprocess.TimeoutExpired:
        return {"sent": False, "detail": "本机 WxPusher 发送超时（10s）"}
    except Exception as exc:
        log.warning("wxpusher_local push failed gracefully: %s", exc)
        return {"sent": False, "detail": f"本机 WxPusher 通道调用异常: {type(exc).__name__}"}


def _send_phone_via_http(
    channel: str,
    endpoint_url: str,
    title: str,
    message: str,
    *,
    timeout_s: float = 8.0,
) -> Dict[str, Any]:
    clean_title = _clean_single_line(title or DEFAULT_TOAST_TITLE, max_len=80)
    clean_msg = _clean_single_line(message, max_len=280)
    masked = _mask_url_host(endpoint_url)

    if channel == "bark":
        payload = json.dumps(
            {"title": clean_title, "body": clean_msg, "group": "FlowSentinel"},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
    elif channel == "ntfy":
        payload = clean_msg.encode("utf-8")
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": "FlowSentinel Reminder",
        }
    else:
        payload = json.dumps(
            {
                "title": clean_title,
                "message": clean_msg,
                "source": "FlowSentinel",
                "timestamp": _now_iso(),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}

    req = urllib.request.Request(endpoint_url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200) or 200)
        if 200 <= status < 300:
            return {"sent": True, "detail": f"已通过 {channel} ({masked}) 送达手机提醒"}
        return {"sent": False, "detail": f"{channel} 通道返回 HTTP {status}"}
    except urllib.error.HTTPError as exc:
        return {"sent": False, "detail": f"{channel} 通道 HTTP {exc.code}"}
    except Exception as exc:
        log.warning("HTTP phone push (%s) failed gracefully: %s", channel, exc)
        return {"sent": False, "detail": f"{channel} 通道请求失败: {type(exc).__name__}"}


class SilentNotifier:
    """线程安全静音多端消息提醒调度器（带分级冷却防轰炸 + 严格 `dry_run` 隔离）。"""

    def __init__(
        self,
        *,
        env: Optional[Mapping[str, str]] = None,
        wx_script_path: Optional[Path] = None,
        wx_vault_path: Optional[Path] = None,
        allow_local_wxpusher: bool = True,
        desktop_sender: Optional[DesktopSenderFn] = None,
        phone_sender: Optional[PhoneSenderFn] = None,
        clock_fn: Optional[Callable[[], float]] = None,
        force_dry_run: bool = False,
    ) -> None:
        self._env = env
        self._wx_script_path = wx_script_path
        self._wx_vault_path = wx_vault_path
        self._allow_local_wxpusher = bool(allow_local_wxpusher)
        self._desktop_sender = desktop_sender
        self._phone_sender = phone_sender
        self._clock_fn = clock_fn or time.monotonic
        self.force_dry_run = bool(force_dry_run)

        self._lock = threading.RLock()
        self._last_desktop_ts: float = -1e9
        self._last_phone_ts: float = -1e9
        self._desktop_sent_count: int = 0
        self._phone_sent_count: int = 0
        self._last_notified_at: str = ""

    def get_channel_info(self) -> Dict[str, Any]:
        info = detect_phone_push_channel(
            env=self._env,
            wx_script_path=self._wx_script_path,
            wx_vault_path=self._wx_vault_path,
            allow_local_wxpusher=self._allow_local_wxpusher,
        )
        return {
            "channel": info["channel"],
            "label": info["label"],
            "ready": bool(info["ready"]),
            "target_masked": info.get("target_masked", ""),
        }

    def get_status(
        self,
        *,
        silent_mode: bool = False,
        desktop_popup_enabled: bool = True,
        phone_push_enabled: bool = True,
        desktop_notify_cooldown_s: int = int(DEFAULT_DESKTOP_COOLDOWN_S),
        phone_notify_cooldown_s: int = int(DEFAULT_PHONE_COOLDOWN_S),
    ) -> Dict[str, Any]:
        ch = self.get_channel_info()
        with self._lock:
            return {
                "silent_mode": bool(silent_mode),
                "desktop_popup_enabled": bool(desktop_popup_enabled),
                "phone_push_enabled": bool(phone_push_enabled),
                "phone_push_channel": ch["channel"],
                "phone_push_channel_label": ch["label"],
                "phone_push_ready": bool(ch["ready"]),
                "desktop_sent_count": self._desktop_sent_count,
                "phone_sent_count": self._phone_sent_count,
                "last_notified_at": self._last_notified_at,
                "desktop_notify_cooldown_s": int(desktop_notify_cooldown_s),
                "phone_notify_cooldown_s": int(phone_notify_cooldown_s),
            }

    def send_desktop_popup(
        self,
        title: str,
        body: str,
        *,
        dry_run: bool = False,
        respect_cooldown: bool = True,
        cooldown_s: float = DEFAULT_DESKTOP_COOLDOWN_S,
    ) -> Dict[str, Any]:
        eff_dry = bool(dry_run or self.force_dry_run)
        now = float(self._clock_fn())
        cd = max(1.0, float(cooldown_s))
        toast_xml = build_winrt_toast_xml(title, body)

        with self._lock:
            elapsed = now - self._last_desktop_ts
            if respect_cooldown and elapsed < cd:
                return {
                    "attempted": False,
                    "sent": False,
                    "dry_run": eff_dry,
                    "cooldown_suppressed": True,
                    "cooldown_remaining_s": round(cd - elapsed, 1),
                    "detail": f"电脑弹窗冷却中（剩余 {int(round(cd - elapsed))}s），防轰炸已跳过",
                }
            if eff_dry:
                if respect_cooldown:
                    self._last_desktop_ts = now
                return {
                    "attempted": True,
                    "sent": False,
                    "dry_run": True,
                    "cooldown_suppressed": False,
                    "detail": "dry_run 模拟电脑无声弹窗（未真实弹窗）",
                    "toast_xml": toast_xml,
                }

        if self._desktop_sender is not None:
            res = dict(self._desktop_sender(title, body) or {})
            sent = bool(res.get("sent", False))
            detail = str(res.get("detail") or ("已发送电脑无声弹窗" if sent else "电脑无声弹窗未送达"))
        else:
            res = _send_windows_silent_toast(title, body)
            sent = bool(res.get("sent", False))
            detail = str(res.get("detail") or "")

        with self._lock:
            if sent:
                self._desktop_sent_count += 1
                self._last_notified_at = _now_iso()
                if respect_cooldown:
                    self._last_desktop_ts = now

        return {
            "attempted": True,
            "sent": sent,
            "dry_run": False,
            "cooldown_suppressed": False,
            "detail": detail,
        }

    def send_phone_push(
        self,
        title: str,
        message: str,
        *,
        dry_run: bool = False,
        respect_cooldown: bool = True,
        cooldown_s: float = DEFAULT_PHONE_COOLDOWN_S,
    ) -> Dict[str, Any]:
        eff_dry = bool(dry_run or self.force_dry_run)
        now = float(self._clock_fn())
        cd = max(1.0, float(cooldown_s))

        raw_info = detect_phone_push_channel(
            env=self._env,
            wx_script_path=self._wx_script_path,
            wx_vault_path=self._wx_vault_path,
            allow_local_wxpusher=self._allow_local_wxpusher,
        )
        channel = str(raw_info["channel"])
        ready = bool(raw_info["ready"])

        if not ready or channel == "unconfigured":
            return {
                "attempted": False,
                "sent": False,
                "dry_run": eff_dry,
                "channel": "unconfigured",
                "cooldown_suppressed": False,
                "detail": "手机推送通道未配置，已安全降级不报错",
            }

        with self._lock:
            elapsed = now - self._last_phone_ts
            if respect_cooldown and elapsed < cd:
                return {
                    "attempted": False,
                    "sent": False,
                    "dry_run": eff_dry,
                    "channel": channel,
                    "cooldown_suppressed": True,
                    "cooldown_remaining_s": round(cd - elapsed, 1),
                    "detail": f"手机推送冷却中（剩余 {int(round(cd - elapsed))}s），防轰炸已跳过",
                }
            if eff_dry:
                if respect_cooldown:
                    self._last_phone_ts = now
                return {
                    "attempted": True,
                    "sent": False,
                    "dry_run": True,
                    "channel": channel,
                    "cooldown_suppressed": False,
                    "detail": f"dry_run 模拟手机推送（通道 {channel}，未真发消息）",
                }

        if self._phone_sender is not None:
            res = dict(self._phone_sender(channel, title, message) or {})
            sent = bool(res.get("sent", False))
            detail = str(res.get("detail") or (f"已通过 {channel} 发送手机推送" if sent else "手机推送未送达"))
        elif channel == "wxpusher_local":
            res = _send_phone_via_wxpusher_local(Path(raw_info["_script_path"]), message)
            sent = bool(res.get("sent", False))
            detail = str(res.get("detail") or "")
        else:
            res = _send_phone_via_http(channel, str(raw_info["_endpoint"]), title, message)
            sent = bool(res.get("sent", False))
            detail = str(res.get("detail") or "")

        with self._lock:
            if sent:
                self._phone_sent_count += 1
                self._last_notified_at = _now_iso()
                if respect_cooldown:
                    self._last_phone_ts = now

        return {
            "attempted": True,
            "sent": sent,
            "dry_run": False,
            "channel": channel,
            "cooldown_suppressed": False,
            "detail": detail,
        }

    def notify_distraction(
        self,
        *,
        state: str,
        os_context: Optional[Mapping[str, Any]] = None,
        distraction_seconds: float = 20.0,
        persona: str = "sharp",
        desktop_popup_enabled: bool = True,
        phone_push_enabled: bool = True,
        desktop_cooldown_s: float = DEFAULT_DESKTOP_COOLDOWN_S,
        phone_cooldown_s: float = DEFAULT_PHONE_COOLDOWN_S,
        dry_run: bool = False,
        message_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        title, default_msg = compose_distraction_message(
            state,
            os_context,
            distraction_seconds=distraction_seconds,
            persona=persona,
        )
        msg = _clean_single_line(message_override, max_len=280) if message_override else default_msg

        if desktop_popup_enabled:
            desktop_res = self.send_desktop_popup(
                title,
                msg,
                dry_run=dry_run,
                respect_cooldown=True,
                cooldown_s=desktop_cooldown_s,
            )
        else:
            desktop_res = {
                "attempted": False,
                "sent": False,
                "dry_run": bool(dry_run or self.force_dry_run),
                "cooldown_suppressed": False,
                "detail": "电脑无声弹窗已关闭",
            }

        if phone_push_enabled:
            phone_res = self.send_phone_push(
                title,
                msg,
                dry_run=dry_run,
                respect_cooldown=True,
                cooldown_s=phone_cooldown_s,
            )
        else:
            ch = self.get_channel_info()["channel"]
            phone_res = {
                "attempted": False,
                "sent": False,
                "dry_run": bool(dry_run or self.force_dry_run),
                "channel": ch,
                "cooldown_suppressed": False,
                "detail": "手机推送提醒已关闭",
            }

        return {
            "ok": True,
            "title": title,
            "message": msg,
            "dry_run": bool(dry_run or self.force_dry_run),
            "desktop": desktop_res,
            "phone": phone_res,
            "timestamp": _now_iso(),
        }

    def test_notify(
        self,
        *,
        channel: str = "both",
        message: Optional[str] = None,
        persona: str = "sharp",
        os_context: Optional[Mapping[str, Any]] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        ch = (channel or "both").strip().lower()
        if ch not in ("desktop", "phone", "both"):
            raise ValueError("channel 必须为 desktop | phone | both 之一")

        title = DEFAULT_TOAST_TITLE
        if message and _clean_single_line(message):
            body = _clean_single_line(message, max_len=280)
        else:
            win_name = _friendly_window_name(os_context)
            body = f"【松果小瑞试推提醒】无声多端提醒链路已就绪，{win_name} 专注护航中，走神确认后将按此通道温和提醒你！"

        ch_info = self.get_channel_info()
        desktop_res: Dict[str, Any] = {
            "attempted": False,
            "sent": False,
            "dry_run": bool(dry_run or self.force_dry_run),
            "detail": "未请求桌面通道",
        }
        phone_res: Dict[str, Any] = {
            "attempted": False,
            "sent": False,
            "dry_run": bool(dry_run or self.force_dry_run),
            "channel": ch_info["channel"],
            "detail": "未请求手机通道",
        }

        if ch in ("desktop", "both"):
            desktop_res = self.send_desktop_popup(
                title,
                body,
                dry_run=dry_run,
                respect_cooldown=False,
            )
        if ch in ("phone", "both"):
            phone_res = self.send_phone_push(
                title,
                body,
                dry_run=dry_run,
                respect_cooldown=False,
            )

        if ch == "desktop":
            overall_sent = bool(desktop_res["sent"])
            summary = str(desktop_res["detail"])
        elif ch == "phone":
            overall_sent = bool(phone_res["sent"])
            summary = str(phone_res["detail"])
        else:
            overall_sent = bool(desktop_res["sent"] or phone_res["sent"])
            summary = f"电脑：{desktop_res['detail']}；手机：{phone_res['detail']}"

        return {
            "ok": True,
            "channel": ch,
            "dry_run": bool(dry_run or self.force_dry_run),
            "sent": overall_sent,
            "message": summary,
            "detail": summary,
            "desktop": desktop_res,
            "phone": phone_res,
            "timestamp": _now_iso(),
        }
