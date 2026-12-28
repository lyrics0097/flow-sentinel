<div align="center">

# 松果小瑞 · FlowSentinel

**把桌角平放即用的松果 PineaCAM（MaixCAM2）和 Windows 桌面连起来，做个能跨屏互动、看屏查 Bug、隔空存笔记、离座自动护屏的开源开发搭子**

[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-38bdf8.svg)](https://www.python.org/)
[![Hardware: PineaCAM](https://img.shields.io/badge/Hardware-PineaCAM%20%2F%20AX630C-0ea5e9.svg)](#系统三层架构)
[![Models: MiniCPM & VoxCPM2](https://img.shields.io/badge/Models-MiniCPM--V--4.7%20%7C%20VoxCPM2-a78bfa.svg)](#端云四级过滤与模型分工)
[![Tests: pytest](https://img.shields.io/badge/Tests-pytest-22c55e.svg)](#快速开始)
[![Maintenance: As-Is](https://img.shields.io/badge/Maintenance-Released%20As--Is-64748b.svg)](#维护说明)

**[简体中文](README.md) · [English](README_EN.md) · [部署指南](docs/DEPLOYMENT.md) · [ModelScope 魔搭仓](https://www.modelscope.cn/models/lyrics0097/flow-sentinel)**

</div>

> **维护说明**：本项目基于 MIT 协议按现状开源，供学习参考与自行复现；仓库 Issues / Discussions 暂未开启，后续不一定持续维护更新。

---

## 🎬 演示视频（03:04 · 4K60）

- **B 站完整版**：`[随 2026-12-29 发布后更新直达链接]`
- **章节导航**：`00:00` 松果与桌面小瑞开场 → `00:13` 系统三层架构拆解 → `00:38` 免驱动跨屏联动 → `00:55` 双击读屏 3 秒揪出越界 Bug + VoxCPM2 语音提醒 → `01:26` 一翻面 23ms 识人切专注雷达 → `01:42` 四级过滤省掉八成多调用 → `02:01` 隔空竖拇指存本地知识库 → `02:24` 离座 6 秒自动磨砂护屏 & 回座续写 → `02:40` 关灯吹泡泡休眠 & 脱机自习

---

## ✨ 为什么这样搭？

平时写代码觉得纯软件桌宠只是个摆件，真想截屏查 Bug 或记笔记还得切窗口；但要是拿便宜小摄像头直接拍显示器，小字又特别容易反光发糊。

所以我干脆让硬件和电脑各干各擅长的事：
- **松果 PineaCAM** 平放桌角（不用支架、不用调焦），负责**看人、认手势、测环境光、以及小屏状态反馈**；
- **Windows PC** 负责**跨屏键鼠联动、四级过滤调度、直接截高清原屏**和**本地 SQLite WAL + FTS5 知识库**；
- **MiniCPM-V-4.7（1B + 35B-A3B）& VoxCPM2** 按需介入——平时本地毫秒级挡掉八成多没变化的画面，真有需要才叫醒大模型看原屏、再用自然语音开口提醒。

---

## 🏗️ 系统三层架构

![FlowSentinel 三层软硬件协同系统架构](assets/flowsentinel_architecture.png)

| 层级 | 核心组件 / 入口 | 工程指标与设计思路 |
| :--- | :--- | :--- |
| **Layer 01 · 端侧感知层** | `board/pet_cam_daemon.py`<br>`board/pet_renderer.py` | **AX630C NPU 23ms** 本地人脸/在位检测；板端单进程稳跑在 **512MB** 内存限制内；翻转镜头秒切**翡翠绿专注雷达屏**；关灯亮度 `< 26` 自动闭眼吹泡泡休眠；支持 USB-C 或充电宝脱机自习 |
| **Layer 02 · PC 编排层** | `flow_sentinel/cross_screen_mouse.py`<br>`flow_sentinel/gate.py`<br>`flow_sentinel/store.py`<br>`flow_sentinel/server.py` | 纯 Win32 **`WM_INPUT` + UDP `:8777`（`< 0.5ms`，60Hz）** 免驱动跨屏键鼠桥；`< 5ms` 本地门控过滤 **610 / 715** 静止帧；离座 **6 秒**盖上磨砂护屏（不强制锁系统）；SQLite **WAL + FTS5** 本地知识库秒搜 |
| **Layer 03 · 模型与语音层** | `flow_sentinel/vlm_client.py` | **`MiniCPM-V-4.7-1B`** 低延迟快筛 → **`MiniCPM-V-4.7-35B-A3B`** 复核与原屏查 Bug（约 **2.9s** 定位第 18 行 `range(len(scores))` 越界）→ **`VoxCPM2`** SSE 分片实时语音（`4.0s` 超时安全降级） |

---

## 🔥 端云四级过滤与模型分工

![FlowSentinel 端云四级过滤调度与省额度漏斗](assets/flowsentinel_filter_funnel.png)

```text
监控心跳 (715 ticks)
  ├─ T1 本地门控 (<5ms, motion_delta / diff_from_ref) ──► 拦截 610 帧 (85.3% LOCAL_PASS)
  └─ T2 明显跳变 (105 帧, 14.7%) ──► MiniCPM-V-4.7-1B 快筛
       ├─ T3 防误判守卫 (前台窗口 + 键鼠活动 + 连续帧) ──► 旁听网课/安静思考不会误判
       └─ T4 争议复核 / 双击查 Bug / 隔空竖拇指存书签 ──► MiniCPM-V-4.7-35B-A3B + VoxCPM2 语音
```

---

## 🧩 5 个日常高频小功能

1. **免驱动跨屏互动**：不用装虚拟显卡或第三方驱动，把桌面小瑞往屏幕边轻轻一推，直接穿过边界撞进松果小屏转蚊香眼，鼠标也能顺滑跨进小屏操作。
2. **双击查 Bug + 语音提醒**：懒得截图切网页问 AI？双击小瑞直接截原屏发给 `MiniCPM-V-4.7-35B-A3B`，不到 3 秒找出越界 Bug，视频 `00:55` 录入了 `VoxCPM2` 现场开口挑错的原声效果。
3. **一翻面切翡翠绿专注雷达**：板载 `AX630C` `23ms` 识人，朝自己做交互宠物、翻过来对人秒切专注雷达，端云四级过滤省掉约 `85.3%` Token，旁听网课也不会误判。
4. **隔空竖大拇指存知识库**：松果只当物理触发开关，电脑直接截原屏交给 `35B-A3B` 提炼标题、摘要与要点，存进本地 SQLite **WAL + FTS5** 随时搜到。
5. **离座 6 秒磨砂护屏 & 关灯吹泡泡**：起身倒水不用反复锁屏输密码，自动记下当前代码位置，坐回来秒续写；关灯变暗（亮度 `< 26`）小瑞会闭眼吹泡泡，插充电宝还能脱机自习。

---

## 🛡️ 隐私与本地运行说明

- **实时画面不落盘**：默认 `ephemeral_frames = True`，监控画面只在内存中处理后即丢弃；只有你主动竖大拇指存书签时，才会把截图与提炼要点存入本地。
- **密钥走环境变量**：源码里不包含任何 API Key，统一从 `FLOW_SENTINEL_VLM_API_KEY` 或 `MODELBEST_API_KEY` 读取。
- **不强锁系统**：离座护屏通过前端磨砂幕布软控实现，回座直接恢复，不打断工作流。

---

## 🚀 快速开始

```bash
git clone https://github.com/lyrics0097/flow-sentinel.git
cd flow-sentinel

# 1. 创建虚拟环境并安装依赖
python -m venv .venv
.venv\Scripts\activate  # Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 2. 运行自动化测试（Mock 模式，无需硬件或联网）
pytest -q

# 3. 本地 Mock 模式启动控制台（默认 :8795）
python -m flow_sentinel.server --host 127.0.0.1 --port 8795 --mock

# 4. 连接松果 PineaCAM 与 MiniCPM API（详见 docs/DEPLOYMENT.md）
set MODELBEST_API_KEY=<your-api-key>
set PINEACAM_HOST=<your-pineacam-ip>  # USB RNDIS 默认自动探测 10.136.161.1
python -m flow_sentinel.server --host 127.0.0.1 --port 8795
```

完整板端部署（`board/pet_cam_daemon.py`）、环境变量说明与常见问题请参阅 **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**。

---

## 📂 目录结构

```text
flow-sentinel/
├── flow_sentinel/                 # PC 端核心包（FastAPI、门控、跨屏桥、VLM 客户端、FTS5 存储、桌宠叠加层）
│   ├── board_camera.py            # 松果 :8776 MJPEG 流代理与帧缓存
│   ├── cross_screen_mouse.py      # 纯 Win32 WM_INPUT + UDP :8777 (<0.5ms) 跨屏键鼠桥
│   ├── engine.py                  # 双模态编排引擎（异步单线程防阻塞 /tick）
│   ├── gate.py                    # 四级过滤门控 LocalCloudGate & 防误判守卫 AntiFalsePositiveGuard
│   ├── mascot_overlay.py          # 跨屏桌面小瑞 UI 与弹球惯性物理引擎
│   ├── notifier.py                # 静音 Toast 通知与可选 Bark/ntfy/Webhook 推送
│   ├── os_context.py              # Windows 前台窗口与键鼠空闲遥测
│   ├── server.py                  # FastAPI 服务入口与高频轮询日志过滤/2MB 轮转
│   ├── store.py                   # SQLite WAL + FTS5 知识库与书签检索
│   └── vlm_client.py              # MiniCPM-V-4.7 (1B/35B-A3B) + VoxCPM2 SSE 客户端
├── board/                         # 松果 PineaCAM (MaixCAM2) 端侧单进程守护与小屏渲染
│   ├── app.yaml                   # MaixApp 应用清单
│   ├── main.py                    # 板端入口
│   ├── pet_cam_daemon.py          # 512MB 单进程守护（:8776 流 / :8777 UDP / 23ms 识人 / 暗房光感）
│   └── pet_renderer.py            # 2.4" 触控屏双形态矢量动画渲染
├── web/                           # 本地控制台前端（原生 HTML/CSS/JS）
├── tests/                         # 自动化测试套件（Mock 模式运行）
├── docs/DEPLOYMENT.md             # 端云部署与复现手册
├── assets/                        # 系统架构图与四级过滤示意图
└── launch_flow_sentinel_bg.pyw    # Windows 无黑框后台启动器（2MB 日志轮转）
```

---

## 🙏 特别鸣谢

- **OpenBMB 开源社区 · 面壁智能（ModelBest）**：提供 `MiniCPM-V-4.7-1B`、`MiniCPM-V-4.7-35B-A3B` 与 `VoxCPM2` 多模态与实时语音模型；
- **松果 CAM（PineaCAM） · 矽速科技（Sipeed · MaixCAM2 硬件平台）**：提供小巧免支架、自带触控屏与 AX630C NPU 的端侧硬件底座。

---

## 📄 开源协议

基于 **[MIT License](LICENSE)** 开源（`Copyright (c) 2026 lyrics0097`）。
