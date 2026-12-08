"""查成分 · 粉丝牌卡片渲染（Pillow）

照着 B站用户主页「粉丝牌」区块的视觉风格：
  ┌──────────────────────────────────────┐
  │ [头像]  鬼汐酱   [LV6]                │
  │         UID 2060418999                │
  │                                       │
  │  4073 粉丝   152 关注   6 等级        │
  │  “签名…”                              │
  │  ─────────────────────────────────    │
  │  ▌粉丝牌（共 10 个）                  │
  │                                       │
  │  ┌────────────┐  ┌────────────┐      │
  │  │ (21) ASAKI │  │ (21) C酱   │      │
  │  │ @Asaki大人  │  │ @傲慢的小肉包│    │
  │  └────────────┘  └────────────┘      │
  └──────────────────────────────────────┘
"""
from __future__ import annotations

import io
import os
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]


FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
FONT_BOLD_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]


def _font(size: int, bold: bool = False):
    if ImageFont is None:
        return None
    for p in (FONT_BOLD_CANDIDATES if bold else FONT_CANDIDATES):
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


# ── 配色（照 B站粉丝牌风格）──
BG = (245, 246, 248)          # 页面底色
CARD_BG = (255, 255, 255)     # 卡片白
PINK = (251, 114, 153)        # B站粉
PINK_LIGHT = (255, 235, 241)  # 粉丝牌浅粉底
BADGE_BLUE = (90, 145, 238)   # 粉丝牌徽章蓝（图二）
TEXT = (24, 25, 28)
TEXT_DIM = (148, 153, 163)
LINE = (232, 234, 238)


def _tw(draw, text: str, font) -> int:
    if not text:
        return 0
    try:
        b = draw.textbbox((0, 0), text, font=font)
        return b[2] - b[0]
    except Exception:  # noqa: BLE001
        return len(text) * 8


def _int_to_rgb(v: int) -> tuple[int, int, int]:
    """B站颜色是 24 位整数（0xRRGGBB），转成 RGB 元组。"""
    try:
        v = int(v)
        return ((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF)
    except (TypeError, ValueError):
        return (251, 114, 153)


def _fmt(n) -> str:
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        return "0"
    if v >= 100000000:
        return f"{v / 100000000:.1f}亿"
    if v >= 10000:
        return f"{v / 10000:.1f}万"
    return f"{v:,}"


def _round_rect(draw, box, r, fill=None, outline=None, width=1):
    """画圆角矩形。"""
    x1, y1, x2, y2 = box
    draw.rounded_rectangle([x1, y1, x2, y2], radius=r, fill=fill, outline=outline, width=width)


def render_medal_card(result, *, avatar_data: bytes | None = None,
                      medal_faces: dict[int, bytes] | None = None,
                      max_medals: int = 40) -> bytes | None:
    """渲染粉丝牌卡片。

    Args:
        result: ProfileResult
        avatar_data: 用户自己的头像字节
        medal_faces: {主播uid: 头像字节}，粉丝牌卡片上显示的up头像
        max_medals: 最多显示多少个粉丝牌

    Returns:
        PNG 字节
    """
    if Image is None:
        return None

    u = result.user
    # 只取粉丝牌，按等级降序
    medals = sorted(result.medals, key=lambda r: (-r.medal_level, r.name))[:max_medals]
    total_medals = result.medal_total or len(result.medals)

    # ── 尺寸 ──
    # SCALE=2 超采样：按 2 倍尺寸绘制，最后缩小一半
    # 这样文字/圆角/头像都有抗锯齿效果，图片清晰度翻倍
    SCALE = 2

    def S(v):
        """按倍数缩放尺寸。"""
        return int(v * SCALE)

    W = S(720)
    PAD = S(14)
    AVATAR = S(82)
    COL_GAP = S(10)
    CARD_W = (W - PAD * 2 - COL_GAP) // 2   # 两列
    CARD_H = S(60)                # 卡片高度
    ROW_GAP = S(8)

    rows = (len(medals) + 1) // 2
    header_h = PAD + AVATAR + S(22) + S(26) + S(38) + S(26)
    section_h = S(50)                              # 「粉丝牌（共N个）」标题
    grid_h = rows * (CARD_H + ROW_GAP) if rows else S(52)
    H = header_h + section_h + grid_h + PAD + S(58)

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # ── 字体 ──
    f_name = _font(S(24), bold=True)
    f_uid = _font(S(13))
    f_stat_num = _font(S(21), bold=True)
    f_stat_lbl = _font(S(12))
    f_sign = _font(S(12))
    f_sec = _font(S(17), bold=True)
    f_md_lv = _font(S(13), bold=True)
    f_md_name = _font(S(13), bold=True)
    f_md_up = _font(S(11))
    f_badge = _font(S(13), bold=True)
    f_small = _font(S(11))

    # ── ① 顶部白色卡片 ──
    card_top = PAD
    card_h = AVATAR + S(34) + S(34) + S(52)
    _round_rect(draw, [PAD, card_top, W - PAD, card_top + card_h], S(14), fill=CARD_BG)

    px = PAD + S(20)
    py = card_top + S(18)

    # 头像
    draw.ellipse([px, py, px + AVATAR, py + AVATAR], fill=(240, 242, 245))
    if avatar_data:
        try:
            from io import BytesIO

            av = Image.open(BytesIO(avatar_data)).convert("RGB").resize((AVATAR, AVATAR), Image.LANCZOS)
            mask = Image.new("L", (AVATAR, AVATAR), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, AVATAR, AVATAR], fill=255)
            img.paste(av, (px, py), mask)
        except Exception:  # noqa: BLE001
            pass

    # 名字 + 等级
    tx = px + AVATAR + S(18)
    ty = py + S(4)
    draw.text((tx, ty), u.name or f"用户{u.uid}", font=f_name, fill=TEXT)
    nw = _tw(draw, u.name or "", f_name)
    # LV 标签
    lv_txt = f"LV{u.level}"
    lv_w = _tw(draw, lv_txt, _font(S(12), bold=True)) + S(14)
    lv_x = tx + nw + S(10)
    _round_rect(draw, [lv_x, ty + S(7), lv_x + lv_w, ty + S(28)], S(5), fill=PINK)
    draw.text((lv_x + S(7), ty + S(9)), lv_txt, font=_font(S(12), bold=True), fill=(255, 255, 255))

    # UID
    draw.text((tx, ty + S(34)), f"UID {u.uid}", font=f_uid, fill=TEXT_DIM)

    # 统计行：粉丝 / 关注 / 等级
    sy = py + AVATAR + S(18)
    sx = px
    stats = [
        (_fmt(u.fans), "粉丝"),
        (_fmt(result.follow_total), "关注"),
        (str(u.level), "等级"),
    ]
    for num, lbl in stats:
        draw.text((sx, sy), num, font=f_stat_num, fill=TEXT)
        nw2 = _tw(draw, num, f_stat_num)
        draw.text((sx + nw2 + S(5), sy + S(8)), lbl, font=f_stat_lbl, fill=TEXT_DIM)
        sx += max(nw2 + _tw(draw, lbl, f_stat_lbl) + S(26), S(96))

    # 签名
    if u.sign:
        sign = u.sign.replace("\n", " ")[:80]
        draw.text((px, sy + S(32)), sign, font=f_sign, fill=TEXT_DIM)

    # ── ② 粉丝牌区块 ──
    sec_y = card_top + card_h + S(18)
    # 左侧粉色竖条
    draw.rectangle([PAD, sec_y + S(2), PAD + S(4), sec_y + S(22)], fill=PINK)

    # 判断粉丝牌是否被隐藏：
    #   B站接口返回 count=0 且 list 为空，同时用户有粉丝牌但设置了隐藏。
    #   这种情况在图上明确写出来，避免用户以为查询失败。
    # ⚠️ 区分「用户真隐藏」和「拉取失败（未登录）」。
    # 之前只要 0 个就显示「用户已隐藏」，但 MedalWall 需要登录态，
    # 没 Cookie 时返回 -101，这时是「拉不到」而不是「用户隐藏」。
    medal_err = getattr(result, "medal_error", "") or ""
    medal_empty = (total_medals == 0 and len(medals) == 0)
    medal_hidden = medal_empty and not medal_err      # 真的隐藏
    medal_failed = medal_empty and bool(medal_err)    # 拉取失败

    if medal_failed:
        title_txt = "粉丝牌（拉取失败）"
    elif medal_hidden:
        title_txt = "粉丝牌（用户已隐藏）"
    else:
        title_txt = f"粉丝牌（共 {total_medals} 个）"
    draw.text((PAD + S(12), sec_y), title_txt, font=f_sec, fill=TEXT)

    # ── ③ 粉丝牌网格（两列）──
    #  每张卡片：[头像] 粉丝牌名 + 等级(彩色)       [舰长标签]
    #              @ 主播名
    grid_y = sec_y + S(38)
    if not medals:
        if medal_failed:
            # 接口拿不到数据（通常是未登录），不是用户隐藏
            hint_txt = f"拉取失败：{medal_err}\n粉丝牌接口需要登录态，请在插件配置里填 B站 Cookie"
        elif medal_hidden:
            # 用户设置了隐藏粉丝牌，B站接口不返回数据
            hint_txt = "该用户设置了「隐藏粉丝牌」，无法查看"
        else:
            hint_txt = "该用户没有粉丝牌"
        draw.text((PAD + S(12), grid_y + S(10)), hint_txt, font=f_sign, fill=TEXT_DIM)
    else:
        for i, m in enumerate(medals):
            col = i % 2
            row = i // 2
            x1 = PAD + col * (CARD_W + COL_GAP)
            y1 = grid_y + row * (CARD_H + ROW_GAP)
            x2 = x1 + CARD_W
            y2 = y1 + CARD_H

            # 浅粉圆角卡片
            _round_rect(draw, [x1, y1, x2, y2], S(11), fill=PINK_LIGHT)

            # ── 主播头像（圆形，无边框）──
            av_size = S(34)
            av_x = x1 + S(9)
            av_y = y1 + (CARD_H - av_size) // 2
            draw.ellipse([av_x, av_y, av_x + av_size, av_y + av_size],
                         fill=(255, 255, 255))
            _face = (medal_faces or {}).get(m.uid) or m.face
            if isinstance(_face, (bytes, bytearray)) and _face:
                try:
                    from io import BytesIO

                    av = Image.open(BytesIO(bytes(_face))).convert("RGB")
                    av = av.resize((av_size, av_size), Image.LANCZOS)
                    mask = Image.new("L", (av_size, av_size), 0)
                    ImageDraw.Draw(mask).ellipse([0, 0, av_size, av_size], fill=255)
                    img.paste(av, (av_x, av_y), mask)
                except Exception:  # noqa: BLE001
                    pass

            # ── 文字区 ──
            tx = av_x + av_size + S(9)

            # 第一行：粉丝牌名
            mname = (m.medal_name or m.name or "")[:10]
            draw.text((tx, y1 + S(10)), mname, font=f_md_name, fill=TEXT)
            nw = _tw(draw, mname, f_md_name)

            # 等级数字：用 B站粉丝牌颜色
            # ⚠️ 用 color_end（渐变终点）而不是 color_start：
            #    color_start 通常是深色（如 #2D0855 深紫），
            #    画在粉色卡片上几乎看不见；
            #    color_end 是亮色（如 #9D9BFF 淡紫），更接近 B站实际显示。
            lv_color = _int_to_rgb(m.color_end or m.color_start or 0) if (m.color_end or m.color_start) else PINK
            draw.text((tx + nw + S(4), y1 + S(10)), str(m.medal_level),
                      font=f_md_lv, fill=lv_color)

            # 第二行：@ 主播名
            up = f"@ {m.name}" if m.name else ""
            draw.text((tx, y1 + S(33)), up[:16], font=f_md_up, fill=TEXT_DIM)

            # ── 右上角：只显示舰长/提督/总督标签 ──
            if m.guard_level:
                gname = {1: "总督", 2: "提督", 3: "舰长"}.get(m.guard_level, "")
                if gname:
                    gw = _tw(draw, gname, f_small) + S(12)
                    gx2 = x2 - S(8)
                    gx1 = gx2 - gw
                    _round_rect(draw, [gx1, y1 + S(7), gx2, y1 + S(25)], S(4),
                                fill=(255, 255, 255), outline=PINK, width=1)
                    draw.text((gx1 + S(6), y1 + S(9)), gname, font=f_small, fill=PINK)

    # ── ④ 底部 ──
    draw.text(
        (PAD, H - S(32)),
        "数据来源：B站粉丝牌",
        font=f_small,
        fill=(160, 165, 172),
    )

    # ── ⑤ 缩小回目标尺寸（超采样抗锯齿）──
    out_w = W // SCALE
    out_h = H // SCALE
    img = img.resize((out_w, out_h), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
