# -*- coding: utf-8 -*-
"""Regression tests for FlowSentinel quiet polling access filter & 2 MiB rotating server log."""
from __future__ import annotations

import logging
from pathlib import Path

from flow_sentinel.server import (
    DEFAULT_LOG_MAX_BYTES,
    QuietPollingAccessFilter,
    RotatingLogStream,
    build_uvicorn_log_config,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_quiet_polling_access_filter_and_uvicorn_log_config() -> None:
    flt = QuietPollingAccessFilter()

    def _rec_tuple(method: str, path: str, status: int) -> logging.LogRecord:
        return logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:54321", method, path, "1.1", status),
            exc_info=None,
        )

    def _rec_str(line: str) -> logging.LogRecord:
        return logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg=line,
            args=(),
            exc_info=None,
        )

    # High-frequency 200 polling endpoints MUST be suppressed
    assert flt.filter(_rec_tuple("GET", "/api/health", 200)) is False
    assert flt.filter(_rec_tuple("GET", "/api/monitor/tick?auto_act=1&vlm_enabled=1&client=mascot", 200)) is False
    assert flt.filter(_rec_tuple("GET", "/api/settings", 200)) is False
    assert flt.filter(_rec_str('127.0.0.1:56711 - "GET /api/health HTTP/1.1" 200 OK')) is False

    # Errors (4xx/5xx), mutations (POST/DELETE), and business routes MUST be preserved
    assert flt.filter(_rec_tuple("GET", "/api/health", 500)) is True
    assert flt.filter(_rec_tuple("GET", "/api/monitor/tick", 503)) is True
    assert flt.filter(_rec_tuple("POST", "/api/settings", 200)) is True
    assert flt.filter(_rec_tuple("POST", "/api/actions/bookmark_screen", 200)) is True
    assert flt.filter(_rec_tuple("GET", "/api/dashboard", 200)) is True
    assert flt.filter(_rec_str("INFO: Application startup complete.")) is True

    cfg = build_uvicorn_log_config(quiet_polling=True)
    assert "quiet_polling" in cfg["filters"]
    assert "quiet_polling" in cfg["loggers"]["uvicorn.access"]["filters"]


def test_rotating_log_stream_compacts_oversized_and_enforces_cap(tmp_path: Path) -> None:
    log_path = tmp_path / "server.log"
    log_path.write_text(("OLD_LINE_PADDING_" * 12 + "\n") * 100, encoding="utf-8")
    assert log_path.stat().st_size > 15_000

    cap = 4096
    stream = RotatingLogStream(log_path, max_bytes=cap, backup_count=1)
    try:
        assert stream.isatty() is False
        assert stream.writable() is True
        assert log_path.stat().st_size == 0
        bak = tmp_path / "server.log.1"
        assert bak.is_file() and bak.stat().st_size <= cap

        for i in range(400):
            stream.write(f"INFO: event-{i:04d} payload={'x' * 60}\n")
        stream.flush()
        assert log_path.stat().st_size <= cap
        assert bak.stat().st_size <= cap
        assert (log_path.stat().st_size + bak.stat().st_size) <= cap * 2
    finally:
        stream.close()


def test_launcher_bg_uses_2mb_rotating_cap() -> None:
    assert DEFAULT_LOG_MAX_BYTES == 2 * 1024 * 1024
    src = (PROJECT_ROOT / "launch_flow_sentinel_bg.pyw").read_text(encoding="utf-8")
    assert "RotatingLogStream" in src
    assert "2 * 1024 * 1024" in src
