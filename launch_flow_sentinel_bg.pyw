# -*- coding: utf-8 -*-
"""Zero-console background launcher for FlowSentinel (:8795 + CrossScreenMouseBridge).

Safe to spawn via WMI `Win32_Process.Create` with `pythonw.exe`:
redirects stdout/stderr to size-bounded rotating `runtime_data/server.log` (<= 2 MiB)
so uvicorn never crashes on `None` streams and logs never bloat unbounded.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "runtime_data" / "server.log"
MAX_LOG_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap
BACKUP_COUNT = 1


def main() -> None:
    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    from flow_sentinel.server import RotatingLogStream, main as server_main

    log_stream = RotatingLogStream(
        LOG_PATH,
        max_bytes=MAX_LOG_BYTES,
        backup_count=BACKUP_COUNT,
    )
    sys.stdout = log_stream
    sys.stderr = log_stream
    sys.argv = [
        "flow_sentinel.server",
        "--host",
        "127.0.0.1",
        "--port",
        "8795",
        *sys.argv[1:],
    ]
    try:
        server_main()
    finally:
        log_stream.close()


if __name__ == "__main__":
    main()
