"""B站用户成分分析（查成分）

原理
────
给一个 B站 UID（或昵称），查他：
  ① 关注列表   api.bilibili.com/x/relation/followings
  ② 粉丝牌列表 api.live.bilibili.com/xlive/web-ucenter/user/MedalWall

然后把两个列表里的主播 UID，和本地维护的「虚拟主播 UID 库」
（vtbs_list.tsv，来自 vtbs.moe）做交集，得出：
  · 关注了多少人 / 其中多少是虚拟主播
  · 佩戴了多少粉丝牌 / 其中多少是虚拟主播
  · 成分占比

数据文件
────────
vtbs_list.tsv  每行：uid<TAB>昵称<TAB>粉丝数
放在插件目录下，随插件一起分发。
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any

try:
    import aiohttp
except ImportError:  # pragma: no cover
    aiohttp = None  # type: ignore[assignment]

from astrbot.api import logger

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


# ─────────────────────────────────────────────
# VTB 名单
# ─────────────────────────────────────────────
# ─────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────
@dataclass
class BiliUser:
    """被查询的用户。"""
    uid: int = 0
    name: str = ""
    face: str = ""
    level: int = 0
    fans: int = 0           # 粉丝数
    following: int = 0      # 关注数
    sign: str = ""          # 签名
    vip: str = ""           # 会员类型


@dataclass
class RelationItem:
    """一条关注 / 粉丝牌记录。"""
    uid: int
    name: str
    face: str = ""
    # 粉丝牌专用
    medal_level: int = 0
    medal_name: str = ""
    guard_level: int = 0    # 1总督 2提督 3舰长
    live_status: int = 0
    # B站粉丝牌配色（接口直接给，不用硬编码）
    color_start: int = 0    # 渐变起始色
    color_end: int = 0      # 渐变结束色
    color_border: int = 0   # 边框色


@dataclass
class ProfileResult:
    user: BiliUser = field(default_factory=BiliUser)
    followings: list[RelationItem] = field(default_factory=list)
    medals: list[RelationItem] = field(default_factory=list)
    follow_total: int = 0
    medal_total: int = 0
    error: str = ""
    # 关注列表是否可见
    #   True  = 拉到了
    #   False = B站隐私设置 / 风控，拿不到
    follow_visible: bool = True
    # 状态描述（照参考图的「状态 - xxx」）
    # 如 "正常" / "用户锁关注、用户隐藏了牌子"
    state_text: str = ""
    # 是否完整拉取（关注数 <= 100 才有价值）
    # B站限制：关注列表最多只能拿到 100 条
    follow_complete: bool = True
    # 实际拉到的关注条数
    follow_sampled: int = 0
    # 粉丝牌拉取失败的原因（空 = 正常拉到或真的没有）
    #   "账号未登录" → 需要给 ProfileClient 传 cookie
    #   ""           → 接口正常返回，用户可能真的隐藏了
    medal_error: str = ""


# ─────────────────────────────────────────────
# 客户端
# ─────────────────────────────────────────────
class ProfileClient:
    """查 B站用户成分的 HTTP 客户端。"""

    def __init__(self, cookie: str = "", timeout: float = 20.0) -> None:
        self.cookie = cookie or ""
        self.timeout = timeout

    # ── 底层请求 ──────────────────────────────
    async def _get(self, url: str, referer: str = "https://space.bilibili.com/") -> dict | None:
        if aiohttp is None:
            return None
        headers = {
            "User-Agent": UA,
            "Referer": referer,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        try:
            tmo = aiohttp.ClientTimeout(total=self.timeout)
            async with aiohttp.ClientSession(timeout=tmo) as sess:
                async with sess.get(url, headers=headers) as r:
                    if r.status != 200:
                        logger.debug(f"[查成分] {url} HTTP {r.status}")
                        return None
                    return await r.json(content_type=None)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[查成分] {url} 失败: {e}")
            return None

    # ── 用户基本信息 ──────────────────────────
    async def get_user(self, uid: int) -> BiliUser:
        """查用户基本信息（昵称/头像/粉丝数/关注数）。"""
        u = BiliUser(uid=int(uid))
        # 主页卡片接口，比 space/acc/info 风控松
        d = await self._get(
            f"https://api.bilibili.com/x/web-interface/card?mid={int(uid)}"
        )
        if d and d.get("code") == 0:
            card = (d.get("data") or {}).get("card") or {}
            u.name = str(card.get("name") or "")
            u.face = str(card.get("face") or "")
            u.sign = str(card.get("sign") or "")
            u.level = int(card.get("level_info", {}).get("current_level") or 0)
            vip = card.get("vip") or {}
            u.vip = "年度大会员" if vip.get("status") == 1 and vip.get("label", {}).get("text") == "年度大会员" else (
                "大会员" if vip.get("status") == 1 else "普通会员"
            )
            stat = (d.get("data") or {}).get("fans") or 0
            u.fans = int(stat)
            relation = (d.get("data") or {}).get("relation") or {}
            u.following = int(relation.get("mid") and 0 or 0)
        # 关注数单独查（card 接口有时不带）
        d2 = await self._get(
            f"https://api.bilibili.com/x/relation/stat?vmid={int(uid)}"
        )
        if d2 and d2.get("code") == 0:
            data = d2.get("data") or {}
            u.following = int(data.get("following") or u.following)
            u.fans = int(data.get("follower") or u.fans)
        if not u.name:
            u.name = f"用户{uid}"
        return u

    # ── 关注/粉丝总数（隐私用户也能拿）─────────
    async def get_relation_stat(self, uid: int) -> tuple[int, int]:
        """查用户的关注数和粉丝数。

        ⚠️ 为什么单独查这个接口：
            关注「列表」有隐私限制（22115），但关注「总数」是公开的。
            /x/relation/stat 对任何人都能返回 following / follower，
            图二的 "242" 就是这个数。

        Returns:
            (following, follower)，失败返回 (0, 0)
        """
        d = await self._get(
            f"https://api.bilibili.com/x/relation/stat?vmid={int(uid)}"
        )
        if not d or d.get("code") != 0:
            return 0, 0
        data = d.get("data") or {}
        return int(data.get("following") or 0), int(data.get("follower") or 0)

    # ── 关注列表 ──────────────────────────────
    async def get_followings(self, uid: int, max_pages: int | None = None) -> tuple[list[dict], int, bool]:
        """拉关注列表，返回 (列表, 总数, 是否可见)。

        ⚠️ B站隐私限制（2023 年起）：
            所有用户的关注列表默认设为隐私，查询别人一律返回
                {"code": 22115, "message": "用户已设置隐私"}
            只有查「自己」（登录账号）才能拿到。

            所以这个函数对大多数人会返回 ([], 0, False)，
            调用方要能优雅处理（只统计粉丝牌）。

        Args:
            uid: 目标用户
            max_pages: 最多翻几页（每页 50 条）
                       None 或 0 = 全量拉取（一直翻到最后一页）

        Returns:
            (关注列表, 总数, 是否可见)
        """
        out: list[dict] = []
        total = 0
        # ⚠️ B站硬限制：关注列表最多只能拿到 100 条
        #    实测 ps=50 只能翻 2 页，ps=20 只能翻 5 页，都是 100 条上限
        #    这不是参数问题，是接口本身的风控策略，全量拉取做不到。
        MAX_FOLLOW = 100
        limit_pages = int(max_pages) if max_pages else 200
        for pn in range(1, limit_pages + 1):
            d = await self._get(
                f"https://api.bilibili.com/x/relation/followings"
                f"?vmid={int(uid)}&pn={pn}&ps=50&order=desc&order_type=attention"
            )
            if not d:
                # 网络失败，保守当不可见
                return out, total, len(out) > 0
            code = d.get("code")
            if code == 22115:
                # 用户已设置隐私 —— 这是最常见的情况，不是错误
                logger.debug(f"[查成分] uid={uid} 关注列表不可见（B站隐私设置）")
                return [], 0, False
            if code != 0:
                logger.debug(f"[查成分] 关注列表 code={code} msg={d.get('message')}")
                return out, total, len(out) > 0
            data = d.get("data") or {}
            total = int(data.get("total") or 0)
            lst = data.get("list") or []
            if not lst:
                break
            out.extend(lst)
            if len(out) >= total:
                break
            if len(out) >= MAX_FOLLOW:
                # 达到 B站上限，停止
                logger.debug(f"[查成分] uid={uid} 关注已达 B站上限 {MAX_FOLLOW} 条")
                break
            await asyncio.sleep(0.25)
        return out[:MAX_FOLLOW], total, True

    # ── 粉丝牌列表 ────────────────────────────
    async def get_medals(self, uid: int) -> tuple[list[dict], int]:
        """拉粉丝牌（勋章墙），返回 (列表, 总数)。

        接口一次返回全部，不需要分页。

        ⚠️ code=-101「账号未登录」时不等于「用户隐藏了粉丝牌」！
        ─────────────────────────────────────────────
        MedalWall 是需要登录态的接口，没带 Cookie 就返回 -101。
        之前这里直接 return [], 0，调用方看到 0 个就判定
        「用户设置了隐藏粉丝牌」，是误报（截图里鬼汐酱的卡片）。
        现在把「拿不到」和「真的空」区分开，用 self.medal_error 记录。
        """
        self.medal_error = ""
        d = await self._get(
            f"https://api.live.bilibili.com/xlive/web-ucenter/user/MedalWall"
            f"?target_id={int(uid)}",
            referer="https://live.bilibili.com/",
        )
        if not d:
            self.medal_error = "接口无响应"
            return [], 0
        code = d.get("code")
        if code != 0:
            msg = str(d.get("message") or "")
            self.medal_error = f"{msg or 'code=' + str(code)}"
            logger.debug(f"[查成分] 粉丝牌 code={code} msg={msg}")
            return [], 0
        data = d.get("data") or {}
        lst = data.get("list") or []
        cnt = int(data.get("count") or len(lst))
        return lst, cnt

    # ── 按名字搜 B站用户（wbi 接口）─────────
    async def search_user(self, keyword: str, limit: int = 10) -> list[dict]:
        """按昵称搜 B站用户，返回 [{uid, name, fans}]。

        ⚠️ 踩坑记录（重要）：
            直接请求 /x/web-interface/search/type 会 412 风控。
            必须满足以下全部条件才能成功：
              ① 用 /x/web-interface/wbi/search/type（带 wbi 前缀的新接口）
              ② 补全 Sec-Fetch-* 系列请求头
              ③ Referer 指向搜索页，并带 URL 编码的 keyword
              ④ Origin: https://search.bilibili.com
              ⑤ 带登录 Cookie

            少任何一条都会 412。这是浏览器行为指纹校验。

        Args:
            keyword: 搜索关键词
            limit: 最多返回几个

        Returns:
            [{uid, name, fans, face}]
        """
        kw = (keyword or "").strip()
        if not kw:
            return []
        if aiohttp is None:
            return []

        from urllib.parse import quote

        enc = quote(kw)
        url = (
            "https://api.bilibili.com/x/web-interface/wbi/search/type"
            f"?search_type=bili_user&keyword={enc}&page=1"
        )
        headers = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": f"https://search.bilibili.com/all?keyword={enc}",
            "Origin": "https://search.bilibili.com",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie

        try:
            tmo = aiohttp.ClientTimeout(total=self.timeout)
            async with aiohttp.ClientSession(timeout=tmo) as sess:
                async with sess.get(url, headers=headers) as r:
                    if r.status != 200:
                        logger.debug(f"[查成分] 搜索 HTTP {r.status}")
                        return []
                    d = await r.json(content_type=None)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[查成分] 搜索失败: {e}")
            return []

        if not isinstance(d, dict) or d.get("code") != 0:
            logger.debug(f"[查成分] 搜索 code={d.get('code') if isinstance(d, dict) else '?'}")
            return []

        out = []
        for x in ((d.get("data") or {}).get("result") or [])[:limit]:
            uname = str(x.get("uname") or "")
            # 搜索结果里昵称带 <em class="keyword"> 高亮标签
            uname = uname.replace('<em class="keyword">', "").replace("</em>", "")
            uid = int(x.get("mid") or 0)
            if not uid:
                continue
            face = str(x.get("upic") or "")
            if face.startswith("//"):
                face = "https:" + face
            out.append({
                "uid": uid,
                "name": uname,
                "fans": int(x.get("fans") or 0),
                "face": face,
            })
        return out

    # ── 综合查询 ──────────────────────────────
    async def analyze(self, uid: int,
                      max_pages: int | None = None) -> ProfileResult:
        """完整查询：用户信息 + 关注列表 + 粉丝牌墙。"""
        res = ProfileResult()

        # 1. 用户信息
        res.user = await self.get_user(uid)

        # 2. 并发：关注列表 + 粉丝牌 + 关注总数（stat）
        foll_res, medals_res, stat_res = await asyncio.gather(
            self.get_followings(uid, max_pages=max_pages),
            self.get_medals(uid),
            self.get_relation_stat(uid),
        )
        fl, ft, fvisible = foll_res
        ml, mt = medals_res
        stat_following, stat_follower = stat_res

        # 关注总数：优先用 relation/stat（隐私用户也能拿到）
        # 粉丝牌拉取失败原因（区分「未登录」和「用户真隐藏」）
        res.medal_error = getattr(self, "medal_error", "") or ""
        res.follow_total = stat_following or ft or len(fl)
        res.medal_total = mt or len(ml)
        res.follow_visible = fvisible
        res.follow_sampled = len(fl)
        # 是否完整：可见 且 拉到的数量 >= 总数
        res.follow_complete = fvisible and len(fl) >= res.follow_total
        if stat_follower:
            res.user.fans = stat_follower

        # 状态描述（照参考图）
        bits = []
        if not fvisible:
            bits.append("用户锁关注")
        if res.medal_total == 0 and len(ml) == 0:
            # ⚠️ 不能一律说「用户隐藏了牌子」！
            # MedalWall 需要登录态，没 Cookie 时返回 -101「账号未登录」，
            # 这时拿不到数据 ≠ 用户隐藏了。
            # get_medals 会把失败原因记在 self.medal_error 里。
            err = getattr(self, "medal_error", "") or ""
            if err:
                bits.append(f"粉丝牌拉取失败（{err}）")
            else:
                bits.append("用户隐藏了牌子")
        res.state_text = "、".join(bits) if bits else "正常"

        # 3. 关注列表打标
        for x in fl:
            mid = int(x.get("mid") or 0)
            if not mid:
                continue
            res.followings.append(RelationItem(
                uid=mid,
                name=str(x.get("uname") or ""),
                face=str(x.get("face") or ""),
            ))

        # 4. 粉丝牌打标
        for x in ml:
            info = x.get("medal_info") or {}
            mid = int(info.get("target_id") or 0)
            if not mid:
                continue
            res.medals.append(RelationItem(
                uid=mid,
                name=str(x.get("target_name") or ""),
                face=str(x.get("target_icon") or ""),
                medal_level=int(info.get("level") or 0),
                medal_name=str(info.get("medal_name") or ""),
                guard_level=int(info.get("guard_level") or 0),
                live_status=int(x.get("live_status") or 0),
                color_start=int(info.get("medal_color_start") or 0),
                color_end=int(info.get("medal_color_end") or 0),
                color_border=int(info.get("medal_color_border") or 0),
            ))

        return res

    # ── 按名字找 UID ──────────────────────────
