<div align="center">

# FlowSentinel

**An open-source hardware-software desktop developer copilot pairing PineaCAM (MaixCAM2 / AX630C) with Windows Win32 cross-screen input, a 4-tier edge-cloud filter, MiniCPM-V-4.7, and VoxCPM2.**

[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-38bdf8.svg)](https://www.python.org/)
[![Hardware: PineaCAM](https://img.shields.io/badge/Hardware-PineaCAM%20%2F%20AX630C-0ea5e9.svg)](#three-layer-architecture)
[![Models: MiniCPM & VoxCPM2](https://img.shields.io/badge/Models-MiniCPM--V--4.7%20%7C%20VoxCPM2-a78bfa.svg)](#4-tier-edge-cloud-filter)
[![Tests: pytest](https://img.shields.io/badge/Tests-pytest-22c55e.svg)](#quick-start)
[![Maintenance: As-Is](https://img.shields.io/badge/Maintenance-Released%20As--Is-64748b.svg)](#maintenance-policy)

**[简体中文](README.md) · [English](README_EN.md) · [Deployment Guide](docs/DEPLOYMENT.md) · [ModelScope](https://www.modelscope.cn/models/lyrics0097/flow-sentinel)**

</div>

> **Maintenance Policy**: FlowSentinel is released as-is under the MIT License for reference and reproduction. Issues and Discussions are currently closed, and ongoing feature support is not guaranteed.

---

## 🎬 Demo Video (03:04 · 4K60)

- **Full Demo (Bilibili)**: `[Link will be added upon release on 2026-12-29]`

---

## Three-Layer Architecture

![FlowSentinel Three-Layer Architecture](assets/flowsentinel_architecture.png)

Pointing a tiny external camera directly at a monitor produces glare, moiré, and blurry code. FlowSentinel splits the work cleanly:

1. **Edge Sensing (`board/`) — PineaCAM / MaixCAM2**: Flat desk-corner form factor (no stand or focus tweaking). Runs a single-process daemon inside a **512 MB** memory envelope with **AX630C NPU** local face/presence detection (**23 ms**), dual-mode flip UX (companion screen ↔ emerald focus radar), and ambient-light auto-sleep (`mean_luma < 26`).
2. **PC Orchestrator (`flow_sentinel/`) — FastAPI `:8795`**: Driver-free **Win32 `WM_INPUT` + UDP `:8777` (`<0.5 ms`, 60 Hz)** cross-screen mouse/mascot bridge, `<5 ms` local frame gate, direct lossless PC screenshots, soft frosted privacy shield (6s away timeout, no forced OS lock), and a **SQLite WAL + FTS5** local bookmark knowledge base.
3. **Multimodal & Voice (`flow_sentinel/vlm_client.py`)**: **`MiniCPM-V-4.7-1B`** fast screening on motion jumps → **`MiniCPM-V-4.7-35B-A3B`** code bug review (~**2.9 s**) & bookmark extraction → **`VoxCPM2`** SSE streaming voice feedback (`4.0 s` hard timeout fallback).

---

## 4-Tier Edge-Cloud Filter

![FlowSentinel 4-Tier Filter Funnel](assets/flowsentinel_filter_funnel.png)

In a 715-tick session, **`610 / 715` steady frames (`85.3%`)** were stopped locally in `<5 ms` without calling a cloud model. Only `105` motion-jump frames went to `MiniCPM-V-4.7-1B`, guarded by Windows foreground-window & keyboard/mouse activity rules so online lectures pass through smoothly, escalating only ambiguous or high-detail frames to `MiniCPM-V-4.7-35B-A3B`.

---

## Privacy & Local Behavior

- **Frames Stay in Memory**: `ephemeral_frames = True` by default — live monitoring frames are discarded immediately after processing. Screenshots are only saved when you explicitly trigger a thumbs-up bookmark.
- **Environment-Based Keys**: API keys are loaded strictly from `FLOW_SENTINEL_VLM_API_KEY` or `MODELBEST_API_KEY` and never committed to source.
- **Soft Privacy Shield**: Leaving your desk for 6s brings up a frosted overlay and remembers your code context instead of locking the OS.

---

## Quick Start

```bash
git clone https://github.com/lyrics0097/flow-sentinel.git
cd flow-sentinel

python -m venv .venv
.venv\Scripts\activate  # Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# Run automated tests (uses mocks; no hardware or API key needed)
pytest -q

# Start local console in mock mode (:8795)
python -m flow_sentinel.server --host 127.0.0.1 --port 8795 --mock
```

For PineaCAM + MiniCPM setup, environment variables, and troubleshooting, see **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**.

---

## Acknowledgements

- **OpenBMB & ModelBest** for `MiniCPM-V-4.7-1B`, `MiniCPM-V-4.7-35B-A3B`, and `VoxCPM2`.
- **PineaCAM & Sipeed (MaixCAM2 / AX630C)** for the compact, self-standing touchscreen edge AI platform.

---

## License

Released under the **[MIT License](LICENSE)** (`Copyright (c) 2026 lyrics0097`).
