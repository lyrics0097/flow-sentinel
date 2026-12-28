# -*- coding: utf-8 -*-
"""松果 CAM `:8776` 实时流代理 + 零开销嗅探缓存 + 无冲突热拍客户端（FlowSentinel）。

复用板端常驻 `cam_stream_daemon.py`（监听 `:8776`：默认 USB RNDIS `10.136.161.1:8776`，Wi-Fi IP 通过环境变量 `PINEACAM_HOST` 指定）：
1. 强制直连绕过系统代理，确保 USB-C RNDIS 与局域网直通；
2. `get_camera_status()` 离线安全返回 `{ok: True, online: False}` 永不抛 500；
3. `open_mjpeg_stream()` 在代理实时流的同时零开销嗅探最新完整 JPEG 帧缓存（TTL 2.5s），
   供 `/api/monitor/tick` 毫秒级复用且绝不重复占板端相机；
4. `capture_snapshot()` 热拍不断流，离线抛出 `BoardCameraOfflineError`（路由转 HTTP 503）。
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

log = logging.getLogger("flow_sentinel.board_camera")

DEFAULT_BOARD_PORT = 8776
DEFAULT_BOARD_HOSTS: Tuple[str, ...] = ("10.136.161.1",)
ENV_PINEACAM_HOST = "PINEACAM_HOST"
DEFAULT_PROBE_TIMEOUT_S = 0.8
STREAM_CACHE_TTL_S = 2.5
MAX_MJPEG_SNIFF_BUFFER_BYTES = 512 * 1024


class BoardCameraOfflineError(RuntimeError):
    """松果 CAM 板端流媒体服务离线或不可达（路由层映射为 HTTP 503）。"""


def _direct_opener() -> urllib.request.OpenerDirector:
    """强制直连（绕过系统代理），确保 USB-C RNDIS 与局域网直通。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _normalize_daemon_url(raw: str, default_port: int = DEFAULT_BOARD_PORT) -> str:
    s = (raw or "").strip().rstrip("/")
    if not s:
        return ""
    if "://" not in s:
        if ":" in s:
            return f"http://{s}"
        return f"http://{s}:{default_port}"
    parsed = urlparse(s)
    if parsed.port is None and parsed.hostname:
        scheme = parsed.scheme or "http"
        return f"{scheme}://{parsed.hostname}:{default_port}"
    return s


def resolve_camera_candidate_urls(
    hosts: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    default_port: int = DEFAULT_BOARD_PORT,
) -> List[str]:
    """按优先级解析松果 `:8776` 候选地址：`PINEACAM_HOST` -> `10.136.161.1`（出厂 USB RNDIS 默认地址）。"""
    src_env = os.environ if env is None else env
    raw_items: List[str] = []

    if hosts is not None:
        raw_items.extend(hosts)
    else:
        env_host = (src_env.get(ENV_PINEACAM_HOST) or "").strip()
        if env_host:
            for part in env_host.split(","):
                if part.strip():
                    raw_items.append(part.strip())
        raw_items.extend(DEFAULT_BOARD_HOSTS)

    urls: List[str] = []
    seen = set()
    for item in raw_items:
        norm = _normalize_daemon_url(item, default_port=default_port)
        if norm and norm not in seen:
            seen.add(norm)
            urls.append(norm)
    return urls


def _probe_single_health(
    base_url: str,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    opener: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    url = f"{base_url.rstrip('/')}/health"
    op = opener or _direct_opener()
    req = urllib.request.Request(url, method="GET")
    try:
        with op.open(req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("ok", True) is not False:
                return data
            return None
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError):
        return None


class BoardCameraClient:
    """松果 CAM `:8776` 线程安全实时流代理 + 零开销帧缓存 + 热拍客户端。"""

    def __init__(
        self,
        *,
        candidate_urls: Optional[Sequence[str]] = None,
        probe_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        cache_ttl_s: float = STREAM_CACHE_TTL_S,
        opener: Optional[Any] = None,
        status_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        stream_fn: Optional[Callable[[], Iterator[bytes]]] = None,
        snapshot_fn: Optional[Callable[..., Tuple[bytes, Dict[str, Any]]]] = None,
        release_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        watch_frame_fn: Optional[Callable[[], Optional[bytes]]] = None,
        pet_push_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
        pet_status_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        clock_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self._explicit_urls = list(candidate_urls) if candidate_urls is not None else None
        self._probe_timeout_s = max(0.1, float(probe_timeout_s))
        self._cache_ttl_s = max(0.2, float(cache_ttl_s))
        self._opener = opener
        self._status_fn = status_fn
        self._stream_fn = stream_fn
        self._snapshot_fn = snapshot_fn
        self._release_fn = release_fn
        self._watch_frame_fn = watch_frame_fn
        self._pet_push_fn = pet_push_fn
        self._pet_status_fn = pet_status_fn
        self._clock = clock_fn or time.monotonic

        self._lock = threading.RLock()
        self._last_online_url: str = ""
        self._last_probe_offline_mono: float = 0.0
        self._last_idle_no_stream_mono: float = 0.0
        self._cached_jpeg: Optional[bytes] = None
        self._cached_mono: float = 0.0
        self._last_pet_push_key: Optional[Tuple[Any, ...]] = None
        self._last_pet_push_state: str = ""
        self._last_pet_push_mono: float = -1e9
        self._last_pet_synced: bool = False
        self._last_pet_offline_mono: float = -1e9

    def _ordered_urls(self) -> List[str]:
        urls = resolve_camera_candidate_urls(self._explicit_urls)
        with self._lock:
            last = self._last_online_url
        if last and last in urls:
            urls.remove(last)
            urls.insert(0, last)
        return urls

    def cache_frame(self, jpeg_bytes: bytes) -> None:
        if (
            jpeg_bytes
            and len(jpeg_bytes) >= 512
            and jpeg_bytes.startswith(b"\xff\xd8")
            and jpeg_bytes.endswith(b"\xff\xd9")
        ):
            with self._lock:
                self._cached_jpeg = jpeg_bytes
                self._cached_mono = time.monotonic()

    def clear_cache(self) -> None:
        with self._lock:
            self._cached_jpeg = None
            self._cached_mono = 0.0

    def get_cached_frame(self, max_age_s: Optional[float] = None) -> Optional[bytes]:
        ttl = self._cache_ttl_s if max_age_s is None else max(0.0, float(max_age_s))
        with self._lock:
            if self._cached_jpeg is None:
                return None
            if (time.monotonic() - self._cached_mono) > ttl:
                return None
            return self._cached_jpeg

    def _cached_age_ms(self) -> Optional[float]:
        with self._lock:
            if self._cached_jpeg is None:
                return None
            age = time.monotonic() - self._cached_mono
            if age > self._cache_ttl_s:
                return None
            return round(age * 1000.0, 1)

    def _probe_active_daemon(self, timeout_s: Optional[float] = None) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        to = self._probe_timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        for url in self._ordered_urls():
            health = _probe_single_health(url, timeout_s=to, opener=self._opener)
            if health is not None:
                with self._lock:
                    self._last_online_url = url
                    self._last_probe_offline_mono = 0.0
                return url, health
        with self._lock:
            self._last_probe_offline_mono = time.monotonic()
        return None, None

    def get_camera_status(self, *, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        if self._status_fn is not None:
            try:
                res = dict(self._status_fn() or {})
                res.setdefault("ok", True)
                res.setdefault("online", False)
                res.setdefault("stream_url", "/api/camera/stream")
                return res
            except Exception as exc:
                log.warning("Custom camera status_fn error: %s", exc)
                return {
                    "ok": True,
                    "online": False,
                    "streaming": False,
                    "cam_open": False,
                    "fps": 0.0,
                    "host": "",
                    "base_url": "",
                    "stream_url": "/api/camera/stream",
                    "cached_frame_age_ms": self._cached_age_ms(),
                }

        try:
            base_url, health = self._probe_active_daemon(timeout_s=timeout_s)
        except Exception as exc:
            log.warning("Board camera status probe error: %s", exc)
            base_url, health = None, None

        if not base_url or not isinstance(health, dict):
            return {
                "ok": True,
                "online": False,
                "streaming": False,
                "cam_open": False,
                "fps": 0.0,
                "host": "",
                "base_url": "",
                "stream_url": "/api/camera/stream",
                "cached_frame_age_ms": self._cached_age_ms(),
            }

        parsed = urlparse(base_url)
        return {
            "ok": True,
            "online": True,
            "streaming": bool(health.get("streaming", False)),
            "cam_open": bool(health.get("cam_open", False)),
            "fps": round(float(health.get("fps", 0.0) or 0.0), 1),
            "host": parsed.hostname or "",
            "base_url": base_url,
            "stream_url": "/api/camera/stream",
            "cached_frame_age_ms": self._cached_age_ms(),
        }

    def _wrap_stream_with_sniffer(self, upstream: Iterator[bytes]) -> Iterator[bytes]:
        buf = bytearray()
        try:
            for chunk in upstream:
                if not chunk:
                    continue
                buf.extend(chunk)
                latest_frame: Optional[bytes] = None
                while True:
                    soi = buf.find(b"\xff\xd8")
                    if soi < 0:
                        if len(buf) > 4096:
                            del buf[:-2]
                        break
                    if soi > 0:
                        del buf[:soi]
                    eoi = buf.find(b"\xff\xd9", 2)
                    if eoi < 0:
                        if len(buf) > MAX_MJPEG_SNIFF_BUFFER_BYTES:
                            del buf[:]
                        break
                    latest_frame = bytes(buf[: eoi + 2])
                    del buf[: eoi + 2]
                if latest_frame is not None:
                    self.cache_frame(latest_frame)
                yield chunk
        finally:
            close_fn = getattr(upstream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    log.debug("Close upstream MJPEG stream warning: %s", exc)

    def open_mjpeg_stream(
        self,
        *,
        chunk_size: int = 16384,
        stream_timeout_s: float = 8.0,
    ) -> Iterator[bytes]:
        if self._stream_fn is not None:
            try:
                upstream = self._stream_fn()
            except BoardCameraOfflineError:
                raise
            except Exception as exc:
                raise BoardCameraOfflineError(f"松果 CAM 实时流打开失败: {exc}") from exc
            return self._wrap_stream_with_sniffer(upstream)

        base_url, _health = self._probe_active_daemon()
        if not base_url:
            raise BoardCameraOfflineError("松果 CAM 未连接或 `:8776` 实时流服务离线，请检查 USB-C / Wi-Fi 连接")

        stream_url = f"{base_url.rstrip('/')}/stream"
        if self._opener is not None:
            req = urllib.request.Request(stream_url, method="GET")
            try:
                resp = self._opener.open(req, timeout=stream_timeout_s)
                if getattr(resp, "status", 200) != 200:
                    resp.close()
                    raise BoardCameraOfflineError(f"松果实时流返回 HTTP {getattr(resp, 'status', 503)}")
            except BoardCameraOfflineError:
                raise
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                raise BoardCameraOfflineError(f"连接松果实时流失败 ({stream_url}): {exc}") from exc

            def _gen_opener() -> Iterator[bytes]:
                try:
                    while True:
                        chunk = resp.read1(chunk_size) if hasattr(resp, "read1") else resp.read(chunk_size)
                        if not chunk:
                            break
                        yield chunk
                except (OSError, TimeoutError):
                    pass
                finally:
                    try:
                        resp.close()
                    except Exception as exc:
                        log.debug("Close opener stream resp warning: %s", exc)

            return self._wrap_stream_with_sniffer(_gen_opener())

        parsed = urlparse(stream_url)
        host = parsed.hostname or DEFAULT_BOARD_HOSTS[0]
        port = parsed.port or DEFAULT_BOARD_PORT
        path = parsed.path or "/stream"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        conn = http.client.HTTPConnection(host, port, timeout=stream_timeout_s)
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            resp = conn.getresponse()
            if resp.status != 200:
                err_body = resp.read(512).decode("utf-8", errors="replace").strip()
                conn.close()
                raise BoardCameraOfflineError(f"松果实时流启动失败 (HTTP {resp.status}): {err_body[:160]}")
        except BoardCameraOfflineError:
            raise
        except (http.client.HTTPException, OSError, TimeoutError) as exc:
            try:
                conn.close()
            except OSError:
                pass
            raise BoardCameraOfflineError(f"连接松果实时流失败 ({stream_url}): {exc}") from exc

        def _gen_http() -> Iterator[bytes]:
            try:
                while True:
                    chunk = resp.read1(chunk_size) if hasattr(resp, "read1") else resp.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
            except (http.client.HTTPException, OSError, TimeoutError):
                pass
            finally:
                try:
                    resp.close()
                except Exception as exc:
                    log.debug("Close HTTP stream resp warning: %s", exc)
                try:
                    conn.close()
                except Exception as exc:
                    log.debug("Close HTTP stream conn warning: %s", exc)

        return self._wrap_stream_with_sniffer(_gen_http())

    def capture_snapshot(
        self,
        *,
        quality: int = 84,
        width: int = 1280,
        height: int = 720,
        timeout_s: float = 3.5,
    ) -> Tuple[bytes, Dict[str, Any]]:
        q = max(50, min(95, int(quality)))
        w = max(320, min(2560, int(width)))
        h = max(240, min(1440, int(height)))

        if self._snapshot_fn is not None:
            try:
                jpg, meta = self._snapshot_fn(quality=q, width=w, height=h)
            except BoardCameraOfflineError:
                raise
            except Exception as exc:
                raise BoardCameraOfflineError(f"松果热拍失败: {exc}") from exc
            if not jpg or len(jpg) < 128:
                raise BoardCameraOfflineError("松果热拍返回空图像")
            self.cache_frame(jpg)
            return jpg, dict(meta or {})

        op = self._opener or _direct_opener()
        errors: List[str] = []
        for base_url in self._ordered_urls():
            url = f"{base_url.rstrip('/')}/snapshot?quality={q}&width={w}&height={h}"
            t0 = time.perf_counter()
            req = urllib.request.Request(url, method="GET")
            try:
                with op.open(req, timeout=timeout_s) as resp:
                    status = getattr(resp, "status", 200)
                    if status != 200:
                        errors.append(f"{base_url}: HTTP {status}")
                        continue
                    jpeg_bytes = resp.read()
                    headers = getattr(resp, "headers", {}) or {}
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                errors.append(f"{base_url}: {exc}")
                continue

            if len(jpeg_bytes) < 512 or not jpeg_bytes.startswith(b"\xff\xd8") or not jpeg_bytes.endswith(b"\xff\xd9"):
                errors.append(f"{base_url}: 无效 JPEG ({len(jpeg_bytes)} B)")
                continue

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            with self._lock:
                self._last_online_url = base_url
                self._last_probe_offline_mono = 0.0
            self.cache_frame(jpeg_bytes)

            parsed = urlparse(base_url)
            meta: Dict[str, Any] = {
                "width": w,
                "height": h,
                "bytes": len(jpeg_bytes),
                "http_roundtrip_ms": elapsed_ms,
                "base_url": base_url,
                "host": parsed.hostname or "",
                "source_device": f"pineacam ({parsed.hostname or base_url})",
                "hot_capture": str(headers.get("X-Hot-Capture", "") if hasattr(headers, "get") else "") == "1",
                "quality": q,
            }
            return jpeg_bytes, meta

        detail = "；".join(errors) if errors else "无可用松果地址"
        raise BoardCameraOfflineError(f"松果 CAM 离线或热拍不可达（{detail}）")

    def get_latest_frame_fast(
        self,
        *,
        snapshot_quality: int = 68,
        offline_backoff_s: float = 3.0,
    ) -> Optional[bytes]:
        """专为 `/api/monitor/tick` (<150ms) 优化的极速取帧：
        1. 优先用注入回调；
        2. 其次零网络开销命中流嗅探缓存；
        3. 若近期刚探测离线则在退避窗内直接返回 None 绝不阻塞 tick；
        4. 否则用极短超时 (0.12s) 轻量探活并热拍。
        """
        if self._watch_frame_fn is not None:
            try:
                frame = self._watch_frame_fn()
                return bytes(frame) if frame else None
            except BoardCameraOfflineError:
                return None
            except Exception as exc:
                log.warning("Custom watch_frame_fn error: %s", exc)
                return None

        cached = self.get_cached_frame(max_age_s=self._cache_ttl_s)
        if cached is not None:
            return cached

        if self._status_fn is not None:
            st = self.get_camera_status()
            if not st.get("online"):
                return None

        if self._snapshot_fn is not None:
            try:
                jpg, _ = self.capture_snapshot(quality=snapshot_quality)
                return jpg
            except BoardCameraOfflineError:
                return None

        with self._lock:
            now_m = time.monotonic()
            if self._last_probe_offline_mono > 0.0 and (now_m - self._last_probe_offline_mono) < offline_backoff_s:
                return None
            if self._last_idle_no_stream_mono > 0.0 and (now_m - self._last_idle_no_stream_mono) < 1.5:
                return None

        base_url, health = self._probe_active_daemon(timeout_s=0.6)
        if not base_url:
            return None
        # 仅当板端相机完全未开启（既未推流也未常开感测）时跳过冷拍；pet_cam_daemon 常开 cam_open=true 时可安全热拍
        if isinstance(health, dict) and not (health.get("streaming", False) or health.get("cam_open", False)):
            with self._lock:
                self._last_idle_no_stream_mono = time.monotonic()
            return None
        try:
            jpg, _ = self.capture_snapshot(quality=snapshot_quality, timeout_s=1.5)
            return jpg
        except BoardCameraOfflineError:
            return None

    def release_camera(self, *, timeout_s: float = 2.0) -> Dict[str, Any]:
        self.clear_cache()
        if self._release_fn is not None:
            try:
                res = dict(self._release_fn() or {})
                res.setdefault("ok", True)
                res.setdefault("released", True)
                return res
            except Exception as exc:
                log.warning("Custom camera release_fn error: %s", exc)
                return {"ok": True, "released": False, "error": str(exc)}

        op = self._opener or _direct_opener()
        for base_url in self._ordered_urls():
            req = urllib.request.Request(f"{base_url.rstrip('/')}/release", data=b"", method="POST")
            try:
                with op.open(req, timeout=timeout_s) as resp:
                    if getattr(resp, "status", 200) == 200:
                        body = resp.read().decode("utf-8", errors="replace")
                        try:
                            parsed = json.loads(body)
                            released = bool(parsed.get("released", True))
                        except json.JSONDecodeError:
                            released = True
                        return {"ok": True, "released": released, "base_url": base_url}
            except (urllib.error.URLError, OSError, TimeoutError):
                continue
        return {"ok": True, "released": False, "base_url": ""}

    # ------------------------------------------------------------------ 板端实体屏小瑞协同 (POST /pet/state, GET /pet/status)
    def push_pet_state(
        self,
        *,
        visual_state: str,
        label: str = "",
        bubble_text: str = "",
        focus_minutes: float = 0.0,
        mode: str = "pc_sync",
        model_badge: str = "",
        timeout_s: float = 0.6,
        min_interval_s: float = 0.35,
        dedup_window_s: float = 2.5,
        offline_backoff_s: float = 4.0,
        force: bool = False,
    ) -> bool:
        """异步/轻量化向松果实体屏推送超萌小瑞表情（超时 0.6s、节流去重、离线静默降级绝不阻塞）。"""
        vs = str(visual_state or "focusing").strip().lower()
        lbl = str(label or "").strip()[:32]
        bub = str(bubble_text or "").strip()[:64]
        fmin = round(max(0.0, float(focus_minutes or 0.0)), 1)
        eff_mode = "standalone" if str(mode or "").strip().lower() == "standalone" else "pc_sync"
        badge = str(model_badge or "").strip()[:24]

        now = self._clock()
        key = (vs, lbl, bub, fmin, eff_mode, badge)
        with self._lock:
            state_changed = vs != self._last_pet_push_state
            if not force:
                if key == self._last_pet_push_key and (now - self._last_pet_push_mono) < dedup_window_s:
                    return self._last_pet_synced
                if (not state_changed) and (now - self._last_pet_push_mono) < min_interval_s:
                    return self._last_pet_synced
                if (now - self._last_pet_offline_mono) < offline_backoff_s and not state_changed:
                    return False

        payload: Dict[str, Any] = {
            "visual_state": vs,
            "label": lbl,
            "bubble_text": bub,
            "focus_minutes": fmin,
            "mode": eff_mode,
        }
        if badge:
            payload["model_badge"] = badge

        if self._pet_push_fn is not None:
            try:
                ok = bool(self._pet_push_fn(payload))
            except Exception as exc:
                log.debug("Custom pet_push_fn degraded: %s", exc)
                ok = False
            with self._lock:
                self._last_pet_push_key = key
                self._last_pet_push_state = vs
                self._last_pet_push_mono = now
                self._last_pet_synced = ok
                if not ok:
                    self._last_pet_offline_mono = now
            return ok

        if self._status_fn is not None:
            try:
                st = self._status_fn() or {}
                if not st.get("online"):
                    with self._lock:
                        self._last_pet_synced = False
                        self._last_pet_offline_mono = now
                    return False
            except Exception as exc:  # fallback(reason=injected_status_fn_error_treats_board_offline)
                log.debug("Board status callback failed before pet push: %s", exc)
                return False

        op = self._opener or _direct_opener()
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        to = max(0.15, min(1.5, float(timeout_s)))

        for base_url in self._ordered_urls():
            req = urllib.request.Request(
                f"{base_url.rstrip('/')}/pet/state",
                data=raw,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with op.open(req, timeout=to) as resp:
                    if getattr(resp, "status", 200) == 200:
                        with self._lock:
                            self._last_online_url = base_url
                            self._last_pet_push_key = key
                            self._last_pet_push_state = vs
                            self._last_pet_push_mono = now
                            self._last_pet_synced = True
                            self._last_pet_offline_mono = -1e9
                        return True
            except (urllib.error.URLError, OSError, TimeoutError):
                continue

        with self._lock:
            self._last_pet_push_key = key
            self._last_pet_push_state = vs
            self._last_pet_push_mono = now
            self._last_pet_synced = False
            self._last_pet_offline_mono = now
        return False

    def send_pet_portal(
        self,
        action: str,
        *,
        entry_y: int = 240,
        visual_state: Optional[str] = None,
        pet_present: Optional[bool] = None,
        vx: float = 0.0,
        vy: float = 0.0,
        timeout_s: float = 0.6,
    ) -> bool:
        """向松果实体屏发送三屏唯一小瑞破壁传送指令（POST /pet/portal，支持透传弹球甩入速度）。"""
        if self._status_fn is not None and self._pet_push_fn is None:
            return False
        payload: Dict[str, Any] = {
            "action": str(action),
            "entry_y": int(entry_y),
            "vx": round(float(vx), 1),
            "vy": round(float(vy), 1),
        }
        if visual_state is not None:
            payload["visual_state"] = str(visual_state)
        if pet_present is not None:
            payload["pet_present"] = bool(pet_present)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        op = self._opener or _direct_opener()
        to = max(0.15, min(1.5, float(timeout_s)))
        for base_url in self._ordered_urls():
            req = urllib.request.Request(
                f"{base_url.rstrip('/')}/pet/portal",
                data=raw,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with op.open(req, timeout=to) as resp:
                    if getattr(resp, "status", 200) == 200:
                        with self._lock:
                            self._last_online_url = base_url
                        return True
            except (urllib.error.URLError, OSError, TimeoutError):
                continue
        return False

    def get_pet_status(self, *, timeout_s: float = 0.5) -> Dict[str, Any]:
        """探测松果实体屏小瑞状态（离线安全返回 `{ok: True, online: False, screen_enabled: False}`）。"""
        if self._pet_status_fn is not None:
            try:
                res = dict(self._pet_status_fn() or {})
                res.setdefault("ok", True)
                res.setdefault("online", bool(res.get("screen_enabled", False)))
                res.setdefault("screen_enabled", False)
                return res
            except Exception as exc:  # fallback(reason=injected_pet_status_fn_error_returns_offline_state)
                log.debug("Board pet status callback failed: %s", exc)
                return {"ok": True, "online": False, "screen_enabled": False}

        if self._status_fn is not None:
            # 注入了模拟 status_fn 且未注入 pet_status_fn 时，不对外发起真实网络探测（保障单测与离线隔离）
            return {"ok": True, "online": False, "screen_enabled": False}

        op = self._opener or _direct_opener()
        to = max(0.15, min(1.5, float(timeout_s)))
        for base_url in self._ordered_urls():
            req = urllib.request.Request(f"{base_url.rstrip('/')}/pet/status", method="GET")
            try:
                with op.open(req, timeout=to) as resp:
                    if getattr(resp, "status", 200) == 200:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                        if isinstance(data, dict) and data.get("ok", True) is not False:
                            data["online"] = True
                            return data
            except (urllib.error.URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError):
                continue
        return {"ok": True, "online": False, "screen_enabled": False}
