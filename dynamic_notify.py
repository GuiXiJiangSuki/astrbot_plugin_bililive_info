"""B站订阅 · 动态推送

每隔 N 秒（默认 30）拉一次已订阅 UP 主的最新动态，
发现新动态就往订阅群里推。

设计要点：
    · 状态存储单独放 dynamic_state.json，不动 live_subscriptions.json
    · 每个 (群, uid) 记一个 last_id，只有 id 变了才推
    · **首次拉取只记录基线，不推送**（否则订阅瞬间会刷一堆历史动态）
    · 同一条动态只推一次（跨群去重按 (origin, uid) 独立记录）

数据来源：汐汐工具箱的 /bililive/api/dynamics
    （B 站动态接口有风控，必须带登录 Cookie；
      登录态在汐汐那边，所以由汐汐代理）
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Callable

from astrbot.api import logger


class DynamicStore:
    """动态推送状态：记录每个 (群, uid) 已推送到的动态 id。"""

    def __init__(self, data_dir: str, log: Callable[..., None] | None = None) -> None:
        self.file = os.path.join(data_dir, "dynamic_state.json")
        self.log = log or (lambda m, lv="info": logger.info(m))
        # {origin: {uid: {"last_id": "...", "primed": 1}}}
        self.data: dict[str, dict[str, dict]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.file, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self.data = raw.get("groups") or {}
        except FileNotFoundError:
            self.data = {}
        except Exception as e:  # noqa: BLE001
            self.log(f"[动态] 读取状态失败: {e}", "warn")
            self.data = {}

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.file), exist_ok=True)
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"groups": self.data}, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.file)
        except Exception as e:  # noqa: BLE001
            self.log(f"[动态] 保存状态失败: {e}", "warn")

    def get(self, origin: str, uid: str) -> dict:
        return (self.data.get(origin) or {}).get(str(uid)) or {}

    def set(self, origin: str, uid: str, *, last_id: str = "", primed: int = 0) -> None:
        g = self.data.setdefault(origin, {})
        info = g.setdefault(str(uid), {})
        if last_id:
            info["last_id"] = str(last_id)
        if primed:
            info["primed"] = 1

    # ── 已推 id 集合（DDBOT 的 MarkDynamicId 思路）──
    MAX_SEEN = 200

    def seen_ids(self, origin: str, uid: str) -> set:
        """取已推送过的动态 id 集合。"""
        info = self.get(origin, uid)
        ids = info.get("seen_ids")
        return set(ids) if isinstance(ids, list) else set()

    def mark_seen(self, origin: str, uid: str, dyn_id: str) -> None:
        """标记某个动态 id 已推送（自动裁剪，只留最近 MAX_SEEN 个）。"""
        if not dyn_id:
            return
        g = self.data.setdefault(origin, {})
        info = g.setdefault(str(uid), {})
        ids = info.get("seen_ids")
        if not isinstance(ids, list):
            ids = []
        sid = str(dyn_id)
        if sid in ids:
            return
        ids.append(sid)
        # 裁剪：只留最后 MAX_SEEN 个（id 是递增的，留末尾即最新的）
        if len(ids) > self.MAX_SEEN:
            ids = ids[-self.MAX_SEEN:]
        info["seen_ids"] = ids

    def drop(self, origin: str, uid: str) -> None:
        g = self.data.get(origin)
        if isinstance(g, dict):
            g.pop(str(uid), None)

    def gc(self, valid: set[tuple[str, str]]) -> None:
        """清掉已经不存在的订阅，避免状态文件无限增长。"""
        changed = False
        for origin in list(self.data.keys()):
            g = self.data.get(origin) or {}
            for uid in list(g.keys()):
                if (origin, uid) not in valid:
                    g.pop(uid, None)
                    changed = True
            if not g:
                self.data.pop(origin, None)
                changed = True
        if changed:
            self.save()


class DynamicNotifier:
    """定时拉动态 → 发现新的就推送。"""

    def __init__(
        self,
        store,
        dstore: DynamicStore,
        *,
        fetch_dynamics: Callable[[int, int], Any],
        send_message: Callable[[str, str, str, bool], Any],
        check_interval: int = 30,
        log: Callable[..., None] | None = None,
        render_card: Callable[..., Any] | None = None,
        tmpl_av: str = "",
        tmpl_draw: str = "",
        tmpl_forward: str = "",
        tmpl_other: str = "",
        append_url: bool = False,
        screenshot_enabled: bool = True,
    ) -> None:
        """
        Args:
            store:          LiveSubscriptionStore（复用订阅关系，不另建一份）
            dstore:         动态推送状态存储
            fetch_dynamics: async (uid, limit) -> list[dict]
            send_message:   async (origin, text, cover, at_all) -> None
            check_interval: 轮询间隔（秒），默认 30
        """
        self.store = store
        self.dstore = dstore
        self.fetch_dynamics = fetch_dynamics
        self.send_message = send_message
        self.check_interval = max(15, int(check_interval or 30))
        self.log = log or (lambda m, lv="info": logger.info(m))
        # 卡片渲染回调：async (*, uname, item) -> bytes | None
        self.render_card = render_card
        # 文案模板（配置里可改；空则用默认）
        self.tmpl_av = str(tmpl_av or "").strip()
        self.tmpl_draw = str(tmpl_draw or "").strip()
        self.tmpl_forward = str(tmpl_forward or "").strip()
        self.tmpl_other = str(tmpl_other or "").strip()
        self.append_url = bool(append_url)
        # 是否发送动态截图（False = 只发文字）
        self.screenshot_enabled = bool(screenshot_enabled)
        self._task: asyncio.Task | None = None
        self._stopping = False
        # 同一个 uid 只拉一次（多个群订阅同一主播时）
        self._uid_cache: dict[str, tuple[float, list[dict]]] = {}

        # ── 默认文案模板（配置留空时用）──
    DEFAULT_TMPL_AV = "🎬 [{uname}]({uid}) 投稿了新视频\n📺 {title}\n⏱ 时长：{duration}\n🔗 {url}"
    DEFAULT_TMPL_DRAW = "🖼 [{uname}]({uid}) 发布了新动态\n{text}\n🔗 {url}"
    DEFAULT_TMPL_FORWARD = "🔁 [{uname}]({uid}) 转发了动态\n{text}\n🔗 {url}"
    DEFAULT_TMPL_OTHER = "📢 [{uname}]({uid}) 发布了新动态\n{text}\n🔗 {url}"

# ── 生命周期 ──

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop())
        self.log(f"[动态] 推送已启动（每 {self.check_interval} 秒）")

    async def stop(self) -> None:
        self._stopping = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _loop(self) -> None:
        # 启动后先等一下，避免和开播检测抢资源
        await asyncio.sleep(8)
        while not self._stopping:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                self.log(f"[动态] 轮询异常: {e}", "warn")
            try:
                await asyncio.sleep(self.check_interval)
            except asyncio.CancelledError:
                break

    # ── 核心 ──

    async def check_once(self) -> int:
        """跑一轮，返回推送条数。"""
        entries = self.store.all_entries()
        if not entries:
            return 0

        # 按 uid 归组（同一主播可能被多个群订阅）
        by_uid: dict[str, list[tuple[str, dict]]] = {}
        for origin, info in entries:
            uid = str(info.get("uid") or "")
            if uid:
                by_uid.setdefault(uid, []).append((origin, info))

        sent = 0
        now = time.time()

        for uid, subs in by_uid.items():
            # 拉动态（60 秒内复用，避免同主播多群时重复请求）
            cached = self._uid_cache.get(uid)
            if cached and now - cached[0] < 60:
                items = cached[1]
            else:
                try:
                    items = await self.fetch_dynamics(int(uid), 20) or []
                    self._uid_cache[uid] = (now, items)
                except Exception as e:  # noqa: BLE001
                    self.log(f"[动态] 拉 {uid} 失败: {e}", "debug")
                    continue
            if not items:
                continue

            # ⚠️ 关键：先记下「原始最新 id」，再过滤直播类动态。
            #
            # 为什么：
            #   如果先过滤再取 items[0]，当最新那条恰好是 LIVE_RCMD 时，
            #   newest_id 会退到第二条（更旧），last_id 就推进不到位，
            #   下一轮会把中间的动态重新算成「新的」再推一遍 → 重复推送。
            #
            #   last_id 必须跟踪「B站动态流的最新位置」，
            #   而不是「过滤后剩下内容的最新位置」。
            raw_newest_id = str((items[0] if items else {}).get("id") or "")

            # 过滤直播类动态（开播通知已由 LiveNotifier 负责）
            #
            # ⚠️ 要同时检查两个字段：
            #   · type     → xixi_client 转换后的类型（live_dynamic / av / draw ...）
            #   · raw_type → B站原始类型（DYNAMIC_TYPE_LIVE_RCMD ...）
            #
            # 之前只检查原始类型名，但转换后 type 已经变成 "other"，
            # 导致直播动态全部漏过过滤器被推送。
            LIVE_TYPES = (
                "live_dynamic",
                "DYNAMIC_TYPE_LIVE_RCMD",
                "DYNAMIC_TYPE_LIVE",
            )

            def _is_live_dynamic(x: dict) -> bool:
                t1 = str(x.get("type") or "")
                t2 = str(x.get("raw_type") or "")
                return t1 in LIVE_TYPES or t2 in LIVE_TYPES

            items = [x for x in items if not _is_live_dynamic(x)]
            if not items:
                # 全是直播动态 → 仍然要推进 last_id，避免下次重复处理
                if raw_newest_id:
                    for origin, _info in subs:
                        self.dstore.set(origin, uid, last_id=raw_newest_id)
                continue

            newest_id = str(items[0].get("id") or "")
            if not newest_id:
                continue

            for origin, info in subs:
                st = self.dstore.get(origin, uid)

                # ── 首次（刚订阅）：立刻推最新 1 条 ──
                #
                # 这是 DDbot 的推送原理：
                #   · 订阅后马上拉最新一条动态推过来，用户能立即确认订阅生效；
                #   · 之前是「只记基线不推」，用户订阅后要等主播发新动态才有反馈，
                #     体验上像「没生效」。
                #   注意只推 1 条（最新的），不会把历史全刷出来。
                if not st.get("primed"):
                    self.log(
                        f"[动态] {uid} 首次订阅，推送最新 1 条"
                        f"（{str(items[0].get('type') or '')}）"
                    )
                    ok = await self._push(origin, info, items[0])
                    if ok:
                        sent += 1
                    # 无论成功与否都标记已初始化，避免重复推同一条
                    # （失败了也不重试，因为订阅时推历史只是「打个招呼」）
                    self.dstore.set(origin, uid, last_id=newest_id, primed=1)
                    continue

                last_id = str(st.get("last_id") or "")
                if last_id == newest_id:
                    continue

                # 找出比 last_id 更新的动态（按 id 倒序，遇到 last_id 就停）
                #
                # ⚠️ 这里必须「全部收集」，不能只取 1 条：
                #    之前限制每轮 1 条，如果主播在两次轮询之间连发多条，
                #    后面的会被跳过（因为下一轮以最新那条为基准，
                #    中间的动态永远追不回来 → 漏推）。
                #    现在改为全部推，另设一个安全上限防止极端刷屏。
                """
                收集「比 last_id 更新」的动态。
                ─────────────────────────────────────────────
                ⚠️ B站动态 id 是雪花算法，数值越大越新。
                   这里用【数值比较】做硬校验，而不是只靠 break。

                之前踩过的坑（2026-12-03 18:38 实测）：
                    插件启动瞬间状态未就绪，last_id 判定异常，
                    导致 fresh 收集越界，把列表第 12 条的旧动态
                    （id 1240xxx，比 last_id 小 47 亿）也推了出去。

                现在的规则：
                    ① 精确等于 last_id      → 到边界，break
                    ② id 数值 ≤ last_id     → 旧动态，跳过（不 break，
                                              继续往后找，兼容乱序）
                    ③ id 在 seen_ids 里     → 已推过，跳过
                    ④ 其余                  → 收进 fresh
                """
                fresh: list[dict] = []
                seen_set = self.dstore.seen_ids(origin, uid)

                # last_id 转数值（不是纯数字就当作 0，退化成「只认 seen_ids」）
                try:
                    last_num = int(last_id) if last_id else 0
                except (TypeError, ValueError):
                    last_num = 0

                for it in items:
                    iid = str(it.get("id") or "")
                    if not iid:
                        continue
                    # ① 精确命中边界
                    if iid == last_id:
                        break
                    # ② id 数值校验
                    try:
                        num = int(iid)
                    except (TypeError, ValueError):
                        continue
                    if last_num and num <= last_num:
                        # 比 last_id 旧（或相同），绝不推送
                        continue
                    # ③ 已推送过
                    if iid in seen_set:
                        self.log(f"[动态] {uid} 跳过已推送过的 {iid[:16]}", "debug")
                        continue
                    # ④ 收进待推队列
                    fresh.append(it)
                    if len(fresh) >= 8:
                        break

                if not fresh:
                    self.log(
                        f"[动态] {uid} 无新动态（last={last_id[:12]} newest={newest_id[:12]}）",
                        "debug",
                    )
                    # 用数值更大的那个推进 last_id，避免回退
                    try:
                        cur = int(last_id) if last_id else 0
                        nxt = int(newest_id) if newest_id else 0
                        if nxt > cur:
                            self.dstore.set(origin, uid, last_id=newest_id)
                    except (TypeError, ValueError):
                        self.dstore.set(origin, uid, last_id=newest_id)
                    continue

                # ── 二次校验：fresh 里绝不允许出现比 last_id 旧的 ──
                if last_num:
                    before = len(fresh)
                    fresh = [
                        x for x in fresh
                        if int(str(x.get("id") or "0") or 0) > last_num
                    ]
                    if len(fresh) != before:
                        self.log(
                            f"[动态] {uid} 二次过滤掉 {before - len(fresh)} 条旧动态"
                            f"（id ≤ last_id）",
                            "warn",
                        )

                if not fresh:
                    self.dstore.set(origin, uid, last_id=newest_id)
                    continue

                self.log(
                    f"[动态] {uid} 发现 {len(fresh)} 条新动态，准备推送"
                )

                # 倒序推送（旧的先发），保证阅读顺序
                all_ok = True
                for it in reversed(fresh):
                    ok = await self._push(origin, info, it)
                    if ok:
                        sent += 1
                        # 每推成功一条就记入 seen_ids 并**立即存盘**。
                        #
                        # ⚠️ 为什么必须立即存盘：
                        #   AstrBot 支持插件热重载（改代码后自动重载）。
                        #   重载会清空内存状态，如果这时还没 save()，
                        #   本轮已推送的记录就丢了 → 重载后当成新动态再推一遍。
                        #   实测踩过：17:31:09 推了一条，17:31:34 热重载，
                        #   17:31:43 又推了同一条。
                        self.dstore.mark_seen(origin, uid, str(it.get("id") or ""))
                        self.dstore.set(origin, uid, last_id=str(it.get("id") or ""))
                        self.dstore.save()
                        await asyncio.sleep(1.5)   # 多条连续推送时避免被 QQ 限流
                    else:
                        all_ok = False

                # 推进策略：
                #   · 全部成功 → last_id 推到最新，正常
                #   · 部分失败 → last_id 也推进到最新，
                #     失败的那条靠 seen_ids 记录、不会重推（宁可漏推也不重复推）
                #
                # ⚠️ 早期实现是「失败就不推进 last_id」，结果下一轮
                #    又把整批重新算成 fresh，导致已推过的动态重复推送。
                #    DDBOT 的原则也是「宁可漏，不可重复」。
                self.dstore.set(origin, uid, last_id=newest_id)
                if not all_ok:
                    self.log(
                        f"[动态] {uid} 有推送失败，已记录 seen_ids 防重，last_id 正常推进",
                        "warn",
                    )

        # 清理已取消的订阅
        valid = {(o, str(i.get("uid") or "")) for o, i in entries}
        self.dstore.gc(valid)
        self.dstore.save()
        return sent

    @staticmethod
    def _render_template(tmpl: str, vars_: dict) -> str:
        """套模板。缺字段用空串，绝不因为一个占位符抛异常。"""
        import re as _re

        # 先把 None 统一成空串
        safe = {k: ("" if v is None else str(v)) for k, v in (vars_ or {}).items()}
        try:
            return str(tmpl).format(**safe)
        except (KeyError, IndexError, ValueError):
            # 模板里有不认识的占位符 → 逐个替换，剩余的清掉
            out = str(tmpl)
            for k, v in safe.items():
                out = out.replace("{" + k + "}", v)
            return _re.sub(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", "", out)

    async def _push(self, origin: str, info: dict, item: dict) -> bool:
        """把一条动态渲染成 B 站卡片图 + 文字，发到群里。"""
        uname = str(item.get("author") or info.get("uname") or "UP主")
        dtype = str(item.get("type") or "")
        title = str(item.get("title") or "").strip()
        text = str(item.get("text") or "").strip()
        url = str(item.get("url") or "")
        cover = str(item.get("cover") or "")
        duration = str(item.get("duration") or "")

        # ── 文案（可配置模板）──
        orig = item.get("orig") or {}
        oauth = str(orig.get("author") or "")
        obody = str(orig.get("title") or orig.get("text") or "").strip()
        obvid = str(orig.get("bvid") or "")

        # 转发动态正文 = 转发者的话 + @原作者的内容
        mywords = str(text or "").strip()
        if mywords in ("转发动态", "转发了动态"):
            mywords = ""
        if dtype == "DYNAMIC_TYPE_FORWARD":
            _parts = []
            if mywords:
                _parts.append(mywords)
            if oauth:
                _parts.append(f"@{oauth}：{obody}" if obody else f"@{oauth} 的动态")
            forward_text = "\n".join(_parts)
        else:
            forward_text = ""

        # 变量表（缺哪个就是空串，不会报错）
        vars_ = {
            "uname": uname,
            "uid": str(item.get("authorUid") or info.get("uid") or ""),
            "title": title,
            "text": forward_text if dtype == "DYNAMIC_TYPE_FORWARD" else (text or title),
            "url": url,
            "bvid": obvid or str(item.get("bvid") or ""),
            "duration": duration,
            "publish_time": str(item.get("pubTime") or ""),
            "orig_author": oauth,
            "orig_text": obody,
            "type": dtype,
        }

        # 选模板
        if dtype == "DYNAMIC_TYPE_FORWARD":
            tmpl = self.tmpl_forward or self.DEFAULT_TMPL_FORWARD
        elif dtype == "DYNAMIC_TYPE_AV":
            tmpl = self.tmpl_av or self.DEFAULT_TMPL_AV
        elif dtype == "DYNAMIC_TYPE_DRAW":
            tmpl = self.tmpl_draw or self.DEFAULT_TMPL_DRAW
        else:
            tmpl = self.tmpl_other or self.DEFAULT_TMPL_OTHER

        msg = self._render_template(tmpl, vars_)

        # 正文为空时收掉多余空行（纯图动态常见）
        if not str(vars_["text"] or "").strip():
            msg = "\n".join(ln for ln in msg.split("\n") if ln.strip())

        # 自动补链接（模板没写 {url} 时）
        if self.append_url and url and url not in msg:
            msg = msg.rstrip() + "\n🔗 " + url

        # 太长截断（QQ 消息有长度限制）
        if len(msg) > 600:
            msg = msg[:597] + "…"


        # 封面：只有视频/图文才有意义，且必须是 http
        use_cover = cover if cover.startswith("http") else ""
        # 转发动态没有自己的封面，用原动态的
        if not use_cover and dtype == "DYNAMIC_TYPE_FORWARD":
            ocover = str(orig.get("cover") or "")
            if ocover.startswith("http"):
                use_cover = ocover

        # ── 渲染成 B 站风格卡片图（可开关）──
        # 开关 xl_dyn_screenshot=true  → 截图 + 文字
        # 开关 xl_dyn_screenshot=false → 只发文字（连视频封面也不发）
        card_png = None
        if self.render_card:
            try:
                card_png = await self.render_card(uname=uname, item=item)
            except Exception as e:  # noqa: BLE001
                self.log(f"[动态] 卡片截图失败: {e}", "warn")

        try:
            if card_png:
                # 有截图：图文一条
                img = card_png
                kind = "截图+文字"
            elif self.screenshot_enabled is False:
                # 明确关掉了截图 → 纯文字，不带封面
                img = ""
                kind = "纯文字（已关闭截图）"
            elif use_cover:
                # 开了截图但这次没截出来 → 退封面
                img = use_cover
                kind = "封面+文字（截图失败）"
            else:
                img = ""
                kind = "纯文字"
            await self.send_message(origin, msg, img, False)
            self.log(f"[动态] 已推送 {uname} · {dtype}（{kind}）")
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"[动态] 推送失败 {uname}: {e}", "warn")
            return False
