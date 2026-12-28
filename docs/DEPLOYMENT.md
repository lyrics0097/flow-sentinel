# FlowSentinel 部署与复现指南

本文档面向本地复现 **FlowSentinel**（松果 PineaCAM / MaixCAM2 + Windows PC + MiniCPM-V-4.7 & VoxCPM2）。

---

## 一、环境与硬件清单

| 组件 | 推荐规格 | 说明 |
| :--- | :--- | :--- |
| **PC 宿主** | Windows 10/11 + Python 3.10+ | 完整支持 Win32 `WM_INPUT` 跨屏键鼠桥、无损原屏截图、静音 Toast 通知 |
| **端侧硬件（可选）** | 松果 PineaCAM（矽速 MaixCAM2，AX630C NPU） | USB-C RNDIS 直连默认地址 `10.136.161.1`，或同局域网 Wi-Fi（通过 `PINEACAM_HOST` 配置） |
| **云端/兼容推理（可选）** | OpenAI 兼容多模态 API（如面壁 `api.modelbest.cn/v1`） | 支持 `MiniCPM-V-4.7-1B`、`MiniCPM-V-4.7-35B-A3B`、`VoxCPM2`；不配 Key 时可用 `--mock` 离线体验 |

> 即使手头暂时没有硬件或 API Key，也可在 PC 上以 `--mock` 模式启动完整 Web 控制台并运行自动化测试。

---

## 二、PC 端安装与启动

```bash
pip install -e ".[dev]"

# 1. 运行自动化测试（Mock 模式，无需硬件与网络）
pytest -q

# 2. 离线 Mock 模式启动（默认监听 127.0.0.1:8795）
python -m flow_sentinel.server --host 127.0.0.1 --port 8795 --mock

# 3. 无黑框后台启动（Windows，自动 2 MiB 日志轮转至 runtime_data/server.log）
pythonw launch_flow_sentinel_bg.pyw
```

常用 CLI 参数：

- `--host` / `--port`：默认 `127.0.0.1:8795`
- `--data-dir`：本地 SQLite WAL + FTS5 知识库与书签存储目录（默认 `runtime_data/`）
- `--mock`：强制离线确定性 Mock 模式
- `--no-cross-mouse`：禁用 Win32 `WM_INPUT` + UDP `:8777` 跨屏键鼠桥
- `--portal-edge {right,left}`：松果小屏相对于 PC 主屏的穿越边缘（默认 `right`）
- `--verbose-access-log`：关闭高频探针静默过滤，记录全部 `uvicorn.access` 日志

---

## 三、环境变量配置（严禁硬编码密钥）

| 变量名 | 默认值 | 用途说明 |
| :--- | :--- | :--- |
| `MODELBEST_API_KEY` | 空 | MiniCPM-V-4.7 & VoxCPM2 API Key（未设时自动回退离线 Mock） |
| `FLOW_SENTINEL_VLM_API_KEY` | 回退 `MODELBEST_API_KEY` | 独立覆盖 VLM API Key |
| `FLOW_SENTINEL_VLM_BASE_URL` | `https://api.modelbest.cn/v1` | OpenAI 兼容推理端点 |
| `PINEACAM_HOST` | `10.136.161.1` (USB RNDIS) | 松果 Wi-Fi IP 或主机名（例：`192.0.2.10`） |
| `FLOWSENTINEL_BARK_URL` | 空 | 可选 Bark 手机推送地址 |
| `FLOWSENTINEL_NTFY_URL` | 空 | 可选 ntfy 手机推送地址 |
| `FLOWSENTINEL_WEBHOOK_URL` | 空 | 可选通用 Webhook 手机推送地址 |
| `FLOWSENTINEL_LOCAL_PUSH_SCRIPT` | 空 | 可选本机推送脚本路径（配合 `FLOWSENTINEL_LOCAL_PUSH_VAULT`） |

---

## 四、松果 PineaCAM（MaixCAM2）端侧部署

1. 将本仓库 `board/` 目录同步至板端 MaixApp 目录（如 `/maixapp/apps/flow_sentinel/`）。
2. 确保板端保留默认端口：
   - **HTTP `:8776`**：MJPEG 实时流、`/health` 状态探针、`/snapshot` 热拍接口（与 PC 端 `flow_sentinel/board_camera.py` 直连，自动绕过系统代理）。
   - **UDP `:8777`**：接收来自 PC 端 `WM_INPUT` 跨屏键鼠桥的 `<0.5ms` 60Hz 坐标与按键包。
3. 从板端启动 `python3 main.py`（或通过 MaixApp 菜单启动），单进程内存稳定控制在 `512 MB` 以内：
   - 镜头朝向自己：交互式桌宠屏（支持跨屏弹球穿越）；
   - 翻转镜头朝人：AX630C NPU `23ms` 本地识人，小屏切翡翠绿专注雷达；
   - 环境光平均亮度 `< 26` 连续 2 帧：自动进入微光吹泡泡休眠，开灯 `> 42` 自动唤醒；
   - 可脱离 PC 接充电宝独立运行专注模式。

---

## 五、常见问题排查

1. **PC 连不上松果 `:8776`**：先确认 USB-C RNDIS 网络（默认 `10.136.161.1`）或在同一局域网下显式设置 `PINEACAM_HOST`；`board_camera.py` 已内置 `ProxyHandler({})` 绕过系统代理。
2. **跨屏鼠标在多屏环境边缘不对齐**：使用 `--portal-edge left|right` 匹配松果实际摆放侧，并确认 Windows 缩放 DPI 已设置完毕后重启服务。
3. **日志体积增长**：使用 `launch_flow_sentinel_bg.pyw` 启动时默认启用 `RotatingLogStream(max_bytes=2 MiB, backup_count=1)` 与 `QuietPollingAccessFilter`，自动静音高频 `200 OK` 轮询并限制总日志 `<= 4 MiB`。
4. **隐私清理**：删除本地 `runtime_data/` 目录即可彻底清空书签图片与 SQLite 知识库。
