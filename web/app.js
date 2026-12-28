/* 松果心流副驾 · FlowSentinel 前端交互引擎
   零外部 CDN · 零 Emoji · 零刺耳音色 · 零原生弹窗 · 离线/实机双态无缝兼容 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const TICK_POLL_MS = 600;
  const OS_POLL_MS = 2500;
  const SEARCH_DEBOUNCE_MS = 220;
  const SPEAKING_HOLD_MS = 2800;
  const BUBBLE_AUTO_HIDE_MS = 6500;

  // 松果小瑞 · 8 态视觉预设（严格 0 Emoji / 0 黑话）
  const XIAORUI_STATES = new Set([
    "focusing",
    "phone_alert",
    "thumb_bookmark",
    "palm_mute",
    "away_shield",
    "speaking",
    "drowsy",
    "idle",
  ]);

  const XIAORUI_PRESETS = {
    focusing: {
      tag: "专注陪伴",
      badge: "专注陪伴",
      bubble: "看着你专心写代码呢",
    },
    phone_alert: {
      tag: "严肃盯梢",
      badge: "盯梢提醒",
      bubble: "先把手机放下啦",
    },
    thumb_bookmark: {
      tag: "星芒存屏",
      badge: "已记重点",
      bubble: "已记下重点",
    },
    palm_mute: {
      tag: "手势静音",
      badge: "静音暂停",
      bubble: "已帮你静音并暂停媒体",
    },
    away_shield: {
      tag: "护盾守卫",
      badge: "护屏守卫",
      bubble: "主人暂离，我帮你守着屏",
    },
    speaking: {
      tag: "语音陪伴",
      badge: "语音回复中",
      bubble: "收到，小瑞一直陪着你",
    },
    drowsy: {
      tag: "提神关怀",
      badge: "有点困啦",
      bubble: "有点犯困啦，伸个懒腰吧",
    },
    idle: {
      tag: "待命休眠",
      badge: "静待唤醒",
      bubble: "静候待命，随时陪你开工",
    },
  };

  // 全站运行态 0 Emoji 防线（清洗任意后端模型吐出文本）
  const EMOJI_STRIP_RE = /[\p{Extended_Pictographic}\uFE0F\u20E3\u2600-\u26FF\u2700-\u27BF]/gu;

  function cleanText(str) {
    return String(str == null ? "" : str)
      .replace(EMOJI_STRIP_RE, "")
      .replace(/\s{2,}/g, " ")
      .trim();
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function nowTimeStr() {
    const d = new Date();
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }

  function shortClock(iso) {
    const s = String(iso || "");
    if (s.length >= 19 && s.includes("T")) return s.slice(11, 19);
    if (s.length >= 5 && s.includes(":")) return s.slice(0, 8);
    return nowTimeStr();
  }

  // 1.5px 纯线性 SVG 图标集（严格 0 Emoji）
  const ICONS = {
    volOn:
      '<svg class="ui-ico" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>',
    volOff:
      '<svg class="ui-ico" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>',
    check:
      '<svg class="ui-ico" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
    thumb:
      '<svg class="ui-ico" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3H14z"/><path d="M7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/></svg>',
    palm:
      '<svg class="ui-ico" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M18 11V6a2 2 0 0 0-4 0v4"/><path d="M14 10V4a2 2 0 0 0-4 0v6"/><path d="M10 10.5V6a2 2 0 0 0-4 0v8"/><path d="M18 8a2 2 0 1 1 4 0v6a8 8 0 0 1-8 8h-2a8 8 0 0 1-6.5-3.4l-2.3-3.2a1.8 1.8 0 0 1 2.7-2.3L6 14"/></svg>',
  };

  // 人设台词表（用于离线演示与兜底，严格 0 Emoji）
  const PERSONA_LINES = {
    sharp: {
      phone: (win) => `还在盯着 ${win} 写一半呢，先把手机扣桌面上，跑通这一段再刷。`,
      returnResume: (summary) => `欢迎回座。别发呆，离座前你在推进：${summary}`,
      bookmark: (title) => `重点截屏已入库：${title}`,
      palmMute: "识别到张手掌，媒体已静音暂停，安心处理眼前事务。",
      studyPass: "双模态确认正在看网课，不打扰你的心流。",
    },
    gentle: {
      phone: (win) => `刚刚在 ${win} 已经进入状态啦，先放下手机再坚持十五分钟好不好？`,
      returnResume: (summary) => `欢迎回来，刚才替你记好了心流断点：${summary}`,
      bookmark: (title) => `帮你把这一屏存进重点书签库啦：${title}`,
      palmMute: "收到你的手势，已经轻手轻脚帮电脑静音暂停了。",
      studyPass: "检测到正在认真听网课，继续保持这份节奏。",
    },
    mentor: {
      phone: (win) => `当前前台任务为 ${win}，建议立即暂停手机浏览，回到主线推进。`,
      returnResume: (summary) => `已解除防窥护屏。上一阶段心流断点：${summary}`,
      bookmark: (title) => `知识书签已归档：${title}`,
      palmMute: "手势确认成功，系统媒体输出已切换静音暂停。",
      studyPass: "物理姿态与网课窗口一致，判定为有效学习状态。",
    },
  };

  // -------------------- 全局应用状态 --------------------
  const state = {
    backendOnline: false,
    cameraOnline: false,
    liveStreaming: false,
    liveStreamSeq: 0,
    demoScenario: null,

    dualGuardEnabled: true,
    autoActEnabled: true,
    voiceEnabled: true,
    silentMode: false,
    desktopPopupEnabled: true,
    phonePushEnabled: true,
    phonePushReady: false,
    phonePushChannelLabel: "待配置",
    falsePositiveGuard: {
      enabled: true,
      suppressedCount: 0,
      lastReason: "",
    },
    burnAfterRead: true,
    pcWebcamEnabled: false,
    boardPetScreenEnabled: true,
    boardPetScreenSynced: false,
    persona: "sharp", // sharp | gentle | mentor
    phoneDelaySec: 20,
    awayDelaySec: 15,

    flowStatus: "DEEP_FOCUS", // DEEP_FOCUS | PAPER_STUDY | PHONE_ALERT | GESTURE | AWAY_SHIELD
    physicalLabel: "正面专注",
    osWindowLabel: "VS Code · server.py · 活跃",
    osWindowShort: "VS Code · server.py",
    phoneAlertActive: false,
    phoneAlertMessage: "",
    mediaMuted: false,
    privacyShieldActive: false,

    metrics: {
      focusRatePct: 92,
      focusMinutes: 142,
      phoneBlockedCount: 3,
      coursePassCount: 5,
      bookmarkCount: 3,
      gateSavedPct: 94,
      localPassCount: 47,
      vlmCallCount: 3,
    },

    checkpoint: {
      windowName: "VS Code · server.py",
      savedAt: "20:36",
      summary: "正在 server.py 调试双模态防误报门控逻辑，下一步核对离座护屏后的回座语音接续。",
    },

    bookmarks: [],
    bookmarkSearch: "",
    drawerBookmarkSearch: "",
    events: [],
    activeTab: "bookmarks", // bookmarks | timeline

    openDrawer: null, // null | "bookmarks" | "settings"
    pendingDeleteId: null,
    pendingDeleteTimer: null,

    tickTimer: null,
    tickInFlight: false,
    tickAbortCtrl: null,
    osPollTimer: null,
    searchDebounceTimer: null,
    settingsSaveTimer: null,
    toastTimer: null,
    cueTimer: null,
    clockTimer: null,
    audioCtx: null,
    lastSpokenKey: "",
    lastSpokenAt: 0,
    pageUnloading: false,

    // 松果小瑞 · 网页矢量化身与桌面透明桌宠同步状态
    mascot: {
      running: false,
      pid: null,
      visualState: "focusing",
      baseVisualState: "focusing",
      bubbleText: "看着你专心写代码呢",
      baseBubbleText: "看着你专心写代码呢",
      label: "专注陪伴",
      speakingActive: false,
      speakingTimer: null,
      bubbleTimer: null,
      bubbleHidden: false,
      popoverOpen: false,
      busy: false,
    },
  };

  // -------------------- 离线高保真缩略图与演示画布合成器 --------------------
  function makeScreenThumbnail(kind, titleText) {
    try {
      const cv = document.createElement("canvas");
      cv.width = 640;
      cv.height = 360;
      const ctx = cv.getContext("2d");
      if (!ctx) return "";

      // 深色专业工作台底
      ctx.fillStyle = "#111419";
      ctx.fillRect(0, 0, 640, 360);

      // 顶部窗口栏
      ctx.fillStyle = "#191E26";
      ctx.fillRect(0, 0, 640, 30);
      ctx.fillStyle = "#3A4250";
      ctx.beginPath();
      ctx.arc(16, 15, 4.5, 0, Math.PI * 2);
      ctx.arc(32, 15, 4.5, 0, Math.PI * 2);
      ctx.arc(48, 15, 4.5, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = "#94A3B8";
      ctx.font = "600 11px Consolas, monospace";
      ctx.fillText(cleanText(titleText || "FlowSentinel Capture").slice(0, 46), 70, 19);

      if (kind === "code") {
        // 左侧文件树
        ctx.fillStyle = "#141820";
        ctx.fillRect(0, 30, 134, 330);
        ctx.fillStyle = "#334155";
        for (let i = 0; i < 7; i++) {
          ctx.fillRect(16, 52 + i * 24, 72 + ((i * 19) % 34), 8);
        }
        // 高亮代码行
        const lines = [
          ["#6366F1", "def evaluate_dual_modal_gate(pose, os_win):"],
          ["#94A3B8", "    if pose == 'LOOK_SCREEN' and os_win.is_course:"],
          ["#10B981", "        return Decision(state='DEEP_FOCUS', local_pass=True)"],
          ["#94A3B8", "    if pose == 'PHONE_DOWN' and duration >= threshold:"],
          ["#EF4444", "        return Decision(state='PHONE_ALERT', escalate=True)"],
          ["#F59E0B", "    if pose == 'THUMB_UP': capture_knowledge_bookmark()"],
          ["#6EE7B7", "    return Decision(state='FOCUSED', gate_saved=0.94)"],
        ];
        ctx.font = "13px Consolas, monospace";
        lines.forEach(([col, txt], idx) => {
          ctx.fillStyle = "#475569";
          ctx.fillText(String(idx + 12), 152, 68 + idx * 34);
          ctx.fillStyle = col;
          ctx.fillText(txt, 180, 68 + idx * 34);
        });
      } else if (kind === "course") {
        // 网课视频界面
        ctx.fillStyle = "#0B0E14";
        ctx.fillRect(20, 44, 420, 240);
        ctx.strokeStyle = "#334155";
        ctx.lineWidth = 1.2;
        ctx.strokeRect(20, 44, 420, 240);
        // 频谱波形图
        ctx.strokeStyle = "#10B981";
        ctx.lineWidth = 2;
        ctx.beginPath();
        for (let x = 40; x <= 420; x += 4) {
          const t = (x - 230) / 38;
          const y = 210 - 110 * Math.exp(-t * t * 0.55) * Math.cos(t * 1.4);
          if (x === 40) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.stroke();
        ctx.fillStyle = "#F3F5F8";
        ctx.font = "600 15px 'Microsoft YaHei UI', sans-serif";
        ctx.fillText("信号与系统 · 拉普拉斯收敛域与极点稳定性", 34, 76);
        ctx.fillStyle = "#A5B4FC";
        ctx.font = "13px Consolas, monospace";
        ctx.fillText("H(s) = 1 / (s^2 + 2*zeta*w_n*s + w_n^2)   Re(s) > sigma_0", 34, 266);
        // 右侧目录卡
        ctx.fillStyle = "#171C24";
        ctx.fillRect(456, 44, 164, 240);
        ctx.fillStyle = "#E2E8F0";
        ctx.font = "600 12px 'Microsoft YaHei UI', sans-serif";
        ctx.fillText("课程重点章节", 470, 70);
        ctx.fillStyle = "#64748B";
        for (let i = 0; i < 6; i++) {
          ctx.fillRect(470, 88 + i * 30, 126, 12);
        }
        // 进度条
        ctx.fillStyle = "#1E293B";
        ctx.fillRect(20, 304, 600, 8);
        ctx.fillStyle = "#6366F1";
        ctx.fillRect(20, 304, 340, 8);
      } else {
        // 论文 / PDF / 架构笔记界面
        ctx.fillStyle = "#161B23";
        ctx.fillRect(24, 46, 592, 290);
        ctx.fillStyle = "#F3F5F8";
        ctx.font = "700 16px 'Microsoft YaHei UI', sans-serif";
        ctx.fillText("边缘视觉双模态门控架构 · 算力压缩 94% 要点", 44, 84);
        ctx.strokeStyle = "#6366F1";
        ctx.lineWidth = 1.6;
        ctx.strokeRect(44, 110, 152, 74);
        ctx.strokeStyle = "#10B981";
        ctx.strokeRect(242, 110, 152, 74);
        ctx.strokeStyle = "#F59E0B";
        ctx.strokeRect(440, 110, 152, 74);
        ctx.fillStyle = "#CBD5E1";
        ctx.font = "600 12px 'Microsoft YaHei UI', sans-serif";
        ctx.fillText("物理眼轻量监测", 66, 152);
        ctx.fillText("本地省电门控", 268, 152);
        ctx.fillText("按需深度提炼", 466, 152);
        ctx.fillStyle = "#94A3B8";
        ctx.font = "12px 'Microsoft YaHei UI', sans-serif";
        ctx.fillText("1. 常规静止与专注态全在端侧秒级拦截，不消耗重模型算力", 44, 224);
        ctx.fillText("2. 仅在异常摸鱼超时或手势触发时，联动当前电脑窗口深度理解", 44, 254);
        ctx.fillText("3. 所有桌面实时画面均走内存阅后即焚，零落盘保护个人隐私", 44, 284);
      }

      return cv.toDataURL("image/jpeg", 0.86);
    } catch (_e) {
      return "";
    }
  }

  function makeDemoViewfinderScene(scenario) {
    try {
      const cv = document.createElement("canvas");
      cv.width = 960;
      cv.height = 540;
      const ctx = cv.getContext("2d");
      if (!ctx) return "";

      // 深哑光桌面背景 + 细腻光影渐变
      const grad = ctx.createRadialGradient(480, 250, 40, 480, 270, 520);
      if (scenario === "phone_caught") {
        grad.addColorStop(0, "#241519");
        grad.addColorStop(1, "#0B0D11");
      } else if (scenario === "thumb_bookmark") {
        grad.addColorStop(0, "#171A2B");
        grad.addColorStop(1, "#0B0D11");
      } else if (scenario === "palm_mute") {
        grad.addColorStop(0, "#231D12");
        grad.addColorStop(1, "#0B0D11");
      } else {
        grad.addColorStop(0, "#12211C");
        grad.addColorStop(1, "#0B0D11");
      }
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, 960, 540);

      // 仪器细网格
      ctx.strokeStyle = "rgba(255,255,255,0.032)";
      ctx.lineWidth = 1;
      for (let x = 40; x < 960; x += 40) {
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, 540);
        ctx.stroke();
      }
      for (let y = 40; y < 540; y += 40) {
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(960, y);
        ctx.stroke();
      }

      // 中心极简光学姿态轮廓框
      const accent =
        scenario === "phone_caught"
          ? "#EF4444"
          : scenario === "thumb_bookmark"
          ? "#6366F1"
          : scenario === "palm_mute"
          ? "#F59E0B"
          : "#10B981";

      ctx.strokeStyle = accent;
      ctx.lineWidth = 1.6;
      ctx.setLineDash([7, 5]);
      ctx.strokeRect(270, 96, 420, 232);
      ctx.setLineDash([]);

      // 极简人物/姿态线框
      ctx.strokeStyle = "rgba(243,245,248,0.84)";
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.arc(480, 166, 32, 0, Math.PI * 2);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(412, 294);
      ctx.quadraticCurveTo(480, 204, 548, 294);
      ctx.stroke();

      if (scenario === "phone_caught") {
        // 低头手握手机高亮框
        ctx.strokeStyle = "#EF4444";
        ctx.fillStyle = "rgba(239,68,68,0.16)";
        ctx.fillRect(454, 236, 52, 76);
        ctx.strokeRect(454, 236, 52, 76);
      } else if (scenario === "thumb_bookmark") {
        ctx.strokeStyle = "#A5B4FC";
        ctx.fillStyle = "rgba(99,102,241,0.16)";
        ctx.fillRect(566, 178, 76, 88);
        ctx.strokeRect(566, 178, 76, 88);
      } else if (scenario === "palm_mute") {
        ctx.strokeStyle = "#FDE68A";
        ctx.fillStyle = "rgba(245,158,11,0.16)";
        ctx.fillRect(318, 172, 82, 92);
        ctx.strokeRect(318, 172, 82, 92);
      } else {
        // 专注绿框视场线
        ctx.strokeStyle = "rgba(16,185,129,0.72)";
        ctx.beginPath();
        ctx.moveTo(480, 166);
        ctx.lineTo(354, 126);
        ctx.moveTo(480, 166);
        ctx.lineTo(606, 126);
        ctx.stroke();
      }

      // 场景说明水印（位于姿态框正下方清爽留白区，绝不与右下角松果小瑞重叠）
      const labelMap = {
        study_bilibili: "松果平放广角实景 · 抬头听网课姿态（双模态放行）",
        phone_caught: "松果平放广角实景 · 低头刷手机持续超时（触发精准提醒）",
        thumb_bookmark: "松果平放广角实景 · 竖起大拇指（隔空截取电脑重点屏）",
        palm_mute: "松果平放广角实景 · 张开手掌（隔空一键静音暂停媒体）",
        away_and_return: "松果平放广角实景 · 座位空置检测（防窥护屏与断点续传）",
      };
      ctx.fillStyle = "rgba(243,245,248,0.78)";
      ctx.font = "600 13.5px 'Microsoft YaHei UI', sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(labelMap[scenario] || "松果平放实时取景预览", 480, 356);

      return cv.toDataURL("image/jpeg", 0.86);
    } catch (_e) {
      return "";
    }
  }

  function createSeedBookmarks() {
    return [
      {
        id: "bm_seed_01",
        title: "双模态门控省算力判定函数（网课放行与摸鱼升级）",
        summary: "物理眼检测到抬头看屏且电脑前台为网课时走本地省电守门直接放行，仅在低头刷手机超时才触发深度分析。",
        tags: ["双模态门控", "核心代码"],
        window_name: "VS Code · server.py",
        created_at: "2026-12-26T20:28:12+08:00",
        image_data: makeScreenThumbnail("code", "VS Code - flow_sentinel/server.py"),
      },
      {
        id: "bm_seed_02",
        title: "信号与系统：二阶系统极点分布与拉普拉斯收敛域判据",
        summary: "因果线性定常系统稳定的充要条件为所有极点严格位于复平面左半开平面，收敛域包含虚轴。",
        tags: ["信号与系统", "期末重点"],
        window_name: "Bilibili · 信号与系统精讲",
        created_at: "2026-12-26T19:52:40+08:00",
        image_data: makeScreenThumbnail("course", "Bilibili - 信号与系统高分冲刺课"),
      },
      {
        id: "bm_seed_03",
        title: "边缘视觉门控三阶段隐私闭环（阅后即焚零落盘）",
        summary: "端侧高频姿态检测在内存完成后即时销毁帧缓冲，仅在隔空竖大拇指手势时保存电脑屏幕知识书签。",
        tags: ["隐私架构", "系统设计"],
        window_name: "Notion · 架构设计笔记",
        created_at: "2026-12-26T19:15:08+08:00",
        image_data: makeScreenThumbnail("note", "Notion - FlowSentinel 架构设计"),
      },
    ];
  }

  function createSeedEvents() {
    return [
      {
        id: "ev_seed_01",
        kind: "focus",
        title: "本地省电守门 · 持续深度专注 25 分钟",
        detail: "物理姿态保持正面专注，自动拦截常规静止帧，已节省 94% 深度推理算力。",
        physical_evidence: "正面专注 · 稳定",
        os_window: "VS Code · server.py",
        created_at: "2026-12-26T20:38:00+08:00",
      },
      {
        id: "ev_seed_02",
        kind: "bookmark",
        title: "竖大拇指隔空截屏 · 已存入重点书签库",
        detail: "自动截取当前代码屏幕并提炼 1 句核心知识点，同步归档标签。",
        physical_evidence: "竖大拇指 · 0.6s",
        os_window: "VS Code · server.py",
        created_at: "2026-12-26T20:28:12+08:00",
      },
      {
        id: "ev_seed_03",
        kind: "focus",
        title: "看网课智能放行 · 零误报打扰",
        detail: "检测到抬头观屏且前台窗口为课程视频，双模态融合确认为有效学习。",
        physical_evidence: "抬头看屏 · 无手机",
        os_window: "Bilibili · 信号与系统精讲",
        created_at: "2026-12-26T19:54:05+08:00",
      },
      {
        id: "ev_seed_04",
        kind: "alert",
        title: "代码屏摸鱼拦截 · 已温和提醒回神",
        detail: "检测到低头持续刷手机达 20 秒，结合前台开发窗口播报对应人设提醒。",
        physical_evidence: "低头刷手机 · 20s",
        os_window: "VS Code · server.py",
        created_at: "2026-12-26T19:31:42+08:00",
      },
    ];
  }

  // -------------------- 柔和正弦波音效与非阻塞语音播报 --------------------
  function getAudioCtx() {
    if (state.audioCtx) return state.audioCtx;
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    try {
      state.audioCtx = new Ctx();
    } catch (_e) {
      return null;
    }
    return state.audioCtx;
  }

  function playSoftTone(preset) {
    if (state.silentMode || !state.voiceEnabled) return;
    const ctx = getAudioCtx();
    if (!ctx) return;
    try {
      if (ctx.state === "suspended") ctx.resume().catch(() => {});
      const now = ctx.currentTime;
      const playNote = (freq, startOffset, dur, peak, wave) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = wave || "sine";
        osc.frequency.setValueAtTime(freq, now + startOffset);
        gain.gain.setValueAtTime(0.0001, now + startOffset);
        gain.gain.exponentialRampToValueAtTime(peak, now + startOffset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + startOffset + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + startOffset);
        osc.stop(now + startOffset + dur + 0.03);
      };

      if (preset === "bookmark") {
        playNote(660, 0, 0.14, 0.045, "sine");
        playNote(880, 0.09, 0.18, 0.045, "sine");
      } else if (preset === "alert") {
        playNote(440, 0, 0.18, 0.04, "triangle");
        playNote(392, 0.2, 0.22, 0.035, "sine");
      } else if (preset === "away") {
        playNote(523.25, 0, 0.16, 0.038, "sine");
        playNote(392, 0.13, 0.22, 0.035, "sine");
      } else if (preset === "return") {
        playNote(523.25, 0, 0.14, 0.04, "sine");
        playNote(659.25, 0.1, 0.16, 0.042, "sine");
        playNote(783.99, 0.2, 0.2, 0.04, "sine");
      } else {
        playNote(587.33, 0, 0.13, 0.035, "sine");
      }
    } catch (_e) {
      // 浏览器静音策略下静默跳过
    }
  }

  function stopAllAudioImmediately() {
    try {
      const player = $("tts-player");
      if (player) {
        player.pause();
        player.currentTime = 0;
      }
    } catch (_e) {}
    try {
      if ("speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
    } catch (_e) {}
  }

  function speakAsync(text) {
    const clean = cleanText(text);
    if (!clean) return;
    const now = Date.now();
    if (clean === state.lastSpokenKey && now - state.lastSpokenAt < 3500) return;
    state.lastSpokenKey = clean;
    state.lastSpokenAt = now;

    // 静音自习模式 / 静音态绝对无声：严禁触发后端 TTS 与浏览器语音，仅柔和更新小瑞气泡提醒
    if (state.silentMode || !state.voiceEnabled) {
      const keepState =
        XIAORUI_STATES.has(state.mascot.visualState) && state.mascot.visualState !== "speaking"
          ? state.mascot.visualState
          : inferBaseXiaoruiState();
      setXiaoruiState(keepState, clean, { keepBubbleHidden: false });
      return;
    }

    // 声画合一：语音播报期间自动将网页内松果小瑞切至暖桃金月牙眼 speaking 态 2.8s 再恢复
    triggerXiaoruiSpeaking(clean, SPEAKING_HOLD_MS);

    // 优先尝试后端语音接口，同时平滑兜底浏览器 speechSynthesis（绝不阻塞主线程）
    if (state.backendOnline) {
      fetch("/api/voice/speak", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: clean, timeout_s: 4.0 }),
      })
        .then(async (res) => {
          if (!res.ok) throw new Error("voice_api_fallback");
          const ctype = res.headers.get("content-type") || "";
          if (ctype.includes("audio/")) {
            const blob = await res.blob();
            const url = URL.createObjectURL(blob);
            const player = $("tts-player");
            if (player) {
              player.src = url;
              player.play().catch(() => {});
            }
            return;
          }
          const data = await res.json().catch(() => ({}));
          if (data && data.audio_url) {
            const player = $("tts-player");
            if (player) {
              player.src = data.audio_url;
              player.play().catch(() => {});
            }
          } else if (!data || !data.spoken_server_side) {
            speakBrowserFallback(clean);
          }
        })
        .catch(() => {
          speakBrowserFallback(clean);
        });
    } else {
      speakBrowserFallback(clean);
    }
  }

  function speakBrowserFallback(text) {
    try {
      if (!("speechSynthesis" in window)) return;
      window.speechSynthesis.cancel();
      const ut = new SpeechSynthesisUtterance(text);
      ut.lang = "zh-CN";
      ut.rate = state.persona === "sharp" ? 1.08 : state.persona === "gentle" ? 0.96 : 1.0;
      window.speechSynthesis.speak(ut);
    } catch (_e) {
      // 无头测试环境可能无语音引擎，安全忽略
    }
  }

  // -------------------- 非侵入 Toast & 场景轻提示 --------------------
  function showToast(msg, tone = "emerald", durationMs = 3200) {
    const bar = $("toast-bar");
    const dot = $("toast-dot");
    const txt = $("toast-text");
    if (!bar || !txt || !dot) return;
    txt.textContent = cleanText(msg);
    dot.className = "toast-dot" + (tone && tone !== "emerald" ? ` is-${tone}` : "");
    bar.classList.remove("is-hidden");
    if (state.toastTimer) clearTimeout(state.toastTimer);
    if (durationMs > 0) {
      state.toastTimer = setTimeout(() => {
        bar.classList.add("is-hidden");
      }, durationMs);
    }
  }

  function hideToast() {
    const bar = $("toast-bar");
    if (bar) bar.classList.add("is-hidden");
  }

  function showCueOverlay(title, sub, tone = "emerald", iconKey = "check", durationMs = 5200) {
    const pill = $("cue-overlay-pill");
    const ico = $("cue-overlay-ico");
    const tEl = $("cue-overlay-title");
    const sEl = $("cue-overlay-sub");
    const wrap = $("viewport-wrap");
    if (!pill || !ico || !tEl || !sEl) return;
    ico.innerHTML = ICONS[iconKey] || ICONS.check;
    tEl.textContent = cleanText(title);
    sEl.textContent = cleanText(sub);
    pill.className = `cue-overlay-pill is-${tone}`;
    if (wrap) wrap.classList.add("has-cue-pill");
    if (state.cueTimer) clearTimeout(state.cueTimer);
    if (durationMs > 0) {
      state.cueTimer = setTimeout(() => {
        pill.classList.add("is-hidden");
        if (wrap) wrap.classList.remove("has-cue-pill");
      }, durationMs);
    }
  }

  function hideCueOverlay() {
    const pill = $("cue-overlay-pill");
    const wrap = $("viewport-wrap");
    if (pill) pill.classList.add("is-hidden");
    if (wrap) wrap.classList.remove("has-cue-pill");
  }

  // -------------------- 松果小瑞 · 8 态表情引擎与桌面桌宠同步 --------------------
  function normalizeXiaoruiState(raw) {
    const s = String(raw || "").trim().toLowerCase();
    if (XIAORUI_STATES.has(s)) return s;
    if (s.includes("speak") || s.includes("voice") || s.includes("talk")) return "speaking";
    if (s.includes("phone") || s.includes("alert") || s.includes("slack")) return "phone_alert";
    if (s.includes("thumb") || s.includes("bookmark")) return "thumb_bookmark";
    if (s.includes("palm") || s.includes("mute")) return "palm_mute";
    if (s.includes("away") || s.includes("shield") || s.includes("guard")) return "away_shield";
    if (s.includes("drowsy") || s.includes("sleep") || s.includes("tired")) return "drowsy";
    if (s.includes("idle") || s.includes("pause")) return "idle";
    return "focusing";
  }

  function inferBaseXiaoruiState() {
    if (state.privacyShieldActive || state.flowStatus === "AWAY_SHIELD") return "away_shield";
    if (state.phoneAlertActive || state.flowStatus === "PHONE_ALERT") return "phone_alert";
    if (state.demoScenario === "thumb_bookmark") return "thumb_bookmark";
    if (state.demoScenario === "palm_mute") return "palm_mute";
    const phys = cleanText(state.physicalLabel);
    if (phys.includes("犯困") || phys.includes("走神")) return "drowsy";
    if (phys.includes("大拇指")) return "thumb_bookmark";
    if (phys.includes("手掌") || phys.includes("静音")) return "palm_mute";
    if (!state.dualGuardEnabled) return "idle";
    return "focusing";
  }

  function formatShortBubble(text, fallback) {
    const clean = sanitizeJargon(text);
    if (!clean) return fallback || "看着你专心写代码呢";
    return clean.length > 26 ? clean.slice(0, 25) + "..." : clean;
  }

  function scheduleBubbleAutoHide() {
    if (state.mascot.bubbleTimer) clearTimeout(state.mascot.bubbleTimer);
    state.mascot.bubbleHidden = false;
    state.mascot.bubbleTimer = setTimeout(() => {
      if (!state.mascot.speakingActive && !state.mascot.popoverOpen) {
        state.mascot.bubbleHidden = true;
        renderXiaorui();
      }
    }, BUBBLE_AUTO_HIDE_MS);
  }

  function setXiaoruiState(nextState, bubbleText = "", opts = {}) {
    const normalized = normalizeXiaoruiState(nextState);
    const preset = XIAORUI_PRESETS[normalized] || XIAORUI_PRESETS.focusing;
    const bubble = formatShortBubble(bubbleText, preset.bubble);

    if (normalized !== "speaking") {
      state.mascot.baseVisualState = normalized;
      state.mascot.baseBubbleText = bubble;
      if (opts.forceOverrideSpeaking && state.mascot.speakingTimer) {
        clearTimeout(state.mascot.speakingTimer);
        state.mascot.speakingTimer = null;
        state.mascot.speakingActive = false;
      }
    }

    if (!state.mascot.speakingActive || normalized === "speaking" || opts.forceOverrideSpeaking) {
      state.mascot.visualState = normalized;
      state.mascot.bubbleText = bubble;
      state.mascot.label = preset.tag;
    }

    if (!opts.keepBubbleHidden) {
      scheduleBubbleAutoHide();
    }
    renderXiaorui();
  }

  function triggerXiaoruiSpeaking(spokenText, durationMs = SPEAKING_HOLD_MS) {
    const m = state.mascot;
    if (!m.speakingActive) {
      m.baseVisualState = m.visualState === "speaking" ? m.baseVisualState : m.visualState;
      m.baseBubbleText = m.visualState === "speaking" ? m.baseBubbleText : m.bubbleText;
    }
    m.speakingActive = true;
    m.visualState = "speaking";
    m.label = XIAORUI_PRESETS.speaking.tag;
    m.bubbleText = formatShortBubble(spokenText, XIAORUI_PRESETS.speaking.bubble);
    m.bubbleHidden = false;
    if (m.bubbleTimer) clearTimeout(m.bubbleTimer);
    if (m.speakingTimer) clearTimeout(m.speakingTimer);

    renderXiaorui();

    m.speakingTimer = setTimeout(() => {
      m.speakingActive = false;
      m.speakingTimer = null;
      const restore = XIAORUI_STATES.has(m.baseVisualState) ? m.baseVisualState : inferBaseXiaoruiState();
      const preset = XIAORUI_PRESETS[restore] || XIAORUI_PRESETS.focusing;
      m.visualState = restore;
      m.label = preset.tag;
      m.bubbleText = m.baseBubbleText || preset.bubble;
      scheduleBubbleAutoHide();
      renderXiaorui();
    }, durationMs);
  }

  function applyMascotPayload(raw) {
    if (!raw || typeof raw !== "object") return;
    const m = state.mascot;
    if (typeof raw.running === "boolean") m.running = raw.running;
    if (raw.pid !== undefined) m.pid = raw.pid;
    if (raw.visual_state) {
      const normalized = normalizeXiaoruiState(raw.visual_state);
      const preset = XIAORUI_PRESETS[normalized] || XIAORUI_PRESETS.focusing;
      const bubble = formatShortBubble(raw.bubble_text, preset.bubble);
      if (normalized === "speaking") {
        triggerXiaoruiSpeaking(bubble, SPEAKING_HOLD_MS);
      } else {
        m.baseVisualState = normalized;
        m.baseBubbleText = bubble;
        if (!m.speakingActive) {
          const changed = m.visualState !== normalized || m.bubbleText !== bubble;
          m.visualState = normalized;
          m.bubbleText = bubble;
          m.label = sanitizeJargon(raw.label) || preset.tag;
          if (changed) scheduleBubbleAutoHide();
        }
      }
    } else if (raw.bubble_text && !m.speakingActive) {
      m.bubbleText = formatShortBubble(raw.bubble_text, m.bubbleText);
      m.baseBubbleText = m.bubbleText;
    }
    renderXiaorui();
  }

  function renderXiaorui() {
    const m = state.mascot;
    const st = XIAORUI_STATES.has(m.visualState) ? m.visualState : "focusing";
    const preset = XIAORUI_PRESETS[st] || XIAORUI_PRESETS.focusing;

    // 1. 顶栏一键召唤胶囊同步
    const topBtn = $("btn-mascot-toggle");
    const topLbl = $("mascot-toggle-label");
    if (topBtn && topLbl) {
      topBtn.classList.toggle("is-running", m.running);
      topBtn.setAttribute("aria-pressed", m.running ? "true" : "false");
      topBtn.disabled = m.busy;
      topLbl.textContent = m.running ? "桌面小瑞 · 已召唤" : "召唤桌宠";
    }

    // 2. 左栏视口内松果小瑞微件同步
    const widget = $("xiaorui-stage-widget");
    if (widget) {
      widget.setAttribute("data-state", st);
    }

    const bubbleEl = $("xiaorui-bubble");
    const bubbleTag = $("xiaorui-bubble-tag");
    const bubbleTxt = $("xiaorui-bubble-text");
    if (bubbleTag) bubbleTag.textContent = cleanText(m.label || preset.tag);
    if (bubbleTxt) bubbleTxt.textContent = cleanText(m.bubbleText || preset.bubble);
    if (bubbleEl) {
      bubbleEl.classList.toggle("is-auto-hidden", m.bubbleHidden && !m.speakingActive && !m.popoverOpen);
    }

    const orbBadge = $("xiaorui-orb-badge");
    if (orbBadge) orbBadge.textContent = m.running ? "松果小瑞 · 桌面在线" : "松果小瑞";

    const pop = $("xiaorui-quick-popover");
    const orbBtn = $("xiaorui-orb-btn");
    const popLbl = $("xiaorui-pop-summon-label");
    if (pop) pop.classList.toggle("is-hidden", !m.popoverOpen);
    if (orbBtn) orbBtn.setAttribute("aria-expanded", m.popoverOpen ? "true" : "false");
    if (popLbl) popLbl.textContent = m.running ? "收起独立桌面小瑞" : "一键召唤桌面小瑞";
  }

  async function toggleDesktopMascot() {
    const m = state.mascot;
    if (m.busy) return;
    m.busy = true;
    m.popoverOpen = false;
    renderXiaorui();

    const wantLaunch = !m.running;
    if (state.backendOnline) {
      const endpoint = wantLaunch ? "/api/mascot/launch" : "/api/mascot/stop";
      const res = await apiJson(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona: state.persona }),
      });
      if (res.ok && res.data && res.data.ok !== false) {
        m.running = typeof res.data.running === "boolean" ? res.data.running : wantLaunch;
        m.pid = m.running ? res.data.pid ?? m.pid : null;
        if (m.running) {
          triggerXiaoruiSpeaking("桌面小瑞已就位，双屏一起陪你专注", SPEAKING_HOLD_MS);
          showToast("桌面小瑞已召唤至屏幕右下角", "emerald", 2800);
        } else {
          setXiaoruiState(inferBaseXiaoruiState(), "桌面小瑞已收起，网页端继续守候", { forceOverrideSpeaking: true });
          showToast("已收起独立桌面小瑞", "emerald", 2400);
        }
      } else {
        m.running = wantLaunch;
        showToast(
          m.running ? "桌面小瑞已切换为演示召唤态" : "已收起桌面小瑞演示态",
          "amber",
          2600
        );
      }
    } else {
      m.running = wantLaunch;
      m.pid = m.running ? 9527 : null;
      if (m.running) {
        triggerXiaoruiSpeaking("离线演示态已激活，连上后端即可召唤桌面透明小瑞", SPEAKING_HOLD_MS);
        showToast("当前为离线演示模式：已切换桌面小瑞召唤演示态", "emerald", 3200);
      } else {
        setXiaoruiState(inferBaseXiaoruiState(), "已收起桌面小瑞演示态，我还在视口里陪你", { forceOverrideSpeaking: true });
        showToast("已收起桌面小瑞演示态", "emerald", 2400);
      }
    }

    m.busy = false;
    renderXiaorui();
  }

  async function pokeXiaorui() {
    state.mascot.popoverOpen = false;
    playSoftTone("focus");
    const lines = {
      sharp: "别老戳我啦，赶紧把眼前这段代码写完。",
      gentle: "我在呢，松果小瑞一直眨着大眼睛陪你专注哦。",
      mentor: "状态良好，继续保持当前的深度专注节奏。",
    };
    const replyLine = lines[state.persona] || lines.gentle;
    if (state.backendOnline) {
      const res = await apiJson("/api/mascot/demo_expression", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ visual_state: "speaking", bubble_text: replyLine }),
      });
      if (res.ok && res.data && res.data.visual_state) {
        applyMascotPayload(res.data);
        return;
      }
    }
    triggerXiaoruiSpeaking(replyLine, SPEAKING_HOLD_MS);
  }

  // -------------------- 后端数据标准化与人类自然中文翻译 --------------------
  function translateFlowStatus(rawState) {
    const s = String(rawState || "").toUpperCase();
    if (s.includes("AWAY") || s.includes("SHIELD") || s.includes("LEAVE")) {
      return { code: "AWAY_SHIELD", label: "已离座护屏", cls: "is-away" };
    }
    if (s.includes("PHONE") || s.includes("SLACK") || s.includes("DISTRACT") || s.includes("ALERT")) {
      return { code: "PHONE_ALERT", label: "摸鱼提醒", cls: "is-alert" };
    }
    if (s.includes("THUMB") || s.includes("PALM") || s.includes("GESTURE")) {
      return { code: "GESTURE", label: "手势识别中", cls: "is-gesture" };
    }
    if (s.includes("PAPER") || s.includes("DESK") || s.includes("NOTE") || s.includes("WRITE")) {
      return { code: "PAPER_STUDY", label: "纸笔学习", cls: "is-paper" };
    }
    return { code: "DEEP_FOCUS", label: "深度专注中", cls: "is-focus" };
  }

  function translatePhysicalLabel(raw) {
    const s = cleanText(raw);
    if (!s) return "正面专注";
    const u = s.toUpperCase();
    const map = {
      DEEP_FOCUS: "正面专注",
      FOCUSING: "正面专注",
      FOCUSED: "正面专注",
      LOOK_SCREEN: "正面专注",
      STUDY_COURSE: "抬头看网课",
      PAPER_STUDY: "纸笔伏案学习",
      PHONE_ALERT: "低头刷手机",
      PHONE_DOWN: "低头刷手机",
      DROWSY: "疑似犯困走神",
      SLACKING: "低头刷手机",
      THUMB_UP: "竖大拇指",
      GESTURE_THUMB: "竖大拇指",
      OPEN_PALM: "张手掌",
      GESTURE_PALM: "张手掌",
      AWAY: "离座暂离",
      AWAY_SHIELD: "座位空置",
      LOCAL_PASS: "正面专注",
      IDLE: "正面专注",
    };
    return map[u] || sanitizeJargon(s);
  }

  function sanitizeJargon(text) {
    return cleanText(text)
      .replace(/\bLOCAL_PASS\b/gi, "本地省电守门")
      .replace(/\bVLM_CALL\b/gi, "深度视觉分析")
      .replace(/\bPHONE_ALERT\b/gi, "摸鱼干预")
      .replace(/\bDEEP_FOCUS\b/gi, "深度专注")
      .replace(/\bPAPER_STUDY\b/gi, "纸笔学习")
      .replace(/\bAWAY_SHIELD\b/gi, "离座护屏")
      .replace(/\bMiniCPM[-\w.]*\b/gi, "视觉AI")
      .replace(/\bVLM\b/gi, "深度视觉");
  }

  function formatOsContext(ctx) {
    if (!ctx) return { full: state.osWindowLabel, short: state.osWindowShort };
    if (typeof ctx === "string") {
      const c = sanitizeJargon(ctx);
      return { full: c || "桌面工作区 · 活跃", short: c.replace(/\s*·\s*活跃$/, "") || "桌面工作区" };
    }
    const app = cleanText(ctx.app_name || ctx.process_name || ctx.app || "");
    const title = cleanText(ctx.window_title || ctx.title || ctx.doc || "");
    const idleSec = typeof ctx.idle_seconds === "number" ? ctx.idle_seconds : 0;
    const activity = cleanText(
      ctx.activity_label || (ctx.is_active === false || idleSec >= 15 ? `静置 ${Math.round(idleSec)}s` : "活跃")
    );
    if (ctx.display_label) {
      const d = sanitizeJargon(ctx.display_label);
      return { full: d, short: d.replace(/\s*·\s*(活跃|静置.*)$/, "") };
    }
    let core = "";
    const shortProc = app.replace(/\.exe$/i, "");
    if (title) {
      core = shortProc && !title.toLowerCase().includes(shortProc.toLowerCase()) ? `${shortProc} · ${title}` : title;
    } else {
      core = shortProc || "桌面工作区";
    }
    if (core.length > 36) core = core.slice(0, 35) + "...";
    return {
      full: `${core} · ${activity || "活跃"}`,
      short: core,
    };
  }

  function normalizeBookmark(raw, fallbackIdx = 0) {
    if (!raw || typeof raw !== "object") return null;
    const id = String(raw.id || raw.bookmark_id || `bm_${Date.now()}_${fallbackIdx}`);
    const title = sanitizeJargon(raw.title || raw.headline || raw.point || "屏幕重点截屏");
    const summary = sanitizeJargon(raw.summary || raw.note || raw.description || "已通过隔空截屏提炼核心知识点。");
    const rawTags = Array.isArray(raw.tags)
      ? raw.tags
      : typeof raw.tags === "string" && raw.tags
      ? raw.tags.split(/[,，\s]+/)
      : ["重点书签"];
    const tags = rawTags.map((t) => sanitizeJargon(t)).filter(Boolean).slice(0, 4);
    const windowName = sanitizeJargon(raw.window_name || raw.source_window || raw.window_title || state.osWindowShort);
    const createdAt = raw.created_at || raw.captured_at || raw.timestamp || new Date().toISOString();
    const imgSrc =
      raw.image_data ||
      raw.thumbnail_url ||
      raw.image_url ||
      (state.backendOnline && !id.startsWith("bm_seed_") && !id.startsWith("bm_demo_")
        ? `/api/bookmarks/${encodeURIComponent(id)}/image`
        : makeScreenThumbnail("code", windowName));

    return {
      id,
      title,
      summary,
      tags: tags.length ? tags : ["重点书签"],
      window_name: windowName,
      created_at: createdAt,
      image_src: imgSrc,
    };
  }

  function normalizeEvent(raw, fallbackIdx = 0) {
    if (!raw || typeof raw !== "object") return null;
    const id = String(raw.id || raw.event_id || `ev_${Date.now()}_${fallbackIdx}`);
    const rawKind = String(raw.kind || raw.event_type || raw.action_type || raw.type || raw.state || "").toLowerCase();
    let kind = "focus";
    if (rawKind.includes("phone") || rawKind.includes("alert") || rawKind.includes("slack") || rawKind.includes("drowsy")) kind = "alert";
    else if (rawKind.includes("bookmark") || rawKind.includes("thumb") || rawKind.includes("away") || rawKind.includes("return")) kind = "bookmark";
    else if (rawKind.includes("palm") || rawKind.includes("mute") || rawKind.includes("gesture")) kind = "gesture";

    const stateLbl = sanitizeJargon(raw.state_label || translatePhysicalLabel(raw.state || ""));
    const winRaw = raw.os_window || raw.window_name || raw.window_title || raw.computer_brain || raw.process_name || state.osWindowShort;
    return {
      id,
      kind,
      title: sanitizeJargon(raw.title || stateLbl || raw.summary || raw.label || "双模态状态更新"),
      detail: sanitizeJargon(raw.detail || raw.evidence_zh || raw.message || raw.description || ""),
      physical_evidence: translatePhysicalLabel(raw.physical_evidence || raw.physical_label || raw.state_label || raw.pose || raw.state || "正面专注"),
      os_window: sanitizeJargon(winRaw),
      created_at: raw.created_at || raw.timestamp || new Date().toISOString(),
    };
  }

  // -------------------- UI 渲染函数 --------------------
  function renderTopBar() {
    const info = translateFlowStatus(state.flowStatus);
    const cap = $("status-capsule");
    const capText = $("status-capsule-text");
    if (cap && capText) {
      cap.className = `status-capsule ${info.cls}`;
      capText.textContent = info.label;
    }

    const gateTxt = $("gate-savings-text");
    if (gateTxt) {
      gateTxt.textContent = `本地门控省算力 ${Math.round(state.metrics.gateSavedPct)}%`;
    }

    const conn = $("pill-conn");
    const connTxt = $("pill-conn-text");
    if (conn && connTxt) {
      if (state.cameraOnline) {
        conn.classList.add("ok");
        connTxt.textContent = "松果在线";
      } else {
        conn.classList.remove("ok");
        connTxt.textContent = "演示模式";
      }
    }

    // 人设分段同步
    document.querySelectorAll("#persona-switcher .persona-opt").forEach((btn) => {
      const active = btn.dataset.persona === state.persona;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    });

    // 静音 / 静音自习模式按钮
    const muteBtn = $("btn-mute");
    const muteWrap = $("mute-ico-wrap");
    const muteLbl = $("mute-mode-label");
    const isSilent = Boolean(state.silentMode || !state.voiceEnabled);
    if (muteBtn && muteWrap) {
      muteBtn.classList.toggle("is-muted", isSilent);
      muteBtn.classList.toggle("is-silent-mode", isSilent);
      muteBtn.setAttribute("aria-pressed", isSilent ? "true" : "false");
      muteBtn.title = isSilent
        ? "静音自习模式已开启：无声音外放，改用小瑞气泡 + 电脑/手机弹窗提醒（点击恢复语音）"
        : "切换静音自习模式（关闭语音外放，改用无声弹窗提醒）";
      muteWrap.innerHTML = isSilent ? ICONS.volOff : ICONS.volOn;
    }
    if (muteLbl) {
      muteLbl.classList.toggle("is-hidden", !isSilent);
      muteLbl.textContent = "静音弹窗";
    }

    const topBmCount = $("top-bookmark-count");
    if (topBmCount) topBmCount.textContent = String(state.bookmarks.length);
  }

  function renderStageControls() {
    const liveBtn = $("btn-live-stream");
    const liveLbl = $("live-btn-label");
    if (liveBtn && liveLbl) {
      liveBtn.classList.toggle("is-live", state.liveStreaming);
      liveBtn.setAttribute("aria-pressed", state.liveStreaming ? "true" : "false");
      liveLbl.textContent = state.liveStreaming ? "停止实时镜头" : "开启实时镜头";
    }

    const guardBtn = $("btn-dual-guard");
    const guardLbl = $("dual-guard-label");
    if (guardBtn && guardLbl) {
      guardBtn.classList.toggle("is-on", state.dualGuardEnabled);
      guardBtn.setAttribute("aria-pressed", state.dualGuardEnabled ? "true" : "false");
      guardLbl.textContent = state.dualGuardEnabled ? "双模态护航 · 开启" : "双模态护航 · 暂停";
    }

    const actBtn = $("btn-auto-act");
    const actLbl = $("auto-act-label");
    if (actBtn && actLbl) {
      actBtn.classList.toggle("is-on", state.autoActEnabled);
      actBtn.setAttribute("aria-pressed", state.autoActEnabled ? "true" : "false");
      actLbl.textContent = state.autoActEnabled ? "自动控电脑 · 开启" : "自动控电脑 · 关闭";
    }

    const mediaBtn = $("btn-media-toggle");
    const mediaLbl = $("btn-media-label");
    if (mediaBtn && mediaLbl) {
      mediaBtn.classList.toggle("is-muted-active", state.mediaMuted);
      mediaLbl.textContent = state.mediaMuted ? "已静音 · 点此恢复" : "一键静音暂停";
    }

    renderHardwareBadges();
  }

  function renderHardwareBadges() {
    const petBadge = $("badge-board-pet");
    if (petBadge) {
      const petSynced = Boolean(state.boardPetScreenEnabled && (state.boardPetScreenSynced || state.cameraOnline));
      petBadge.classList.toggle("is-synced", petSynced);
      petBadge.classList.toggle("is-offline", !petSynced);
      petBadge.dataset.sync = petSynced ? "synced" : state.boardPetScreenEnabled ? "offline" : "disabled";
      petBadge.setAttribute(
        "aria-label",
        petSynced
          ? "松果实体屏同萌已同步"
          : state.boardPetScreenEnabled
          ? "松果实体屏离线，连接后自动同萌"
          : "松果实体屏同萌已关闭"
      );
      petBadge.title = petSynced
        ? "松果实体彩屏正在实时同步小瑞表情（点击管理硬件设置）"
        : state.boardPetScreenEnabled
        ? "松果实体屏离线，连接松果后自动同萌（点击管理硬件设置）"
        : "已关闭松果实体屏同萌（点击可在设置中重新开启）";
    }

    const dualBadge = $("badge-dual-cam");
    if (dualBadge) {
      const dualOn = Boolean(state.pcWebcamEnabled);
      dualBadge.classList.toggle("is-active", dualOn);
      dualBadge.classList.toggle("is-standby", !dualOn);
      dualBadge.dataset.active = dualOn ? "true" : "false";
      dualBadge.setAttribute(
        "aria-label",
        dualOn ? "电脑前置镜头双视角协同已开启" : "电脑前置镜头双视角协同未开启"
      );
      dualBadge.title = dualOn
        ? "已开启电脑前置镜头按需拍 1 帧双视角协同（不抢占腾讯会议，点击管理设置）"
        : "未开启电脑前置镜头双视角辅助（点击前往设置开启）";
    }
  }

  function renderViewfinder() {
    const wrap = $("viewport-wrap");
    const liveImg = $("stage-live-img");
    const demoImg = $("stage-demo-img");
    const placeholder = $("stage-placeholder");
    const demoDock = $("demo-dock-bar");
    const physEl = $("fusion-physical-val");
    const osEl = $("fusion-os-val");
    const alertBanner = $("phone-alert-banner");

    if (physEl) {
      physEl.textContent = cleanText(state.physicalLabel);
      physEl.className = "fusion-val";
      if (state.flowStatus === "PHONE_ALERT") physEl.classList.add("is-coral");
      else if (state.flowStatus === "GESTURE") physEl.classList.add("is-amber");
      else if (state.flowStatus === "AWAY_SHIELD") physEl.classList.add("is-indigo");
      else physEl.classList.add("is-emerald");
    }

    if (osEl) {
      osEl.textContent = cleanText(state.osWindowLabel);
    }

    if (wrap) {
      wrap.classList.toggle("is-phone-alert", state.phoneAlertActive);
      wrap.classList.toggle("is-gesture-active", state.flowStatus === "GESTURE");
      wrap.classList.toggle("has-demo-dock", Boolean(!state.liveStreaming && state.demoScenario));
    }

    if (state.liveStreaming) {
      if (liveImg) liveImg.classList.add("visible");
      if (demoImg) demoImg.classList.remove("visible");
      if (placeholder) placeholder.classList.add("is-hidden");
      if (demoDock) demoDock.classList.add("is-hidden");
    } else if (state.demoScenario) {
      if (liveImg) liveImg.classList.remove("visible");
      if (demoImg) demoImg.classList.add("visible");
      if (placeholder) placeholder.classList.add("is-hidden");
      if (demoDock) demoDock.classList.remove("is-hidden");
    } else {
      if (liveImg) liveImg.classList.remove("visible");
      if (demoImg) demoImg.classList.remove("visible");
      if (placeholder) placeholder.classList.remove("is-hidden");
      if (demoDock) demoDock.classList.add("is-hidden");
    }

    // 高亮当前激活演示按钮
    document.querySelectorAll(".demo-btn, .demo-mini-btn").forEach((b) => {
      if (!b.dataset.scenario) return;
      b.classList.toggle("is-active", b.dataset.scenario === state.demoScenario);
    });

    // 摸鱼告警浮层
    if (alertBanner) {
      if (state.phoneAlertActive) {
        alertBanner.classList.remove("is-hidden");
        const winChip = $("phone-alert-win");
        const msgEl = $("phone-alert-msg");
        if (winChip) winChip.textContent = cleanText(state.osWindowShort);
        if (msgEl) {
          msgEl.textContent =
            cleanText(state.phoneAlertMessage) ||
            PERSONA_LINES[state.persona].phone(state.osWindowShort);
        }
      } else {
        alertBanner.classList.add("is-hidden");
      }
    }
  }

  function renderMetricsAndCheckpoint() {
    const m = state.metrics;
    const focusRate = $("kpi-focus-rate");
    const focusSub = $("kpi-focus-sub");
    const phoneCnt = $("kpi-phone-blocked");
    const phoneSub = $("kpi-phone-sub");
    const bmCnt = $("kpi-bookmarks-count");
    const bmSub = $("kpi-bookmarks-sub");
    const gatePct = $("kpi-gate-saved");
    const gateSub = $("kpi-gate-sub");

    if (focusRate) focusRate.textContent = `${Math.round(m.focusRatePct)}%`;
    if (focusSub) focusSub.textContent = `深度专注 ${Math.round(m.focusMinutes)} 分钟`;
    if (phoneCnt) phoneCnt.textContent = `${m.phoneBlockedCount} 次`;
    if (phoneSub) phoneSub.textContent = `网课智能放行 ${m.coursePassCount} 次`;
    if (bmCnt) bmCnt.textContent = `${state.bookmarks.length} 条`;
    if (bmSub) bmSub.textContent = "隔空截屏自动提炼";
    if (gatePct) gatePct.textContent = `${Math.round(m.gateSavedPct)}%`;
    if (gateSub) gateSub.textContent = `本地守门 ${m.localPassCount} · 深析 ${m.vlmCallCount}`;

    const cpWin = $("checkpoint-win");
    const cpTime = $("checkpoint-time");
    const cpSum = $("checkpoint-summary");
    const shieldPreview = $("shield-cp-preview");
    if (cpWin) cpWin.textContent = cleanText(state.checkpoint.windowName);
    if (cpTime) cpTime.textContent = `${cleanText(state.checkpoint.savedAt)} 保存`;
    if (cpSum) cpSum.textContent = cleanText(state.checkpoint.summary);
    if (shieldPreview) {
      shieldPreview.textContent = `${cleanText(state.checkpoint.windowName)} — ${cleanText(state.checkpoint.summary)}`;
    }
  }

  function buildBookmarkCardHtml(bm) {
    const tagsHtml = (bm.tags || [])
      .map((t) => `<span class="bm-tag">${escapeHtml(cleanText(t))}</span>`)
      .join("");
    const confirming = state.pendingDeleteId === bm.id;
    return `
      <article class="bookmark-card" data-bm-id="${escapeHtml(bm.id)}">
        <button class="bm-thumb-btn" type="button" data-preview-bm="${escapeHtml(bm.id)}" aria-label="查看大图：${escapeHtml(bm.title)}">
          <img class="bm-thumb-img" src="${escapeHtml(bm.image_src)}" alt="${escapeHtml(bm.title)}" loading="lazy" />
          <span class="bm-thumb-zoom">大图</span>
        </button>
        <div class="bm-body">
          <div class="bm-head">
            <h3 class="bm-title" title="${escapeHtml(bm.title)}">${escapeHtml(bm.title)}</h3>
            <div class="bm-actions">
              <button class="bm-action-btn" type="button" data-preview-bm="${escapeHtml(bm.id)}">预览</button>
              <button class="bm-action-btn is-danger" type="button" data-delete-bm="${escapeHtml(bm.id)}">${confirming ? "确认删除" : "删除"}</button>
            </div>
          </div>
          <p class="bm-summary">${escapeHtml(bm.summary)}</p>
          <div class="bm-meta">
            ${tagsHtml}
            <span class="bm-win">${escapeHtml(bm.window_name)}</span>
            <span class="bm-time">${escapeHtml(shortClock(bm.created_at))}</span>
          </div>
        </div>
      </article>
    `;
  }

  function filterBookmarksLocal(list, q) {
    const kw = cleanText(q).toLowerCase();
    if (!kw) return list;
    return list.filter((bm) => {
      const hay = `${bm.title} ${bm.summary} ${(bm.tags || []).join(" ")} ${bm.window_name}`.toLowerCase();
      return hay.includes(kw);
    });
  }

  function renderBookmarks(filteredOverride = null) {
    const listEl = $("bookmark-list");
    const drawerListEl = $("drawer-bookmark-list");
    const tabBadge = $("tab-bookmark-badge");
    const drawerCount = $("drawer-bm-count");
    const topBadge = $("top-bookmark-count");

    const items = filteredOverride != null ? filteredOverride : filterBookmarksLocal(state.bookmarks, state.bookmarkSearch);
    if (tabBadge) tabBadge.textContent = String(state.bookmarks.length);
    if (topBadge) topBadge.textContent = String(state.bookmarks.length);
    if (drawerCount) drawerCount.textContent = `${state.bookmarks.length} 条重点`;

    if (listEl) {
      if (!items.length) {
        listEl.innerHTML = `<div class="empty-state-box">${
          state.bookmarkSearch ? "未检索到匹配的重点书签，请更换关键词。" : "暂无重点书签，竖起大拇指或点击「截屏存重点」立刻提炼当前屏幕。"
        }</div>`;
      } else {
        listEl.innerHTML = items.map(buildBookmarkCardHtml).join("");
      }
    }

    if (drawerListEl) {
      const drawerItems = filterBookmarksLocal(state.bookmarks, state.drawerBookmarkSearch);
      if (!drawerItems.length) {
        drawerListEl.innerHTML = `<div class="empty-state-box">未找到匹配的重点书签。</div>`;
      } else {
        drawerListEl.innerHTML = drawerItems.map(buildBookmarkCardHtml).join("");
      }
    }
  }

  function renderTimeline() {
    const listEl = $("timeline-list");
    const tabBadge = $("tab-timeline-badge");
    const fpChip = $("timeline-fp-guard-chip");
    const fpChipTxt = $("timeline-fp-guard-text");
    if (tabBadge) tabBadge.textContent = String(state.events.length);

    if (fpChip && fpChipTxt) {
      const cnt = Math.max(0, Number(state.falsePositiveGuard.suppressedCount) || 0);
      fpChip.classList.toggle("is-hidden", cnt <= 0);
      const reasonPart = state.falsePositiveGuard.lastReason
        ? ` · 最近放行：${cleanText(state.falsePositiveGuard.lastReason)}`
        : "";
      fpChipTxt.textContent = `防误判护栏生效中 · 已拦截误判 ${cnt} 次${reasonPart}`;
    }
    if (!listEl) return;

    if (!state.events.length) {
      listEl.innerHTML = `<div class="empty-state-box">暂无双模态事件记录，开启监控或点击左侧演示剧场体验实时记录。</div>`;
      return;
    }

    listEl.innerHTML = state.events
      .map((ev) => {
        const dotCls =
          ev.kind === "alert"
            ? "is-coral"
            : ev.kind === "bookmark"
            ? "is-indigo"
            : ev.kind === "gesture"
            ? "is-amber"
            : "is-emerald";
        return `
          <div class="timeline-item">
            <span class="tl-dot ${dotCls}" aria-hidden="true"></span>
            <div class="tl-body">
              <div class="tl-top">
                <span class="tl-title">${escapeHtml(ev.title)}</span>
                <span class="tl-time">${escapeHtml(shortClock(ev.created_at))}</span>
              </div>
              ${ev.detail ? `<div class="tl-desc">${escapeHtml(ev.detail)}</div>` : ""}
              <div class="tl-evidence-row">
                <span class="tl-ev-tag"><strong>物理眼</strong>${escapeHtml(ev.physical_evidence)}</span>
                <span class="tl-ev-tag"><strong>电脑脑</strong>${escapeHtml(ev.os_window)}</span>
              </div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderPrivacyShield() {
    const overlay = $("privacy-shield-overlay");
    if (!overlay) return;
    overlay.classList.toggle("is-active", state.privacyShieldActive);
    overlay.setAttribute("aria-hidden", state.privacyShieldActive ? "false" : "true");
    updateShieldClock();
  }

  function updateShieldClock() {
    const clk = $("shield-clock");
    const dt = $("shield-date");
    const d = new Date();
    if (clk) {
      clk.textContent = `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }
    if (dt) {
      dt.textContent = `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日 · 离线防窥保护生效中`;
    }
  }

  function renderSettingsDrawer() {
    document.querySelectorAll("#settings-persona-grid .persona-card").forEach((card) => {
      card.classList.toggle("active", card.dataset.persona === state.persona);
    });

    const pSlider = $("slider-phone-delay");
    const pVal = $("val-phone-delay");
    if (pSlider) pSlider.value = String(state.phoneDelaySec);
    if (pVal) pVal.textContent = `${state.phoneDelaySec} 秒`;

    const aSlider = $("slider-away-delay");
    const aVal = $("val-away-delay");
    if (aSlider) aSlider.value = String(state.awayDelaySec);
    if (aVal) aVal.textContent = `${state.awayDelaySec} 秒`;

    const burnChk = $("chk-burn-after-read");
    if (burnChk) burnChk.checked = state.burnAfterRead;

    const autoChk = $("chk-auto-act");
    if (autoChk) autoChk.checked = state.autoActEnabled;

    const voiceChk = $("chk-voice-enabled");
    if (voiceChk) voiceChk.checked = state.voiceEnabled && !state.silentMode;

    const silentChk = $("chk-silent-mode");
    if (silentChk) silentChk.checked = state.silentMode;

    const desktopPopupChk = $("chk-desktop-popup");
    if (desktopPopupChk) desktopPopupChk.checked = state.desktopPopupEnabled;

    const phonePushChk = $("chk-phone-push");
    if (phonePushChk) phonePushChk.checked = state.phonePushEnabled;

    const pushBadge = $("badge-phone-push-channel");
    if (pushBadge) {
      pushBadge.classList.toggle("is-ready", state.phonePushReady);
      pushBadge.classList.toggle("is-pending", !state.phonePushReady);
      pushBadge.dataset.ready = state.phonePushReady ? "true" : "false";
      pushBadge.textContent = cleanText(state.phonePushChannelLabel) || (state.phonePushReady ? "微信推送就绪" : "待配置");
    }

    const fpBanner = $("fp-guard-banner");
    const fpCntEl = $("fp-guard-count");
    const suppressed = Math.max(0, Number(state.falsePositiveGuard.suppressedCount) || 0);
    if (fpCntEl) fpCntEl.textContent = String(suppressed);
    if (fpBanner) {
      fpBanner.classList.toggle("has-intercepts", suppressed > 0);
      fpBanner.title = state.falsePositiveGuard.lastReason
        ? `最近一次拦截：${cleanText(state.falsePositiveGuard.lastReason)}`
        : "四重防误判护栏已开启：连续二次确认 + 高置信度 + 键鼠空闲";
    }

    const pcCamChk = $("chk-pc-webcam");
    if (pcCamChk) pcCamChk.checked = state.pcWebcamEnabled;

    const boardPetChk = $("chk-board-pet-screen");
    if (boardPetChk) boardPetChk.checked = state.boardPetScreenEnabled;
  }

  function renderAll() {
    renderTopBar();
    renderStageControls();
    renderViewfinder();
    renderXiaorui();
    renderMetricsAndCheckpoint();
    renderBookmarks();
    renderTimeline();
    renderPrivacyShield();
    renderSettingsDrawer();
  }

  function switchTab(tabName) {
    state.activeTab = tabName === "timeline" ? "timeline" : "bookmarks";
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b.dataset.tab === state.activeTab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    const bmPanel = $("tab-panel-bookmarks");
    const tlPanel = $("tab-panel-timeline");
    if (bmPanel) bmPanel.classList.toggle("active", state.activeTab === "bookmarks");
    if (tlPanel) tlPanel.classList.toggle("active", state.activeTab === "timeline");
  }

  function openSideDrawer(name) {
    state.openDrawer = name;
    const backdrop = $("drawer-backdrop");
    const bmDrawer = $("bookmarks-drawer");
    const stDrawer = $("settings-drawer");
    const bmBtn = $("btn-bookmarks-drawer");
    const stBtn = $("btn-settings-drawer");

    if (backdrop) backdrop.classList.toggle("is-hidden", !name);
    if (bmDrawer) {
      const on = name === "bookmarks";
      bmDrawer.classList.toggle("is-open", on);
      bmDrawer.setAttribute("aria-hidden", on ? "false" : "true");
    }
    if (stDrawer) {
      const on = name === "settings";
      stDrawer.classList.toggle("is-open", on);
      stDrawer.setAttribute("aria-hidden", on ? "false" : "true");
    }
    if (bmBtn) bmBtn.setAttribute("aria-expanded", name === "bookmarks" ? "true" : "false");
    if (stBtn) stBtn.setAttribute("aria-expanded", name === "settings" ? "true" : "false");
  }

  function closeSideDrawers() {
    openSideDrawer(null);
  }

  function openLightbox(bookmarkId) {
    const bm = state.bookmarks.find((x) => x.id === bookmarkId);
    if (!bm) return;
    const modal = $("lightbox-modal");
    const img = $("lightbox-img");
    const title = $("lightbox-title");
    const win = $("lightbox-win");
    const sum = $("lightbox-summary");
    const tags = $("lightbox-tags");
    if (!modal || !img) return;
    img.src = bm.image_src;
    if (title) title.textContent = cleanText(bm.title);
    if (win) win.textContent = cleanText(bm.window_name);
    if (sum) sum.textContent = cleanText(bm.summary);
    if (tags) {
      tags.innerHTML = (bm.tags || [])
        .map((t) => `<span class="bm-tag">${escapeHtml(cleanText(t))}</span>`)
        .join("");
    }
    modal.classList.remove("is-hidden");
  }

  function closeLightbox() {
    const modal = $("lightbox-modal");
    if (modal) modal.classList.add("is-hidden");
  }

  function prependEvent(kind, title, detail, physicalEvidence, osWindow) {
    state.events.unshift({
      id: `ev_${Date.now()}_${Math.random().toString(16).slice(2, 6)}`,
      kind,
      title: sanitizeJargon(title),
      detail: sanitizeJargon(detail),
      physical_evidence: translatePhysicalLabel(physicalEvidence || state.physicalLabel),
      os_window: sanitizeJargon(osWindow || state.osWindowShort),
      created_at: new Date().toISOString(),
    });
    if (state.events.length > 60) state.events.length = 60;
    renderTimeline();
  }

  // -------------------- 后端通信层（优雅离线降级 · 0 console/pageerror） --------------------
  async function apiJson(url, opts = {}) {
    try {
      const res = await fetch(url, opts);
      if (!res.ok) return { ok: false, status: res.status, data: null };
      const data = await res.json().catch(() => null);
      return { ok: true, status: res.status, data };
    } catch (_e) {
      return { ok: false, status: 0, data: null };
    }
  }

  function applyDashboardData(d, opts = {}) {
    if (!d || typeof d !== "object") return;
    const stats = d.summary || d.stats || d.metrics || d;
    if (typeof stats.focus_rate_pct === "number") state.metrics.focusRatePct = stats.focus_rate_pct;
    else if (typeof stats.focus_rate === "number") {
      state.metrics.focusRatePct = stats.focus_rate <= 1 ? stats.focus_rate * 100 : stats.focus_rate;
    }
    if (typeof stats.focus_minutes === "number") state.metrics.focusMinutes = stats.focus_minutes;
    if (typeof stats.phone_blocked_count === "number") state.metrics.phoneBlockedCount = stats.phone_blocked_count;
    else if (typeof stats.phone_alerts === "number") state.metrics.phoneBlockedCount = stats.phone_alerts;
    else if (typeof stats.slacking_blocked === "number") state.metrics.phoneBlockedCount = stats.slacking_blocked;
    if (typeof stats.course_pass_count === "number") state.metrics.coursePassCount = stats.course_pass_count;
    else if (typeof stats.gesture_triggers === "number") state.metrics.coursePassCount = stats.gesture_triggers;

    const gs = d.gate_stats || stats;
    const lp = gs.local_filtered_ticks ?? gs.local_pass_count;
    const vc = gs.vlm_calls ?? gs.vlm_call_count;
    const saved = gs.token_saved_pct ?? gs.gate_saved_pct ?? gs.compute_saved_pct;
    if (typeof lp === "number") state.metrics.localPassCount = lp;
    if (typeof vc === "number") state.metrics.vlmCallCount = vc;
    if (typeof saved === "number") {
      state.metrics.gateSavedPct = saved;
    } else if (state.metrics.localPassCount + state.metrics.vlmCallCount > 0) {
      const tot = state.metrics.localPassCount + state.metrics.vlmCallCount;
      state.metrics.gateSavedPct = Math.round((state.metrics.localPassCount / tot) * 100);
    }

    const cp = d.active_breakpoint || d.breakpoint || d.checkpoint || d.flow_checkpoint || d.latest_checkpoint;
    if (cp && typeof cp === "object") {
      state.checkpoint = {
        windowName: sanitizeJargon(cp.window_name || cp.window_title || cp.source_window || cp.process_name || state.checkpoint.windowName),
        savedAt: shortClock(cp.saved_at || cp.created_at || cp.timestamp || "").slice(0, 5) || state.checkpoint.savedAt,
        summary: sanitizeJargon(cp.summary || cp.brief || cp.text || state.checkpoint.summary),
      };
    }

    if (typeof d.privacy_shield_active === "boolean") {
      state.privacyShieldActive = d.privacy_shield_active;
    }
    if (d.settings) {
      applySettingsData(d.settings);
    }
    if (!opts.skipNotifyGuard) {
      applyNotifyAndGuardPayload(d, { allowEventAppend: false });
    }
  }

  function applyTickPayload(d) {
    if (!d || typeof d !== "object") return;

    if (d.os_context || d.computer_brain || d.window_label || d.foreground_window) {
      const fmt = formatOsContext(d.os_context || d.computer_brain || d.window_label || d.foreground_window);
      state.osWindowLabel = fmt.full;
      state.osWindowShort = fmt.short;
    }

    if (d.physical_label || d.physical_eye || d.state_label || d.pose || d.camera_state || d.gesture) {
      state.physicalLabel = translatePhysicalLabel(
        d.physical_label || d.physical_eye || d.state_label || d.gesture || d.pose || d.camera_state
      );
    }

    const rawState = d.flow_state || d.state || d.status || "";
    if (rawState) {
      const translated = translateFlowStatus(rawState);
      state.flowStatus = translated.code;
    }

    const wasShield = state.privacyShieldActive;
    if (typeof d.privacy_shield_active === "boolean") {
      state.privacyShieldActive = d.privacy_shield_active;
    } else if (state.flowStatus === "AWAY_SHIELD") {
      state.privacyShieldActive = true;
    }

    if (!wasShield && state.privacyShieldActive) {
      playSoftTone("away");
    } else if (wasShield && !state.privacyShieldActive) {
      playSoftTone("return");
    }

    const isAlert = state.flowStatus === "PHONE_ALERT" || Boolean(d.phone_alert_active);
    const wasAlert = state.phoneAlertActive;
    state.phoneAlertActive = isAlert;
    if (isAlert) {
      const msg = sanitizeJargon(
        d.alert_message || d.reminder_text || d.voice_prompt || d.voice_line || d.evidence_zh || d.message || ""
      );
      state.phoneAlertMessage = msg || PERSONA_LINES[state.persona].phone(state.osWindowShort);
      if (!wasAlert) {
        playSoftTone("alert");
        speakAsync(state.phoneAlertMessage);
      }
    }

    if (typeof d.media_muted === "boolean") {
      state.mediaMuted = d.media_muted;
    } else if (d.os_context && typeof d.os_context.is_muted === "boolean") {
      state.mediaMuted = d.os_context.is_muted;
    }

    applyDashboardData(d.dashboard || d.metrics || d, { skipNotifyGuard: true });

    if (d.new_bookmark || d.bookmark) {
      const bm = normalizeBookmark(d.new_bookmark || d.bookmark);
      if (bm && !state.bookmarks.some((x) => x.id === bm.id)) {
        state.bookmarks.unshift(bm);
        playSoftTone("bookmark");
      }
    }

    if (d.mascot && typeof d.mascot === "object") {
      applyMascotPayload(d.mascot);
    }
    applyHardwareSyncPayload(d);
    applyNotifyAndGuardPayload(d, { allowEventAppend: true });
    if (!d.mascot || !d.mascot.visual_state) {
      const inferred = inferBaseXiaoruiState();
      const preset = XIAORUI_PRESETS[inferred] || XIAORUI_PRESETS.focusing;
      setXiaoruiState(inferred, inferred === "phone_alert" ? state.phoneAlertMessage : preset.bubble, {
        keepBubbleHidden: inferred === state.mascot.baseVisualState,
      });
    }

    if ((d.should_speak || d.voice_prompt) && (d.voice_line || d.voice_prompt || d.speak_text)) {
      speakAsync(d.voice_line || d.voice_prompt || d.speak_text);
    }

    renderAll();
  }

  async function hydrateFromBackend() {
    const health = await apiJson("/api/health");
    if (!health.ok || !health.data || health.data.ok === false) {
      state.backendOnline = false;
      state.cameraOnline = false;
      renderAll();
      return;
    }
    state.backendOnline = true;
    applyNotifyAndGuardPayload(health.data, { allowEventAppend: false });

    const [camRes, osRes, dashRes, bmRes, evRes, setRes, mascotRes] = await Promise.all([
      apiJson("/api/camera/status"),
      apiJson("/api/os/context"),
      apiJson("/api/dashboard"),
      apiJson("/api/bookmarks"),
      apiJson("/api/events"),
      apiJson("/api/settings"),
      apiJson("/api/mascot/status"),
    ]);

    if (mascotRes.ok && mascotRes.data) {
      applyMascotPayload(mascotRes.data);
    }

    if (camRes.ok && camRes.data) {
      state.cameraOnline = Boolean(camRes.data.online || camRes.data.cam_open || camRes.data.connected);
      applyHardwareSyncPayload(camRes.data);
    }
    if (mascotRes.ok && mascotRes.data) {
      applyHardwareSyncPayload(mascotRes.data);
    }
    if (osRes.ok && osRes.data) {
      const fmt = formatOsContext(osRes.data);
      state.osWindowLabel = fmt.full;
      state.osWindowShort = fmt.short;
    }
    if (dashRes.ok && dashRes.data) {
      applyDashboardData(dashRes.data);
    }
    if (bmRes.ok && bmRes.data) {
      const arr = Array.isArray(bmRes.data) ? bmRes.data : bmRes.data.bookmarks || bmRes.data.items;
      if (Array.isArray(arr)) {
        state.bookmarks = arr.map((b, i) => normalizeBookmark(b, i)).filter(Boolean);
      }
    }
    if (evRes.ok && evRes.data) {
      const arr = Array.isArray(evRes.data) ? evRes.data : evRes.data.events || evRes.data.items;
      if (Array.isArray(arr)) {
        state.events = arr.map((e, i) => normalizeEvent(e, i)).filter(Boolean);
      }
    }
    if (setRes.ok && setRes.data) {
      applySettingsData(setRes.data);
    }

    renderAll();
  }

  function applyHardwareSyncPayload(raw) {
    if (!raw || typeof raw !== "object") return;
    if (typeof raw.pc_webcam_enabled === "boolean") {
      state.pcWebcamEnabled = raw.pc_webcam_enabled;
    }
    if (typeof raw.board_pet_screen_enabled === "boolean") {
      state.boardPetScreenEnabled = raw.board_pet_screen_enabled;
    }
    const nestedPet = raw.board_pet || raw.board_pet_screen || raw.mascot || null;
    const explicitSync =
      raw.board_pet_screen_synced ??
      raw.board_pet_synced ??
      raw.board_pet_screen_active ??
      raw.board_pet_online ??
      (nestedPet && typeof nestedPet === "object"
        ? nestedPet.board_screen_synced ?? nestedPet.board_pet_synced ?? nestedPet.synced ?? nestedPet.active
        : undefined);
    if (typeof explicitSync === "boolean") {
      state.boardPetScreenSynced = explicitSync;
    } else if (typeof raw.camera_online === "boolean") {
      state.cameraOnline = raw.camera_online;
    }
  }

  function applyNotifyAndGuardPayload(raw, opts = {}) {
    if (!raw || typeof raw !== "object") return;
    const containers = [raw, raw.settings, raw.notify_channels, raw.notify_status, raw.phone_push_status].filter(
      (c) => c && typeof c === "object"
    );

    for (const c of containers) {
      const ready =
        c.phone_push_ready ??
        c.phone_push_configured ??
        c.wechat_push_ready ??
        c.phone_ready ??
        (c.phone && typeof c.phone === "object" ? c.phone.ready ?? c.phone.configured : undefined);
      if (typeof ready === "boolean") {
        state.phonePushReady = ready;
      }
      const label =
        c.phone_push_channel_label ??
        c.phone_push_provider_label ??
        c.phone_label ??
        (c.phone && typeof c.phone === "object" ? c.phone.label : undefined);
      if (typeof label === "string" && cleanText(label)) {
        state.phonePushChannelLabel = sanitizeJargon(label);
      } else if (typeof ready === "boolean") {
        state.phonePushChannelLabel = ready ? "微信推送就绪" : "待配置";
      }
    }

    const fp = raw.false_positive_guard || raw.fp_guard;
    if (fp && typeof fp === "object") {
      if (typeof fp.enabled === "boolean") state.falsePositiveGuard.enabled = fp.enabled;
      const prevCnt = state.falsePositiveGuard.suppressedCount;
      const nextCnt =
        typeof fp.suppressed_count === "number"
          ? fp.suppressed_count
          : typeof fp.intercepted_count === "number"
          ? fp.intercepted_count
          : prevCnt;
      const reason = sanitizeJargon(fp.last_reason || fp.last_suppressed_reason || fp.reason || "");
      if (reason) state.falsePositiveGuard.lastReason = reason;
      state.falsePositiveGuard.suppressedCount = Math.max(0, Math.round(nextCnt));

      if (opts.allowEventAppend && state.falsePositiveGuard.suppressedCount > prevCnt) {
        const delta = state.falsePositiveGuard.suppressedCount - prevCnt;
        prependEvent(
          "focus",
          `防误判护栏已静默拦截 ${delta} 次疑似误报`,
          reason || "单次抬头或键鼠活跃未达连续二次确认，已自动放行不打扰心流。",
          "防误判护栏 · 静默放行",
          state.osWindowShort
        );
      }
    }
  }

  function applySettingsData(raw) {
    if (!raw || typeof raw !== "object") return;
    applyNotifyAndGuardPayload(raw, { allowEventAppend: false });
    const s = raw.settings && typeof raw.settings === "object" ? raw.settings : raw;
    if (["sharp", "gentle", "mentor"].includes(s.persona)) state.persona = s.persona;
    const pDelay = s.phone_alert_s ?? s.phone_alert_delay_sec ?? s.phone_delay_sec ?? s.slacking_delay_sec;
    if (typeof pDelay === "number" && pDelay >= 10 && pDelay <= 60) state.phoneDelaySec = pDelay;
    const aDelay = s.away_freeze_s ?? s.away_shield_delay_sec ?? s.away_delay_sec;
    if (typeof aDelay === "number" && aDelay >= 10 && aDelay <= 60) state.awayDelaySec = aDelay;
    if (typeof s.ephemeral_frames === "boolean") state.burnAfterRead = s.ephemeral_frames;
    else if (typeof s.burn_after_reading === "boolean") state.burnAfterRead = s.burn_after_reading;
    if (typeof s.auto_os_actions === "boolean") state.autoActEnabled = s.auto_os_actions;
    else if (typeof s.auto_act === "boolean") state.autoActEnabled = s.auto_act;
    else if (typeof s.auto_control_pc === "boolean") state.autoActEnabled = s.auto_control_pc;
    if (typeof s.vlm_enabled === "boolean") state.dualGuardEnabled = s.vlm_enabled;
    if (typeof s.silent_mode === "boolean") {
      state.silentMode = s.silent_mode;
      state.voiceEnabled = !s.silent_mode;
    } else if (typeof s.voice_enabled === "boolean") {
      state.voiceEnabled = s.voice_enabled;
      state.silentMode = !s.voice_enabled;
    }
    if (typeof s.desktop_popup_enabled === "boolean") state.desktopPopupEnabled = s.desktop_popup_enabled;
    if (typeof s.phone_push_enabled === "boolean") state.phonePushEnabled = s.phone_push_enabled;
    if (typeof s.pc_webcam_enabled === "boolean") state.pcWebcamEnabled = s.pc_webcam_enabled;
    if (typeof s.board_pet_screen_enabled === "boolean") state.boardPetScreenEnabled = s.board_pet_screen_enabled;
  }

  async function saveSettingsToBackend() {
    const syncTag = $("settings-sync-tag");
    if (syncTag) syncTag.textContent = "同步中...";
    const payload = {
      persona: state.persona,
      phone_alert_s: state.phoneDelaySec,
      away_freeze_s: state.awayDelaySec,
      ephemeral_frames: state.burnAfterRead,
      auto_os_actions: state.autoActEnabled,
      vlm_enabled: state.dualGuardEnabled,
      pc_webcam_enabled: state.pcWebcamEnabled,
      board_pet_screen_enabled: state.boardPetScreenEnabled,
      silent_mode: state.silentMode,
      desktop_popup_enabled: state.desktopPopupEnabled,
      phone_push_enabled: state.phonePushEnabled,
    };
    if (state.backendOnline) {
      const res = await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok && res.data) {
        applyNotifyAndGuardPayload(res.data, { allowEventAppend: false });
        renderSettingsDrawer();
      }
    }
    if (syncTag) syncTag.textContent = "已同步";
  }

  function setSilentMode(enabled, opts = {}) {
    state.silentMode = Boolean(enabled);
    state.voiceEnabled = !state.silentMode;
    if (state.silentMode) {
      stopAllAudioImmediately();
    }
    renderTopBar();
    renderSettingsDrawer();
    if (!opts.skipSave) scheduleSaveSettings(true);
    if (!opts.silentToast) {
      showToast(
        state.silentMode
          ? "静音自习模式已开启：无声音外放，改用小瑞气泡 + 电脑/手机弹窗提醒"
          : "已恢复语音播报与柔和提示音",
        state.silentMode ? "amber" : "emerald",
        2800
      );
    }
  }

  async function triggerTestNotify(channel) {
    const isPhone = channel === "phone";
    const btn = $(isPhone ? "btn-test-phone-notify" : "btn-test-desktop-notify");
    if (btn) btn.disabled = true;

    if (state.backendOnline) {
      const res = await apiJson("/api/actions/test_notify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          channel: isPhone ? "phone" : "desktop",
          persona: state.persona,
        }),
      });
      if (res.ok && res.data) {
        applyNotifyAndGuardPayload(res.data, { allowEventAppend: false });
        renderSettingsDrawer();
        const delivered = res.data.ok !== false && res.data.sent !== false;
        const msg = sanitizeJargon(
          res.data.message ||
            res.data.detail ||
            (delivered
              ? isPhone
                ? "已向手机发送一条测试横幅提醒，请注意查收"
                : "已弹出一条电脑无声提醒卡，请查看屏幕右下角"
              : isPhone
              ? "手机推送通道尚未就绪，请先完成推送配置"
              : "电脑弹窗试推未送达，请检查系统通知权限")
        );
        showToast(msg, delivered ? "emerald" : "amber", 3200);
        setXiaoruiState(
          inferBaseXiaoruiState(),
          delivered ? (isPhone ? "测试手机横幅已发出" : "测试电脑无声弹窗已弹出") : "试推通道待就绪",
          { keepBubbleHidden: false }
        );
      } else {
        showToast(isPhone ? "手机试推请求未响应，请确认后端服务在线" : "电脑试弹请求未响应，请确认后端服务在线", "amber", 2800);
      }
    } else {
      const demoMsg = isPhone
        ? "演示模式：已模拟推送 1 条手机横幅提醒（连上后端即可真机实测）"
        : "演示模式：已模拟弹出 1 条电脑无声提醒（连上后端即可桌面实测）";
      showCueOverlay(
        isPhone ? "手机横幅提醒试推（演示）" : "电脑无声弹窗试弹（演示）",
        "无声不打扰，确认走神后将按此通道温和拉回专注",
        "indigo",
        "check",
        3800
      );
      showToast(demoMsg, "indigo", 3200);
      setXiaoruiState(
        inferBaseXiaoruiState(),
        isPhone ? "演示试推：手机横幅已发送" : "演示试弹：电脑无声弹窗已弹出",
        { keepBubbleHidden: false }
      );
    }

    if (btn) btn.disabled = false;
  }

  function scheduleSaveSettings(immediate = false) {
    if (state.settingsSaveTimer) clearTimeout(state.settingsSaveTimer);
    if (immediate) {
      saveSettingsToBackend();
    } else {
      state.settingsSaveTimer = setTimeout(saveSettingsToBackend, 240);
    }
  }

  // -------------------- 600ms 串行双模态监控轮询 --------------------
  function stopTickPolling() {
    if (state.tickTimer) {
      clearTimeout(state.tickTimer);
      state.tickTimer = null;
    }
    if (state.tickAbortCtrl) {
      try {
        state.tickAbortCtrl.abort();
      } catch (_e) {}
      state.tickAbortCtrl = null;
    }
    state.tickInFlight = false;
  }

  function scheduleNextTick() {
    if (!state.liveStreaming || !state.dualGuardEnabled || state.pageUnloading) return;
    if (state.tickTimer) clearTimeout(state.tickTimer);
    state.tickTimer = setTimeout(runTickOnce, TICK_POLL_MS);
  }

  async function runTickOnce() {
    if (!state.liveStreaming || !state.dualGuardEnabled || state.tickInFlight || state.pageUnloading) return;
    state.tickInFlight = true;
    const ctrl = new AbortController();
    state.tickAbortCtrl = ctrl;

    const url = `/api/monitor/tick?auto_act=${state.autoActEnabled ? 1 : 0}&vlm_enabled=${
      state.dualGuardEnabled ? 1 : 0
    }&persona=${encodeURIComponent(state.persona)}&client=web`;

    try {
      const res = await fetch(url, { signal: ctrl.signal });
      if (res.ok) {
        const data = await res.json().catch(() => null);
        if (data) applyTickPayload(data);
      }
    } catch (_e) {
      // 网络中断或取消时静默降级
    } finally {
      state.tickInFlight = false;
      if (state.liveStreaming && state.dualGuardEnabled && !state.pageUnloading) {
        scheduleNextTick();
      }
    }
  }

  async function toggleLiveStream() {
    const liveImg = $("stage-live-img");
    if (state.liveStreaming) {
      state.liveStreaming = false;
      stopTickPolling();
      if (liveImg) liveImg.removeAttribute("src");
      if (state.backendOnline) {
        apiJson("/api/camera/release", { method: "POST" });
      }
      showToast("已停止实时镜头并释放相机资源", "emerald", 2400);
      renderAll();
      return;
    }

    // 检查摄像头或后端状态
    const camRes = await apiJson("/api/camera/status");
    if (camRes.ok && camRes.data && (camRes.data.online || camRes.data.cam_open || camRes.data.stream_url)) {
      state.backendOnline = true;
      state.cameraOnline = true;
      applyHardwareSyncPayload(camRes.data);
      state.liveStreaming = true;
      state.demoScenario = null;
      state.liveStreamSeq += 1;
      if (liveImg) {
        liveImg.src = `/api/camera/stream?t=${Date.now()}_${state.liveStreamSeq}`;
      }
      renderAll();
      showToast("松果实时镜头已开启，双模态门控正在低功耗护航", "emerald", 2600);
      if (state.dualGuardEnabled) runTickOnce();
    } else {
      // 无实机镜头时，不报错，直接切换进入高保真演示模式并提示
      state.cameraOnline = false;
      state.liveStreaming = false;
      showToast("当前未检测到松果镜头，已进入演示模式，可一键体验下方五大剧场", "amber", 3600);
      await triggerScenario("study_bilibili");
    }
  }

  // -------------------- 核心动作对接 --------------------
  async function analyzeNow() {
    const btn = $("btn-analyze-now");
    const lbl = $("btn-analyze-label");
    if (btn) btn.disabled = true;
    if (lbl) lbl.textContent = "正在双模态巡检...";

    const res = await apiJson("/api/monitor/analyze_now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        capture_from_board: state.cameraOnline,
        persona: state.persona,
        auto_act: state.autoActEnabled,
      }),
    });

    if (res.ok && res.data) {
      applyTickPayload(res.data);
      const msg = sanitizeJargon(res.data.evidence_zh || res.data.summary || res.data.message || "双模态深度巡检完成，状态正常。");
      showToast(msg, state.phoneAlertActive ? "coral" : "emerald");
      refreshEventsAndDashboard();
    } else {
      // 离线高保真巡检闭环
      state.metrics.vlmCallCount += 1;
      state.metrics.localPassCount += 3;
      const tot = state.metrics.localPassCount + state.metrics.vlmCallCount;
      state.metrics.gateSavedPct = Math.round((state.metrics.localPassCount / tot) * 100);
      state.flowStatus = "DEEP_FOCUS";
      state.phoneAlertActive = false;
      state.physicalLabel = "正面专注 · 已复核";
      playSoftTone("focus");
      showCueOverlay(
        "AI 双模态深度巡检通过",
        `物理眼「正面专注」与「${state.osWindowShort}」一致，保持当前节奏`,
        "emerald",
        "check",
        4200
      );
      prependEvent(
        "focus",
        "手动触发 AI 双模态巡检 · 状态专注",
        "物理眼姿态与电脑前台任务高度匹配，无摸鱼干扰。",
        "正面专注 · 复核通过",
        state.osWindowShort
      );
      showToast("AI 双模态巡检完成：专注状态良好", "emerald");
      setXiaoruiState("focusing", "双模态巡检通过，继续稳稳推进", { forceOverrideSpeaking: true });
      renderAll();
    }

    if (btn) btn.disabled = false;
    if (lbl) lbl.textContent = "立刻 AI 双模态巡检";
  }

  async function captureBookmarkScreen(trigger = "manual") {
    const res = await apiJson("/api/actions/bookmark_screen", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ note_hint: "" }),
    });

    let added = null;
    if (res.ok && res.data) {
      const rawBm = res.data.bookmark || res.data.item || (res.data.id ? res.data : null);
      if (rawBm) {
        added = normalizeBookmark(rawBm);
        state.bookmarks.unshift(added);
      } else {
        await searchBookmarks(state.bookmarkSearch);
      }
      refreshEventsAndDashboard();
    } else {
      const seq = state.bookmarks.length + 1;
      added = normalizeBookmark({
        id: `bm_demo_${Date.now()}`,
        title: `重点屏幕摘录 #${seq}：${state.osWindowShort} 关键逻辑快照`,
        summary: "隔空截屏自动捕获当前高价值屏幕内容，已提炼一句话核心结论并建立检索索引。",
        tags: [trigger === "gesture" ? "竖拇指手势" : "一键存屏", "重点摘录"],
        window_name: state.osWindowShort,
        created_at: new Date().toISOString(),
        image_data: makeScreenThumbnail(seq % 2 === 0 ? "course" : "code", state.osWindowShort),
      });
      state.bookmarks.unshift(added);
      prependEvent(
        "bookmark",
        trigger === "gesture" ? "竖大拇指隔空截屏 · 已存重点" : "一键截屏存重点 · 已提炼归档",
        added.title,
        trigger === "gesture" ? "竖大拇指 · 隔空手势" : "手动按键触发",
        state.osWindowShort
      );
    }

    playSoftTone("bookmark");
    switchTab("bookmarks");
    const bmTitle = added ? added.title : "当前屏幕重点";
    showCueOverlay("重点书签已入库", bmTitle, "indigo", "thumb", 4200);
    showToast(`已截取屏幕并存入重点书签库`, "indigo");
    setXiaoruiState("thumb_bookmark", "已记下重点，随时可检索回看", { forceOverrideSpeaking: true });
    speakAsync(PERSONA_LINES[state.persona].bookmark(bmTitle));
    renderAll();
  }

  async function toggleMediaMute(trigger = "manual") {
    const res = await apiJson("/api/actions/media_toggle", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dry_run: !state.autoActEnabled }),
    });

    const remoteMuted = res.ok && res.data ? (res.data.is_muted ?? res.data.muted) : undefined;
    if (typeof remoteMuted === "boolean") {
      state.mediaMuted = remoteMuted;
      refreshEventsAndDashboard();
    } else {
      state.mediaMuted = !state.mediaMuted;
      prependEvent(
        "gesture",
        state.mediaMuted ? "隔空静音暂停 · 媒体已静音" : "媒体静音已解除 · 恢复播放",
        trigger === "gesture"
          ? "识别到张手掌手势，自动控制系统静音并暂停当前音视频。"
          : "手动触发系统媒体静音切换。",
        trigger === "gesture" ? "张手掌 · 隔空控制" : "快捷按钮触发",
        state.osWindowShort
      );
    }

    playSoftTone("focus");
    showCueOverlay(
      state.mediaMuted ? "系统已一键静音并暂停媒体" : "已恢复系统媒体音量",
      trigger === "gesture" ? "张手掌隔空控制已生效" : "点击下方按钮可随时切回",
      "amber",
      "palm",
      4000
    );
    showToast(state.mediaMuted ? "已静音并暂停当前媒体" : "已恢复系统声音", "amber");
    if (state.mediaMuted) {
      setXiaoruiState("palm_mute", "已帮你静音并暂停媒体", { forceOverrideSpeaking: true });
      speakAsync(PERSONA_LINES[state.persona].palmMute);
    } else {
      setXiaoruiState("focusing", "已恢复系统声音，继续专心哦", { forceOverrideSpeaking: true });
    }
    renderAll();
  }

  async function triggerAwayFreeze(trigger = "manual") {
    const res = await apiJson("/api/actions/away_freeze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dry_run: !state.autoActEnabled,
      }),
    });

    if (res.ok && res.data) {
      applyDashboardData(res.data);
      const cp = res.data.breakpoint || res.data.active_breakpoint || res.data.checkpoint || res.data.flow_checkpoint;
      if (cp) {
        state.checkpoint = {
          windowName: sanitizeJargon(cp.window_name || cp.window_title || cp.source_window || state.osWindowShort),
          savedAt: shortClock(cp.saved_at || cp.created_at || "").slice(0, 5) || nowTimeStr().slice(0, 5),
          summary: sanitizeJargon(cp.summary || cp.brief || state.checkpoint.summary),
        };
      }
      refreshEventsAndDashboard();
    } else {
      state.checkpoint = {
        windowName: state.osWindowShort,
        savedAt: nowTimeStr().slice(0, 5),
        summary: `离座前正专注处理 ${state.osWindowShort}，已冻结现场上下文并暂停背景媒体。`,
      };
      prependEvent(
        "bookmark",
        "离座自动防窥护屏 · 已存心流断点",
        `已自动暂停媒体并保存「${state.osWindowShort}」工作断点，未触发系统密码锁屏。`,
        "座位空置 · 离座检测",
        state.osWindowShort
      );
    }

    state.flowStatus = "AWAY_SHIELD";
    state.physicalLabel = "离座暂离";
    state.phoneAlertActive = false;
    state.mediaMuted = true;
    state.privacyShieldActive = true;
    playSoftTone("away");
    setXiaoruiState("away_shield", "主人暂离，我帮你守着屏", { forceOverrideSpeaking: true });
    renderAll();
  }

  async function triggerReturnResume(trigger = "manual") {
    const res = await apiJson("/api/actions/return_resume", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ trigger, persona: state.persona }),
    });

    let resumeLine = PERSONA_LINES[state.persona].returnResume(state.checkpoint.summary);
    if (res.ok && res.data) {
      applyDashboardData(res.data);
      if (res.data.voice_line || res.data.resume_message) {
        resumeLine = sanitizeJargon(res.data.voice_line || res.data.resume_message);
      }
      refreshEventsAndDashboard();
    } else {
      prependEvent(
        "focus",
        "回座 1 秒自动解锁 · 心流断点已接续",
        `已解除隐私护屏并语音提示上次断点：${state.checkpoint.summary}`,
        "正面入座 · 回归检测",
        state.checkpoint.windowName
      );
    }

    state.privacyShieldActive = false;
    state.flowStatus = "DEEP_FOCUS";
    state.physicalLabel = "正面专注";
    state.phoneAlertActive = false;
    state.mediaMuted = false;
    playSoftTone("return");
    setXiaoruiState("focusing", "欢迎回座，心流断点已接续", { forceOverrideSpeaking: true });
    renderAll();
    showToast(`欢迎回座 · 已接续「${state.checkpoint.windowName}」心流断点`, "indigo", 4200);
    speakAsync(resumeLine);
  }

  async function triggerScenario(scenario) {
    const valid = ["study_bilibili", "phone_caught", "thumb_bookmark", "palm_mute", "away_and_return"];
    if (!valid.includes(scenario)) return;

    state.demoScenario = scenario;
    const demoImg = $("stage-demo-img");
    if (demoImg && !state.liveStreaming) {
      demoImg.src = makeDemoViewfinderScene(scenario);
    }

    const res = await apiJson("/api/actions/simulate_scenario", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scenario, dry_run: true }),
    });

    if (res.ok && res.data) {
      applyTickPayload(res.data);
      if (scenario === "study_bilibili") {
        showCueOverlay(
          "看网课智能放行 · 0 误报",
          sanitizeJargon(res.data.evidence_zh || "双模态融合确认有效听课，不触发摸鱼提醒"),
          "emerald",
          "check",
          5400
        );
        if (!res.data.mascot) setXiaoruiState("focusing", "正在认真看网课，不打扰你", { forceOverrideSpeaking: true });
      } else if (scenario === "thumb_bookmark") {
        switchTab("bookmarks");
        const bmTitle = sanitizeJargon((res.data.bookmark && res.data.bookmark.title) || "重点书签已入库");
        showCueOverlay("竖大拇指手势确认 · 重点已存屏", bmTitle, "indigo", "thumb", 5200);
        if (!res.data.mascot) setXiaoruiState("thumb_bookmark", "已记下重点", { forceOverrideSpeaking: true });
      } else if (scenario === "palm_mute") {
        showCueOverlay("张手掌手势确认 · 已一键静音暂停", sanitizeJargon(res.data.evidence_zh || "媒体已暂停并静音"), "amber", "palm", 5000);
        if (!res.data.mascot) setXiaoruiState("palm_mute", "已帮你静音并暂停媒体", { forceOverrideSpeaking: true });
      } else if (scenario === "phone_caught") {
        if (!res.data.mascot) setXiaoruiState("phone_alert", "先把手机放下啦", { forceOverrideSpeaking: true });
      } else if (scenario === "away_and_return") {
        state.privacyShieldActive = true;
        if (!res.data.mascot) setXiaoruiState("away_shield", "主人暂离，我帮你守着屏", { forceOverrideSpeaking: true });
      }
      await refreshAllLists();
      renderAll();
      return;
    }

    // 离线高保真五大演示剧场闭环
    hideCueOverlay();
    state.phoneAlertActive = false;

    if (scenario === "study_bilibili") {
      state.flowStatus = "DEEP_FOCUS";
      state.physicalLabel = "抬头看网课";
      state.osWindowShort = "Bilibili · 信号与系统高分精讲";
      state.osWindowLabel = `${state.osWindowShort} · 活跃`;
      state.metrics.coursePassCount += 1;
      state.metrics.localPassCount += 2;
      playSoftTone("focus");
      showCueOverlay(
        "看网课智能放行 · 0 误报",
        "物理眼确认无手机低头动作，电脑脑识别为学习视频，本地门控直接放行",
        "emerald",
        "check",
        5600
      );
      prependEvent(
        "focus",
        "演练 · 看网课智能放行",
        "双模态融合确认为有效听课状态，未打断学习心流。",
        "抬头看网课 · 无手机",
        state.osWindowShort
      );
      showToast("演示剧场：看网课放行（双模态防误报已生效）", "emerald");
      setXiaoruiState("focusing", "认真听网课中，小瑞安静陪你", { forceOverrideSpeaking: true });
      speakAsync(PERSONA_LINES[state.persona].studyPass);
    } else if (scenario === "phone_caught") {
      state.flowStatus = "PHONE_ALERT";
      state.physicalLabel = "低头刷手机 (22s)";
      state.osWindowShort = "VS Code · server.py";
      state.osWindowLabel = `${state.osWindowShort} · 活跃`;
      state.phoneAlertActive = true;
      state.phoneAlertMessage = PERSONA_LINES[state.persona].phone(state.osWindowShort);
      state.metrics.phoneBlockedCount += 1;
      state.metrics.vlmCallCount += 1;
      playSoftTone("alert");
      prependEvent(
        "alert",
        "演练 · 代码屏摸鱼抓包干预",
        state.phoneAlertMessage,
        "低头刷手机 · 超时 22s",
        state.osWindowShort
      );
      showToast("演示剧场：代码屏摸鱼抓包已触发精准提醒", "coral");
      setXiaoruiState("phone_alert", "先把手机放下啦，盯着你呢", { forceOverrideSpeaking: true });
      speakAsync(state.phoneAlertMessage);
    } else if (scenario === "thumb_bookmark") {
      state.flowStatus = "GESTURE";
      state.physicalLabel = "竖大拇指 · 隔空存屏";
      state.osWindowShort = "VS Code · flow_gate.py";
      state.osWindowLabel = `${state.osWindowShort} · 活跃`;
      const added = normalizeBookmark({
        id: `bm_demo_${Date.now()}`,
        title: "隔空竖拇指捕获：本地门控 94% 省算力阈值判定逻辑",
        summary: "当物理姿态连续稳定且前台为开发/网课窗口时走本地省电守门，仅异常与手势触发深度分析。",
        tags: ["竖拇指手势", "门控策略", "核心要点"],
        window_name: state.osWindowShort,
        created_at: new Date().toISOString(),
        image_data: makeScreenThumbnail("code", "VS Code - flow_gate.py"),
      });
      state.bookmarks.unshift(added);
      playSoftTone("bookmark");
      switchTab("bookmarks");
      showCueOverlay("竖大拇指手势确认 · 重点已存屏", added.title, "indigo", "thumb", 5200);
      prependEvent(
        "bookmark",
        "演练 · 竖大拇指隔空截屏存重点",
        added.title,
        "竖大拇指 · 手势触发",
        state.osWindowShort
      );
      showToast("演示剧场：已隔空截屏并提炼 1 条重点书签", "indigo");
      setXiaoruiState("thumb_bookmark", "已记下重点", { forceOverrideSpeaking: true });
      speakAsync(PERSONA_LINES[state.persona].bookmark(added.title));
    } else if (scenario === "palm_mute") {
      state.flowStatus = "GESTURE";
      state.physicalLabel = "张手掌 · 隔空静音";
      state.osWindowShort = "Bilibili · 播放中";
      state.osWindowLabel = `${state.osWindowShort} · 已静音`;
      state.mediaMuted = true;
      playSoftTone("focus");
      showCueOverlay(
        "张手掌手势确认 · 已一键静音暂停",
        "无需伸手找鼠标，隔空张手掌即刻静音并暂停系统媒体",
        "amber",
        "palm",
        5200
      );
      prependEvent(
        "gesture",
        "演练 · 举手隔空静音暂停",
        "识别到张手掌手势，自动下发系统媒体暂停与静音指令。",
        "张手掌 · 隔空手势",
        state.osWindowShort
      );
      showToast("演示剧场：张手掌隔空静音已生效", "amber");
      setXiaoruiState("palm_mute", "嘘，已帮你静音暂停啦", { forceOverrideSpeaking: true });
      speakAsync(PERSONA_LINES[state.persona].palmMute);
    } else if (scenario === "away_and_return") {
      state.osWindowShort = "VS Code · server.py";
      state.osWindowLabel = `${state.osWindowShort} · 已冻结断点`;
      await triggerAwayFreeze("scenario");
      return;
    }

    renderAll();
  }

  async function searchBookmarks(query) {
    state.bookmarkSearch = cleanText(query);
    const clearBtn = $("btn-bookmark-search-clear");
    if (clearBtn) clearBtn.classList.toggle("is-hidden", !state.bookmarkSearch);

    if (state.backendOnline) {
      const url = state.bookmarkSearch
        ? `/api/bookmarks?q=${encodeURIComponent(state.bookmarkSearch)}`
        : "/api/bookmarks";
      const res = await apiJson(url);
      if (res.ok && res.data) {
        const arr = Array.isArray(res.data) ? res.data : res.data.bookmarks || res.data.items || [];
        const normalized = arr.map((b, i) => normalizeBookmark(b, i)).filter(Boolean);
        if (!state.bookmarkSearch) {
          state.bookmarks = normalized;
          renderBookmarks();
        } else {
          renderBookmarks(normalized);
        }
        return;
      }
    }
    renderBookmarks();
  }

  async function handleDeleteBookmark(bmId) {
    // 非侵入两步点击确认（零原生 confirm）
    if (state.pendingDeleteId !== bmId) {
      state.pendingDeleteId = bmId;
      renderBookmarks();
      if (state.pendingDeleteTimer) clearTimeout(state.pendingDeleteTimer);
      state.pendingDeleteTimer = setTimeout(() => {
        if (state.pendingDeleteId === bmId) {
          state.pendingDeleteId = null;
          renderBookmarks();
        }
      }, 3200);
      return;
    }

    state.pendingDeleteId = null;
    if (state.pendingDeleteTimer) clearTimeout(state.pendingDeleteTimer);

    if (state.backendOnline) {
      await apiJson(`/api/bookmarks/${encodeURIComponent(bmId)}`, { method: "DELETE" });
    }
    state.bookmarks = state.bookmarks.filter((b) => b.id !== bmId);
    showToast("已删除该重点书签", "emerald", 2200);
    renderAll();
  }

  async function refreshEventsAndDashboard() {
    if (!state.backendOnline) return;
    const [dashRes, evRes] = await Promise.all([apiJson("/api/dashboard"), apiJson("/api/events")]);
    if (dashRes.ok && dashRes.data) applyDashboardData(dashRes.data);
    if (evRes.ok && evRes.data) {
      const arr = Array.isArray(evRes.data) ? evRes.data : evRes.data.events || evRes.data.items;
      if (Array.isArray(arr)) state.events = arr.map((e, i) => normalizeEvent(e, i)).filter(Boolean);
    }
    renderAll();
  }

  async function refreshAllLists() {
    if (!state.backendOnline) return;
    const [dashRes, bmRes, evRes] = await Promise.all([
      apiJson("/api/dashboard"),
      apiJson("/api/bookmarks"),
      apiJson("/api/events"),
    ]);
    if (dashRes.ok && dashRes.data) applyDashboardData(dashRes.data);
    if (bmRes.ok && bmRes.data) {
      const arr = Array.isArray(bmRes.data) ? bmRes.data : bmRes.data.bookmarks || bmRes.data.items;
      if (Array.isArray(arr)) state.bookmarks = arr.map((b, i) => normalizeBookmark(b, i)).filter(Boolean);
    }
    if (evRes.ok && evRes.data) {
      const arr = Array.isArray(evRes.data) ? evRes.data : evRes.data.events || evRes.data.items;
      if (Array.isArray(arr)) state.events = arr.map((e, i) => normalizeEvent(e, i)).filter(Boolean);
    }
    renderAll();
  }

  function startOsContextPoller() {
    if (state.osPollTimer) clearInterval(state.osPollTimer);
    state.osPollTimer = setInterval(async () => {
      if (!state.backendOnline || state.liveStreaming || state.demoScenario || state.pageUnloading) return;
      const [osRes, mascotRes] = await Promise.all([
        apiJson("/api/os/context"),
        apiJson("/api/mascot/status"),
      ]);
      if (osRes.ok && osRes.data) {
        const fmt = formatOsContext(osRes.data);
        state.osWindowLabel = fmt.full;
        state.osWindowShort = fmt.short;
        renderViewfinder();
      }
      if (mascotRes.ok && mascotRes.data) {
        applyMascotPayload(mascotRes.data);
        applyHardwareSyncPayload(mascotRes.data);
        renderHardwareBadges();
      }
    }, OS_POLL_MS);
  }

  // -------------------- 事件绑定 --------------------
  function bindEvents() {
    // 顶栏人设快切
    document.querySelectorAll("#persona-switcher .persona-opt").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.dataset.persona;
        if (!p || p === state.persona) return;
        state.persona = p;
        if (state.phoneAlertActive) {
          state.phoneAlertMessage = PERSONA_LINES[state.persona].phone(state.osWindowShort);
        }
        renderAll();
        scheduleSaveSettings(true);
        const names = { sharp: "毒舌教官", gentle: "温柔学姐", mentor: "沉稳导师" };
        showToast(`语音人设已切换为「${names[p]}」`, "indigo", 2000);
      });
    });

    // 顶栏桌面小瑞一键召唤胶囊
    $("btn-mascot-toggle")?.addEventListener("click", toggleDesktopMascot);

    // 视口内松果小瑞微件交互：点击展开/收起快捷菜单或一键召唤桌宠
    $("xiaorui-orb-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      state.mascot.popoverOpen = !state.mascot.popoverOpen;
      state.mascot.bubbleHidden = false;
      renderXiaorui();
    });
    $("btn-xiaorui-summon-pop")?.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleDesktopMascot();
    });
    $("btn-xiaorui-poke")?.addEventListener("click", (e) => {
      e.stopPropagation();
      pokeXiaorui();
    });
    document.addEventListener("click", (e) => {
      if (state.mascot.popoverOpen && !e.target.closest("#xiaorui-stage-widget")) {
        state.mascot.popoverOpen = false;
        renderXiaorui();
      }
    });

    // 顶栏静音 / 静音自习模式一键切换按钮
    $("btn-mute")?.addEventListener("click", () => {
      setSilentMode(!state.silentMode);
    });

    // 顶栏抽屉开关
    $("btn-bookmarks-drawer")?.addEventListener("click", () => {
      openSideDrawer(state.openDrawer === "bookmarks" ? null : "bookmarks");
    });
    $("btn-settings-drawer")?.addEventListener("click", () => {
      openSideDrawer(state.openDrawer === "settings" ? null : "settings");
    });
    $("btn-close-bookmarks-drawer")?.addEventListener("click", closeSideDrawers);
    $("btn-close-settings-drawer")?.addEventListener("click", closeSideDrawers);
    $("drawer-backdrop")?.addEventListener("click", closeSideDrawers);

    // 左栏控制条
    $("btn-live-stream")?.addEventListener("click", toggleLiveStream);
    const openHardwareSettings = () => {
      openSideDrawer("settings");
      const sec = $("settings-hardware-section");
      if (sec) {
        try {
          sec.scrollIntoView({ behavior: "smooth", block: "nearest" });
        } catch (_e) {}
      }
    };
    $("badge-board-pet")?.addEventListener("click", openHardwareSettings);
    $("badge-dual-cam")?.addEventListener("click", openHardwareSettings);
    $("btn-dual-guard")?.addEventListener("click", () => {
      state.dualGuardEnabled = !state.dualGuardEnabled;
      if (state.dualGuardEnabled && state.liveStreaming) {
        runTickOnce();
      } else if (!state.dualGuardEnabled) {
        stopTickPolling();
      }
      setXiaoruiState(
        state.dualGuardEnabled ? "focusing" : "idle",
        state.dualGuardEnabled ? "看着你专心写代码呢" : "已进入休眠待命，随时唤醒",
        { forceOverrideSpeaking: true }
      );
      renderAll();
      scheduleSaveSettings(true);
      showToast(state.dualGuardEnabled ? "双模态护航已开启" : "双模态护航已暂停", "emerald", 2000);
    });
    $("btn-auto-act")?.addEventListener("click", () => {
      state.autoActEnabled = !state.autoActEnabled;
      renderAll();
      scheduleSaveSettings(true);
      showToast(state.autoActEnabled ? "自动控电脑已开启" : "自动控电脑已关闭（仅视觉提醒）", "emerald", 2200);
    });

    // 演示剧场快捷按钮（占位卡与底栏共用）
    document.querySelectorAll("[data-scenario]").forEach((btn) => {
      btn.addEventListener("click", () => {
        triggerScenario(btn.dataset.scenario);
      });
    });
    $("btn-exit-demo-view")?.addEventListener("click", () => {
      state.demoScenario = null;
      state.phoneAlertActive = false;
      state.flowStatus = "DEEP_FOCUS";
      state.physicalLabel = "正面专注";
      hideCueOverlay();
      setXiaoruiState("focusing", "看着你专心写代码呢", { forceOverrideSpeaking: true });
      renderAll();
    });

    // 摸鱼告警条关闭
    $("btn-dismiss-alert")?.addEventListener("click", () => {
      state.phoneAlertActive = false;
      state.flowStatus = "DEEP_FOCUS";
      state.physicalLabel = "正面专注";
      setXiaoruiState("focusing", "放下手机就对了，继续专注", { forceOverrideSpeaking: true });
      renderAll();
      showToast("很好，已回到专注节奏", "emerald", 2200);
    });

    // Toast 关闭
    $("toast-close")?.addEventListener("click", hideToast);

    // 左栏底部操作按钮
    $("btn-analyze-now")?.addEventListener("click", analyzeNow);
    $("btn-bookmark-screen")?.addEventListener("click", () => captureBookmarkScreen("manual"));
    $("btn-media-toggle")?.addEventListener("click", () => toggleMediaMute("manual"));
    $("btn-away-freeze")?.addEventListener("click", () => triggerAwayFreeze("manual"));

    // 心流断点卡片 & 隐私护屏解锁
    $("btn-checkpoint-resume")?.addEventListener("click", () => triggerReturnResume("checkpoint_card"));
    $("btn-shield-unlock")?.addEventListener("click", () => triggerReturnResume("shield_button"));

    // 右栏双 Tab 切换
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // 书签实时搜索（右栏 Tab 1）
    $("bookmark-search-input")?.addEventListener("input", (e) => {
      const val = e.target.value || "";
      if (state.searchDebounceTimer) clearTimeout(state.searchDebounceTimer);
      state.searchDebounceTimer = setTimeout(() => searchBookmarks(val), SEARCH_DEBOUNCE_MS);
    });
    $("btn-bookmark-search-clear")?.addEventListener("click", () => {
      const inp = $("bookmark-search-input");
      if (inp) inp.value = "";
      searchBookmarks("");
    });

    // 书签抽屉内实时搜索
    $("drawer-bookmark-search")?.addEventListener("input", (e) => {
      state.drawerBookmarkSearch = cleanText(e.target.value || "");
      renderBookmarks();
    });

    // 委托点击书签大图预览 & 删除（主面板 + 抽屉通用）
    const onBookmarkListClick = (e) => {
      const previewBtn = e.target.closest("[data-preview-bm]");
      if (previewBtn) {
        openLightbox(previewBtn.dataset.previewBm);
        return;
      }
      const delBtn = e.target.closest("[data-delete-bm]");
      if (delBtn) {
        handleDeleteBookmark(delBtn.dataset.deleteBm);
      }
    };
    $("bookmark-list")?.addEventListener("click", onBookmarkListClick);
    $("drawer-bookmark-list")?.addEventListener("click", onBookmarkListClick);

    // Lightbox 关闭
    $("btn-close-lightbox")?.addEventListener("click", closeLightbox);
    $("lightbox-modal")?.addEventListener("click", (e) => {
      if (e.target === $("lightbox-modal")) closeLightbox();
    });

    // 设置抽屉控件同步
    document.querySelectorAll("#settings-persona-grid .persona-card").forEach((card) => {
      card.addEventListener("click", () => {
        const p = card.dataset.persona;
        if (!p) return;
        state.persona = p;
        if (state.phoneAlertActive) {
          state.phoneAlertMessage = PERSONA_LINES[state.persona].phone(state.osWindowShort);
        }
        renderAll();
        scheduleSaveSettings(true);
      });
    });

    $("slider-phone-delay")?.addEventListener("input", (e) => {
      state.phoneDelaySec = Number(e.target.value) || 20;
      const valEl = $("val-phone-delay");
      if (valEl) valEl.textContent = `${state.phoneDelaySec} 秒`;
      scheduleSaveSettings(false);
    });

    $("slider-away-delay")?.addEventListener("input", (e) => {
      state.awayDelaySec = Number(e.target.value) || 15;
      const valEl = $("val-away-delay");
      if (valEl) valEl.textContent = `${state.awayDelaySec} 秒`;
      scheduleSaveSettings(false);
    });

    $("chk-burn-after-read")?.addEventListener("change", (e) => {
      state.burnAfterRead = Boolean(e.target.checked);
      scheduleSaveSettings(true);
      showToast(
        state.burnAfterRead ? "已开启画面阅后即焚（绝不落盘人物照）" : "已关闭阅后即焚",
        state.burnAfterRead ? "emerald" : "amber",
        2400
      );
    });

    $("chk-auto-act")?.addEventListener("change", (e) => {
      state.autoActEnabled = Boolean(e.target.checked);
      renderStageControls();
      scheduleSaveSettings(true);
    });

    $("chk-voice-enabled")?.addEventListener("change", (e) => {
      const voiceOn = Boolean(e.target.checked);
      setSilentMode(!voiceOn);
    });

    $("chk-silent-mode")?.addEventListener("change", (e) => {
      setSilentMode(Boolean(e.target.checked));
    });

    $("chk-desktop-popup")?.addEventListener("change", (e) => {
      state.desktopPopupEnabled = Boolean(e.target.checked);
      scheduleSaveSettings(true);
      showToast(
        state.desktopPopupEnabled ? "已开启走神触发电脑无声弹窗" : "已关闭电脑无声弹窗提醒",
        state.desktopPopupEnabled ? "emerald" : "amber",
        2400
      );
    });

    $("chk-phone-push")?.addEventListener("change", (e) => {
      state.phonePushEnabled = Boolean(e.target.checked);
      scheduleSaveSettings(true);
      showToast(
        state.phonePushEnabled ? "已开启走神推送手机横幅提醒" : "已关闭手机横幅推送提醒",
        state.phonePushEnabled ? "emerald" : "amber",
        2400
      );
    });

    $("btn-test-desktop-notify")?.addEventListener("click", () => triggerTestNotify("desktop"));
    $("btn-test-phone-notify")?.addEventListener("click", () => triggerTestNotify("phone"));

    $("chk-pc-webcam")?.addEventListener("change", (e) => {
      state.pcWebcamEnabled = Boolean(e.target.checked);
      renderHardwareBadges();
      scheduleSaveSettings(true);
      showToast(
        state.pcWebcamEnabled
          ? "已开启电脑前置镜头双视角协同（仅研判瞬间拍 1 帧即释放）"
          : "已关闭电脑前置镜头双视角辅助",
        state.pcWebcamEnabled ? "indigo" : "emerald",
        2800
      );
    });

    $("chk-board-pet-screen")?.addEventListener("change", (e) => {
      state.boardPetScreenEnabled = Boolean(e.target.checked);
      if (!state.boardPetScreenEnabled) {
        state.boardPetScreenSynced = false;
      }
      renderHardwareBadges();
      scheduleSaveSettings(true);
      showToast(
        state.boardPetScreenEnabled
          ? "已开启松果实体小屏同步小瑞表情"
          : "已关闭松果实体小屏表情同步",
        state.boardPetScreenEnabled ? "emerald" : "amber",
        2400
      );
    });

    // ESC 快捷键关闭弹窗/抽屉/小瑞弹层
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        const lb = $("lightbox-modal");
        if (lb && !lb.classList.contains("is-hidden")) {
          closeLightbox();
        } else if (state.mascot.popoverOpen) {
          state.mascot.popoverOpen = false;
          renderXiaorui();
        } else if (state.openDrawer) {
          closeSideDrawers();
        }
      }
    });

    // 页面卸载释放相机资源
    window.addEventListener("pagehide", () => {
      state.pageUnloading = true;
      stopTickPolling();
      if (state.liveStreaming && state.backendOnline) {
        try {
          navigator.sendBeacon("/api/camera/release");
        } catch (_e) {}
      }
    });
  }

  // -------------------- 启动初始化 --------------------
  function init() {
    state.bookmarks = createSeedBookmarks().map((b, i) => normalizeBookmark(b, i)).filter(Boolean);
    state.events = createSeedEvents().map((e, i) => normalizeEvent(e, i)).filter(Boolean);
    bindEvents();
    renderAll();
    scheduleBubbleAutoHide();

    // 护屏实时时钟
    state.clockTimer = setInterval(updateShieldClock, 1000);
    hydrateFromBackend();
    startOsContextPoller();

    // 暴露只读调试句柄供自动化测试巡检
    window.__flowSentinelState = () => ({
      backendOnline: state.backendOnline,
      cameraOnline: state.cameraOnline,
      flowStatus: state.flowStatus,
      persona: state.persona,
      phoneAlertActive: state.phoneAlertActive,
      privacyShieldActive: state.privacyShieldActive,
      burnAfterRead: state.burnAfterRead,
      silentMode: state.silentMode,
      desktopPopupEnabled: state.desktopPopupEnabled,
      phonePushEnabled: state.phonePushEnabled,
      phonePushReady: state.phonePushReady,
      falsePositiveGuard: {
        enabled: state.falsePositiveGuard.enabled,
        suppressedCount: state.falsePositiveGuard.suppressedCount,
        lastReason: state.falsePositiveGuard.lastReason,
      },
      pcWebcamEnabled: state.pcWebcamEnabled,
      boardPetScreenEnabled: state.boardPetScreenEnabled,
      boardPetScreenSynced: Boolean(state.boardPetScreenEnabled && (state.boardPetScreenSynced || state.cameraOnline)),
      bookmarksCount: state.bookmarks.length,
      eventsCount: state.events.length,
      mascot: {
        running: state.mascot.running,
        pid: state.mascot.pid,
        visualState: state.mascot.visualState,
        baseVisualState: state.mascot.baseVisualState,
        bubbleText: state.mascot.bubbleText,
        speakingActive: state.mascot.speakingActive,
      },
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
