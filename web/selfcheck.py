# -*- coding: utf-8 -*-
"""松果心流副驾 · FlowSentinel 前端 Playwright 自动化验收门禁脚本。

用法：
    # 离线静态/演示模式自检（默认自动产出 4 张高清截图）
    python projects/flow_sentinel/web/selfcheck.py

    # 直连 LIVE 后端自检
    python projects/flow_sentinel/web/selfcheck.py --url http://127.0.0.1:8795
"""
from __future__ import annotations

import argparse
import functools
import http.server
import io
import json
import re
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE / "selfcheck_out"
RESULTS: List[Tuple[str, bool, str]] = []

EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U0001FC00-\U0001FFFF"
    "\u231A-\u231B"
    "\u2328"
    "\u23CF"
    "\u23E9-\u23FA"
    "\u25AA-\u25AB"
    "\u25B6"
    "\u25C0"
    "\u25FB-\u25FE"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\u2B05-\u2B07"
    "\u2B1B-\u2B1C"
    "\u2B50"
    "\u2B55"
    "\uFE0F"
    "\u20E3"
    "]"
)

FIRST_SCREEN_JARGON = [
    "LOCAL_PASS",
    "VLM_CALL",
    "PHONE_ALERT",
    "DEEP_FOCUS",
    "AWAY_SHIELD",
    "SQLite",
    "OpenCV",
    "FastAPI",
    "MJPEG",
    "MiniCPM",
    "SIMULATION",
    "MOCK",
]


def find_emojis(text: str) -> List[str]:
    return sorted(set(EMOJI_RE.findall(text or "")))


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_static_server(directory: Path) -> Tuple[ThreadedServer, str]:
    port = free_port()
    handler = functools.partial(QuietStaticHandler, directory=str(directory))
    srv = ThreadedServer(("127.0.0.1", port), handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{port}"


def make_live_frame_jpeg() -> bytes:
    im = Image.new("RGB", (640, 360), (16, 20, 26))
    dr = ImageDraw.Draw(im)
    for x in range(32, 640, 32):
        dr.line([(x, 0), (x, 360)], fill=(24, 29, 38), width=1)
    for y in range(32, 360, 32):
        dr.line([(0, y), (640, y)], fill=(24, 29, 38), width=1)
    dr.rectangle([180, 72, 460, 292], outline=(16, 185, 129), width=2)
    dr.ellipse([284, 110, 356, 182], outline=(235, 240, 248), width=2)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def check_live_backend(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


LAYOUT_JS = """() => {
  const de = document.documentElement;
  const bad = [];
  document.querySelectorAll('.panel, header.top-bar, .stage-bar').forEach(e => {
    if (e.scrollWidth > e.clientWidth + 2) bad.push(e.className);
  });
  const tb = document.querySelector('header.top-bar');
  const tbRect = tb ? tb.getBoundingClientRect() : { height: 0 };
  const sb = document.querySelector('.stage-bar');
  const sbRect = sb ? sb.getBoundingClientRect() : { height: 0, right: 0 };
  const mBtn = document.getElementById('btn-mascot-toggle');
  const mRect = mBtn ? mBtn.getBoundingClientRect() : null;
  const mascotInTopBar = Boolean(
    mRect && tbRect && mRect.width > 40 && mRect.height <= 36 &&
    mRect.right <= tbRect.right + 1 && mRect.bottom <= tbRect.bottom + 1
  );
  const bPet = document.getElementById('badge-board-pet');
  const bDual = document.getElementById('badge-dual-cam');
  const petRect = bPet ? bPet.getBoundingClientRect() : null;
  const dualRect = bDual ? bDual.getBoundingClientRect() : null;
  const hwBadgesSingleLine = Boolean(
    petRect && dualRect && sbRect &&
    petRect.width > 50 && dualRect.width > 50 &&
    sbRect.height <= 42 &&
    Math.abs(petRect.top - dualRect.top) <= 3 &&
    dualRect.right <= sbRect.right + 1
  );
  return {
    w: innerWidth,
    h: innerHeight,
    sw: de.scrollWidth,
    sh: de.scrollHeight,
    tbH: Math.round(tbRect.height),
    sbH: Math.round(sbRect.height),
    mascotInTopBar,
    hwBadgesSingleLine,
    bad,
  };
}"""

XIAORUI_OVERLAP_JS = """() => {
  const widget = document.getElementById('xiaorui-stage-widget');
  const orb = document.getElementById('xiaorui-orb-btn');
  const stage = document.getElementById('viewport-wrap');
  if (!widget || !orb || !stage) return { ok: false, reason: 'missing_nodes' };
  const wr = orb.getBoundingClientRect();
  const sr = stage.getBoundingClientRect();
  const insideStage = wr.left >= sr.left - 1 && wr.right <= sr.right + 1 && wr.top >= sr.top - 1 && wr.bottom <= sr.bottom + 1;
  const overlaps = [];
  const targets = [
    '#fusion-hud-bar',
    '#phone-alert-banner',
    '#demo-dock-bar',
    '#cue-overlay-pill',
    '#stage-placeholder .demo-theater-row',
  ];
  for (const sel of targets) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
    if (el.closest('.is-hidden')) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const ox = Math.min(wr.right, r.right) - Math.max(wr.left, r.left);
    const oy = Math.min(wr.bottom, r.bottom) - Math.max(wr.top, r.top);
    if (ox > 1 && oy > 1) {
      overlaps.push({ sel, ox: Math.round(ox), oy: Math.round(oy) });
    }
  }
  const hasGlasses = Boolean(document.querySelector('#xiaorui-stage-svg .xr-optical-glasses, #shield-xiaorui-emblem .xr-optical-glasses'));
  const hasOrbit = Boolean(document.querySelector('#xiaorui-stage-svg .xr-orbit-front'));
  const hasCheeks = document.querySelectorAll('#xiaorui-stage-svg .xr-cheek').length >= 2;
  const hasSparkles = document.querySelectorAll('#xiaorui-stage-svg .xr-spark-lg, #xiaorui-stage-svg .xr-spark-sm').length >= 4;
  const hasMouth = Boolean(document.querySelector('#xiaorui-stage-svg .xr-mouth'));
  return {
    ok: insideStage && overlaps.length === 0 && !hasGlasses && hasOrbit && hasCheeks && hasSparkles && hasMouth && wr.width >= 60,
    insideStage,
    hasGlasses,
    hasOrbit,
    hasCheeks,
    hasSparkles,
    hasMouth,
    orbSize: [Math.round(wr.width), Math.round(wr.height)],
    overlaps,
  };
}"""


def main() -> int:
    ap = argparse.ArgumentParser(description="FlowSentinel Playwright 验收门禁")
    ap.add_argument("--url", default="", help="可选：直连 LIVE 后端 URL，例如 http://127.0.0.1:8795")
    ap.add_argument("--shots", action="store_true", help="显式开启截图保存（默认已开启）")
    ap.add_argument("--no-shots", action="store_true", help="跳过截图落盘")
    args = ap.parse_args()
    save_shots = not args.no_shots
    OUT.mkdir(exist_ok=True)

    # ---------- 静态源码 4 项硬门禁 ----------
    static_emoji_hits: List[str] = []
    cdn_hits: List[str] = []
    for fname in ("index.html", "styles.css", "app.js"):
        src = (HERE / fname).read_text(encoding="utf-8")
        hits = find_emojis(src)
        if hits:
            static_emoji_hits.append(f"{fname}: {[hex(ord(c)) for c in hits]}")
        if fname == "index.html":
            if re.search(r'<script[^>]+src=["\']https?://|<link[^>]+href=["\']https?://', src, re.I):
                cdn_hits.append(fname)

    check("静态源码 0 Emoji 硬门禁（index.html / styles.css / app.js）", not static_emoji_hits, "; ".join(static_emoji_hits) or "0 hits")
    check("零外部 CDN 依赖门禁（100% 离线自包含）", not cdn_hits, "0 CDN")

    app_js_src = (HERE / "app.js").read_text(encoding="utf-8")
    index_html_src = (HERE / "index.html").read_text(encoding="utf-8")
    cache_v14_ok = 'styles.css?v=1.4' in index_html_src and 'app.js?v=1.4' in index_html_src
    check("静态资源缓存版本号升级门禁（styles.css?v=1.4 & app.js?v=1.4）", cache_v14_ok, "v=1.4" if cache_v14_ok else "missing ?v=1.4")
    no_glasses_copy = all(tok not in (index_html_src + app_js_src) for tok in ("戴镜", "眼镜", "目镜", "xr-optical-glasses"))
    check("超萌去镜框硬门禁（index.html / app.js 零眼镜框与零戴镜文案）", no_glasses_copy, "glasses_hits=0" if no_glasses_copy else "found glasses token")
    check("音频去噪硬门禁（app.js 零 sawtooth 刺耳电子音）", "sawtooth" not in app_js_src.lower(), "sawtooth=0")
    check("非侵入交互门禁（app.js 零原生 alert/confirm/prompt）", not re.search(r"\b(alert|confirm|prompt)\s*\(", app_js_src), "native_dialog=0")

    srv = None
    live_mode = False
    if args.url:
        base_url = args.url.rstrip("/")
        live_mode = check_live_backend(base_url)
    else:
        srv, base_url = start_static_server(HERE)

    errors: List[str] = []
    live_jpeg = make_live_frame_jpeg()

    def install_offline_clean_api(pg):
        """在无后端静态模式下阻断 /api/* 的 404 网络噪声，触发纯前端演示引擎并保持 0 console.error。"""
        pg.route(
            "**/api/health",
            lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":false,"mode":"demo"}'),
        )
        # 其余未命中接口统一返回 204/演示空态，避免静态文件服务器回 404 导致 Chromium console.error
        pg.route(
            "**/api/**",
            lambda r: r.fulfill(status=204, body=""),
        )

    try:
        with sync_playwright() as p:
            try:
                br = p.chromium.launch(channel="msedge", headless=True)
            except Exception:
                br = p.chromium.launch(headless=True)

            def open_page(w: int, h: int, track_console: bool = True, use_offline_stub: bool = True):
                ctx = br.new_context(viewport={"width": w, "height": h})
                pg = ctx.new_page()
                pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
                if track_console:
                    pg.on(
                        "console",
                        lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None,
                    )
                if not live_mode and use_offline_stub:
                    install_offline_clean_api(pg)
                return ctx, pg

            # ---------- 1) 四档视口单屏零溢出 + 52px 单行顶栏 + 首屏零黑话零 Emoji ----------
            for w, h in [(1920, 1080), (2560, 1440), (1366, 768), (900, 1200)]:
                ctx, pg = open_page(w, h)
                pg.goto(f"{base_url}/", wait_until="domcontentloaded")
                pg.wait_for_timeout(320)
                o = pg.evaluate(LAYOUT_JS)
                if w == 1920 and save_shots:
                    pg.evaluate("document.getElementById('toast-bar').classList.add('is-hidden')")
                    pg.screenshot(path=str(OUT / "flowsentinel_main_1080p.png"))
                if w == 1366 and save_shots:
                    pg.evaluate("document.getElementById('toast-bar').classList.add('is-hidden')")
                    pg.screenshot(path=str(OUT / "flowsentinel_compact_1366p.png"))

                # 额外验证在同时切换为最长的「桌面小瑞 · 已召唤」+「静音弹窗」双胶囊文案时，四档视口顶栏依然严格 52px 零溢出
                pg.click("#btn-mascot-toggle")
                pg.click("#btn-mute")
                pg.wait_for_timeout(120)
                o_running = pg.evaluate(LAYOUT_JS)
                mute_silent_visible = pg.locator("#btn-mute").evaluate(
                    "el => el.classList.contains('is-silent-mode') && el.innerText.includes('静音弹窗')"
                )
                pg.click("#btn-mute")
                pg.click("#btn-mascot-toggle")
                pg.wait_for_timeout(120)
                check(
                    f"单屏零溢出与 52px 顶栏 {w}x{h}（含召唤桌宠 + 静音弹窗双胶囊 + 实体屏/双视角徽章单行零折行）",
                    o["sw"] <= o["w"]
                    and o["sh"] <= o["h"] + 2
                    and 48 <= o["tbH"] <= 54
                    and o["mascotInTopBar"]
                    and o["hwBadgesSingleLine"]
                    and not o["bad"]
                    and o_running["sw"] <= o_running["w"]
                    and 48 <= o_running["tbH"] <= 54
                    and o_running["mascotInTopBar"]
                    and o_running["hwBadgesSingleLine"]
                    and mute_silent_visible
                    and not o_running["bad"],
                    f"idle={o}, running_silent={o_running}, mute_pill={mute_silent_visible}",
                )

                if w in (1920, 1366):
                    xr_box = pg.evaluate(XIAORUI_OVERLAP_JS)
                    check(
                        f"超萌松果小瑞视口微件 0 遮挡与萌眼腮红 SVG 完整渲染 {w}x{h}",
                        xr_box["ok"],
                        str(xr_box),
                    )

                if w == 1920:
                    visible_txt = pg.evaluate("() => document.body.innerText")
                    jargon_hits = [tok for tok in FIRST_SCREEN_JARGON if tok in visible_txt]
                    emoji_hits = find_emojis(visible_txt)
                    check(
                        "首屏零工程师黑话与运行态 0 Emoji 门禁",
                        not jargon_hits and not emoji_hits,
                        f"jargon={jargon_hits}, emoji={emoji_hits}",
                    )
                    top_txt = pg.inner_text("header.top-bar")
                    check(
                        "52px 顶栏要素齐全（品牌 / 状态胶囊 / 门控节能徽章 / 人设快切 / 召唤桌宠 / 抽屉入口）",
                        all(k in top_txt for k in ("松果心流副驾", "物理眼 × 电脑脑", "本地门控省算力", "毒舌教官", "召唤桌宠", "重点书签库", "设置")),
                    )
                    ph_txt = pg.inner_text("#stage-placeholder")
                    demo_btn_cnt = pg.locator("#stage-placeholder .demo-btn").count()
                    check(
                        "未开镜头优雅占位卡与 5 演示剧场快捷按钮就绪",
                        "把松果平放电脑旁即可，0 支架 0 调焦" in ph_txt and demo_btn_cnt == 5,
                        f"demo_btns={demo_btn_cnt}",
                    )
                    kpi_cnt = pg.locator(".kpi-strip .kpi-card").count()
                    cp_visible = pg.locator("#flow-checkpoint-card").is_visible()
                    thumb_stats = pg.evaluate(
                        """() => {
                          const imgs = Array.from(document.querySelectorAll('#bookmark-list img.bm-thumb-img'));
                          return {
                            total: imgs.length,
                            loaded: imgs.filter(i => i.complete && i.naturalWidth > 0).length
                          };
                        }"""
                    )
                    check(
                        "右栏 4 格数据卡、心流断点卡与书签缩略图 100% 完整加载",
                        kpi_cnt == 4 and cp_visible and (thumb_stats["total"] == 0 or thumb_stats["loaded"] == thumb_stats["total"]),
                        f"kpi={kpi_cnt}, checkpoint={cp_visible}, thumbs={thumb_stats}",
                    )

                ctx.close()

            # ---------- 2) 五大演示剧场 + 摸鱼告警 + 书签存屏/搜索/大图/删除 + 护屏解锁 + 设置抽屉 ----------
            ctx, pg = open_page(1920, 1080)
            pg.goto(f"{base_url}/", wait_until="domcontentloaded")
            pg.wait_for_timeout(280)

            # 2-pre) 顶栏「召唤桌宠 / 桌面小瑞 · 已召唤」胶囊切换 + 暖桃金月牙眼 speaking 态 + 小瑞快捷弹层
            pg.click("#btn-mascot-toggle")
            pg.wait_for_timeout(180)
            mascot_on_lbl = pg.inner_text("#mascot-toggle-label").strip()
            mascot_on_cls = pg.locator("#btn-mascot-toggle").evaluate("el => el.classList.contains('is-running')")
            mascot_top_ok_on = pg.evaluate(LAYOUT_JS)["mascotInTopBar"]
            speaking_info = pg.evaluate(
                """() => {
                  const w = document.getElementById('xiaorui-stage-widget');
                  const eyes = document.querySelector('#xiaorui-stage-svg .xr-eyes-speaking');
                  return {
                    state: w ? w.getAttribute('data-state') : '',
                    crescentVisible: eyes ? getComputedStyle(eyes).display !== 'none' : false,
                  };
                }"""
            )
            pg.click("#xiaorui-orb-btn")
            pg.wait_for_timeout(120)
            pop_open = pg.locator("#xiaorui-quick-popover").is_visible()
            pg.click("#btn-xiaorui-summon-pop")
            pg.wait_for_timeout(180)
            mascot_off_lbl = pg.inner_text("#mascot-toggle-label").strip()
            mascot_off_cls = not pg.locator("#btn-mascot-toggle").evaluate("el => el.classList.contains('is-running')")
            check(
                "小瑞专项 1：顶栏「召唤桌宠 / 桌面小瑞 · 已召唤」一键切换与视口小瑞弹层联动",
                mascot_on_lbl == "桌面小瑞 · 已召唤" and mascot_on_cls and mascot_top_ok_on and pop_open and mascot_off_lbl == "召唤桌宠" and mascot_off_cls,
                f"on={mascot_on_lbl}, off={mascot_off_lbl}, pop={pop_open}",
            )
            check(
                "小瑞专项 2：语音/互动触发暖桃金月牙眼 speaking 态生效",
                speaking_info["state"] == "speaking" and speaking_info["crescentVisible"],
                str(speaking_info),
            )

            # 2a) 看网课放行
            pg.click('#stage-placeholder .demo-btn[data-scenario="study_bilibili"]')
            pg.wait_for_timeout(240)
            hud_phys = pg.inner_text("#fusion-physical-val").strip()
            hud_os = pg.inner_text("#fusion-os-val").strip()
            alert_hidden = pg.locator("#phone-alert-banner").evaluate("el => el.classList.contains('is-hidden')")
            speak_from_tts = pg.evaluate("() => document.getElementById('xiaorui-stage-widget').getAttribute('data-state')")
            check(
                "演练 1：看网课放行（双模态融合零误报 + 播报自动联动 speaking 态）",
                ("Bilibili" in hud_os or "网课" in hud_os or "网课" in hud_phys) and alert_hidden and speak_from_tts == "speaking",
                f"phys={hud_phys}, os={hud_os}, xr_state={speak_from_tts}",
            )

            # 2b) 竖大拇指存屏 -> 新增书签并高亮 Tab 1 + 静音校验基础多态切换
            bm_before = pg.locator("#bookmark-list .bookmark-card").count()
            pg.click('#demo-dock-bar .demo-mini-btn[data-scenario="thumb_bookmark"]')
            pg.wait_for_timeout(260)
            thumb_base_state = pg.evaluate("() => window.__flowSentinelState().mascot.baseVisualState")
            bm_after_thumb = pg.locator("#bookmark-list .bookmark-card").count()
            pg.click("#btn-bookmark-screen")
            pg.wait_for_timeout(240)
            bm_after_btn = pg.locator("#bookmark-list .bookmark-card").count()
            check(
                "演练 2：竖大拇指隔空存屏与手动截屏存重点（书签递增 + 缩略图渲染）",
                bm_after_thumb >= bm_before + 1 and bm_after_btn >= bm_after_thumb + 1 and thumb_base_state == "thumb_bookmark",
                f"before={bm_before}, thumb={bm_after_thumb}, manual={bm_after_btn}, xr_base={thumb_base_state}",
            )

            # 2c) 代码屏摸鱼抓包 -> 红边呼吸 + 窗口名精准提醒 + 等待 2.8s 语音结束后锁定珊瑚红压眉盯梢眼 + 0 遮挡截图
            pg.click('#demo-dock-bar .demo-mini-btn[data-scenario="phone_caught"]')
            pg.wait_for_timeout(2950)
            is_red_frame = pg.locator("#viewport-wrap").evaluate("el => el.classList.contains('is-phone-alert')")
            alert_vis = pg.locator("#phone-alert-banner").is_visible()
            cap_txt = pg.inner_text("#status-capsule-text").strip()
            xr_alert_state = pg.evaluate(
                """() => {
                  const w = document.getElementById('xiaorui-stage-widget');
                  const eyes = document.querySelector('#xiaorui-stage-svg .xr-eyes-phone_alert');
                  return {
                    state: w ? w.getAttribute('data-state') : '',
                    alertEyesVisible: eyes ? getComputedStyle(eyes).display !== 'none' : false,
                  };
                }"""
            )
            xr_alert_overlap = pg.evaluate(XIAORUI_OVERLAP_JS)
            check(
                "演练 3：代码屏摸鱼告警态渲染（红边呼吸 + 窗口上下文提醒 + 顶栏摸鱼态）",
                is_red_frame and alert_vis and "摸鱼" in cap_txt,
                f"red={is_red_frame}, visible={alert_vis}, cap={cap_txt}",
            )
            check(
                "小瑞专项 3：语音 2.8s 后自动恢复奶凶鼓腮撇嘴 phone_alert 且与告警条 0 遮挡",
                xr_alert_state["state"] == "phone_alert" and xr_alert_state["alertEyesVisible"] and xr_alert_overlap["ok"],
                f"xr={xr_alert_state}, overlap={xr_alert_overlap}",
            )
            if save_shots:
                pg.evaluate("document.getElementById('toast-bar').classList.add('is-hidden')")
                pg.screenshot(path=str(OUT / "flowsentinel_alert_bookmarks_1080p.png"))

            # 2d) 重点书签搜索 + 大图 Lightbox + 非侵入两步删除
            search_kw = "RLC" if live_mode else "信号与系统"
            pg.fill("#bookmark-search-input", search_kw)
            pg.wait_for_timeout(320)
            filtered_cnt = pg.locator("#bookmark-list .bookmark-card").count()
            pg.click("#btn-bookmark-search-clear")
            pg.wait_for_timeout(260)
            restored_cnt = pg.locator("#bookmark-list .bookmark-card").count()
            pg.locator("#bookmark-list .bm-thumb-btn").first.click()
            pg.wait_for_timeout(160)
            lb_open = pg.locator("#lightbox-modal").is_visible()
            pg.click("#btn-close-lightbox")
            pg.wait_for_timeout(140)
            # 两步删除首条书签
            first_del = pg.locator("#bookmark-list [data-delete-bm]").first
            first_del.click()
            pg.wait_for_timeout(120)
            confirm_txt = pg.locator("#bookmark-list [data-delete-bm]").first.inner_text().strip()
            pg.locator("#bookmark-list [data-delete-bm]").first.click()
            pg.wait_for_timeout(260)
            after_del_cnt = pg.locator("#bookmark-list .bookmark-card").count()
            check(
                "重点书签实时搜索、大图预览与两步防误删闭环",
                filtered_cnt >= 1 and restored_cnt >= filtered_cnt and lb_open and confirm_txt == "确认删除" and after_del_cnt == restored_cnt - 1,
                f"kw={search_kw}, filtered={filtered_cnt}, restored={restored_cnt}, lb={lb_open}, after_del={after_del_cnt}",
            )

            # 2e) 举手静音 + 切换双模态时间轴 Tab 2 + 多态表情切换（静音态 / 休眠态）
            pg.click("#btn-mute")
            pg.wait_for_timeout(120)
            pg.click('#demo-dock-bar .demo-mini-btn[data-scenario="palm_mute"]')
            pg.wait_for_timeout(220)
            xr_palm_state = pg.evaluate("() => document.getElementById('xiaorui-stage-widget').getAttribute('data-state')")
            pg.click('#demo-dock-bar .demo-mini-btn[data-scenario="thumb_bookmark"]')
            pg.wait_for_timeout(200)
            xr_thumb_state = pg.evaluate("() => document.getElementById('xiaorui-stage-widget').getAttribute('data-state')")
            pg.click("#btn-dual-guard")
            pg.wait_for_timeout(140)
            xr_idle_state = pg.evaluate("() => document.getElementById('xiaorui-stage-widget').getAttribute('data-state')")
            pg.click("#btn-dual-guard")
            pg.click("#btn-mute")
            pg.wait_for_timeout(120)
            check(
                "小瑞专项 4：多态表情随演示剧本与控制开关实时同步（palm_mute / thumb_bookmark / idle）",
                xr_palm_state == "palm_mute" and xr_thumb_state == "thumb_bookmark" and xr_idle_state == "idle",
                f"palm={xr_palm_state}, thumb={xr_thumb_state}, idle={xr_idle_state}",
            )

            pg.click("#tab-btn-timeline")
            pg.wait_for_timeout(180)
            tl_items = pg.locator("#timeline-list .timeline-item").count()
            ev_tags = pg.locator("#timeline-list .tl-ev-tag").count()
            check(
                "演练 4：举手静音与双模态时间轴（物理眼 × 电脑脑双栏标签）",
                tl_items >= 4 and ev_tags >= 8,
                f"timeline={tl_items}, ev_tags={ev_tags}",
            )
            pg.click("#tab-btn-bookmarks")

            # 2f) 立刻 AI 双模态巡检按钮
            pg.click("#btn-analyze-now")
            pg.wait_for_function("!document.getElementById('btn-analyze-now').disabled", timeout=8000)
            pg.wait_for_timeout(120)
            check(
                "主按钮「立刻 AI 双模态巡检」触发闭环",
                not pg.locator("#btn-analyze-now").is_disabled(),
                "analyze_now ok",
            )

            # 2g) 全屏磨砂「离座隐私护屏层」激活 + 戴镜小瑞护盾守卫态徽章可见 + 截图 3 + 回座解锁
            pg.click("#btn-away-freeze")
            pg.wait_for_timeout(380)
            shield_active = pg.locator("#privacy-shield-overlay").evaluate("el => el.classList.contains('is-active')")
            shield_txt = pg.inner_text("#privacy-shield-overlay")
            shield_xiaorui_ok = pg.evaluate(
                """() => {
                  const emb = document.getElementById('shield-xiaorui-emblem');
                  const svg = emb ? emb.querySelector('svg.shield-xiaorui-svg') : null;
                  const r = svg ? svg.getBoundingClientRect() : null;
                  const xrState = document.getElementById('xiaorui-stage-widget')?.getAttribute('data-state');
                  return {
                    visible: Boolean(r && r.width >= 70 && r.height >= 70),
                    xrState,
                  };
                }"""
            )
            check(
                "演练 5：全屏磨砂离座隐私护屏层激活（时钟 + 暂停提示 + 心流断点确认徽章）",
                shield_active
                and "主人暂离 · 隐私护屏已开启 · 媒体已自动暂停" in shield_txt
                and "心流断点卡" in shield_txt,
                f"active={shield_active}",
            )
            check(
                "小瑞专项 5：隐私护屏层「松果小瑞 · 护盾守卫态」超萌无眼镜框 SVG 徽章可见且同步 away_shield",
                shield_xiaorui_ok["visible"] and shield_xiaorui_ok["xrState"] == "away_shield",
                str(shield_xiaorui_ok),
            )
            if save_shots:
                pg.screenshot(path=str(OUT / "flowsentinel_privacy_shield_1080p.png"))

            pg.click("#btn-shield-unlock")
            pg.wait_for_timeout(320)
            shield_closed = not pg.locator("#privacy-shield-overlay").evaluate("el => el.classList.contains('is-active')")
            check("回座一键解锁隐私护屏并恢复专注态", shield_closed and "深度专注" in pg.inner_text("#status-capsule-text"))

            # 2h) 顶栏「重点书签库」抽屉开关
            pg.click("#btn-bookmarks-drawer")
            pg.wait_for_timeout(280)
            bm_drawer_open = pg.locator("#bookmarks-drawer").evaluate("el => el.classList.contains('is-open')")
            pg.click("#btn-close-bookmarks-drawer")
            pg.wait_for_timeout(220)
            check("顶栏「重点书签库」侧滑抽屉开关流畅", bm_drawer_open)

            # 2i) 「设置与隐私保护」抽屉：阅后即焚默认开启 + 人设联动 + 滑块联动 + 硬件联动双开关与状态徽章联动
            pet_init_offline = pg.locator("#badge-board-pet").evaluate(
                "el => el.classList.contains('is-offline') && !el.classList.contains('is-synced') && el.innerText.includes('实体屏同萌')"
            )
            dual_init_standby = pg.locator("#badge-dual-cam").evaluate(
                "el => el.classList.contains('is-standby') && !el.classList.contains('is-active') && el.innerText.includes('双视角协同')"
            )
            pg.click("#badge-dual-cam")
            pg.wait_for_timeout(340)
            st_open = pg.locator("#settings-drawer").evaluate("el => el.classList.contains('is-open')")
            burn_checked = pg.locator("#chk-burn-after-read").is_checked()
            pc_cam_init = pg.locator("#chk-pc-webcam").is_checked()
            board_pet_init = pg.locator("#chk-board-pet-screen").is_checked()
            hw_copy_txt = pg.inner_text("#settings-hardware-section")
            hw_copy_ok = (
                "电脑前置镜头双视角辅助" in hw_copy_txt
                and "绝不抢占腾讯会议" in hw_copy_txt
                and "松果实体小屏同步小瑞表情" in hw_copy_txt
                and "脱机自习模式" in hw_copy_txt
            )
            pc_cam_row = pg.locator("label.toggle-row:has(#chk-pc-webcam)")
            board_pet_row = pg.locator("label.toggle-row:has(#chk-board-pet-screen)")
            pc_cam_row.scroll_into_view_if_needed()
            pc_cam_row.click()
            pg.wait_for_timeout(160)
            pc_cam_after_on = pg.locator("#chk-pc-webcam").is_checked()
            dual_lit_indigo = pg.locator("#badge-dual-cam").evaluate(
                "el => el.classList.contains('is-active') && el.dataset.active === 'true'"
            )
            if save_shots:
                pg.evaluate("document.getElementById('toast-bar').classList.add('is-hidden')")
                pg.screenshot(path=str(OUT / "flowsentinel_hw_dualcam_settings_1080p.png"))
            board_pet_row.scroll_into_view_if_needed()
            board_pet_row.click()
            pg.wait_for_timeout(120)
            pet_disabled = (not pg.locator("#chk-board-pet-screen").is_checked()) and pg.locator("#badge-board-pet").evaluate(
                "el => el.dataset.sync === 'disabled' && el.classList.contains('is-offline')"
            )
            board_pet_row.click()
            pc_cam_row.click()
            pg.wait_for_timeout(120)
            dual_back_off = (not pg.locator("#chk-pc-webcam").is_checked()) and pg.locator("#badge-dual-cam").evaluate(
                "el => el.classList.contains('is-standby') && el.dataset.active === 'false'"
            )
            pg.locator('#settings-persona-grid .persona-card[data-persona="gentle"]').scroll_into_view_if_needed()
            pg.click('#settings-persona-grid .persona-card[data-persona="gentle"]')
            pg.wait_for_timeout(160)
            top_gentle_active = pg.locator('#persona-switcher .persona-opt[data-persona="gentle"]').evaluate(
                "el => el.classList.contains('active')"
            )
            pg.locator("#slider-phone-delay").scroll_into_view_if_needed()
            pg.locator("#slider-phone-delay").fill("35")
            pg.locator("#slider-phone-delay").dispatch_event("input")
            pg.wait_for_timeout(120)
            slider_lbl = pg.inner_text("#val-phone-delay").strip()
            pg.click("#btn-close-settings-drawer")
            pg.wait_for_timeout(220)
            check(
                "设置与隐私保护抽屉（画面阅后即焚默认开启 + 人设双向同步 + 延迟滑块）",
                st_open and burn_checked and top_gentle_active and slider_lbl == "35 秒",
                f"open={st_open}, burn={burn_checked}, gentle={top_gentle_active}, delay={slider_lbl}",
            )
            check(
                "硬件联动 V1.2（#chk-pc-webcam / #chk-board-pet-screen 与 #badge-dual-cam / #badge-board-pet 离线联动闭环）",
                pet_init_offline
                and dual_init_standby
                and (not pc_cam_init)
                and board_pet_init
                and hw_copy_ok
                and pc_cam_after_on
                and dual_lit_indigo
                and pet_disabled
                and dual_back_off,
                f"pet_init={pet_init_offline}, dual_init={dual_init_standby}, pc_init={pc_cam_init}, pet_chk={board_pet_init}, pc_on={pc_cam_after_on}, dual_lit={dual_lit_indigo}, pet_dis={pet_disabled}",
            )

            # 2j) V1.3 静音自习模式 + 电脑/手机弹窗开关 + 试弹/试推按钮 + 防误判护栏状态条（离线零发声实证）
            pg.evaluate(
                """() => {
                  window.__speechCalls = 0;
                  if ('speechSynthesis' in window) {
                    const orig = window.speechSynthesis.speak.bind(window.speechSynthesis);
                    window.speechSynthesis.speak = function(...a) {
                      window.__speechCalls += 1;
                      return orig(...a);
                    };
                  }
                }"""
            )
            pg.click("#btn-mute")
            pg.wait_for_timeout(140)
            top_silent_ok = pg.locator("#btn-mute").evaluate(
                "el => el.classList.contains('is-silent-mode') && el.innerText.includes('静音弹窗')"
            )
            pg.click('#demo-dock-bar .demo-mini-btn[data-scenario="phone_caught"]')
            pg.wait_for_timeout(200)
            silent_speech_calls = pg.evaluate("() => window.__speechCalls")
            silent_xr_state = pg.evaluate("() => document.getElementById('xiaorui-stage-widget').getAttribute('data-state')")
            silent_bubble_visible = pg.evaluate(
                "() => !document.getElementById('xiaorui-bubble').classList.contains('is-auto-hidden')"
            )
            pg.click("#btn-dismiss-alert")
            pg.wait_for_timeout(120)

            pg.click("#btn-settings-drawer")
            pg.wait_for_timeout(320)
            silent_chk_synced = pg.locator("#chk-silent-mode").is_checked()
            desk_popup_init = pg.locator("#chk-desktop-popup").is_checked()
            phone_push_init = pg.locator("#chk-phone-push").is_checked()
            push_badge_txt = pg.inner_text("#badge-phone-push-channel").strip()
            fp_guard_txt = pg.inner_text("#fp-guard-banner").strip()
            fp_guard_copy_ok = (
                "防误判护栏生效中" in fp_guard_txt
                and "连续二次确认" in fp_guard_txt
                and "已拦截误判" in fp_guard_txt
            )
            pg.locator("#settings-silent-notify-section").scroll_into_view_if_needed()
            pg.wait_for_timeout(140)
            if save_shots:
                pg.evaluate("document.getElementById('toast-bar').classList.add('is-hidden')")
                pg.screenshot(path=str(OUT / "flowsentinel_silent_notify_settings_1080p.png"))

            pg.locator("#btn-test-desktop-notify").click()
            pg.wait_for_timeout(140)
            desk_test_toast = pg.inner_text("#toast-text").strip()
            pg.locator("#btn-test-phone-notify").click()
            pg.wait_for_timeout(140)
            phone_test_toast = pg.inner_text("#toast-text").strip()

            # 切换电脑/手机弹窗开关并恢复
            desk_row = pg.locator("label.toggle-row:has(#chk-desktop-popup)")
            phone_row = pg.locator("label.toggle-row:has(#chk-phone-push)")
            silent_row = pg.locator("label.toggle-row:has(#chk-silent-mode)")
            desk_row.click()
            phone_row.click()
            pg.wait_for_timeout(100)
            notify_toggled_off = (not pg.locator("#chk-desktop-popup").is_checked()) and (not pg.locator("#chk-phone-push").is_checked())
            desk_row.click()
            phone_row.click()
            silent_row.click()
            pg.wait_for_timeout(120)
            top_silent_off_ok = pg.locator("#btn-mute").evaluate("el => !el.classList.contains('is-silent-mode')")
            pg.click("#btn-close-settings-drawer")
            pg.wait_for_timeout(200)
            check(
                "V1.3 静音自习模式与无声弹窗/防误判护栏闭环（零发声 + 顶栏「静音弹窗」双向同步 + 试弹/试推按钮）",
                top_silent_ok
                and silent_speech_calls == 0
                and silent_xr_state == "phone_alert"
                and silent_bubble_visible
                and silent_chk_synced
                and desk_popup_init
                and phone_push_init
                and push_badge_txt == "待配置"
                and fp_guard_copy_ok
                and "电脑无声提醒" in desk_test_toast
                and "手机横幅提醒" in phone_test_toast
                and notify_toggled_off
                and top_silent_off_ok,
                f"top_on={top_silent_ok}, speech_calls={silent_speech_calls}, xr={silent_xr_state}, sync={silent_chk_synced}, badge={push_badge_txt}, fp={fp_guard_copy_ok}",
            )

            ctx.close()

            # ---------- 3) LIVE 接口契约全链路验证（600ms /api/monitor/tick?client=web + 小瑞 API 契约 + 镜头流 + 隐私护屏） ----------
            ctx_live, pg_live = open_page(1920, 1080, use_offline_stub=False)
            tick_hits: List[str] = []
            release_hits: List[int] = []
            settings_posts: List[Dict[str, Any]] = []
            mascot_launch_hits: List[int] = []
            mascot_stop_hits: List[int] = []
            test_notify_posts: List[Dict[str, Any]] = []
            voice_speak_hits: List[Dict[str, Any]] = []
            tick_phase = {"step": 0}

            def _mock_tick(route):
                tick_hits.append(route.request.url)
                tick_phase["step"] += 1
                if tick_phase["step"] >= 2:
                    payload = {
                        "ok": True,
                        "flow_state": "AWAY_SHIELD",
                        "physical_label": "离座暂离",
                        "os_context": {"app_name": "VS Code", "window_title": "flow_gate.py", "is_active": True},
                        "privacy_shield_active": True,
                        "gate_saved_pct": 96,
                        "local_pass_count": 96,
                        "vlm_call_count": 4,
                        "mascot": {
                            "running": True,
                            "visual_state": "away_shield",
                            "label": "护盾守卫",
                            "bubble_text": "离座护屏中，小瑞替你守着",
                        },
                    }
                else:
                    payload = {
                        "ok": True,
                        "flow_state": "DEEP_FOCUS",
                        "physical_label": "正面专注",
                        "os_context": {"app_name": "VS Code", "window_title": "flow_gate.py", "is_active": True},
                        "privacy_shield_active": False,
                        "gate_saved_pct": 95,
                        "local_pass_count": 95,
                        "vlm_call_count": 5,
                        "mascot": {
                            "running": True,
                            "visual_state": "drowsy",
                            "label": "提神关怀",
                            "bubble_text": "有点犯困啦，起来喝口水",
                        },
                        "board_pet_screen_synced": True,
                        "false_positive_guard": {
                            "enabled": True,
                            "suppressed_count": 3,
                            "last_reason": "单次抬头看验证码未达连续二次确认，已静默放行",
                        },
                    }
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload, ensure_ascii=False))

            pg_live.route("**/api/health", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":true,"status":"ok"}'))
            pg_live.route("**/api/camera/status", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":true,"online":true,"stream_url":"/api/camera/stream"}'))
            pg_live.route("**/api/camera/stream*", lambda r: r.fulfill(status=200, content_type="image/jpeg", body=live_jpeg))
            pg_live.route("**/api/camera/release", lambda r: (release_hits.append(1), r.fulfill(status=200, content_type="application/json", body='{"ok":true}')))
            pg_live.route("**/api/os/context", lambda r: r.fulfill(status=200, content_type="application/json", body='{"app_name":"VS Code","window_title":"flow_gate.py","is_active":true}'))
            pg_live.route("**/api/dashboard", lambda r: r.fulfill(status=200, content_type="application/json", body='{"focus_rate_pct":95,"focus_minutes":160,"phone_blocked_count":2,"course_pass_count":6,"gate_saved_pct":95,"local_pass_count":95,"vlm_call_count":5}'))
            pg_live.route("**/api/bookmarks*", lambda r: r.fulfill(status=200, content_type="application/json", body='{"bookmarks":[]}'))
            pg_live.route("**/api/events", lambda r: r.fulfill(status=200, content_type="application/json", body='{"events":[]}'))
            pg_live.route(
                "**/api/mascot/status",
                lambda r: r.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"ok":true,"running":false,"pid":null,"visual_state":"focusing","bubble_text":"后端在线陪伴中","label":"专注陪伴","persona":"sharp"}',
                ),
            )
            pg_live.route(
                "**/api/mascot/launch",
                lambda r: (
                    mascot_launch_hits.append(1),
                    r.fulfill(status=200, content_type="application/json", body='{"ok":true,"running":true,"pid":43210}'),
                ),
            )
            pg_live.route(
                "**/api/mascot/stop",
                lambda r: (
                    mascot_stop_hits.append(1),
                    r.fulfill(status=200, content_type="application/json", body='{"ok":true,"running":false,"stopped_pid":43210}'),
                ),
            )
            pg_live.route(
                "**/api/mascot/demo_expression",
                lambda r: r.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"ok":true,"visual_state":"speaking","bubble_text":"小瑞收到指令啦"}',
                ),
            )
            pg_live.route(
                "**/api/settings",
                lambda r: (
                    settings_posts.append(json.loads(r.request.post_data or "{}")) if r.request.method == "POST" else None,
                    r.fulfill(
                        status=200,
                        content_type="application/json",
                        body='{"ok":true,"settings":{"persona":"sharp","phone_alert_s":20,"away_freeze_s":15,"ephemeral_frames":true,"auto_os_actions":true,"pc_webcam_enabled":false,"board_pet_screen_enabled":true,"silent_mode":false,"desktop_popup_enabled":true,"phone_push_enabled":true,"phone_push_ready":true,"phone_push_channel_label":"微信推送就绪"}}',
                    ),
                ),
            )
            pg_live.route("**/api/monitor/tick*", _mock_tick)
            pg_live.route("**/api/actions/return_resume", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":true,"voice_line":"欢迎回到 flow_gate.py"}'))
            pg_live.route(
                "**/api/actions/test_notify",
                lambda r: (
                    test_notify_posts.append(json.loads(r.request.post_data or "{}")),
                    r.fulfill(status=200, content_type="application/json", body='{"ok":true,"sent":true,"message":"试推通知已送达","phone_push_ready":true,"phone_push_channel_label":"微信推送就绪"}'),
                ),
            )
            pg_live.route(
                "**/api/voice/speak",
                lambda r: (
                    voice_speak_hits.append(json.loads(r.request.post_data or "{}")),
                    r.fulfill(status=200, content_type="application/json", body='{"ok":true,"spoken_server_side":true}'),
                ),
            )

            pg_live.goto(f"{base_url}/", wait_until="domcontentloaded")
            pg_live.wait_for_function("document.getElementById('pill-conn').classList.contains('ok')", timeout=4000)
            conn_live_txt = pg_live.inner_text("#pill-conn").strip()

            # 顶栏召唤 + 收起桌面小瑞（验证 /api/mascot/launch 与 /api/mascot/stop 契约）
            pg_live.click("#btn-mascot-toggle")
            pg_live.wait_for_timeout(180)
            live_mascot_running = pg_live.locator("#btn-mascot-toggle").evaluate("el => el.classList.contains('is-running')")
            pg_live.click("#btn-mascot-toggle")
            pg_live.wait_for_timeout(180)

            # 开启实时镜头 -> 触发 600ms /api/monitor/tick?client=web -> 同步 tick.mascot -> 第 2 拍自动拉起隐私护屏 -> 解锁 -> 停止镜头释放相机
            pg_live.click("#btn-live-stream")
            pg_live.wait_for_function(
                "document.getElementById('privacy-shield-overlay').classList.contains('is-active')",
                timeout=5000,
            )
            tick_url_ok = (
                bool(tick_hits)
                and "auto_act=1" in tick_hits[0]
                and "vlm_enabled=1" in tick_hits[0]
                and "persona=sharp" in tick_hits[0]
                and "client=web" in tick_hits[0]
            )
            tick_mascot_synced = pg_live.locator("#btn-mascot-toggle").evaluate("el => el.classList.contains('is-running')")
            pg_live.click("#btn-shield-unlock")
            pg_live.wait_for_timeout(200)
            pg_live.click("#btn-live-stream")
            pg_live.wait_for_timeout(250)
            pg_live.click('#persona-switcher .persona-opt[data-persona="mentor"]')
            pg_live.wait_for_timeout(200)

            # LIVE 契约验证实体屏翡翠同步徽章 + 设置抽屉切换 pc_webcam_enabled / board_pet_screen_enabled 直连 POST /api/settings
            live_pet_synced = pg_live.locator("#badge-board-pet").evaluate(
                "el => el.classList.contains('is-synced') && el.dataset.sync === 'synced'"
            )
            pg_live.click("#btn-settings-drawer")
            pg_live.wait_for_timeout(320)
            live_pc_row = pg_live.locator("label.toggle-row:has(#chk-pc-webcam)")
            live_pet_row = pg_live.locator("label.toggle-row:has(#chk-board-pet-screen)")
            live_pc_row.scroll_into_view_if_needed()
            live_pc_row.click()
            pg_live.wait_for_timeout(160)
            live_dual_active = pg_live.locator("#badge-dual-cam").evaluate(
                "el => el.classList.contains('is-active') && el.dataset.active === 'true'"
            )
            live_pet_row.scroll_into_view_if_needed()
            live_pet_row.click()
            pg_live.wait_for_timeout(160)
            live_pet_turned_off = pg_live.locator("#badge-board-pet").evaluate(
                "el => el.classList.contains('is-offline') && el.dataset.sync === 'disabled'"
            )

            # V1.3 LIVE 契约：验证通道就绪徽标、防误判拦截计数、静音开关、试弹/试推 API 调用以及静音态零调用 /api/voice/speak
            live_push_ready = pg_live.locator("#badge-phone-push-channel").evaluate(
                "el => el.classList.contains('is-ready') && el.innerText.includes('微信推送就绪')"
            )
            live_fp_count = pg_live.inner_text("#fp-guard-count").strip()
            pg_live.locator("#settings-silent-notify-section").scroll_into_view_if_needed()
            pg_live.locator("label.toggle-row:has(#chk-silent-mode)").click()
            pg_live.wait_for_timeout(120)
            pg_live.locator("label.toggle-row:has(#chk-desktop-popup)").click()
            pg_live.locator("label.toggle-row:has(#chk-phone-push)").click()
            pg_live.wait_for_timeout(120)
            pg_live.locator("#btn-test-desktop-notify").click()
            pg_live.locator("#btn-test-phone-notify").click()
            pg_live.wait_for_timeout(180)
            pg_live.click("#btn-close-settings-drawer")
            pg_live.wait_for_timeout(160)
            pg_live.click("#tab-btn-timeline")
            pg_live.wait_for_timeout(140)
            live_tl_fp_visible = pg_live.locator("#timeline-fp-guard-chip").is_visible()
            live_tl_fp_txt = pg_live.inner_text("#timeline-fp-guard-chip").strip()

            # 静音自习态触发一次回座恢复，验证绝不触发 /api/voice/speak
            voice_hits_before_silent = len(voice_speak_hits)
            pg_live.click("#btn-checkpoint-resume")
            pg_live.wait_for_timeout(180)
            silent_voice_zero = len(voice_speak_hits) == voice_hits_before_silent

            post_has_pc_true = any(p.get("pc_webcam_enabled") is True for p in settings_posts)
            post_has_pet_false = any(p.get("board_pet_screen_enabled") is False for p in settings_posts)
            post_has_silent_true = any(p.get("silent_mode") is True for p in settings_posts)
            post_has_desk_false = any(p.get("desktop_popup_enabled") is False for p in settings_posts)
            post_has_phone_false = any(p.get("phone_push_enabled") is False for p in settings_posts)
            notify_channels = {p.get("channel") for p in test_notify_posts}

            check(
                "LIVE 契约全链路（松果在线 + tick/mascot/防误判护栏同步 + launch/stop + 释放相机 + POST /api/settings 全量字段 + 试弹/试推 + 静音零发声）",
                "松果在线" in conn_live_txt
                and tick_url_ok
                and tick_mascot_synced
                and live_mascot_running
                and live_pet_synced
                and live_dual_active
                and live_pet_turned_off
                and live_push_ready
                and live_fp_count == "3"
                and live_tl_fp_visible
                and "已拦截误判 3 次" in live_tl_fp_txt
                and silent_voice_zero
                and post_has_pc_true
                and post_has_pet_false
                and post_has_silent_true
                and post_has_desk_false
                and post_has_phone_false
                and notify_channels == {"desktop", "phone"}
                and len(mascot_launch_hits) >= 1
                and len(mascot_stop_hits) >= 1
                and len(tick_hits) >= 2
                and len(release_hits) >= 1
                and len(settings_posts) >= 6,
                f"conn={conn_live_txt}, push_ready={live_push_ready}, fp={live_fp_count}, tl_fp={live_tl_fp_visible}, silent_zero={silent_voice_zero}, notify={notify_channels}, posts={len(settings_posts)}",
            )
            ctx_live.close()

            # ---------- 4) 极端 404/断网优雅降级（0 未捕获 pageerror） ----------
            ctx_err, pg_err = open_page(1920, 1080, track_console=False, use_offline_stub=False)
            pe_404: List[str] = []
            pg_err.on("pageerror", lambda e: pe_404.append(str(e)))
            pg_err.route("**/api/**", lambda r: r.fulfill(status=404, content_type="application/json", body='{"detail":"Not Found"}'))
            pg_err.goto(f"{base_url}/", wait_until="domcontentloaded")
            pg_err.wait_for_timeout(260)
            pg_err.click('#stage-placeholder .demo-btn[data-scenario="phone_caught"]')
            pg_err.wait_for_timeout(220)
            check("后端 404/断网优雅降级到演示模式（0 pageerror）", not pe_404 and pg_err.locator("#phone-alert-banner").is_visible(), f"pageerrors={pe_404}")
            ctx_err.close()

            br.close()
    finally:
        if srv is not None:
            srv.shutdown()

    check("全程零 JS pageerror 与零 console.error", not errors, "; ".join(errors[:5]) or "0 errors")

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    mode_tag = "LIVE" if live_mode else "OFFLINE-DEMO + CONTRACT"
    print(f"\nFLOWSENTINEL SELFCHECK ({mode_tag}) {passed}/{total} PASS", flush=True)
    if save_shots:
        print(f"SCREENSHOTS DIR: {OUT}", flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
