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

            # 双保险：过滤直播类动态（开播通知已由 LiveNotifier 负责）
            items = [
                x for x in items
                if str(x.get("type") or "") not in (
                    "DYNAMIC_TYPE_LIVE_RCMD",
                    "DYNAMIC_TYPE_LIVE",
                )
            ]
            if not items:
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
                fresh: list[dict] = []
                for it in items:
                    iid = str(it.get("id") or "")
                    if not iid or iid == last_id:
                        break
                    fresh.append(it)
                    if len(fresh) >= 8:   # 安全上限：避免异常情况一次推几十条
                        break

                if not fresh:
                    self.log(
                        f"[动态] {uid} 无新动态（last={last_id[:12]} newest={newest_id[:12]}）",
                        "debug",
                    )
                    self.dstore.set(origin, uid, last_id=newest_id)
                    continue

                # ── 保护：last_id 不在本次拉取的列表里 ──
                # 说明距离上次检查期间发了太多条（超过拉取上限），
                # 或 last_id 是很久以前的。不能把整页都推了，
                # 只推最新的 3 条，其余丢弃（避免一次刷几十条历史）。
                found_last = any(str(x.get("id") or "") == last_id for x in items)
                if not found_last and len(items) > 3:
                    self.log(
                        f"[动态] {uid} last_id 超出拉取范围"
                        f"（{len(items)} 条），只推最新 3 条"
                    )
                    fresh = fresh[:3]

                self.log(
                    f"[动态] {uid} 发现 {len(fresh)} 条新动态，准备推送"
                )

                # 倒序推送（旧的先发），保证阅读顺序
                all_ok = True
                for it in reversed(fresh):
                    ok = await self._push(origin, info, it)
                    if ok:
                        sent += 1
                        await asyncio.sleep(1.5)   # 多条连续推送时避免被 QQ 限流
                    else:
                        all_ok = False

                # 只有全部成功才推进 last_id；否则保留旧值，下一轮重试
                if all_ok:
                    self.dstore.set(origin, uid, last_id=newest_id)
                else:
                    self.log(
                        f"[动态] {uid} 有推送失败，last_id 不推进（下轮重试）",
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
