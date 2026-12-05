"""B站订阅（开播 / 下播通知）

功能
────
    /B站订阅 <主播UID|房间号>    订阅开播+下播通知
    /取消订阅 <主播UID|房间号>    取消订阅
    /订阅列表                     查本群订阅了哪些主播

数据存哪
────────
    插件数据目录下的 live_subscriptions.json

    {
      "groups": {
        "<unified_msg_origin>": {
          "<uid>": {
            "uid": "194484313",
            "uname": "Asaki大人",
            "room_id": 6154037,
            "added_by": "谁订阅的",
            "added_at": 1700000000000,
            "at_all": false,
            "last_live": 0            # 上次检测到的直播状态（0未播 1在播）
          }
        }
      }
    }

怎么检测开播
────────────
    每 N 秒拉一次汐汐工具箱的 GET /bililive/api/rooms，
    里面有每个已监听房间的 anchor.liveStatus（0/1）。
    状态从 0 → 1 推「开播」，1 → 0 推「下播」。

    为什么走汐汐而不是直连 B 站：
      · 汐汐已经在长连 B 站，数据是实时的
      · 不用再维护一套 B 站 cookie / 风控
      · 和 /查直播 看到的完全是同一份数据

    代价：必须先被汐汐监听（/添加监听）的房间才能检测到。
    订阅时会自动帮它加进汐汐的监听列表。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

from astrbot.api import logger


class LiveSubscriptionStore:
    """订阅数据 + 开播状态的持久化存储。"""

    def __init__(self, data_dir: str, log=None) -> None:
        self.data_dir = data_dir
        self.file = os.path.join(data_dir, "live_subscriptions.json")
        self.log = log or (lambda m, lv="info": logger.info(m))
        self.data: dict[str, Any] = {"groups": {}}
        self.load()

    # ── 读写 ────────────────────────────────────────

    def load(self) -> None:
        try:
            with open(self.file, encoding="utf-8") as f:
                j = json.load(f)
            if isinstance(j, dict) and isinstance(j.get("groups"), dict):
                self.data = j
                return
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            self.log(f"[订阅] 读取订阅文件失败: {e}", "warn")
        self.data = {"groups": {}}

    def save(self) -> None:
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.file)
        except Exception as e:  # noqa: BLE001
            self.log(f"[订阅] 保存订阅文件失败: {e}", "warn")

    # ── 群维度 ──────────────────────────────────────

    def group_map(self, origin: str) -> dict[str, dict]:
        groups = self.data.setdefault("groups", {})
        return groups.setdefault(str(origin), {})

    def groups(self) -> list[str]:
        return list((self.data.get("groups") or {}).keys())

    def all_entries(self) -> list[tuple[str, dict]]:
        """[(群origin, 订阅项), ...]"""
        out: list[tuple[str, dict]] = []
        for origin, uids in (self.data.get("groups") or {}).items():
            if not isinstance(uids, dict):
                continue
            for info in uids.values():
                if isinstance(info, dict):
                    out.append((origin, info))
        return out

    # ── 订阅项 ──────────────────────────────────────

    def get(self, origin: str, uid: str) -> dict | None:
        return self.group_map(origin).get(str(uid))

    def has(self, origin: str, uid: str) -> bool:
        return str(uid) in self.group_map(origin)

    def add(
        self,
        origin: str,
        uid: str,
        uname: str,
        room_id: int,
        added_by: str = "",
        at_all: bool = False,
        last_live: int = 0,
        face: str = "",
    ) -> None:
        self.group_map(origin)[str(uid)] = {
            "uid": str(uid),
            "uname": str(uname or ""),
            "room_id": int(room_id or 0),
            "added_by": str(added_by or ""),
            "added_at": int(time.time() * 1000),
            "at_all": bool(at_all),
            "last_live": int(last_live or 0),
            # 主播头像（页面展示用；不是直播间封面）
            "face": str(face or ""),
        }
        self.save()

    # ── 通知开关（每条订阅独立；缺字段视为开启）──

    def notify_live(self, origin: str, uid: str) -> bool:
        """这条订阅是否推送直播通知。"""
        info = self.get(origin, uid) or {}
        return bool(int(info.get("notify_live", 1) or 0))

    def notify_dynamic(self, origin: str, uid: str) -> bool:
        """这条订阅是否推送动态通知。"""
        info = self.get(origin, uid) or {}
        return bool(int(info.get("notify_dynamic", 1) or 0))

    def set_notify(
        self,
        origin: str,
        uid: str,
        *,
        live: int | None = None,
        dynamic: int | None = None,
    ) -> bool:
        """改通知开关。live/dynamic 传 0 或 1，None 表示不改。"""
        info = self.get(origin, uid)
        if info is None:
            return False
        if live is not None:
            info["notify_live"] = 1 if int(live) else 0
        if dynamic is not None:
            info["notify_dynamic"] = 1 if int(dynamic) else 0
        self.save()
        return True

    def remove(self, origin: str, uid: str) -> bool:
        m = self.group_map(origin)
        if str(uid) not in m:
            return False
        m.pop(str(uid), None)
        if not m:
            (self.data.get("groups") or {}).pop(str(origin), None)
        self.save()
        return True

    def find_by_room(self, origin: str, room_id: int) -> dict | None:
        for info in self.group_map(origin).values():
            if int(info.get("room_id") or 0) == int(room_id):
                return info
        return None

    def inc_not_live_count(self, origin: str, uid: str) -> int:
        """连续检测到「未播」的轮数 +1，返回当前计数。

        参考 DDBOT 的做法：B 站接口偶尔会抖动（查询失败或返回异常），
        单轮检测到未播就推「下播」容易误报。
        只有连续 N 轮都确认未播，才真的推。
        """
        info = self.get(origin, uid)
        if not info:
            return 0
        n = int(info.get("not_live_count") or 0) + 1
        info["not_live_count"] = n
        return n

    def clear_not_live_count(self, origin: str, uid: str) -> None:
        """重置未播计数器（检测到在播时调用）。"""
        info = self.get(origin, uid)
        if info and info.pop("not_live_count", None) is not None:
            return

    def set_last_live(self, origin: str, uid: str, live: int) -> None:
        info = self.get(origin, uid)
        if not info:
            return
        info["last_live"] = int(live or 0)
        # 注意：不立即 save，由调用方批量保存（每轮最多存一次）

    def subscribed_uids(self) -> set[str]:
        """所有被订阅的 UID（去重，跨群）。"""
        return {str(info.get("uid") or "") for _o, info in self.all_entries() if info.get("uid")}


class LiveNotifier:
    """开播 / 下播轮询检测 + 通知派发。"""

    def __init__(
        self,
        store: LiveSubscriptionStore,
        *,
        fetch_rooms,
        send_message,
        check_interval: int = 60,
        log=None,
        live_tmpl: str = "",
        end_tmpl: str = "",
    ) -> None:
        """
        Args:
            store:          订阅存储
            fetch_rooms:    async () -> list[dict]  拉汐汐的房间列表
            send_message:   async (origin, text, cover, at_all) -> None  发消息
            check_interval: 轮询间隔（秒）
            live_tmpl:      开播通知模板（空则用默认）
            end_tmpl:       下播通知模板（空则用默认）
        """
        self.store = store
        self.fetch_rooms = fetch_rooms
        self.send_message = send_message
        self.check_interval = max(20, int(check_interval or 60))
        self.log = log or (lambda m, lv="info": logger.info(m))
        self._task: asyncio.Task | None = None
        self._stopping = False
        # 文案模板（支持插件配置覆盖）
        self.live_tmpl = str(live_tmpl or "").strip()
        self.end_tmpl = str(end_tmpl or "").strip()

    # ── 生命周期 ────────────────────────────────────

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop())
        self.log(f"[订阅] 开播检测已启动（每 {self.check_interval} 秒）")

    async def stop(self) -> None:
        self._stopping = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._task = None

    # ── 主循环 ──────────────────────────────────────

    async def _loop(self) -> None:
        # 启动后先等 15 秒，给汐汐一点时间连上 B 站
        await asyncio.sleep(15)
        while not self._stopping:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.log(f"[订阅] 检测异常: {e}", "warn")
            try:
                await asyncio.sleep(self.check_interval)
            except asyncio.CancelledError:
                raise

    async def check_once(self) -> int:
        """跑一轮检测，返回本轮推送的通知条数。"""
        entries = self.store.all_entries()
        if not entries:
            return 0

        rooms = await self.fetch_rooms()
        if not isinstance(rooms, list) or not rooms:
            return 0

        # 房间号 → 房间数据
        by_room: dict[int, dict] = {}
        by_uid: dict[str, dict] = {}
        for r in rooms:
            if not isinstance(r, dict):
                continue
            rid = int(r.get("roomId") or 0)
            anchor = r.get("anchor") or {}
            uid = str(anchor.get("uid") or "")
            if rid:
                by_room[rid] = anchor
            if uid:
                by_uid[uid] = anchor

        sent = 0
        changed = False

        for origin, info in entries:
            uid = str(info.get("uid") or "")
            rid = int(info.get("room_id") or 0)

            anchor = by_uid.get(uid) or by_room.get(rid)
            if not anchor:
                # 这个房间没被汐汐监听（或刚加还没拉到），跳过
                continue

            now_live = 1 if int(anchor.get("liveStatus") or 0) == 1 else 0
            prev_live = int(info.get("last_live") or 0)

            # ── 首轮只「记录状态」，不发通知 ──
            # 为什么需要这个：
            #   刚订阅时无法确定 last_live 是否准确（B 站接口字段差异、
            #   主播恰好升降播的瞬间），如果直接比较就会误推
            #   「开播」或「下播」通知。
            #   primed 标记表示「已经用真实状态同步过一次」，
            #   只有 primed=1 之后的状态变化才是真变化。
            if not info.get("primed"):
                info["primed"] = 1
                info["last_live"] = now_live
                if now_live == 1:
                    st = int(anchor.get("liveStart") or 0)
                    if st > 0:
                        info["live_start"] = st
                else:
                    info.pop("live_start", None)
                changed = True
                continue

            if prev_live == now_live:
                # 状态没变，但如果在播且还没记开播时刻，补记一下
                # （否则真下播时算不出时长）
                if now_live == 1 and not info.get("live_start"):
                    st = int(anchor.get("liveStart") or 0)
                    if st > 0:
                        info["live_start"] = st
                        changed = True
                continue

            if now_live == 1:
                # 在播：清掉未播计数器（可能之前有误判累积）
                if info.get("not_live_count"):
                    info.pop("not_live_count", None)
                    changed = True
                changed = True
                self.store.set_last_live(origin, uid, 1)
                # 记录开播时刻（下播时算时长用）
                st = int(anchor.get("liveStart") or 0)
                if st <= 0:
                    import time as _t

                    st = int(_t.time() * 1000)
                info["live_start"] = st
                ok = await self._notify_live(origin, info, anchor)
                if ok:
                    sent += 1
            else:
                """
                下播：连续 3 轮确认才推送（参考 DDBOT）。

                ⚠️ 为什么需要这个：
                  B 站接口偶尔会抖动 —— 某轮查询失败、返回字段异常、
                  或者刚好在开播/下播切换的瞬间。如果一检测到未播就推，
                  会出现「下播」通知刚发完，下一轮又发「开播」的情况。

                DDBOT 的做法是 IncNotLiveCount，连续 3 轮不到就推。
                这里保持一致：第 1、2 轮只计数不推也不改 last_live，
                第 3 轮才确认下播并推送。
                """
                cnt = self.store.inc_not_live_count(origin, uid)
                changed = True   # 计数器要落盘
                if cnt < 3:
                    self.log(
                        f"[订阅] {info.get('uname') or uid} 检测到未播 "
                        f"（第 {cnt}/3 次确认）",
                        "debug",
                    )
                    continue   # 先不推，也不改 last_live
                # 确认下播
                info.pop("not_live_count", None)
                self.store.set_last_live(origin, uid, 0)
                ok = await self._notify_end(origin, info, anchor)
                # 下播后清掉开播时刻，避免下次复用
                info.pop("live_start", None)
                if ok:
                    sent += 1

        if changed:
            self.store.save()
        return sent

    # ── 文案 ────────────────────────────────────────

    # 默认模板（可在插件配置里覆盖）
    DEFAULT_LIVE_TMPL = (
        "🔴 [{uname}]({uid}) 开播啦！\n"
        "🎈 直播分区：{area}\n"
        "📺 直播标题：{title}\n"
        "🔗 直播间：{url}"
    )
    DEFAULT_END_TMPL = (
        "[{uname}]({uid}) 下播了\n"
        "⏱ 直播时长：{duration}"
    )

    @staticmethod
    def _fmt_duration(seconds: int) -> str:
        """秒数 → 「3小时52分」这种。"""
        try:
            sec = int(seconds or 0)
        except (TypeError, ValueError):
            sec = 0
        if sec <= 0:
            return "未知"
        h, rem = divmod(sec, 3600)
        m = rem // 60
        if h and m:
            return f"{h}小时{m}分"
        if h:
            return f"{h}小时"
        return f"{m}分钟"

    def _render(self, tmpl: str, vars_: dict) -> str:
        """套模板。缺字段用空串，绝不因为一个占位符抛异常。"""
        try:
            return tmpl.format(**vars_)
        except (KeyError, IndexError, ValueError):
            # 模板里有不认识的占位符 → 逐个替换，忽略未知的
            out = tmpl
            for k, v in vars_.items():
                out = out.replace("{" + k + "}", str(v))
            import re as _re

            return _re.sub(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", "", out)

    async def _notify_live(self, origin: str, info: dict, anchor: dict) -> bool:
        uname = str(anchor.get("uname") or info.get("uname") or "未知主播")
        uid = str(anchor.get("uid") or info.get("uid") or "")
        title = str(anchor.get("title") or "").strip() or "（无标题）"
        rid = int(anchor.get("room_id") or info.get("room_id") or 0)

        # 直播分区：优先「父分区 · 子分区」
        parent = str(anchor.get("parentArea") or "").strip()
        area = str(anchor.get("area") or "").strip()
        if parent and area:
            area_txt = f"{parent} · {area}"
        else:
            area_txt = parent or area or "未知"

        # 直播间封面图（不是主播头像！）
        cover = str(anchor.get("cover") or "")

        vars_ = {
            "uname": uname,
            "uid": uid,
            "title": title,
            "area": area_txt,
            "room_id": rid,
            "url": f"https://live.bilibili.com/{rid}",
        }
        text = self._render(self.live_tmpl or self.DEFAULT_LIVE_TMPL, vars_)

        try:
            await self.send_message(origin, text, cover, bool(info.get("at_all")))
            self.log(
                f"[订阅] 开播通知 → {uname}"
                f"（分区={area_txt} 封面={'有' if cover else '无'}）"
            )
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"[订阅] 开播通知发送失败 {uname}: {e}", "warn")
            return False

    async def _notify_end(self, origin: str, info: dict, anchor: dict) -> bool:
        uname = str(anchor.get("uname") or info.get("uname") or "未知主播")
        uid = str(anchor.get("uid") or info.get("uid") or "")
        rid = int(anchor.get("room_id") or info.get("room_id") or 0)
        cover = str(anchor.get("cover") or "")

        """
        直播时长算法
        ────────────
        ⚠️ 不能用 B 站的 live_time：主播**下播后**这个字段会变成
           "0000-00-00 00:00:00"（实测鬼汐酱就是），算不出时长。

        正确做法：开播那一刻把时间戳存进订阅记录（info["live_start"]），
                 下播时用「现在 - 开播时刻」。

        兜底顺序：
          ① info["live_start"]（自己记录的，最准）
          ② anchor["liveStart"]（B 站在播时会给）
          ③ 都拿不到 → 显示「未知」
        """
        import time as _t

        start = int(info.get("live_start") or 0)
        if start <= 0:
            start = int(anchor.get("liveStart") or 0)

        dur_sec = 0
        if start > 0:
            start_sec = start // 1000 if start > 1e11 else start
            dur_sec = max(0, int(_t.time()) - start_sec)

        vars_ = {
            "uname": uname,
            "uid": uid,
            "room_id": rid,
            "url": f"https://live.bilibili.com/{rid}",
            "duration": self._fmt_duration(dur_sec),
        }
        text = self._render(self.end_tmpl or self.DEFAULT_END_TMPL, vars_)

        try:
            await self.send_message(origin, text, cover, False)
            self.log(f"[订阅] 下播通知 → {uname}（时长={vars_['duration']}）")
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"[订阅] 下播通知发送失败 {uname}: {e}", "warn")
            return False
