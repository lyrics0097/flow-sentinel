# -*- coding: utf-8 -*-
"""FlowSentinel SQLite WAL + FTS5 持久化仓库（事件时间线 + AI 原屏书签库 + 心流断点卡 + 用户设置）。"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

BJT = timezone(timedelta(hours=8))

DEFAULT_SETTINGS: Dict[str, Any] = {
    "persona": "sharp",  # sharp | gentle | mentor
    "phone_alert_s": 20,
    "away_freeze_s": 15,
    "ephemeral_frames": True,
    "auto_os_actions": True,
    "vlm_enabled": True,
    "pc_webcam_enabled": False,
    "board_pet_screen_enabled": True,
    "silent_mode": False,
    "desktop_popup_enabled": True,
    "phone_push_enabled": True,
    "phone_notify_cooldown_s": 180,
    "desktop_notify_cooldown_s": 45,
}
VALID_PERSONAS = ("sharp", "gentle", "mentor")


def _now_iso() -> str:
    return datetime.now(tz=BJT).isoformat(timespec="seconds")


def build_fts_tokens(text: str) -> str:
    """将中英文混合文本展开为 FTS5 unicode61 友好的检索 token 串（中文 1/2/3-gram + 英文词）。"""
    raw_lower = (text or "").lower()
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", " ", raw_lower).strip()
    if not cleaned:
        return ""
    tokens: List[str] = []
    seen = set()

    def add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for chunk in cleaned.split():
        add(chunk)
        for en in re.findall(r"[a-z0-9]+", chunk):
            add(en)
        for zh in re.findall(r"[\u4e00-\u9fff]+", chunk):
            n = len(zh)
            add(zh)
            for size in (2, 3, 1):
                if n >= size:
                    for i in range(n - size + 1):
                        add(zh[i : i + size])
    return " ".join(tokens)


def _build_fts_match_expr(query: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (query or "").strip().lower()).strip()
    if not cleaned:
        return ""
    terms: List[str] = []
    seen = set()
    for piece in cleaned.split():
        if piece not in seen:
            seen.add(piece)
            terms.append(f'"{piece}"')
        for zh in re.findall(r"[\u4e00-\u9fff]{3,}", piece):
            for i in range(len(zh) - 1):
                bg = zh[i : i + 2]
                if bg not in seen:
                    seen.add(bg)
                    terms.append(f'"{bg}"')
    return " OR ".join(terms[:12])


class FlowStore:
    """线程安全 SQLite WAL + FTS5 存储（书签原屏图严格隔离在 `bookmarks_dir`）。"""

    def __init__(self, db_path: Path, bookmarks_dir: Path) -> None:
        self.db_path = Path(db_path)
        self.bookmarks_dir = Path(bookmarks_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.bookmarks_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA busy_timeout=5000;")

            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitor_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    state TEXT NOT NULL,
                    state_label TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.9,
                    evidence_zh TEXT NOT NULL DEFAULT '',
                    window_title TEXT NOT NULL DEFAULT '',
                    process_name TEXT NOT NULL DEFAULT '',
                    app_category TEXT NOT NULL DEFAULT 'other',
                    intervention_level INTEGER NOT NULL DEFAULT 0,
                    action_type TEXT NOT NULL DEFAULT '',
                    voice_prompt TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'live',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_monitor_events_created
                    ON monitor_events(created_at DESC, id DESC);

                CREATE TABLE IF NOT EXISTS screen_bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bookmark_id TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    key_points_json TEXT NOT NULL DEFAULT '[]',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    window_title TEXT NOT NULL DEFAULT '',
                    process_name TEXT NOT NULL DEFAULT '',
                    app_category TEXT NOT NULL DEFAULT 'other',
                    image_path TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'live',
                    model TEXT NOT NULL DEFAULT '',
                    latency_ms REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_screen_bookmarks_created
                    ON screen_bookmarks(created_at DESC, id DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS screen_bookmarks_fts USING fts5(
                    bookmark_id UNINDEXED,
                    title,
                    summary,
                    tags,
                    window_title,
                    search_tokens,
                    tokenize = 'unicode61'
                );

                CREATE TABLE IF NOT EXISTS flow_breakpoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    breakpoint_id TEXT UNIQUE NOT NULL,
                    summary TEXT NOT NULL,
                    window_title TEXT NOT NULL DEFAULT '',
                    process_name TEXT NOT NULL DEFAULT '',
                    app_category TEXT NOT NULL DEFAULT 'other',
                    voice_resume TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    resumed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_flow_breakpoints_created
                    ON flow_breakpoints(created_at DESC, id DESC);

                CREATE TABLE IF NOT EXISTS kv_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    # ------------------------------------------------------------------ 设置管理
    def get_settings(self) -> Dict[str, Any]:
        settings = dict(DEFAULT_SETTINGS)
        with self._lock:
            rows = self._conn.execute("SELECT key, value_json FROM kv_settings;").fetchall()
        for r in rows:
            k = str(r["key"])
            if k in settings:
                try:
                    settings[k] = json.loads(r["value_json"])
                except json.JSONDecodeError:
                    pass
        return settings

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.get_settings()
        if "persona" in patch and patch["persona"] is not None:
            p = str(patch["persona"]).strip().lower()
            if p not in VALID_PERSONAS:
                raise ValueError(f"persona 必须为 {VALID_PERSONAS} 之一")
            cur["persona"] = p
        if "phone_alert_s" in patch and patch["phone_alert_s"] is not None:
            cur["phone_alert_s"] = max(10, min(60, int(patch["phone_alert_s"])))
        if "away_freeze_s" in patch and patch["away_freeze_s"] is not None:
            cur["away_freeze_s"] = max(5, min(300, int(patch["away_freeze_s"])))
        if "phone_notify_cooldown_s" in patch and patch["phone_notify_cooldown_s"] is not None:
            cur["phone_notify_cooldown_s"] = max(10, min(3600, int(patch["phone_notify_cooldown_s"])))
        if "desktop_notify_cooldown_s" in patch and patch["desktop_notify_cooldown_s"] is not None:
            cur["desktop_notify_cooldown_s"] = max(5, min(600, int(patch["desktop_notify_cooldown_s"])))
        for bkey in (
            "ephemeral_frames",
            "auto_os_actions",
            "vlm_enabled",
            "pc_webcam_enabled",
            "board_pet_screen_enabled",
            "silent_mode",
            "desktop_popup_enabled",
            "phone_push_enabled",
        ):
            if bkey in patch and patch[bkey] is not None:
                cur[bkey] = bool(patch[bkey])

        with self._lock:
            for k, v in cur.items():
                self._conn.execute(
                    "INSERT INTO kv_settings(key, value_json) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json;",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
            self._conn.commit()
        return cur

    # ------------------------------------------------------------------ 监控事件
    def record_event(
        self,
        *,
        state: str,
        state_label: str,
        confidence: float,
        evidence_zh: str,
        window_title: str = "",
        process_name: str = "",
        app_category: str = "other",
        intervention_level: int = 0,
        action_type: str = "",
        voice_prompt: str = "",
        source: str = "live",
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        eid = f"fev_{uuid.uuid4().hex[:10]}"
        ts = created_at or _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO monitor_events (
                    event_id, state, state_label, confidence, evidence_zh,
                    window_title, process_name, app_category, intervention_level,
                    action_type, voice_prompt, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    state,
                    state_label,
                    round(float(confidence), 3),
                    evidence_zh,
                    window_title,
                    process_name,
                    app_category,
                    int(intervention_level),
                    action_type,
                    voice_prompt,
                    source,
                    ts,
                ),
            )
            self._conn.commit()
        return {
            "event_id": eid,
            "state": state,
            "state_label": state_label,
            "confidence": round(float(confidence), 3),
            "evidence_zh": evidence_zh,
            "window_title": window_title,
            "process_name": process_name,
            "app_category": app_category,
            "intervention_level": int(intervention_level),
            "action_type": action_type,
            "voice_prompt": voice_prompt,
            "source": source,
            "created_at": ts,
        }

    def list_events(self, *, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM monitor_events ORDER BY id DESC LIMIT ?;",
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "state": r["state"],
                "state_label": r["state_label"],
                "confidence": float(r["confidence"]),
                "evidence_zh": r["evidence_zh"],
                "window_title": r["window_title"],
                "process_name": r["process_name"],
                "app_category": r["app_category"],
                "intervention_level": int(r["intervention_level"]),
                "action_type": r["action_type"],
                "voice_prompt": r["voice_prompt"],
                "source": r["source"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ AI 重点原屏书签库（FTS5）
    def _row_to_bookmark(self, r: sqlite3.Row) -> Dict[str, Any]:
        try:
            kp = json.loads(r["key_points_json"] or "[]")
        except json.JSONDecodeError:
            kp = []
        try:
            tags = json.loads(r["tags_json"] or "[]")
        except json.JSONDecodeError:
            tags = []
        bid = str(r["bookmark_id"])
        img_path = str(r["image_path"] or "")
        return {
            "bookmark_id": bid,
            "title": str(r["title"]),
            "summary": str(r["summary"]),
            "key_points": [str(x) for x in kp],
            "tags": [str(x) for x in tags],
            "window_title": str(r["window_title"]),
            "process_name": str(r["process_name"]),
            "app_category": str(r["app_category"]),
            "image_path": img_path,
            "image_url": f"/api/bookmarks/{bid}/image" if img_path else "",
            "source": str(r["source"]),
            "model": str(r["model"]),
            "latency_ms": round(float(r["latency_ms"] or 0.0), 1),
            "created_at": str(r["created_at"]),
        }

    def save_bookmark(
        self,
        *,
        title: str,
        summary: str,
        key_points: Sequence[str],
        tags: Sequence[str],
        window_title: str,
        process_name: str,
        app_category: str,
        image_bytes: Optional[bytes] = None,
        source: str = "live",
        model: str = "",
        latency_ms: float = 0.0,
        bookmark_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        bid = bookmark_id or f"bm_{uuid.uuid4().hex[:10]}"
        if not re.fullmatch(r"[a-zA-Z0-9_-]{3,48}", bid):
            raise ValueError("Invalid bookmark_id")
        ts = _now_iso()
        img_filename = ""
        if image_bytes:
            img_filename = f"{bid}.jpg"
            target = (self.bookmarks_dir / img_filename).resolve()
            if target.parent != self.bookmarks_dir.resolve():
                raise ValueError("Unsafe bookmark image path")
            target.write_bytes(image_bytes)

        kp_list = [str(x).strip() for x in (key_points or []) if str(x).strip()]
        tags_list = [str(x).strip() for x in (tags or []) if str(x).strip()]
        clean_title = (title or "").strip() or "重点屏幕书签"
        clean_summary = (summary or "").strip() or clean_title
        tags_str = " ".join(tags_list)
        tokens = build_fts_tokens(f"{clean_title} {clean_summary} {' '.join(kp_list)} {tags_str} {window_title} {process_name}")

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO screen_bookmarks (
                    bookmark_id, title, summary, key_points_json, tags_json,
                    window_title, process_name, app_category, image_path,
                    source, model, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    clean_title,
                    clean_summary,
                    json.dumps(kp_list, ensure_ascii=False),
                    json.dumps(tags_list, ensure_ascii=False),
                    window_title,
                    process_name,
                    app_category,
                    img_filename,
                    source,
                    model,
                    float(latency_ms or 0.0),
                    ts,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO screen_bookmarks_fts (
                    bookmark_id, title, summary, tags, window_title, search_tokens
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (bid, clean_title, clean_summary, tags_str, window_title, tokens),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM screen_bookmarks WHERE bookmark_id = ?;", (bid,)).fetchone()
        assert row is not None
        return self._row_to_bookmark(row)

    def get_bookmark(self, bookmark_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM screen_bookmarks WHERE bookmark_id = ?;",
                (bookmark_id.strip(),),
            ).fetchone()
        return self._row_to_bookmark(row) if row else None

    def get_bookmark_image_path(self, bookmark_id: str) -> Optional[Path]:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{3,48}", (bookmark_id or "").strip()):
            return None
        bm = self.get_bookmark(bookmark_id)
        if not bm or not bm.get("image_path"):
            return None
        root = self.bookmarks_dir.resolve()
        candidate = (root / bm["image_path"]).resolve()
        if candidate.parent != root or not candidate.is_file():
            return None
        return candidate

    def list_bookmarks(self, *, query: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        lim = max(1, min(200, int(limit)))
        q = (query or "").strip()
        with self._lock:
            if q:
                expr = _build_fts_match_expr(q)
                if not expr:
                    return []
                rows = self._conn.execute(
                    """
                    SELECT b.*
                    FROM screen_bookmarks_fts f
                    JOIN screen_bookmarks b ON b.bookmark_id = f.bookmark_id
                    WHERE screen_bookmarks_fts MATCH ?
                    ORDER BY b.id DESC
                    LIMIT ?;
                    """,
                    (expr, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM screen_bookmarks ORDER BY id DESC LIMIT ?;",
                    (lim,),
                ).fetchall()
        return [self._row_to_bookmark(r) for r in rows]

    def delete_bookmark(self, bookmark_id: str) -> bool:
        bid = (bookmark_id or "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{3,48}", bid):
            return False
        bm = self.get_bookmark(bid)
        if bm is None:
            return False
        img_path = bm.get("image_path") or ""
        with self._lock:
            self._conn.execute("DELETE FROM screen_bookmarks WHERE bookmark_id = ?;", (bid,))
            self._conn.execute("DELETE FROM screen_bookmarks_fts WHERE bookmark_id = ?;", (bid,))
            self._conn.commit()
        if img_path:
            root = self.bookmarks_dir.resolve()
            candidate = (root / img_path).resolve()
            if candidate.parent == root and candidate.is_file():
                try:
                    candidate.unlink()
                except OSError:
                    pass
        return True

    # ------------------------------------------------------------------ 心流断点卡
    def _row_to_breakpoint(self, r: sqlite3.Row) -> Dict[str, Any]:
        return {
            "breakpoint_id": str(r["breakpoint_id"]),
            "summary": str(r["summary"]),
            "window_title": str(r["window_title"]),
            "process_name": str(r["process_name"]),
            "app_category": str(r["app_category"]),
            "voice_resume": str(r["voice_resume"]),
            "active": bool(r["active"]),
            "created_at": str(r["created_at"]),
            "resumed_at": str(r["resumed_at"]),
        }

    def create_breakpoint(
        self,
        *,
        summary: str,
        window_title: str,
        process_name: str,
        app_category: str,
        voice_resume: str,
    ) -> Dict[str, Any]:
        bpid = f"bp_{uuid.uuid4().hex[:10]}"
        ts = _now_iso()
        with self._lock:
            self._conn.execute("UPDATE flow_breakpoints SET active = 0 WHERE active = 1;")
            self._conn.execute(
                """
                INSERT INTO flow_breakpoints (
                    breakpoint_id, summary, window_title, process_name,
                    app_category, voice_resume, active, created_at, resumed_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, '')
                """,
                (bpid, summary, window_title, process_name, app_category, voice_resume, ts),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM flow_breakpoints WHERE breakpoint_id = ?;", (bpid,)).fetchone()
        assert row is not None
        return self._row_to_breakpoint(row)

    def get_active_breakpoint(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM flow_breakpoints WHERE active = 1 ORDER BY id DESC LIMIT 1;"
            ).fetchone()
        return self._row_to_breakpoint(row) if row else None

    def get_latest_breakpoint(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM flow_breakpoints ORDER BY id DESC LIMIT 1;").fetchone()
        return self._row_to_breakpoint(row) if row else None

    def mark_breakpoint_resumed(self) -> Optional[Dict[str, Any]]:
        ts = _now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM flow_breakpoints WHERE active = 1 ORDER BY id DESC LIMIT 1;"
            ).fetchone()
            if row is None:
                row = self._conn.execute("SELECT * FROM flow_breakpoints ORDER BY id DESC LIMIT 1;").fetchone()
                return self._row_to_breakpoint(row) if row else None
            bpid = str(row["breakpoint_id"])
            self._conn.execute(
                "UPDATE flow_breakpoints SET active = 0, resumed_at = ? WHERE breakpoint_id = ?;",
                (ts, bpid),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM flow_breakpoints WHERE breakpoint_id = ?;", (bpid,)).fetchone()
        return self._row_to_breakpoint(updated) if updated else None

    # ------------------------------------------------------------------ 统计看板
    def get_counts(self) -> Dict[str, int]:
        with self._lock:
            ev = int(self._conn.execute("SELECT COUNT(*) FROM monitor_events;").fetchone()[0])
            bm = int(self._conn.execute("SELECT COUNT(*) FROM screen_bookmarks;").fetchone()[0])
            bp = int(self._conn.execute("SELECT COUNT(*) FROM flow_breakpoints;").fetchone()[0])
        return {"events": ev, "bookmarks": bm, "breakpoints": bp}

    def get_dashboard_summary(self, *, focus_seconds_runtime: float = 0.0) -> Dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT state, action_type FROM monitor_events;").fetchall()
            bm_cnt = int(self._conn.execute("SELECT COUNT(*) FROM screen_bookmarks;").fetchone()[0])
            bp_cnt = int(self._conn.execute("SELECT COUNT(*) FROM flow_breakpoints;").fetchone()[0])

        focus_events = sum(1 for r in rows if r["state"] in ("FOCUSING", "PAPER_STUDY"))
        phone_alerts = sum(1 for r in rows if r["state"] == "PHONE_ALERT")
        drowsy_events = sum(1 for r in rows if r["state"] == "DROWSY")
        gesture_triggers = sum(
            1
            for r in rows
            if r["state"] in ("GESTURE_THUMB", "GESTURE_PALM")
            or r["action_type"] in ("bookmark_screen", "mute_pause")
        )
        scored_total = focus_events + phone_alerts + drowsy_events
        focus_rate_pct = round((focus_events / scored_total) * 100.0, 1) if scored_total > 0 else 100.0
        est_minutes = round(max(focus_seconds_runtime / 60.0, focus_events * 0.5), 1)
        return {
            "focus_rate_pct": focus_rate_pct,
            "focus_minutes": est_minutes,
            "phone_alerts": phone_alerts,
            "bookmarks_count": bm_cnt,
            "gesture_triggers": gesture_triggers,
            "breakpoints_count": bp_cnt,
        }
