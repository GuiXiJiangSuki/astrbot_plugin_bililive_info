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
            logger.warning(f"[bili_live] Chromium 启动失败，动态将退回纯文字: {e}")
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
) -> bytes | None:
    """打开动态官方页面并截取 .bili-opus-view。

    Args:
        dyn_id: 动态 id（id_str）
        cookies: B 站登录 cookie（可选，有则更稳）
        timeout_ms: 页面加载超时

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
