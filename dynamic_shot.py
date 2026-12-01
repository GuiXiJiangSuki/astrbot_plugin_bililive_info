"""B站动态网页截图渲染器

直接打开动态的官方页面，截取 .bili-opus-view 元素 —— 100% 还原 B 站样式。
比手写 HTML 还原度高得多，而且自动跟随 B 站改版。

动态 URL 规则：
  · 图文/纯文字动态 → https://www.bilibili.com/opus/<id>
  · 视频投稿动态     → https://www.bilibili.com/opus/<id>  （同样适用）
  · 旧版动态         → https://t.bilibili.com/<id>
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from astrbot.api import logger

# 全局浏览器（复用）
_browser = None
_pw = None
_ctx = None
_lock: asyncio.Lock | None = None
_failed = False


def _lock_obj() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def find_chromium() -> str:
    """找可用的 chromium 可执行文件（绕开 playwright 版本号绑定）。"""
    import glob
    import shutil

    cands = []
    for pat in (
        "/root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
        "/root/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"),
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux/chrome"),
    ):
        cands.extend(sorted(glob.glob(pat), reverse=True))
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        p = shutil.which(name)
        if p:
            cands.append(p)
    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""


async def _get_context(cookies: dict | None = None):
    """懒启动浏览器 + 带 cookie 的上下文。"""
    global _browser, _pw, _ctx, _failed
    if _ctx is not None:
        return _ctx
    if _failed:
        return None

    async with _lock_obj():
        if _ctx is not None:
            return _ctx
        try:
            from playwright.async_api import async_playwright

            _pw = await async_playwright().start()
            exe = find_chromium()
            kwargs: dict[str, Any] = {
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-blink-features=AutomationControlled",
                ]
            }
            if exe:
                kwargs["executable_path"] = exe
            _browser = await _pw.chromium.launch(**kwargs)

            _ctx = await _browser.new_context(
                viewport={"width": 1280, "height": 1400},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="zh-CN",
                device_scale_factor=2,
            )

            # 注入登录 cookie（有的话，能避免风控、看到完整内容）
            if cookies:
                ck_list = []
                for k, v in cookies.items():
                    if not v:
                        continue
                    ck_list.append({
                        "name": str(k),
                        "value": str(v),
                        "domain": ".bilibili.com",
                        "path": "/",
                    })
                if ck_list:
                    try:
                        await _ctx.add_cookies(ck_list)
                        logger.info(f"[bili_live] 动态截图已注入 {len(ck_list)} 个 cookie")
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"[bili_live] cookie 注入失败: {e}")

            logger.info("[bili_live] 动态截图渲染器已启动（Chromium）")
            return _ctx
        except Exception as e:  # noqa: BLE001
            _failed = True
            msg = str(e)
            # 三种常见失败原因给出针对性提示，别让用户去猜
            if "No module named 'playwright'" in msg or "playwright" in msg.lower() and "module" in msg.lower():
                hint = (
                    "未安装 Playwright。执行：pip install playwright>=1.40.0"
                    "（插件 requirements.txt 已包含，通常是装依赖时被跳过）"
                )
            elif "Executable doesn't exist" in msg or "executable" in msg.lower():
                hint = (
                    "浏览器未下载。执行：playwright install chromium"
                    "\n若下载卡住，可用国内镜像："
                    "\n  PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright "
                    "playwright install chromium"
                )
            elif "shared libraries" in msg or "libnspr4" in msg or "libnss3" in msg:
                hint = (
                    "缺少 Chromium 系统依赖库（Linux）。执行："
                    "\n  apt-get update && apt-get install -y "
                    "libnspr4 libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 "
                    "libxcomposite1 libxdamage1 libatspi2.0-0 libxrandr2 libgbm1 "
                    "libpango-1.0-0 libcairo2 libasound2"
                )
            else:
                hint = "详见 README「动态截图」章节"
            logger.warning(
                f"[bili_live] Chromium 启动失败，动态将退回纯文字。{hint}\n  原始错误: {msg}"
            )
            return None


async def close_browser() -> None:
    global _browser, _pw, _ctx
    try:
        if _ctx:
            await _ctx.close()
        if _browser:
            await _browser.close()
        if _pw:
            await _pw.stop()
    except Exception:  # noqa: BLE001
        pass
    _browser = None
    _pw = None
    _ctx = None


# 要隐藏的区块（评论区、导航、侧边栏）—— 只留动态本体
_HIDE_JS = """() => {
  const sels = [
    '.bili-tabs', '.comment-wrap', '.bili-comment-container',
    '.bili-header', '.bili-header__bar', '.right-side-bar',
    '.left-side-bar', '.adblock-tips', '.bili-opus-tabs',
    '.opus-module-bottom', '.bili-rich-text__bottom',
    '.reply-list', '.bili-comments', '#commentapp',
    '.bili-footer', '.bili-dyn-comment', '.bili-opus-bottom',
  ];
  sels.forEach(sel => {
    document.querySelectorAll(sel).forEach(el => { el.style.display = 'none'; });
  });
  // 去掉固定定位的浮层，避免截图错位
  document.querySelectorAll('*').forEach(el => {
    const cs = getComputedStyle(el);
    if (cs.position === 'fixed' && el.offsetHeight > 100) {
      el.style.display = 'none';
    }
  });
}"""


async def screenshot_dynamic(
    dyn_id: str,
    *,
    cookies: dict | None = None,
    timeout_ms: int = 40000,
    footer_text: str = "",
) -> bytes | None:
    """打开动态官方页面并截取 .bili-opus-view。

    Args:
        dyn_id: 动态 id（id_str）
        cookies: B 站登录 cookie（可选，有则更稳）
        timeout_ms: 页面加载超时
        footer_text: 非空时，在图片底部拼一条白底信息条

    Returns:
        PNG 字节；失败返回 None
    """
    ctx = await _get_context(cookies)
    if ctx is None:
        return None

    page = None
    try:
        page = await ctx.new_page()

        # 优先 opus 页面（新版动态），失败再试 t.bilibili.com
        urls = [
            f"https://www.bilibili.com/opus/{dyn_id}",
            f"https://t.bilibili.com/{dyn_id}",
        ]

        ok = False
        for url in urls:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # 等内容渲染（B 站是 CSR，要等 JS 跑完）
                await page.wait_for_timeout(4500)
                has = await page.eval_on_selector_all(
                    ".bili-opus-view, .opus-detail, .bili-dyn-item", "els => els.length"
                )
                if has:
                    ok = True
                    break
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] 打开动态页失败 {url}: {e}")
                continue

        if not ok:
            logger.warning(f"[bili_live] 动态 {dyn_id} 页面未渲染出内容")
            return None

        # 隐藏评论区等干扰区块
        try:
            await page.evaluate(_HIDE_JS)
            await page.wait_for_timeout(600)
        except Exception:  # noqa: BLE001
            pass

        # 优先截动态本体，退而求其次截详情区
        for sel in (
            ".bili-opus-view",
            ".bili-dyn-item",
            ".opus-detail",
            ".opus-module-content",
        ):
            el = await page.query_selector(sel)
            if el is None:
                continue
            try:
                box = await el.bounding_box()
                if not box or box["width"] < 200 or box["height"] < 80:
                    continue
                png = await el.screenshot(type="png")
                if png and len(png) > 3000:
                    if footer_text:
                        png = append_footer(png, footer_text)
                    logger.info(
                        f"[bili_live] 动态 {dyn_id} 截图成功"
                        f"（{sel} {int(box['width'])}x{int(box['height'])}，"
                        f"{len(png) / 1024:.0f}KB）"
                    )
                    return png
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] 截 {sel} 失败: {e}")
                continue

        return None
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[bili_live] 动态截图异常 {dyn_id}: {e}")
        return None
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass


def load_auth_cookies(auth_file: str) -> dict:
    """从汐汐的 bilibili-auth.json 读 cookie。

    ⚠️ 注意：AstrBot 容器通常挂载不到汐汐的 data 目录，
       所以这个函数一般返回 {}，此时截图会走「未登录」方式，
       B 站动态页对未登录用户也基本能看到内容。
    """
    try:
        if not auth_file or not os.path.isfile(auth_file):
            return {}
        d = json.load(open(auth_file, encoding="utf-8"))
        return d.get("cookies") or {}
    except Exception:  # noqa: BLE001
        return {}


# ══════════════════════════════════════════════════════════
# 底部信息条（白底 + 文字）
# ══════════════════════════════════════════════════════════

_FOOTER_FONTS = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _footer_font(size: int):
    from PIL import ImageFont
    for fp in _FOOTER_FONTS:
        try:
            if os.path.exists(fp):
                return ImageFont.truetype(fp, size)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default()
    except Exception:  # noqa: BLE001
        return None


def append_footer(png: bytes, text: str, *, scale: int = 2) -> bytes:
    """在图片底部拼一条白底信息条。

    Args:
        png:  原始截图（PNG 字节）
        text: 底栏文字，如 "2026-11-30 22:01 · AstrBot x 鬼汐酱 · 数据来源：汐汐工具箱"
        scale: 渲染倍率（截图是 DPR=2 的，底栏也用 2 倍保持清晰）

    Returns:
        合成后的 PNG 字节；失败原样返回
    """
    if not png or not str(text or "").strip():
        return png
    try:
        import io
        from PIL import Image, ImageDraw

        img = Image.open(io.BytesIO(png)).convert("RGB")
        w, h = img.size

        fs = max(int(12 * scale), 16)          # 字号
        pad_x = int(18 * scale)                # 左右内边距
        pad_y = int(11 * scale)                # 上下内边距
        bar_h = fs + pad_y * 2

        font = _footer_font(fs)

        # 量文字宽度，必要时截断加省略号
        tmp = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        txt = str(text)

        def _tw(t: str) -> int:
            try:
                return int(tmp.textlength(t, font=font))
            except Exception:  # noqa: BLE001
                return len(t) * fs

        max_w = w - pad_x * 2
        if _tw(txt) > max_w:
            s2 = txt
            while s2 and _tw(s2 + "…") > max_w:
                s2 = s2[:-1]
            txt = (s2 + "…") if s2 else "…"

        # 新建画布：原图 + 白条
        out = Image.new("RGB", (w, h + bar_h), (255, 255, 255))
        out.paste(img, (0, 0))

        d = ImageDraw.Draw(out)
        # 白条与图片之间的细分隔线（浅灰，几乎看不出但有层次）
        d.line([(0, h), (w, h)], fill=(238, 238, 242), width=max(1, scale))
        # 文字：居左，垂直居中
        d.text((pad_x, h + pad_y), txt, font=font, fill=(136, 136, 144))

        buf = io.BytesIO()
        out.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[bili_live] 底部信息条合成失败（返回原图）: {e}")
        return png
