"""B站动态卡片渲染（HTML + Chromium 截图）

比 PIL 手绘还原度高得多：直接写 HTML/CSS，用 Playwright 截图。
样式仿 B 站 App 动态页。

依赖：playwright（AstrBot 环境已装，含 chromium-1255）
"""

from __future__ import annotations

import asyncio
import html
import os
from typing import Any

from astrbot.api import logger

# 全局浏览器实例（整个插件生命周期复用，避免反复启动）
_browser = None
_pw = None
_lock: asyncio.Lock | None = None
_failed = False


def _lock_obj() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _find_chromium() -> str:
    """找可用的 chromium 可执行文件（绕开 playwright 版本号绑定）。"""
    import glob

    cands = []
    # 1) ms-playwright 里的完整版 chromium
    for pat in (
        "/root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
        "/root/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"),
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux/chrome"),
    ):
        cands.extend(sorted(glob.glob(pat), reverse=True))
    # 2) 系统 chromium
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        import shutil

        p = shutil.which(name)
        if p:
            cands.append(p)

    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""


async def _get_browser():
    """懒启动 Chromium，失败返回 None。"""
    global _browser, _pw, _failed
    if _browser is not None:
        return _browser
    if _failed:
        return None
    async with _lock_obj():
        if _browser is not None:
            return _browser
        try:
            from playwright.async_api import async_playwright

            _pw = await async_playwright().start()
            # ⚠️ playwright 1.62 期望 chromium_headless_shell-1234，
            #    但环境里装的是 -1255，自动查找会失败。
            #    这里手动指定已存在的 chromium 可执行文件。
            exe = _find_chromium()
            launch_kwargs: dict[str, Any] = {
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--font-render-hinting=none",
                ]
            }
            if exe:
                launch_kwargs["executable_path"] = exe
                logger.info(f"[bili_live] 使用 Chromium: {exe}")
            _browser = await _pw.chromium.launch(**launch_kwargs)
            logger.info("[bili_live] 动态卡片渲染器已启动（Chromium）")
            return _browser
        except Exception as e:  # noqa: BLE001
            _failed = True
            logger.warning(f"[bili_live] Chromium 启动失败，动态卡片将退回纯文字: {e}")
            return None


async def close_browser() -> None:
    global _browser, _pw
    try:
        if _browser:
            await _browser.close()
        if _pw:
            await _pw.stop()
    except Exception:  # noqa: BLE001
        pass
    _browser = None
    _pw = None


def _e(s: Any) -> str:
    return html.escape(str(s or ""), quote=True)


def _num(v: Any) -> str:
    """数字格式化：12345 → 1.2万"""
    try:
        n = int(v or 0)
    except (TypeError, ValueError):
        return str(v or "0")
    if n >= 100000000:
        return "%.1f亿" % (n / 100000000)
    if n >= 10000:
        v2 = n / 10000
        return ("%.1f万" % v2) if v2 < 10 else ("%d万" % int(v2))
    return str(n)


def build_dynamic_html(
    *,
    uname: str = "",
    avatar: bytes | None = None,
    pub_time: str = "",
    action: str = "发布了动态",
    topic: str = "",
    text: str = "",
    cover: bytes | None = None,
    images: list | None = None,
    duration: str = "",
    stats: dict | None = None,
    width: int = 720,
) -> str:
    """生成 B 站动态卡片的 HTML。"""
    stats = stats or {}

    # 头像 / 封面转 data URI
    def to_data_uri(data: bytes | None, mime: str = "image/jpeg") -> str:
        if not data:
            return ""
        import base64

        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{b64}"

    av_uri = to_data_uri(avatar)
    cv_uri = to_data_uri(cover)

    # 头像块
    if av_uri:
        avatar_html = f'<img class="av" src="{av_uri}" alt="" />'
    else:
        avatar_html = '<div class="av av-ph">UP</div>'

    # 话题块
    topic_html = ""
    if topic:
        topic_html = f'<div class="topic"><span class="dot"></span>{_e(topic)}</div>'

    # 正文：按行切分，保留换行
    body_html = ""
    if text:
        lines = [ln for ln in str(text).split("\n")]
        body_html = '<div class="body">' + "<br/>".join(_e(ln) for ln in lines) + "</div>"

    # ── 图片区 ──
    # 三种情况：
    #   ① 有文字 + 有封面（视频/带文字图文）→ 左图右文
    #   ② 纯图片动态（无文字）→ 图片单独居中大图展示
    #   ③ 多图 → B 站九宫格样式
    img_list = []
    if images:
        for im in images[:9]:
            u = to_data_uri(im)
            if u:
                img_list.append(u)
    elif cv_uri:
        img_list.append(cv_uri)

    cover_html = ""
    multi_grid_html = ""
    pure_img_html = ""

    if img_list:
        dur_html = f'<span class="dur">{_e(duration)}</span>' if duration else ""

        if len(img_list) == 1:
            single = f'<img src="{img_list[0]}" alt="" />{dur_html}'
            if text:
                # 左图右文
                cover_html = f'<div class="cover">{single}</div>'
            else:
                # 纯图片：居中大图
                pure_img_html = f'<div class="pure-img">{single}</div>'
        else:
            # 多图网格
            cells = "".join(f'<div class="gcell"><img src="{u}" alt="" /></div>' for u in img_list)
            multi_grid_html = f'<div class="grid g{min(len(img_list), 9)}">{cells}</div>'

    # 互动数据
    stats_html = ""
    if stats:
        def cell(label: str, v: Any) -> str:
            return (
                f'<div class="st"><span class="st-label">{label}</span>'
                f'<span class="st-num">{_num(v)}</span></div>'
            )

        stats_html = (
            '<div class="stats">'
            + cell("转发", stats.get("forward", 0))
            + cell("评论", stats.get("comment", 0))
            + cell("点赞", stats.get("like", 0))
            + "</div>"
        )

    # 布局
    if cover_html:
        # 左图右文
        main_html = f'''
        <div class="main">
          {cover_html}
          <div class="side">{body_html}</div>
        </div>'''
    elif pure_img_html:
        # 纯图片：文字（若有）在上，大图在下
        main_html = f'<div class="main2">{body_html}</div>{pure_img_html}' if body_html else pure_img_html
    elif multi_grid_html:
        main_html = f'<div class="main2">{body_html}</div>{multi_grid_html}' if body_html else multi_grid_html
    else:
        main_html = f'<div class="main2">{body_html}</div>' if body_html else ""

    return f'''<!doctype html>
<html><head><meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {width}px;
    background: #ffffff;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC",
                 "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC",
                 Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .card {{ width: {width}px; padding: 18px 20px 14px; }}

  /* 头部 */
  .head {{ display: flex; align-items: flex-start; gap: 12px; }}
  .av {{
    width: 46px; height: 46px; border-radius: 50%;
    object-fit: cover; flex: 0 0 46px; background: #f1f2f5;
  }}
  .av-ph {{
    display: flex; align-items: center; justify-content: center;
    color: #98a0ad; font-size: 14px; font-weight: 600;
  }}
  .who {{ flex: 1; min-width: 0; padding-top: 2px; }}
  .name {{
    font-size: 15px; font-weight: 600; color: #fb7299;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }}
  .meta {{ font-size: 12px; color: #949ba2; margin-top: 5px; }}

  /* 话题 */
  .topic {{
    display: inline-flex; align-items: center; gap: 5px;
    margin-top: 10px; padding: 3px 10px; border-radius: 4px;
    background: #e8f4ff; color: #007aff; font-size: 12px;
  }}
  .topic .dot {{
    width: 7px; height: 7px; border-radius: 50%;
    background: #007aff; flex: 0 0 7px;
  }}

  /* 正文 */
  .body {{
    font-size: 14px; line-height: 1.65; color: #181a1c;
    word-break: break-word;
  }}
  .main2 {{ margin-top: 12px; }}
  .main2 .body {{ margin-top: 0; }}

  /* 左图右文 */
  .main {{
    display: flex; gap: 12px; margin-top: 12px;
    border: 1px solid #e9ebef; border-radius: 8px;
    overflow: hidden;
  }}
  .cover {{
    position: relative; flex: 0 0 190px; width: 190px;
    height: 122px; background: #f1f2f5; overflow: hidden;
  }}
  .cover img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .dur {{
    position: absolute; right: 5px; bottom: 5px;
    padding: 1px 5px; border-radius: 3px;
    background: rgba(0,0,0,.75); color: #fff;
    font-size: 11px; line-height: 15px;
  }}
  .side {{
    flex: 1; min-width: 0; padding: 12px 14px 12px 0;
    max-height: 122px; overflow: hidden;
  }}
  .side .body {{
    display: -webkit-box; -webkit-line-clamp: 4;
    -webkit-box-orient: vertical; overflow: hidden;
  }}

  /* 纯图片动态：宽度撑满、固定高度裁切（避免卡片过长） */
  .pure-img {{
    margin-top: 12px;
    border: 1px solid #e9ebef; border-radius: 8px;
    overflow: hidden; background: #f7f8fa;
    position: relative;
    height: 420px;                 /* 固定高度，竖图裁上部 */
  }}
  .pure-img img {{
    display: block; width: 100%; height: 100%;
    object-fit: cover; object-position: center 6%;
  }}
  /* 多图时同样限高 */
  .pure-img.multi {{ height: auto; }}
  .pure-img.multi img {{ height: auto; max-height: 420px; object-fit: contain; }}
  .pure-img .dur {{
    position: absolute; right: 8px; bottom: 8px;
    padding: 1px 6px; border-radius: 3px;
    background: rgba(0,0,0,.75); color: #fff; font-size: 11px;
  }}

  /* 多图九宫格 */
  .grid {{
    display: grid; gap: 4px; margin-top: 12px;
    border-radius: 8px; overflow: hidden;
  }}
  .grid.g2 {{ grid-template-columns: repeat(2, 1fr); max-width: 420px; }}
  .grid.g3 {{ grid-template-columns: repeat(3, 1fr); }}
  .grid.g4, .grid.g5, .grid.g6 {{ grid-template-columns: repeat(3, 1fr); }}
  .grid.g7, .grid.g8, .grid.g9 {{ grid-template-columns: repeat(3, 1fr); }}
  .gcell {{ position: relative; aspect-ratio: 1 / 1; overflow: hidden; background: #f1f2f5; }}
  .gcell img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}

  /* 互动 */
  .stats {{
    display: flex; margin-top: 14px; padding-top: 12px;
    border-top: 1px solid #f0f1f4;
  }}
  .st {{
    flex: 1; display: flex; align-items: center; justify-content: center;
    gap: 5px; font-size: 12px; color: #949ba2;
  }}
  .st-label {{ color: #949ba2; }}
  .st-num {{ color: #61666d; font-weight: 500; }}
</style></head>
<body>
  <div class="card">
    <div class="head">
      {avatar_html}
      <div class="who">
        <div class="name">{_e(uname or "UP主")}</div>
        <div class="meta">{_e(pub_time)}{" · " if pub_time else ""}{_e(action)}</div>
      </div>
    </div>
    {topic_html}
    {main_html}
    {stats_html}
  </div>
</body></html>'''


async def render_dynamic_card(
    *,
    uname: str = "",
    avatar: bytes | None = None,
    pub_time: str = "",
    action: str = "发布了动态",
    topic: str = "",
    text: str = "",
    cover: bytes | None = None,
    images: list | None = None,
    duration: str = "",
    stats: dict | None = None,
    width: int = 720,
    scale: int = 1,          # 1 = 720px 宽，够清晰且体积小（QQ 上传更稳）
) -> bytes | None:
    """渲染动态卡片，返回 PNG 字节；失败返回 None（调用方退回纯文字）。"""
    browser = await _get_browser()
    if browser is None:
        return None

    html_text = build_dynamic_html(
        uname=uname,
        avatar=avatar,
        pub_time=pub_time,
        action=action,
        topic=topic,
        text=text,
        cover=cover,
        images=images,
        duration=duration,
        stats=stats,
        width=width,
    )

    page = None
    try:
        page = await browser.new_page(
            viewport={"width": int(width), "height": 400},
            device_scale_factor=max(1, int(scale)),
        )
        await page.set_content(html_text, wait_until="load")
        # 等图片解码完成
        try:
            await page.wait_for_function(
                "() => Array.from(document.images).every(i => i.complete)",
                timeout=6000,
            )
        except Exception:  # noqa: BLE001
            pass
        el = await page.query_selector(".card")
        if el is None:
            return None
        png = await el.screenshot(type="png")
        return png
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[bili_live] 动态卡片渲染失败: {e}")
        return None
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
