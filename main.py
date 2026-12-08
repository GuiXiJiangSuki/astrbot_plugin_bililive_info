"""AstrBot 插件：哔哩哔哩查成分 · 直播信息。

第一版功能：
    /查直播 <房间号>   查询直播间数据，渲染成看板图片

数据来源：汐汐工具箱（本地 HTTP API，默认 http://<NAS>:8800）
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import time
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star

try:
    from .live_board import (
        render_blindbox_board,
        render_live_board,
        render_live_records,
        render_live_sub_list,
        render_sub_list,
    )
    from .live_notify import LiveNotifier, LiveSubscriptionStore
    from .dynamic_notify import DynamicNotifier, DynamicStore
    from .relay import RelayForwarder
    from .xixi_client import LiveSnapshot, XixiClient
except ImportError:
    from live_board import (  # type: ignore
        render_blindbox_board,
        render_live_board,
        render_live_records,
        render_live_sub_list,
        render_sub_list,
    )
    from live_notify import LiveNotifier, LiveSubscriptionStore  # type: ignore
    from dynamic_notify import DynamicNotifier, DynamicStore  # type: ignore
    from relay import RelayForwarder  # type: ignore
    from xixi_client import LiveSnapshot, XixiClient  # type: ignore


def _find_qq_platform_id(context) -> str:
    """找出 qq_official 平台的实例 id。

    AstrBot 允许多个平台实例，这里挑第一个 qq_official 的。
    找不到就返回空串（调用方会走兜底逻辑）。
    """
    try:
        insts = context.platform_manager.platform_insts or []
    except Exception:  # noqa: BLE001
        return ""
    for p in insts:
        try:
            meta = p.meta()
            pid = str(getattr(meta, "id", "") or "")
            name = str(getattr(meta, "name", "") or "")
            if "qq" in pid.lower() or "qq" in name.lower():
                return pid
        except Exception:  # noqa: BLE001
            continue
    return ""


class BiliLiveInfoPlugin(Star):
    """B站直播间数据看板。"""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.astrbot_config = config
        self._store: LiveSubscriptionStore | None = None
        self._notifier: LiveNotifier | None = None
        self._dstore: DynamicStore | None = None
        self._dnotifier: DynamicNotifier | None = None
        self.relay: RelayForwarder | None = None
        self._data_dir: str = ""

    # ───────── 配置 ─────────

    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            v = self.astrbot_config.get(key, default)
            return default if v is None else v
        except Exception:  # noqa: BLE001
            return default

    @property
    def xixi_url(self) -> str:
        return str(self._cfg("xl_xixi_url", "http://127.0.0.1:8800")).strip()

    @property
    def db_api_url(self) -> str:
        """SQLite 查询服务地址（可选）。

        不填则只用汐汐的 HTTP 接口（弹幕会被截断在 20000 条）。
        填了能拿到完整数据。
        """
        return str(self._cfg("xl_db_api_url", "http://127.0.0.1:8801")).strip()

    @property
    def show_avatar(self) -> bool:
        return bool(self._cfg("xl_show_avatar", True))

    async def initialize(self) -> None:
        logger.info(f"[bili_live] 已启动 · 汐汐={self.xixi_url}")

        # 数据目录：订阅配置、转发规则都放这里
        # ⚠️ 必须用 StarTools.get_data_dir()：
        #    Star / Context 上都没有 get_data_dir()，
        #    之前写 self.context.get_data_dir() 一直抛异常，
        #    结果用了插件目录下的 data/，
        #    而 AstrBot 标准的插件数据目录是 data/plugin_data/<插件名>/，
        #    导致读不到用户已有的转发规则（表现为「0 条规则」）。
        data_dir = ""
        try:
            from astrbot.core.star.star_tools import StarTools

            data_dir = str(StarTools.get_data_dir("astrbot_plugin_bililive_info"))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[bili_live] 取插件数据目录失败，退回插件目录: {e}")
            data_dir = ""
        if not data_dir:
            data_dir = os.path.join(os.path.dirname(__file__), "data")
        logger.info(f"[bili_live] 数据目录: {data_dir}")
        self._data_dir = data_dir

        # ── 监听转发（礼物/SC/盲盒/上舰 → 群）──
        # RelayForwarder 维护一条到汐汐 /bililive/api/relay 的 WebSocket，
        # 按「群 + 房间」规则把事件转成文字推到群里。
        #
        # ⚠️ 状态文件名必须是 state.json：
        #    旧版本用的就是这个文件（AstrBot 的 plugin_data 目录下），
        #    改成 relay_state.json 会把用户已有的转发规则全部丢掉。
        try:
            self.relay = RelayForwarder(
                xixi_url=self.xixi_url,
                state_file=os.path.join(data_dir, "state.json"),
                send_func=self._relay_send,
                log=lambda m, lv="info": logger.info(f"[bili_live] {m}"),
                show_prefix=bool(self._cfg("xl_relay_prefix", True)),
                gift_min_yuan=float(self._cfg("xl_relay_gift_min", 0) or 0),
                danmaku_rate=int(self._cfg("xl_relay_danmaku_rate", 10) or 0),
                danmaku_interval=float(self._cfg("xl_relay_danmaku_interval", 3) or 0),
            )
            if bool(self._cfg("xl_relay_enabled", True)):
                self.relay.start()
                logger.info(f"[bili_live] 监听转发已启动 · {len(self.relay.list_rules())} 条规则")
            else:
                logger.info("[bili_live] 监听转发已关闭（xl_relay_enabled = false）")
        except Exception as e:  # noqa: BLE001
            self.relay = None
            logger.error(f"[bili_live] 监听转发启动失败: {e}", exc_info=True)

        # ── 开播 / 下播订阅通知 ──
        # 用汐汐的 /bililive/api/rooms 做状态源：
        # 它已经长连着 B 站，数据实时，不用我们再维护一套 cookie/风控。
        try:
            self._store = LiveSubscriptionStore(
                data_dir, log=lambda m, lv="info": logger.info(m)
            )
            self._notifier = LiveNotifier(
                self._store,
                fetch_rooms=self._fetch_rooms_for_notify,
                send_message=self._send_subscription_message,
                check_interval=int(self._cfg("xl_notify_interval", 60) or 60),
                log=lambda m, lv="info": logger.info(m),
                live_tmpl=str(self._cfg("xl_notify_live_tmpl", "") or ""),
                end_tmpl=str(self._cfg("xl_notify_end_tmpl", "") or ""),
            )
            self._notifier.start()
            logger.info(
                f"[bili_live] B站订阅通知已启用"
                f"（{len(self._store.groups())} 个群 / "
                f"{len(self._store.all_entries())} 条订阅）"
            )

            # ── 动态推送（和开播通知共用同一份订阅关系）──
            self._dstore = DynamicStore(
                data_dir, log=lambda m, lv="info": logger.info(m)
            )
            self._dnotifier = DynamicNotifier(
                self._store,
                self._dstore,
                fetch_dynamics=self._fetch_dynamics_for_notify,
                send_message=self._send_subscription_message,
                check_interval=int(self._cfg("xl_dynamic_interval", 30) or 30),
                log=lambda m, lv="info": logger.info(m),
                render_card=self._render_dynamic_card,
                tmpl_av=str(self._cfg("xl_dyn_tmpl_av", "") or ""),
                tmpl_draw=str(self._cfg("xl_dyn_tmpl_draw", "") or ""),
                tmpl_forward=str(self._cfg("xl_dyn_tmpl_forward", "") or ""),
                tmpl_other=str(self._cfg("xl_dyn_tmpl_other", "") or ""),
                append_url=bool(self._cfg("xl_dyn_tmpl_append_url", False)),
                screenshot_enabled=bool(self._cfg("xl_dyn_screenshot", True)),
            )
            self._dnotifier.start()
            logger.info(
                f"[bili_live] 动态推送已启用（每 "
                f"{int(self._cfg('xl_dynamic_interval', 30) or 30)} 秒）"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] 订阅通知初始化失败: {e}", exc_info=True)

        # ── WebUI 管理接口 ──
        # 「监听转发」页面的数据来源。之前一直没注册 → 页面报「未找到该路由」。
        #
        # ⚠️ 注册要延迟：initialize() 跑的时机可能早于 AstrBot 的
        #    star_context 就绪，直接注册会静默失败（页面还是「未找到该路由」）。
        #    这里注册一次，再起个后台任务兜底重试几次。
        self._register_web_apis()
        try:
            asyncio.create_task(self._ensure_web_apis_registered())
        except Exception:  # noqa: BLE001
            pass

    async def _ensure_web_apis_registered(self) -> None:
        """确保 WebUI 接口注册成功（最多重试 5 次）。"""
        for i in range(5):
            await asyncio.sleep(2.0 * (i + 1))
            try:
                apis = []
                try:
                    apis = list(self.context.registered_web_apis or [])
                except Exception:  # noqa: BLE001
                    pass
                mine = [
                    a for a in apis
                    if "bililive_info/relay-" in str(a[0])
                    or "bililive_info/subs-" in str(a[0])
                    or "bililive_info/groups-list" in str(a[0])
                ]
                if len(mine) >= 11:
                    logger.info(f"[bili_live] WebUI 接口确认已注册（{len(mine)} 个）")
                    return
                self._register_web_apis()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] WebUI 接口重试 {i + 1} 失败: {e}")

    def _register_web_apis(self) -> None:
        """注册插件自定义页面用的 API。

        路径会被 AstrBot 统一挂到：
            /api/plug/astrbot_plugin_bililive_info/<这里的 path>
        页面里 fetch 的就是这个前缀。
        """
        P = "astrbot_plugin_bililive_info"

        async def relay_list():
            """监听转发列表（页面主数据）。"""
            try:
                if not self.relay:
                    return {
                        "success": True,
                        "groups": [],
                        "total": 0,
                        "prefix": True,
                        "giftMin": 0,
                        "message": "监听转发未启用",
                    }
                rules = self.relay.list_rules()
                # 按群聚合：{群openid: {...}}
                # ─────────────────────────────────────────────
                # 不能按完整的 group id 聚合！
                #
                # qq_official 的会话 id 形如：
                #     qqbot:GroupMessage:<机器人ID>_<群openid>
                # 同一个群在不同机器人账号下，group id 完全不同
                # （机器人ID 那段不一样），按它聚合会把同一个群
                # 拆成多个卡片（表现：界面上出现 3 个「汐汐魔仙堡」）。
                #
                # 所以先剥掉机器人ID，只按「群 openid」聚合，
                # 同一个 openid 下的多个机器人规则合并到一个卡片里。
                by_group: dict[str, dict] = {}
                for r in rules:
                    gid = str(r.get("group") or "")
                    if not gid:
                        continue
                    # 聚合键 = 群 openid（剥掉机器人 ID）
                    openid = self._group_openid(gid) or gid
                    g = by_group.setdefault(openid, {
                        "group": gid,          # 保留第一条的完整 id（删除等操作用）
                        "openid": openid,
                        "allGroups": [],       # 这个群涉及的所有完整 group id
                        "rooms": [],
                    })
                    if gid not in g["allGroups"]:
                        g["allGroups"].append(gid)
                    g["rooms"].append({
                        # 这条规则自己的完整 group id（含机器人ID），
                        # 删除/改开关/改价格都要用它精确定位，
                        # 不能用卡片级的 g["group"]（那只是第一条的）。
                        "group": gid,
                        "roomId": int(r.get("roomId") or 0),
                        "alias": str(r.get("alias") or ""),
                        "minPrice": float(r.get("minPrice") or 0),
                        "addedAt": int(r.get("addedAt") or 0),
                        # 5 类事件开关（缺字段用默认值）
                        "kinds": self.relay.rule_kinds(gid, int(r.get("roomId") or 0)),
                    })
                # 补主播名 / 是否在播
                try:
                    client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
                    rooms_meta = {int(x.get("roomId") or 0): x for x in await client.get_rooms()}
                except Exception:  # noqa: BLE001
                    rooms_meta = {}
                groups = []
                # 头像缓存（同一 URL 只下载一次，转发/订阅共用）
                face_cache: dict[str, str] = getattr(self, "_face_cache", None) or {}
                self._face_cache = face_cache

                for g in by_group.values():
                    for rm in g["rooms"]:
                        meta = rooms_meta.get(rm["roomId"]) or {}
                        anchor = meta.get("anchor") or {}
                        rm["uname"] = str(anchor.get("uname") or "")
                        rm["live"] = int(anchor.get("liveStatus") or 0) == 1
                        # 头像：和订阅页一样转 data URI（B 站 CDN 防盗链）
                        raw_face = str(anchor.get("face") or "")
                        if raw_face:
                            if raw_face in face_cache:
                                rm["face"] = face_cache[raw_face]
                            else:
                                try:
                                    data_uri = await self._fetch_image_data_uri(raw_face)
                                    face_cache[raw_face] = data_uri
                                    rm["face"] = data_uri
                                except Exception:  # noqa: BLE001
                                    rm["face"] = ""
                        else:
                            rm["face"] = ""
                    g["rooms"].sort(key=lambda x: x["roomId"])
                    # 群名（拿不到就空着，页面显示 openid）
                    # 聚合键本身就是群 openid，不用再算一遍
                    gid_openid = g.get("openid") or self._group_openid(g["group"])
                    g["groupOpenid"] = gid_openid
                    try:
                        g["groupName"] = await self._qq_group_name(gid_openid)
                    except Exception:  # noqa: BLE001
                        g["groupName"] = ""
                    groups.append(g)
                groups.sort(key=lambda x: (x.get("groupName") or "", x["group"]))
                return {
                    "success": True,
                    "groups": groups,
                    "total": len(rules),
                    "prefix": bool(getattr(self.relay, "show_prefix", True)),
                    "giftMin": float(getattr(self.relay, "gift_min_yuan", 0) or 0),
                }
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] relay-list 失败: {e}", exc_info=True)
                return {"success": False, "message": f"读取失败: {e}"}

        async def relay_remove():
            """删除一条转发规则。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)
                gid = str(payload.get("group") or "").strip()
                rid = int(payload.get("room") or 0)
                if not gid or not rid:
                    return {"success": False, "message": "缺少 group 或 room 参数"}
                if not self.relay:
                    return {"success": False, "message": "监听转发未启用"}
                ok = self.relay.remove_rule(gid, rid)
                return {"success": bool(ok), "message": "已删除" if ok else "规则不存在"}
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] relay-remove 失败: {e}", exc_info=True)
                return {"success": False, "message": f"删除失败: {e}"}

        async def relay_add():
            """手动添加一条监听转发规则（等价于群里发 /添加监听转发）。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)

                gid_full = str(payload.get("group") or "").strip()
                raw = str(payload.get("target") or "").strip()
                if not gid_full or not raw:
                    return {"success": False, "message": "缺少 group 或 target 参数"}
                if not self.relay:
                    return {"success": False, "message": "监听转发未启用"}

                # 解析主播（房间体系：只认房间号或主播名字，不认 UID）
                client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
                room_id, uname = await self._resolve_target(client, raw)
                if not room_id:
                    hint = "（注意：数字按房间号处理，不认 UID）" if raw.isdigit() else ""
                    return {
                        "success": False,
                        "message": f"找不到「{raw}」对应的直播间{hint}，只支持房间号或主播名字",
                    }
                gid = self._group_openid(gid_full)

                ok = self.relay.add_rule(gid_full, room_id, alias=uname)
                if not ok:
                    return {
                        "success": False,
                        "message": f"该群已在转发房间 {room_id}（{uname}）",
                    }

                # 顺手加进汐汐监听，否则没有事件来源
                try:
                    await client.add_room(room_id)
                except Exception:  # noqa: BLE001
                    pass

                logger.info(f"[bili_live] 转发规则已添加: {gid[:12]}… ← {uname}({room_id})")
                return {
                    "success": True,
                    "message": f"已添加转发：{uname or room_id}",
                    "roomId": room_id,
                    "uname": uname,
                }
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] relay-add 失败: {e}", exc_info=True)
                return {"success": False, "message": f"添加失败: {e}"}

        async def relay_set_kind():
            """改某条转发规则的某类事件开关。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)

                gid = str(payload.get("group") or "").strip()
                rid = int(payload.get("room") or 0)
                kind = str(payload.get("kind") or "").strip()
                enabled = bool(payload.get("enabled"))
                if not gid or not rid or not kind:
                    return {"success": False, "message": "缺少参数"}
                if not self.relay:
                    return {"success": False, "message": "监听转发未启用"}
                ok = self.relay.set_rule_kind(gid, rid, kind, enabled)
                return {
                    "success": bool(ok),
                    "message": "已保存" if ok else "规则不存在或类型非法",
                    "kinds": self.relay.rule_kinds(gid, rid),
                }
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] relay-set-kind 失败: {e}", exc_info=True)
                return {"success": False, "message": f"保存失败: {e}"}

        async def relay_set_price():
            """修改某条规则的礼物最低金额。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)
                gid = str(payload.get("group") or "").strip()
                rid = int(payload.get("room") or 0)
                price = float(payload.get("minPrice") or 0)
                if not gid or not rid:
                    return {"success": False, "message": "缺少 group 或 room 参数"}
                if not self.relay:
                    return {"success": False, "message": "监听转发未启用"}
                ok = self.relay.set_rule_min_price(gid, rid, price)
                return {"success": bool(ok), "message": "已保存" if ok else "规则不存在"}
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] relay-set-price 失败: {e}", exc_info=True)
                return {"success": False, "message": f"保存失败: {e}"}

        # ── B站订阅（开播/下播通知）管理 ──

        async def subs_list():
            """本群/全部群的B站订阅列表。"""
            try:
                if self._store is None:
                    return {"success": True, "groups": [], "total": 0, "message": "订阅功能未初始化"}

                # 拉一次房间状态，标出谁在播
                live_map: dict[str, int] = {}
                try:
                    client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
                    for r in (await client.get_rooms()) or []:
                        if not isinstance(r, dict):
                            continue
                        a = r.get("anchor") or {}
                        u = str(a.get("uid") or "")
                        if u:
                            live_map[u] = int(a.get("liveStatus") or 0)
                except Exception:  # noqa: BLE001
                    pass

                groups = []
                total = 0
                # 头像缓存（同一 UID 只下载一次）
                face_cache: dict[str, str] = getattr(self, "_face_cache", None) or {}
                self._face_cache = face_cache

                for origin, uids in ((self._store.data.get("groups") or {}).items()):
                    if not isinstance(uids, dict):
                        continue
                    rooms = []
                    for uid, info in uids.items():
                        if not isinstance(info, dict):
                            continue
                        raw_face = str(info.get("face") or "")
                        # ⚠️ B 站 CDN 防盗链：浏览器直连 403，插件接口又要鉴权，
                        #    而 <img> 标签没法带 Authorization 头。
                        #    → 后端把头像下载下来转成 data URI，直接内联进 JSON。
                        #    这样页面上是 <img src="data:image/...">，不发任何请求。
                        face_data = ""
                        if raw_face:
                            if raw_face in face_cache:
                                face_data = face_cache[raw_face]
                            else:
                                try:
                                    face_data = await self._fetch_image_data_uri(raw_face)
                                    face_cache[raw_face] = face_data
                                except Exception:  # noqa: BLE001
                                    face_data = ""
                        rooms.append({
                            "uid": str(uid),
                            "uname": str(info.get("uname") or ""),
                            "roomId": int(info.get("room_id") or 0),
                            "live": live_map.get(str(uid)) == 1,
                            "atAll": bool(info.get("at_all")),
                            # 通知开关（缺字段视为开启）
                            "notifyLive": bool(int(info.get("notify_live", 1) or 0)),
                            "notifyDynamic": bool(int(info.get("notify_dynamic", 1) or 0)),
                            "addedBy": str(info.get("added_by") or ""),
                            "addedAt": int(info.get("added_at") or 0),
                            "lastLive": int(info.get("last_live") or 0),
                            # 头像：data URI（可直接给 img.src），拿不到就空
                            "face": face_data,
                        })
                    rooms.sort(key=lambda x: x["roomId"])
                    total += len(rooms)
                    gid = self._group_openid(origin)
                    # 查群名（QQ 官方 API 能拿到 group_name，拿不到就空着）
                    gname = await self._qq_group_name(gid)
                    groups.append({
                        "group": gid,
                        "groupName": gname,
                        "origin": str(origin),
                        "rooms": rooms,
                    })
                groups.sort(key=lambda x: x["group"])
                return {"success": True, "groups": groups, "total": total}
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] subs-list 失败: {e}", exc_info=True)
                return {"success": False, "message": f"读取失败: {e}"}

        async def subs_remove():
            """删除一条B站订阅。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)

                origin = str(payload.get("origin") or "").strip()
                uid = str(payload.get("uid") or "").strip()
                if not origin or not uid:
                    return {"success": False, "message": "缺少 origin 或 uid 参数"}
                if self._store is None:
                    return {"success": False, "message": "订阅功能未初始化"}
                ok = self._store.remove(origin, uid)
                return {"success": bool(ok), "message": "已删除" if ok else "订阅不存在"}
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] subs-remove 失败: {e}", exc_info=True)
                return {"success": False, "message": f"删除失败: {e}"}

        async def subs_add():
            """手动添加一条订阅（给页面用，等价于群里发 /B站订阅）。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)

                origin = str(payload.get("origin") or "").strip()
                raw = str(payload.get("target") or "").strip()
                at_all = bool(payload.get("atAll"))
                if not origin or not raw:
                    return {"success": False, "message": "缺少 origin 或 target 参数"}
                if self._store is None:
                    return {"success": False, "message": "订阅功能未初始化"}

                # 解析主播（订阅体系：只认 UID 或主播名字，不认房间号）
                client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
                uid, info, err = await self._resolve_by_uid_or_name(client, raw)
                if not uid:
                    return {"success": False, "message": err or f"找不到「{raw}」对应的主播"}

                room_id = int(info.get("room_id") or 0)
                uname = str(info.get("uname") or "")
                live_now = int(info.get("live_status") or 0)
                try:
                    await client.add_room(room_id)
                except Exception:  # noqa: BLE001
                    pass
                self._store.add(
                    origin, uid, uname, room_id,
                    added_by="WebUI", at_all=at_all, last_live=live_now,
                    face=str(info.get("face") or ""),
                )
                return {
                    "success": True,
                    "message": f"已订阅 {uname or uid}",
                    "uid": uid, "uname": uname, "roomId": room_id,
                }
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] subs-add 失败: {e}", exc_info=True)
                return {"success": False, "message": f"添加失败: {e}"}

        async def subs_set_notify():
            """改某条订阅的「直播通知」/「动态通知」开关。"""
            try:
                from quart import request

                payload = {}
                try:
                    if request.is_json:
                        payload = await request.get_json(silent=True) or {}
                except Exception:  # noqa: BLE001
                    payload = {}
                payload.update(request.args)

                origin = str(payload.get("origin") or "").strip()
                uid = str(payload.get("uid") or "").strip()
                if not origin or not uid:
                    return {"success": False, "message": "缺少 origin 或 uid"}
                if self._store is None:
                    return {"success": False, "message": "订阅功能未初始化"}

                live = payload.get("live")
                dyn = payload.get("dynamic")
                ok = self._store.set_notify(
                    origin, uid,
                    live=None if live is None else int(bool(live)),
                    dynamic=None if dyn is None else int(bool(dyn)),
                )
                if not ok:
                    return {"success": False, "message": "订阅不存在"}
                return {
                    "success": True,
                    "message": "已保存",
                    "notifyLive": self._store.notify_live(origin, uid),
                    "notifyDynamic": self._store.notify_dynamic(origin, uid),
                }
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] subs-set-notify 失败: {e}", exc_info=True)
                return {"success": False, "message": f"保存失败: {e}"}

        async def groups_list():
            """机器人见过的所有 QQ 群（给订阅页下拉框用）。"""
            try:
                groups = await self._list_qq_groups()
                # 补充：哪些群已经有订阅了
                subscribed: set[str] = set()
                try:
                    if self._store:
                        for origin in (self._store.data.get("groups") or {}):
                            subscribed.add(self._group_openid(origin))
                except Exception:  # noqa: BLE001
                    pass
                for g in groups:
                    g["subscribed"] = g["openid"] in subscribed
                return {"success": True, "groups": groups, "total": len(groups)}
            except Exception as e:  # noqa: BLE001
                logger.error(f"[bili_live] groups-list 失败: {e}", exc_info=True)
                return {"success": False, "message": f"读取失败: {e}"}

        async def img_proxy():
            """代理 B 站头像/图片。

            ⚠️ 为什么要代理：
               B 站 CDN（i0/i1.hdslb.com）有防盗链，
               浏览器直接从页面 <img src> 请求时不带 Referer，
               会被拒（403）。由后端带上 Referer 取一次再转回来就没事。

            用法：/img-proxy?u=<urlencoded B站图片地址>
            """
            try:
                from quart import Response, request

                raw = str(request.args.get("u") or "").strip()
                if not raw:
                    return Response(b"", status=400)
                # 只允许 B 站域名，防 SSRF
                if not re.match(
                    r"^https?://(i0|i1|i2)\.hdslb\.com/", raw
                ):
                    return Response(b"", status=403)

                import aiohttp

                tmo = aiohttp.ClientTimeout(total=15)
                async with aiohttp.ClientSession(timeout=tmo) as sess:
                    async with sess.get(
                        raw,
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
                            ),
                            "Referer": "https://live.bilibili.com/",
                        },
                    ) as resp:
                        if resp.status != 200:
                            return Response(b"", status=resp.status)
                        data = await resp.read()
                        ctype = resp.headers.get("Content-Type") or "image/jpeg"

                return Response(
                    data,
                    status=200,
                    headers={
                        "Content-Type": ctype,
                        "Cache-Control": "public, max-age=86400",
                    },
                )
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] 图片代理失败: {e}")
                try:
                    from quart import Response

                    return Response(b"", status=500)
                except Exception:  # noqa: BLE001
                    return {"success": False}

        try:
            self.context.register_web_api(
                f"/{P}/relay-list", relay_list, ["GET"], "监听转发列表"
            )
            self.context.register_web_api(
                f"/{P}/relay-add", relay_add, ["POST"], "添加监听转发"
            )
            self.context.register_web_api(
                f"/{P}/relay-remove", relay_remove, ["POST"], "删除转发规则"
            )
            self.context.register_web_api(
                f"/{P}/relay-set-price", relay_set_price, ["POST"], "修改礼物门槛"
            )
            self.context.register_web_api(
                f"/{P}/relay-set-kind", relay_set_kind, ["POST"], "开关转发事件类型"
            )
            self.context.register_web_api(
                f"/{P}/subs-list", subs_list, ["GET"], "B站订阅列表"
            )
            self.context.register_web_api(
                f"/{P}/subs-remove", subs_remove, ["POST"], "删除B站订阅"
            )
            self.context.register_web_api(
                f"/{P}/subs-add", subs_add, ["POST"], "添加B站订阅"
            )
            self.context.register_web_api(
                f"/{P}/subs-set-notify", subs_set_notify, ["POST"], "开关某条订阅的通知"
            )
            self.context.register_web_api(
                f"/{P}/groups-list", groups_list, ["GET"], "机器人所在的 QQ 群列表"
            )
            self.context.register_web_api(
                f"/{P}/img-proxy", img_proxy, ["GET"], "B站图片代理"
            )
            logger.info("[bili_live] WebUI 接口已注册（转发 + 订阅 + 群列表 + 图片代理）")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] WebUI 接口注册失败: {e}", exc_info=True)

    async def _fetch_image_data_uri(self, url: str) -> str:
        """下载图片并转成 data URI（可直接塞进 <img src>）。

        为什么需要：B 站 CDN 有防盗链，浏览器直连会 403；
        而 AstrBot 的插件接口又都要鉴权，<img> 标签带不了 Authorization 头。
        所以在后端取一次、转 base64 内联，页面就不用再发请求了。

        体积控制：
          头像框只有 34px，没必要传原图。B 站图片支持
          「@<宽>w_<高>h_1c.webp」缩略参数，能把 1.2MB 的装扮图
          压到 3KB。优先取缩略图，失败再取原图。
        """
        raw = str(url or "").strip()
        if not raw.startswith(("http://", "https://")):
            return ""

        # 已经是缩略图 / data URI 就不动
        import aiohttp

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": "https://live.bilibili.com/",
        }
        # 候选：先缩略图（webp → avif），最后原图
        cands = []
        if "@" not in raw:
            cands.append(raw + "@96w_96h_1c.webp")
            cands.append(raw + "@96w_96h_1c.avif")
        cands.append(raw)

        tmo = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=tmo) as sess:
            for u in cands:
                try:
                    async with sess.get(u, headers=headers) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.read()
                        ctype = (resp.headers.get("Content-Type") or "image/jpeg")
                        ctype = ctype.split(";")[0].strip() or "image/jpeg"
                    # 大于 400KB 的不要（会把 JSON 撑爆），换下一个候选
                    if not data or len(data) > 400 * 1024:
                        continue
                    b64 = base64.b64encode(data).decode("ascii")
                    return f"data:{ctype};base64,{b64}"
                except Exception:  # noqa: BLE001
                    continue
        return ""

    async def _qq_group_name(self, group_openid: str) -> str:
        """用 QQ 官方 API 查群名字。

        端点：GET /v2/groups/{group_openid}/info
        返回字段里 **只有 group_name / group_member_num**，
        **没有群头像** —— 这是 QQ 官方机器人的接口限制，拿不到群头像。

        Args:
            group_openid: 32 位群 openid（不是完整 origin）

        Returns:
            群名字；查不到返回空串（页面会退化成显示 openid）
        """
        gid = str(group_openid or "").strip()
        if not gid:
            return ""

        # 简单进程内缓存，避免每次刷新列表都请求
        cache = getattr(self, "_group_name_cache", None)
        if cache is None:
            cache = {}
            self._group_name_cache = cache
        now = time.time()
        hit = cache.get(gid)
        if hit and now - hit[0] < 3600:
            return hit[1]

        try:
            platform = self.context.get_platform_inst(
                _find_qq_platform_id(self.context)
            )
            bot = getattr(platform, "client", None)
            api = getattr(bot, "api", None)
            if api is None:
                return ""

            from botpy.http import Route

            route = Route(
                "GET", "/v2/groups/{group_openid}/info", group_openid=gid
            )
            resp = await asyncio.wait_for(
                api._http.request(route), timeout=5.0
            )
            name = ""
            if isinstance(resp, dict):
                name = str(resp.get("group_name") or "").strip()
            # 空结果也缓存（1 小时内不重复请求），避免页面卡
            cache[gid] = (now, name)
            if name:
                logger.info(f"[bili_live] 群名 {gid[:12]}… = {name}")
            return name
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[bili_live] 查群名失败 {gid[:12]}…: {e}")
            cache[gid] = (now, "")
            return ""

    async def _list_qq_groups(self, limit: int = 100) -> list:
        """列出机器人见过的所有 QQ 群（带群名）。

        ⚠️ QQ 官方 API 没有「列出机器人所在群」的接口，
           只能从 AstrBot 自己的数据库里翻历史记录：

           data_v4.db 的 umo_aliases 表：
             umo        完整会话 id：qqbot:GroupMessage:<机器人ID>_<群openid>
             auto_name  群名（AstrBot 收到消息时自动补的）
             user_alias 用户自定义别名（优先用这个）

           同一个群在不同机器人下会有多条记录，
           按「群 openid」（下划线后半段）去重。

        Returns:
            [{"openid": "A13C...", "origin": "qqbot:GroupMessage:...", "name": "测试"}, ...]
        """
        out = []
        seen = set()
        try:
            import sqlite3

            from astrbot.core.config.default import DB_PATH

            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute(
                "SELECT umo, auto_name, user_alias FROM umo_aliases "
                "WHERE umo LIKE '%GroupMessage%' ORDER BY id DESC LIMIT 500"
            )
            rows = cur.fetchall()
            conn.close()

            for row in rows:
                umo = str(row["umo"] or "")
                if not umo:
                    continue
                openid = self._group_openid(umo)
                if not openid or openid in seen:
                    continue
                name = str(row["user_alias"] or "").strip() or str(
                    row["auto_name"] or ""
                ).strip()
                seen.add(openid)
                out.append({
                    "openid": openid,
                    "origin": umo,          # 完整 origin，直接拿来用
                    "name": name,           # 群名（可能为空）
                })
                if len(out) >= limit:
                    break
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[bili_live] 读群列表失败: {e}")

        out.sort(key=lambda x: (x["name"] or "zzz", x["openid"]))
        return out

    async def _relay_send(self, group_id: str, text: str = "") -> bool:
        """把转发文字发到指定群。

        ⚠️ 为什么不能直接用 context.send_message：
           AstrBot 的 send_message 文档明确写了
           「qq_official(QQ 官方 API 平台) 不支持此方法」，
           而本插件用的正是 qq_official。

        所以走「直连发送」：找到 qq_official 平台适配器，
        直接调它的 client.api.post_group_message(group_openid=..., ...)。

        group_id 可能是：
           · 纯 group_openid：A13C979D1EE90713E3F294C903761CED
           · unified_msg_origin：qqbot:GroupMessage:84CE..._A13C...
           · 会话 id：84CE..._A13C...
        统一由 _group_openid() 转成纯 openid。
        """
        if not group_id or not text:
            return False

        gid = self._group_openid(group_id)
        if not gid:
            logger.warning(f"[bili_live] 无法解析 group_openid: {group_id}")
            return False

        try:
            platform = self.context.get_platform_inst(
                _find_qq_platform_id(self.context)
            )
        except Exception:  # noqa: BLE001
            platform = None

        if platform is None:
            # 兜底：实在找不到平台适配器，试试通用 send_message
            try:
                await self.context.send_message(group_id, [Plain(text)])
                return True
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bili_live] 转发到 {group_id} 失败（无平台适配器）: {e}")
                return False

        try:
            api = getattr(getattr(platform, "client", None), "api", None)
            if api is None:
                logger.warning("[bili_live] qq_official 适配器没有 client.api")
                return False
            await api.post_group_message(
                group_openid=gid,
                msg_type=0,
                content=text,
            )
            logger.info(f"[bili_live] 直连发送成功 group={gid[:20]}…")
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[bili_live] 直连发送失败 group={gid[:20]}…: {e}")
            return False

    async def terminate(self) -> None:
        """插件卸载/重载时停掉所有后台任务。"""
        try:
            if self.relay:
                await self.relay.stop()
                logger.info("[bili_live] 监听转发已停止")
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._dnotifier:
                await self._dnotifier.stop()
            if self._notifier:
                await self._notifier.stop()
                logger.info("[bili_live] 订阅通知轮询已停止")
        except Exception:  # noqa: BLE001
            pass

    # ───────── 订阅通知的后端支撑 ─────────

    async def _render_dynamic_card(self, *, uname: str, item: dict):
        """把一条动态渲染成图片 —— 直接截 B 站官方页面。

        为什么用网页截图而不是手绘 HTML：
          B 站动态排版复杂（表情、图文混排、多图九宫格、话题标签…），
          手写 HTML 很难 100% 还原；而直接打开官方动态页、
          截取 .bili-opus-view 那个「框」，效果和 B 站 App 完全一致，
          而且 B 站改版时也不用跟着改代码。

        失败返回 None，调用方会退回视频封面或纯文字。
        """
        try:
            from .dynamic_shot import load_auth_cookies, screenshot_dynamic
        except ImportError:  # type: ignore
            from dynamic_shot import load_auth_cookies, screenshot_dynamic  # type: ignore

        # 开关：关掉就直接返回 None（只发文字）
        if not bool(self._cfg("xl_dyn_screenshot", True)):
            return None

        dyn_id = str(item.get("id") or "").strip()
        if not dyn_id:
            return None

        # B 站 cookie（能读到就读，读不到也能截图，只是成功率低一些）
        # 路径优先取配置项 xl_bili_auth_file，未配置时只用 AstrBot 数据目录下的默认位置。
        # 不写死任何作者环境的绝对路径。
        cookies = {}
        try:
            cand = []
            cfg_path = str(self._cfg("xl_bili_auth_file", "") or "").strip()
            if cfg_path:
                cand.append(cfg_path)
            # AstrBot 插件数据目录下的通用位置
            cand.append("/AstrBot/data/bilibili-auth.json")
            for fp in cand:
                cookies = load_auth_cookies(fp)
                if cookies:
                    break
        except Exception:  # noqa: BLE001
            cookies = {}

        # 底栏文字：渲染时刻 · 插件名 · 数据来源
        # 注意时间取的是「渲染这一刻」，不是动态的发布时间
        # （发布时间截图里 B 站自己会显示，底栏标渲染时刻便于判断新旧）
        footer = ""
        try:
            import datetime as _dt

            now_txt = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            footer = (
                f"{now_txt} · AstrBot x astrbot_plugin_bililive_info"
                f" · 数据来源：汐汐工具箱"
            )
        except Exception:  # noqa: BLE001
            footer = "数据来源：汐汐工具箱"

        try:
            png = await screenshot_dynamic(
                dyn_id, cookies=cookies, footer_text=footer,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[bili_live] 动态截图失败 {dyn_id}: {e}")
            return None

        return png

    async def _fetch_dynamics_for_notify(self, uid: int, limit: int = 5) -> list[dict]:
        """给 DynamicNotifier 用：拉某个 UP 主的最新动态。

        走汐汐工具箱的 /bililive/api/dynamics：
        B 站动态接口有风控（-352），必须带登录 Cookie，
        而登录态在汐汐那边，插件拿不到。
        """
        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
        try:
            return await client.get_dynamics(int(uid), int(limit))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[bili_live] 拉动态失败 {uid}: {e}")
            return []

    async def _fetch_rooms_for_notify(self) -> list[dict]:
        """给 LiveNotifier 用：拉房间列表 + 直播间封面/分区/开播时间。

        ⚠️ 汐汐的 /rooms 只有 uid/uname/face/title/liveStatus，
           **没有** 直播间封面、直播分区、开播时间。
           这些是通知模板必需的，所以要额外查 B 站 get_info 补上：

              cover      直播间封面      user_cover（不是 face 头像！）
              area       直播分区        parent_area_name · area_name
              liveStart  开播时间戳      live_time
        """
        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
        try:
            rooms = await client.get_rooms()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[bili_live] 拉房间列表失败: {e}")
            return []
        if not isinstance(rooms, list) or not rooms:
            return rooms if isinstance(rooms, list) else []

        # 只给「已订阅」的房间补详情，省请求
        want: set[int] = set()
        try:
            if self._store:
                for _o, info in self._store.all_entries():
                    rid = int(info.get("room_id") or 0)
                    if rid:
                        want.add(rid)
        except Exception:  # noqa: BLE001
            pass

        async def enrich(room: dict) -> None:
            rid = int(room.get("roomId") or 0)
            if not rid or (want and rid not in want):
                return
            anchor = room.setdefault("anchor", {})
            try:
                d = await client.get_room_info(rid)
            except Exception:  # noqa: BLE001
                return
            if not d:
                return
            # 直播间封面（用户设置的那张，不是主播头像）
            cover = str(d.get("user_cover") or d.get("cover_from_user") or "")
            if cover:
                anchor["cover"] = cover
            # 直播分区
            parent = str(d.get("parent_area_name") or "").strip()
            area = str(d.get("area_name") or "").strip()
            anchor["parentArea"] = parent
            anchor["area"] = area
            # 开播时间（B 站返回 "2026-11-28 15:00:13"）
            lt = str(d.get("live_time") or "").strip()
            if lt and lt != "0000-00-00 00:00:00":
                try:
                    import datetime as _dt

                    anchor["liveStart"] = int(
                        _dt.datetime.strptime(lt, "%Y-%m-%d %H:%M:%S").timestamp() * 1000
                    )
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(*[enrich(r) for r in rooms if isinstance(r, dict)])
        return rooms

    async def _send_subscription_message(
        self, origin: str, text: str, cover, at_all: bool
    ) -> None:
        """给 LiveNotifier 用：把开播/下播通知发到群里。

        ⚠️ 必须是**图文同一条消息**：
           之前拆成「先发文字、再发图片」两条，用户看到的是两个气泡，
           而需求是「一张封面图 + 下面一段文字」合成一条。

           QQ 官方 API 的做法：
             ① post_group_file(file_type=1, url=封面) → 拿到 file_info
             ② post_group_message(msg_type=7, media={file_info}, content=文字)
           msg_type=7 就是「富媒体 + 文案」的混合消息。

        配置项 xl_notify_cover（是否推送封面图）：
           True  → 封面图 + 文案一起发（msg_type=7）
           False → 只发文字（msg_type=0），连上传都跳过，省一次请求

        拿不到封面 / 上传失败时，退回纯文字，保证通知不丢。
        """
        if not text:
            return
        body = text
        if at_all:
            body = "@全体成员 " + text

        gid = self._group_openid(origin)
        if not gid:
            logger.warning(f"[bili_live] 无法解析 group_openid: {origin}")
            raise RuntimeError("群 id 无效")

        # 封面图开关（每次实时读配置，改完不用重启）
        # 注意：bytes（动态卡片图）不受这个开关影响 —— 它是推送的主体
        push_cover = bool(self._cfg("xl_notify_cover", True))
        if not push_cover and isinstance(cover, str):
            cover = ""

        try:
            platform = self.context.get_platform_inst(
                _find_qq_platform_id(self.context)
            )
            api = getattr(getattr(platform, "client", None), "api", None)
        except Exception:  # noqa: BLE001
            api = None

        if api is None:
            # 没有平台适配器 → 退回通用通道
            await self.context.send_message(origin, [Plain(body)])
            return

        # ── ① 有封面就先上传，争取图文合并 ──
        # cover 可以是：
        #   str   → 网络图片 URL（开播/下播通知）
        #   bytes → 本地 PNG（动态卡片图）
        #
        # ⚠️ botpy 的 post_group_file(url=...) 只认真实 http URL，
        #    塞 data URI 会报「上传URL错误」。
        #    本地图必须走 file_data(base64)，也就是 QQ 官方 API 的
        #    /v2/groups/{openid}/files + {"file_data": "..."}，
        #    AstrBot 内部传本地图就是这么做的。
        file_info = ""
        has_cover = bool(cover) and (
            isinstance(cover, (bytes, bytearray)) or str(cover).startswith("http")
        )
        if has_cover:
            try:
                import base64 as _b64

                if isinstance(cover, (bytes, bytearray)):
                    # 本地图片：base64 走 file_data
                    _b64data = _b64.b64encode(bytes(cover)).decode("ascii")
                    from botpy.http import Route

                    _route = Route(
                        "POST",
                        "/v2/groups/{group_openid}/files",
                        group_openid=gid,
                    )
                    media = await api._http.request(
                        _route,
                        json={
                            "file_data": _b64data,
                            "file_type": 1,
                            "srv_send_msg": False,
                            "group_openid": gid,
                        },
                    )
                else:
                    media = await api.post_group_file(
                        group_openid=gid,
                        file_type=1,      # 1 = 图片
                        url=str(cover),
                    )
                if isinstance(media, dict):
                    file_info = str(media.get("file_info") or "")
                else:
                    file_info = str(getattr(media, "file_info", "") or "")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bili_live] 封面上传失败，改发纯文字: {e}")

        # ── ② 发消息（图文一条）──
        try:
            if file_info:
                await api.post_group_message(
                    group_openid=gid,
                    msg_type=7,
                    content=body,
                    media={"file_info": file_info},
                )
                logger.info(f"[bili_live] 图文通知已发送 group={gid[:16]}…")
            else:
                await api.post_group_message(
                    group_openid=gid,
                    msg_type=0,
                    content=body,
                )
                logger.info(f"[bili_live] 文字通知已发送 group={gid[:16]}…")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[bili_live] 通知发送失败 group={gid[:16]}…: {e}")
            raise

    # ───────── 命令 ─────────

    @filter.command("查直播")
    async def cmd_live(self, event: AstrMessageEvent):
        """查询 B 站直播间数据看板。

        用法：
            /查直播 6154037              房间号
            /查直播 Asaki大人            主播名字（自动搜索）
            /查直播 --name Asaki大人     强制按名字搜索

        ⚠️ 不接受 UID（2026-11-30 统一）
            房间号和 UID 都是纯数字，混用会查错人。
            查 UID 请用 /B站订阅 体系。
        """
        raw = (event.message_str or "").strip()
        # 去掉首行的命令前缀，取剩余参数（支持名字带空格）
        body = raw
        if raw.startswith("/"):
            body = raw.split(None, 1)[1] if " " in raw else ""
        elif " " in raw:
            body = raw.split(None, 1)[1]
        else:
            body = ""

        body = body.strip()
        if not body:
            yield event.plain_result(
                "用法：\n"
                "  /查直播 <房间号>        例：/查直播 6154037\n"
                "  /查直播 <主播名字>      例：/查直播 Asaki大人\n"
                "  /查直播 --name <名字>   强制按名字搜索\n\n"
                "说明：只支持房间号和主播名字，不支持 UID\n"
                "  （UID 与房间号都是数字，混用会查错人）"
            )
            return

        # 解析 --name / --uid 前缀
        force_name = False
        force_uid = False
        for tag in ("--name", "-name", "--用户名", "-用户名"):
            if body.lower().startswith(tag.lower()):
                force_name = True
                body = body[len(tag):].strip()
                break
        if not force_name:
            for tag in ("--uid", "-uid", "--id", "-id"):
                if body.lower().startswith(tag.lower()):
                    force_uid = True
                    body = body[len(tag):].strip()
                    break

        if not body:
            yield event.plain_result("参数为空，请提供房间号 / 主播名字 / UID")
            return

        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
        rooms = await client.get_rooms()
        tracked_rooms = {
            int(r.get("roomId") or 0) for r in rooms if isinstance(r, dict)
        }
        tracked_uids: dict[int, int] = {}
        tracked_names: dict[str, int] = {}
        for r in rooms:
            if not isinstance(r, dict):
                continue
            a = r.get("anchor") or {}
            try:
                u = int(a.get("uid") or 0)
                rid = int(r.get("roomId") or 0)
                if u and rid:
                    tracked_uids[u] = rid
                nm = str(a.get("uname") or "").strip().lower()
                if nm and rid:
                    tracked_names[nm] = rid
            except (TypeError, ValueError):
                continue

        room_id = 0
        display = ""

        # ── 情况 1：纯数字 → 只当房间号 ──
        # 房间类指令严格只认「房间号」和「主播名字」，不认 UID。
        # （UID 与房间号都是纯数字，混用会查错人；查 UID 请用 /B站订阅 体系）
        if body.isdigit():
            n = int(body)
            if force_name:
                yield event.plain_result("--name 后面需要跟主播名字，不是数字")
                return
            if force_uid:
                yield event.plain_result(
                    "⚠️ /查直播 不再支持 --uid 参数。\n\n"
                    "本指令只认「房间号」和「主播名字」：\n"
                    "  /查直播 6154037       房间号\n"
                    "  /查直播 Asaki大人     主播名字\n\n"
                    "需要按 UID 查询请用：/B站订阅 <UID>"
                )
                return
            room_id = n
            display = f"房间 {n}"

        # ── 情况 2：名字 ──
        else:
            name = body
            # 不做「正在按名字查找」提示 —— 用户不需要知道中间步骤，
            # 只保留最后「正在拉取 xxx 的数据…」，避免连续两条消息刷屏。

            # 2.1 本地已跟踪房间精确/模糊匹配
            rid, uname = await client.find_local_by_name(name)
            if rid:
                room_id = rid
                display = uname or name
            else:
                # 2.2 B 站搜索
                rid2, uname2, uid2 = await client.search_anchor_by_name(name)
                if rid2:
                    room_id = rid2
                    display = uname2 or name
                else:
                    yield event.plain_result(
                        f"❌ 没找到主播「{name}」。\n\n"
                        "可能原因：\n"
                        "· 名字拼写不对（注意繁简、大小写）\n"
                        "· B站搜索被限流（稍后重试）\n\n"
                        "建议改用房间号：/查直播 6154037"
                    )
                    return

        if not room_id:
            yield event.plain_result(
                f"❌ 没能定位到「{body}」对应的直播间。\n"
                "请确认名字/房间号/UID 是否正确。"
            )
            return

        # ── 在发提示前先解析出主播名，提示语里带上 ──
        anchor_name = await self._peek_anchor_name(client, room_id, rooms)
        if anchor_name:
            tip_text = f"正在拉取 {anchor_name}「房间号 {room_id}」的数据…"
        else:
            tip_text = f"正在拉取「房间号 {room_id}」的数据…"
        yield event.plain_result(tip_text)

        snap = await client.snapshot(room_id)
        if snap is None:
            """
            房间没被汐汐监听 → 不出图，只回文字提示。
            ─────────────────────────────────────────────
            原因：没监听就没有弹幕/礼物/SC/舰长数据，
            画出来的图全是 0，反而误导人（实测全是空柱子）。
            """
            logger.info(f"[bili_live] 房间 {room_id} 未监听，只回文字提示")
            name = await self._peek_anchor_name(client, room_id, rooms)
            who = f"「{name}」" if name else ""
            yield event.plain_result(
                f"ℹ️ 房间 {room_id} {who}尚未被汐汐监听，无法提供统计数据。\n\n"
                f"如需弹幕 / 礼物 / SC / 舰长 等实时统计，请先发：\n"
                f"/添加监听 {room_id}\n\n"
                "订阅后汐汐会自动连接该直播间，之后就能查了。"
            )
            return

        # 拉头像
        avatar = None
        if self.show_avatar and snap.face:
            try:
                avatar = await self._fetch_bytes(snap.face)
            except Exception:  # noqa: BLE001
                avatar = None

        try:
            png = render_live_board(snap, avatar_data=avatar)
            yield event.chain_result(
                [Image.fromBase64(base64.b64encode(png).decode("ascii"))]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 渲染失败: {exc}", exc_info=True)
            yield event.plain_result(
                f"【直播数据】{snap.uname}（房间 {snap.room_id}）\n"
                f"状态：{snap.state or ('直播中' if snap.is_live_now else '未开播')}　人气：{snap.online}\n"
                f"弹幕 {snap.danmaku}　进场 {snap.enter}　礼物 {snap.gift}\n"
                f"SC {snap.sc}（¥{snap.sc_total_yuan:.0f}）　舰长 {snap.guards_count}\n"
                f"观众 {snap.users}"
            )

    # ⚠️ AstrBot 的指令匹配是 startswith 精确比对，区分大小写，
    # 且「/B站帮助」这种连写不会匹配「B站」，必须把每种写法都列成别名。
    @filter.command(
        "B站",
        alias={
            # 中文连写（B 大写）
            "B站帮助", "B站功能", "B站菜单", "B站指令", "B站说明",
            # 中文连写（b 小写）
            "b站", "b站帮助", "b站功能", "b站菜单", "b站指令", "b站说明",
            # 英文
            "bilihelp", "bilibilihelp",
        },
    )
    async def cmd_bili_help(self, event: AstrMessageEvent):
        """查看本插件的全部指令和功能。

        支持的写法（大小写不限）：
            /B站  /b站
            /B站帮助  /B站功能  /B站菜单  /B站指令  /B站说明
            /b站帮助  /b站功能  /b站菜单  /b站指令  /b站说明
            /bilihelp  /bili  /bilibilihelp

        另外 /B站 后面跟任意参数（如「/B站 帮助」）也会显示帮助。
        """
        text = (
            "📺 哔哩哔哩查直播 · 指令说明\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "\n"
            "⚠️ 参数规则：UID 和房间号分开用\n"
            "   房间类（数字=房间号）：查直播 / 添加监听 / 查盲盒\n"
            "                         查直播记录 / 添加监听转发 / 撤销监听转发\n"
            "   订阅类（数字=UID）：   B站订阅 / 取消订阅\n"
            "   两类都支持填主播名字。填错会提示正确用法。\n"
            "\n"
            "【一、数据查询】\n"
            "  /查直播 <房间号|名字>      直播间实时看板（图片）\n"
            "    --name <名字>            强制按名字搜索\n"
            "  /查盲盒 <房间号|名字>      盲盒盈亏统计（图片）\n"
            "    --days N                 查询天数（默认7，最大30）\n"
            "    --top N                  列出用户数（默认5，最大20）\n"
            "    --user <UID>             只看某个观众\n"
            "  /查直播记录 [房间号|名字]  直播场次记录（图片）\n"
            "    只查汐汐已添加的主播\n"
            "  /监听列表                  汐汐正在监听的主播（图片）\n"
            "  /查成分 <UID>              观众成分分析（占位）\n"
            "\n"
            "【二、监听管理】\n"
            "  /添加监听 <房间号|名字>    让汐汐开始采集该直播间数据\n"
            "    仅采集不推送。采集后才能用上面的查询命令。\n"
            "\n"
            "【三、事件转发】\n"
            "  /添加监听转发 <房间号|名字> 直播间事件转发到本群\n"
            "    支持：弹幕 / 礼物 / SC / 盲盒 / 上舰\n"
            "  /撤销监听转发 <房间号|名字> 停止转发到本群\n"
            "\n"
            "【四、B站订阅】\n"
            "  /B站订阅 <UID|名字>        订阅开播/下播/动态推送\n"
            "    加 at_all                 开播时 @全体成员\n"
            "  /取消订阅 <UID|名字>       取消订阅\n"
            "  /订阅列表                  查看本群订阅（图片）\n"
            "\n"
            "【五、其他】\n"
            "  /bili_login                 扫码登录 B站（下载高清用）\n"
            "  /bili_check                 检查登录状态\n"
            "  /B站                        查看本帮助\n"
            "\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 /添加监听 = 采集数据（不推送）\n"
            "   /B站订阅  = 开播/动态时推送通知\n"
            "\n"
            "📦 数据由汐汐工具箱提供，需先部署工具箱。\n"
            "🔗 https://github.com/GuiXiJiangSuki/xixi-toolbox-release"
        )
        # ── 图片模式：发排好版的菜单卡片 ──
        # 配置项 xl_help_mode = image 时启用；
        # 图片放插件数据目录，文件名由 xl_help_image 指定（默认 help-menu.png）。
        # 读不到图片 / 配置成 text 时，一律退回上面的文字版。
        mode = str(self._cfg("xl_help_mode", "text") or "text").strip().lower()
        if mode == "image":
            img_name = str(self._cfg("xl_help_image", "help-menu.png") or "").strip()
            if img_name:
                try:
                    import os

                    fname = os.path.basename(img_name)   # 防目录穿越
                    # ⚠️ 属性名是 self._data_dir（initialize 里赋值），
                    #    写成 self.data_dir 会 AttributeError，静默退回文字。
                    data_dir = getattr(self, "_data_dir", "") or os.path.dirname(__file__)
                    img_path = os.path.join(data_dir, fname)
                    if os.path.isfile(img_path):
                        with open(img_path, "rb") as f:
                            raw = f.read()
                        if raw:
                            yield event.chain_result(
                                [Image.fromBase64(base64.b64encode(raw).decode("ascii"))]
                            )
                            return
                    logger.warning(
                        f"[bili_live] 帮助图片不存在，退回文字: {img_path}"
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[bili_live] 帮助图片读取失败，退回文字: {exc}")

        yield event.plain_result(text)

    @filter.command("监听列表")
    async def cmd_sub_list(self, event: AstrMessageEvent):
        """查看已被汐汐监听的主播列表，渲染成图片。

        用法：
            /监听列表

        注意：这是「汐汐在监听谁」，不是「本群订阅了哪些开播通知」。
        查本群订阅用 /订阅列表。
        """
        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
        try:
            rooms = await client.get_rooms()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 查监听列表失败: {exc}")
            yield event.plain_result("⚠️ 查询失败，请确认汐汐工具箱正在运行。")
            return

        if not rooms:
            yield event.plain_result(
                "📋 当前还没有订阅任何主播。\n\n"
                "发送以下命令可以添加：\n"
                "  /添加监听 <房间号>\n"
                "  /添加监听 <主播名字>\n"
                "  /添加监听 <主播UID>"
            )
            return

        # 整理数据（get_rooms 兼容新旧结构）
        items = []
        for r in rooms:
            if not isinstance(r, dict):
                continue
            a = r.get("anchor") or {}
            room_id = int(r.get("roomId") or 0)
            items.append({
                "roomId": room_id,
                "uname": str(a.get("uname") or r.get("uname") or r.get("alias") or f"房间 {room_id}"),
                "face": str(a.get("face") or r.get("face") or ""),
                "alias": str(r.get("alias") or ""),
                "live": (
                    int(a.get("liveStatus") or 0) == 1
                    if "liveStatus" in a
                    else bool(r.get("live"))
                ),
                "online": int(a.get("online") or r.get("online") or 0),
                "title": str(a.get("title") or r.get("title") or ""),
                "lastStartText": str(r.get("lastStartText") or ""),
                "lastEndText": str(r.get("lastEndText") or ""),
                "lastDurationText": str(r.get("lastDurationText") or ""),
            })

        # 按「在播优先、人气降序」排
        items.sort(key=lambda x: (not x["live"], -x["online"]))

        # 并发下载头像
        # ─────────────────────────────────────────────
        # ⚠️ 之前限制 `[:12]`，17 个主播只下了前 12 个 ——
        #    items 是按「在播优先→人气降序」排的，
        #    所以被砍掉的正好全是最下面的未开播主播，
        #    表现就是「未开播的那几个没头像」。
        #
        # 现在全量下载。头像是几十 KB 的小图，
        # 并发拉 20 个也就一秒内，没必要省这点流量。
        # 仍加个合理上限（50）防极端情况打爆。
        avatars = {}
        face_list = [(it["roomId"], it["face"]) for it in items if it.get("face")][:50]
        if face_list:
            async def _one(rid, url):
                try:
                    b = await self._fetch_bytes(url)
                    if b:
                        avatars[rid] = b
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.gather(*[_one(rid, u) for rid, u in face_list])

        try:
            png = render_sub_list(items, avatars=avatars)
            yield event.chain_result(
                [Image.fromBase64(base64.b64encode(png).decode("ascii"))]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 监听列表渲染失败: {exc}", exc_info=True)
            # 渲染失败退回文字
            living = [x for x in items if x["live"]]
            offline = [x for x in items if not x["live"]]
            lines = [f"📋 已订阅 {len(items)} 个主播：", ""]
            if living:
                lines.append(f"🔴 正在直播（{len(living)}）：")
                for it in living:
                    lines.append(f"  · {it['uname']}（{it['roomId']}）人气 {self._fmt_num(it['online'])}")
                lines.append("")
            if offline:
                lines.append(f"⚪ 未开播（{len(offline)}）：")
                for it in offline:
                    lines.append(f"  · {it['uname']}（{it['roomId']}）")
            yield event.plain_result("\n".join(lines).strip())

    @filter.command("添加监听")
    async def cmd_subscribe(self, event: AstrMessageEvent):
        """把主播添加进汐汐工具箱的监听列表。

        ⚠️ 这只让汐汐开始采集数据，**不会推送任何消息**。
           要开播/下播通知请用 /B站订阅。

        用法：
            /添加监听 6154037
            /添加监听 Asaki大人
            /添加监听 194484313
        """
        body = self._strip_cmd(event.message_str)
        if not body:
            yield event.plain_result(
                "用法：\n"
                "  /添加监听 <房间号>    例：/添加监听 6154037\n"
                "  /添加监听 <主播名字>  例：/添加监听 Asaki大人\n"
                "  /添加监听 <主播UID>   例：/添加监听 194484313\n\n"
                "添加后汐汐会持续监听该主播，/查直播 才有实时数据。"
            )
            return

        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
        room_id, display = await self._resolve_target(client, body)
        if not room_id:
            hint = (
                "⚠️ 注意：纯数字按**房间号**处理，不是 UID。\n"
                "如果填的是 UID，请改用主播名字，例如：\n"
                f"  /添加监听 <主播名字>\n\n"
                if body.isdigit() else ""
            )
            yield event.plain_result(
                f"❌ 没能定位到「{body}」对应的直播间。\n\n"
                + hint +
                "只支持：房间号 或 主播名字。"
            )
            return

        # 已经在列表里？
        rooms = await client.get_rooms()
        tracked = {int(r.get("roomId") or 0) for r in rooms if isinstance(r, dict)}
        if room_id in tracked:
            yield event.plain_result(
                f"ℹ️ 「{display}」（房间 {room_id}）已经在监听列表里了。\n"
                "如果查不到数据，可能需要到汐汐工具箱里切换到该房间。"
            )
            return

        who = display or f"房间 {room_id}"
        yield event.plain_result(
            f"正在把「{who}」（{room_id}）加入汐汐监听…"
        )

        # alias 只在有真实名字时填（避免把「房间 123」写出别名）
        ok, err = await client.add_room(room_id, alias=display or "")
        if not ok:
            yield event.plain_result(
                f"❌ 添加失败：{err}\n\n"
                "可能原因：\n"
                "· 汐汐工具箱未运行\n"
                "· 该房间已存在（但状态异常）\n"
                "· 房间号无效"
            )
            return

        after = await client.get_rooms()
        cnt = len(after)
        yield event.plain_result(
            f"✅ 已添加「{display or f'房间 {room_id}'}」（{room_id}）到汐汐监听列表。\n"
            f"当前共 {cnt} 个直播间被监听。\n\n"
            f"汐汐会自动连接该房间，稍等几秒后就可以用：\n"
            f"/查直播 {room_id}"
        )

    @filter.command("查盲盒")
    async def cmd_blindbox(self, event: AstrMessageEvent):
        """查询直播间近七天的盲盒记录。

        用法：
            /查盲盒 6154037            房间号
            /查盲盒 Asaki大人          主播名字（自动搜索）

        参数支持：
            --days N      改天数（默认 7，最大 30）
            --top N       列几个用户（默认 5）
            --user <UID>  只看某个观众（显式参数，避免与房间号混淆）

        ⚠️ 不接受主播 UID
            房间号和 UID 都是纯数字，无法区分。
            查某个主播请用「房间号」或「主播名字」。
        """
        raw = (event.message_str or "").strip()
        # 去掉命令前缀，取剩余参数
        if raw.startswith("/"):
            body = raw.split(None, 1)[1] if " " in raw else ""
        elif " " in raw:
            body = raw.split(None, 1)[1]
        else:
            body = ""
        body = body.strip()

        # ── 解析选项 ──
        days = 7
        top_n = 5
        want_uid = 0          # --user 指定，0 = 全部观众
        parts = body.split()
        rest = []
        i = 0
        while i < len(parts):
            t = parts[i]
            if t in ("--days", "-d") and i + 1 < len(parts):
                try:
                    days = max(1, min(int(parts[i + 1]), 30))
                except (TypeError, ValueError):
                    pass
                i += 2
                continue
            if t in ("--top", "-t") and i + 1 < len(parts):
                try:
                    top_n = max(1, min(int(parts[i + 1]), 20))
                except (TypeError, ValueError):
                    pass
                i += 2
                continue
            # --user <UID>：只看某个观众（显式参数，避免和房间号位置冲突）
            if t in ("--user", "-u") and i + 1 < len(parts):
                try:
                    want_uid = int(parts[i + 1])
                except (TypeError, ValueError):
                    want_uid = 0
                i += 2
                continue
            rest.append(t)
            i += 1
        body = " ".join(rest).strip()

        if not body:
            yield event.plain_result(
                "用法：/查盲盒 <房间号|主播名字> [选项]\n"
                "示例：\n"
                "  /查盲盒 6154037\n"
                "  /查盲盒 Asaki大人\n"
                "  /查盲盒 6154037 --user 7452713   （只看某个观众）\n"
                "  /查盲盒 6154037 --days 3\n"
                "  /查盲盒 6154037 --days 14 --top 10\n\n"
                "说明：只支持房间号和主播名字，不支持主播 UID"
            )
            return

        # ── 目标：整个 body 就是房间号或主播名字 ──
        # 早期实现会把末尾的数字当「观众 UID」，
        # 但房间号本身也是数字，容易把房间号的一部分吃掉。
        # 现在只看 --user，位置参数不再有第二含义。
        target = body.strip()

        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)

        try:
            room_id, anchor_name = await self._resolve_target(client, target)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 查盲盒 解析目标失败: {exc}")
            yield event.plain_result(f"❌ 解析「{target}」失败，请换房间号试试。")
            return

        if not room_id:
            hint = (
                "⚠️ 注意：纯数字按**房间号**处理，不是 UID。\n"
                "如果填的是 UID，请改用主播名字。\n\n"
                if target.isdigit() else ""
            )
            yield event.plain_result(
                f"❌ 找不到「{target}」对应的直播间。\n\n"
                + hint +
                "只支持：房间号（如 6154037）或 主播名字。"
            )
            return

        try:
            data = await client.get_db_blindbox(room_id, days=days, uid=want_uid, limit=500)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 查盲盒 查询失败: {exc}")
            yield event.plain_result("❌ 查询失败，数据库服务可能没开。")
            return

        summary = data.get("summary") or {}
        records = data.get("list") or []
        cnt = int(summary.get("count") or 0)
        cost = float(summary.get("cost") or 0)
        value = float(summary.get("value") or 0)
        profit = float(summary.get("profit") or 0)
        users = summary.get("users") or []

        title = anchor_name or f"房间 {room_id}"
        head = f"🎁 {title} · 近 {days} 天盲盒"

        # 明细模式：从记录里取被查用户的名字（拿不到就用 uid）
        detail_name = ""
        if want_uid:
            for r in records:
                if int(r.get("uid") or 0) == want_uid:
                    detail_name = str(r.get("uname") or "") or f"UID {want_uid}"
                    break
            if not detail_name:
                detail_name = f"UID {want_uid}"

        if not cnt:
            yield event.plain_result(
                f"{head}\n\n"
                "这段时间没有盲盒记录。\n"
                "（只统计汐汐工具箱已接入的直播间）"
            )
            return

        # ── 优先渲染成图片 ──
        # 渲染失败（缺字体 / PIL 异常）就退回文字版，保证功能不挂
        if records:
            try:
                png = render_blindbox_board(
                    title=title,
                    days=days,
                    summary=summary,
                    records=records,
                    detail_user=detail_name,
                    scale=2,
                )
                yield event.chain_result(
                    [Image.fromBase64(base64.b64encode(png).decode("ascii"))]
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[bili_live] 盲盒图渲染失败: {exc}", exc_info=True)
                # 掉到下面的文字版

        # ── 汇总行 ──
        arrow = "📈" if profit > 0 else ("📉" if profit < 0 else "➖")
        lines = [
            head,
            "",
            f"次数　{cnt} 次",
            f"花费　{cost:.2f} 元",
            f"价值　{value:.2f} 元",
            f"盈亏　{arrow} {profit:+.2f} 元",
        ]

        # ── 用户榜 ──
        if users:
            lines.append("")
            if want_uid:
                lines.append("开盒明细：")
                for r in records[:15]:
                    t = self._fmt_time(r.get("ts"))
                    box = r.get("boxName") or "盲盒"
                    gift = r.get("giftName") or "?"
                    c = float(r.get("cost") or 0)
                    v = float(r.get("value") or 0)
                    p = float(r.get("profit") or 0)
                    lines.append(f"  {t} {box} → {gift}　{c:.2f}→{v:.2f}　{p:+.2f}")
                if len(records) > 15:
                    lines.append(f"  …… 还有 {len(records) - 15} 条")
            else:
                lines.append(f"开得最多（前 {top_n}）：")
                for idx, u in enumerate(users[:top_n], 1):
                    nm = u.get("uname") or "?"
                    c2 = int(u.get("count") or 0)
                    p2 = float(u.get("profit") or 0)
                    # 码掉过长的名字，避免刷屏
                    if len(nm) > 12:
                        nm = nm[:11] + "…"
                    lines.append(f"  {idx}. {nm}　{c2} 次　{p2:+.2f} 元")

        yield event.plain_result("\n".join(lines))

    @staticmethod
    def _fmt_time(ts) -> str:
        """时间戳 → MM-DD HH:MM。"""
        try:
            n = int(ts or 0)
            if n <= 0:
                return "--"
            # 毫秒 → 秒
            if n > 1e11:
                n = n // 1000
            from datetime import datetime

            return datetime.fromtimestamp(n).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            return "--"

    # ───────── 查直播记录 ─────────

    @filter.command("查直播记录")
    async def cmd_live_records(self, event: AstrMessageEvent):
        """查询已由汐汐工具箱添加的主播的直播记录，渲染成图片。

        用法：
            /查直播记录                 列出可查询的主播
            /查直播记录 31368705        房间号
            /查直播记录 米汀Nagisa      主播名字
            /查直播记录 31368705 20     指定场次（默认 10，最多 30）

        注意：只能查「汐汐工具箱已添加（监听）」的主播。
              没添加会提示用 /添加监听 命令。
        """
        raw = (event.message_str or "").strip()
        if raw.startswith("/"):
            body = raw.split(None, 1)[1] if " " in raw else ""
        elif " " in raw:
            body = raw.split(None, 1)[1]
        else:
            body = ""
        body = body.strip()

        client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
        try:
            rooms = await client.get_rooms()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 查直播记录时拉取房间失败: {exc}")
            yield event.plain_result("⚠️ 查询失败，请确认汐汐工具箱正在运行。")
            return

        # 只保留有房间号的条目
        pool = []
        for r in rooms or []:
            if not isinstance(r, dict):
                continue
            try:
                rid = int(r.get("roomId") or 0)
            except (TypeError, ValueError):
                continue
            if not rid:
                continue
            a = r.get("anchor") or {}
            pool.append({
                "roomId": rid,
                "uname": str(a.get("uname") or r.get("uname") or f"房间 {rid}"),
                "alias": str(r.get("alias") or ""),
                "uid": int(r.get("uid") or a.get("uid") or 0),
                "face": str(r.get("face") or a.get("face") or ""),
                "live": bool(r.get("live") if r.get("live") is not None
                             else int(a.get("liveStatus") or 0) == 1),
                "online": int(r.get("online") or a.get("online") or 0),
                "title": str(r.get("title") or a.get("title") or ""),
            })

        # ── 没添加任何主播 ──
        if not pool:
            yield event.plain_result(
                "📋 汐汐工具箱还没有添加任何主播，无法查询直播记录。\n\n"
                "请先用以下命令添加主播：\n"
                "  /添加监听 <房间号>     例：/添加监听 31368705\n"
                "  /添加监听 <主播名字>   例：/添加监听 米汀Nagisa\n"
                "  /添加监听 <主播UID>\n\n"
                "添加后才能记录开播/下播时间，之后再用 /查直播记录 查询。"
            )
            return

        # ── 解析尾部场次参数 ──
        limit = 10
        parts = body.rsplit(None, 1)
        if len(parts) == 2 and parts[1].isdigit():
            n = int(parts[1])
            if 1 <= n <= 30:
                limit = n
                body = parts[0].strip()

        # ── 无参数：列出可查的主播 ──
        if not body:
            lines = [f"汐汐工具箱已添加 {len(pool)} 个主播，可查询直播记录：", ""]
            for it in pool[:20]:
                alias = f"（{it['alias']}）" if it["alias"] else ""
                lines.append(f"  · {it['uname']}{alias}  房间 {it['roomId']}")
            if len(pool) > 20:
                lines.append(f"  … 还有 {len(pool) - 20} 个")
            lines.append("")
            lines.append("用法：/查直播记录 <房间号|主播名字> [场次]")
            yield event.plain_result("\n".join(lines))
            return

        # ── 在当前主播里匹配 ──
        target = None
        if body.isdigit():
            rid = int(body)
            for it in pool:
                if it["roomId"] == rid:
                    target = it
                    break
        if not target:
            key = body.strip().lower()
            # 精确匹配
            for it in pool:
                if it["uname"].lower() == key or it["alias"].lower() == key:
                    target = it
                    break
        if not target:
            # 模糊匹配
            for it in pool:
                if key in it["uname"].lower() or (it["alias"] and key in it["alias"].lower()):
                    target = it
                    break

        if not target:
            near = [it["uname"] for it in pool[:6]]
            yield event.plain_result(
                f"❌ 汐汐工具箱没有添加「{body}」这个主播，查不到直播记录。\n\n"
                f"当前已添加：{'、'.join(near)}"
                f"{' 等' if len(pool) > 6 else ''}\n\n"
                f"请先添加：/添加监听 {body}\n"
                f"或查看列表：/查直播记录"
            )
            return

        rid = target["roomId"]
        uname = target["uname"]

        yield event.plain_result(f"正在拉取 {uname}（房间 {rid}）的直播记录…")

        data = await client.get_live_log(rid, limit=limit)
        records = (data or {}).get("list") or []
        if not records:
            yield event.plain_result(
                f"ℹ️ {uname}（房间 {rid}）还没有直播记录。\n\n"
                f"可能原因：\n"
                f"· 汐汐刚添加该主播，还没赶上开播\n"
                f"· 该主播近期没有开播\n\n"
                f"开播后汐汐会记录场次，之后就能查了。"
            )
            return

        # ── 渲染 ──
        try:
            # 头像 + 主播信息（失败不影响出图）
            avatar = None
            followers = 0
            area = ""
            face = str(target.get("face") or "")
            if face:
                try:
                    avatar = await self._fetch_bytes(face)
                except Exception:  # noqa: BLE001
                    avatar = None
            # 粉丝数 / 分区：顺手查一次，失败就留空
            try:
                uid_v = int(target.get("uid") or 0)
                if uid_v:
                    followers = await client.get_followers(uid_v)
            except Exception:  # noqa: BLE001
                pass
            try:
                ri = await client.get_room_info(rid)
                if isinstance(ri, dict):
                    area = str(ri.get("area_name") or "")
            except Exception:  # noqa: BLE001
                pass

            png = render_live_records(
                uname=uname,
                room_id=rid,
                records=records,
                # 单房间接口字段名是 count（all=1 的总览接口才叫 total）
                total=int((data or {}).get("count")
                          or (data or {}).get("total") or 0),
                avatar_data=avatar,
                uid=int(target.get("uid") or 0),
                live_now=bool(target.get("live")),
                followers=followers,
                online=int(target.get("online") or 0),
                area=area,
            )
            yield event.chain_result(
                [Image.fromBase64(base64.b64encode(png).decode("ascii"))]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili_live] 直播记录渲染失败: {exc}", exc_info=True)
            # 降级纯文字
            lines = [f"【直播记录】{uname}（房间 {rid}）"]
            for r in records[:10]:
                dur = "直播中" if r.get("live") else (r.get("durationText") or "—")
                lines.append(
                    f"{r.get('startText') or '—'} - {r.get('endText') or '—'}  "
                    f"{dur}  {r.get('title') or ''}"
                )
            yield event.plain_result("\n".join(lines))

    # ───────── B站订阅（开播 / 下播通知）─────────

    @filter.command("B站订阅")
    async def cmd_live_subscribe(self, event: AstrMessageEvent):
        """订阅主播的开播 / 下播 / 动态通知。

        用法：
            /B站订阅 194484313          主播 UID
            /B站订阅 Asaki大人          主播名字
            /B站订阅 194484313 at_all   开播时 @全体成员

        ⚠️ 不接受房间号：UID 和房间号都是纯数字，无法区分，
           早期版本会把 UID 误当房间号，订阅到错误主播。
           现在纯数字一律按 UID 处理，非数字按名字搜索。

        和 /添加监听 的区别：
            /添加监听  → 只让汐汐采集数据，不推送
            /B站订阅  → 开播/下播/发动态时往本群推通知
        """
        try:
            body = self._strip_cmd(event.message_str)
            args = body.split()
            if not args:
                yield event.plain_result(
                    "用法：\n"
                    "  /B站订阅 <主播UID>      例：/B站订阅 194484313\n"
                    "  /B站订阅 <主播名字>     例：/B站订阅 Asaki大人\n"
                    "  /B站订阅 <UID> at_all   开播时@全体成员\n\n"
                    "订阅后开播、下播、发动态都会在本群推送。\n"
                    "说明：只支持 UID 和主播名字，不支持房间号\n"
                    "  （UID 与房间号都是数字，混用会订阅错人）\n"
                    "查本群订阅：/订阅列表\n"
                    "取消订阅：/取消订阅 <UID|主播名字>"
                )
                return

            # 支持名字带空格：把 at_all 之外的部分整体当目标
            at_all = any(a.lower() == "at_all" for a in args[1:])
            target_parts = [a for a in args if a.lower() != "at_all"]
            raw = " ".join(target_parts).strip()

            if not raw:
                yield event.plain_result("❌ 请填主播 UID 或主播名字")
                return

            if self._store is None:
                yield event.plain_result("❌ 订阅功能未初始化，请联系管理员重启插件")
                return

            origin = event.unified_msg_origin

            client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
            uid, info, err = await self._resolve_by_uid_or_name(client, raw)
            if not uid:
                yield event.plain_result(err or f"❌ 找不到「{raw}」对应的主播。")
                return

            if self._store.has(origin, uid):
                old = self._store.get(origin, uid) or {}
                yield event.plain_result(
                    f"❌ 本群已订阅 {old.get('uname') or uid}(UID:{uid})，无需重复订阅\n"
                    "查本群订阅：/订阅列表"
                )
                return

            room_id = int(info.get("room_id") or 0)
            uname = str(info.get("uname") or "")
            live_now = int(info.get("live_status") or 0)

            # 顺手把它加进汐汐的监听列表 —— 不加的话检测不到状态
            # 注意 add_room 返回 (成功?, 错误信息)，不抛异常
            try:
                # ⚠️ room_id 可能是 0（UP主没开通直播），不能拿去添加监听
                if room_id:
                    ok, err = await client.add_room(room_id)
                    if not ok:
                        logger.info(f"[bili_live] 添加监听 {room_id} 未成功: {err}")
                else:
                    logger.info(f"[bili_live] {uname or uid} 没有直播间，跳过添加监听")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bili_live] 自动添加监听失败 {room_id}: {e}")

            self._store.add(
                origin, uid, uname, room_id,
                added_by=event.get_sender_name(),
                at_all=at_all,
                last_live=live_now,
                face=str(info.get("face") or ""),
            )

            lines = [
                f"✅ 已订阅 {uname or uid}",
                f"　UID：{uid}",
                f"　房间：https://live.bilibili.com/{room_id}" if room_id else "",
                "",
                "开播和下播时都会在本群推送通知。",
            ]
            if at_all:
                lines.append("（开播通知会 @全体成员）")
            if live_now:
                lines.extend(["", "⚠️ 该主播当前正在直播，下次开播才会推送。"])
            yield event.plain_result("\n".join([x for x in lines if x is not None]))

        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] B站订阅失败: {e}", exc_info=True)
            yield event.plain_result("❌ 订阅失败，请稍后重试")

    @filter.command("取消订阅")
    async def cmd_live_unsubscribe(self, event: AstrMessageEvent):
        """取消主播的开播 / 下播 / 动态通知。

        用法：
            /取消订阅 194484313    主播 UID
            /取消订阅 Asaki大人    主播名字

        ⚠️ 不接受房间号，理由同 /B站订阅：UID 与房间号都是数字，无法区分。
        """
        try:
            body = self._strip_cmd(event.message_str)
            raw = body.strip()
            if not raw:
                yield event.plain_result(
                    "用法：\n"
                    "  /取消订阅 <主播UID>   例：/取消订阅 194484313\n"
                    "  /取消订阅 <主播名字>  例：/取消订阅 Asaki大人\n\n"
                    "说明：只支持 UID 和主播名字，不支持房间号\n"
                    "查本群订阅：/订阅列表"
                )
                return

            if self._store is None:
                yield event.plain_result("❌ 订阅功能未初始化，请联系管理员重启插件")
                return

            origin = event.unified_msg_origin

            # ① 纯数字 → 当 UID 直接找（不用请求网络）
            target = raw if self._store.has(origin, raw) else ""
            nm = ""
            if target:
                nm = str((self._store.get(origin, target) or {}).get("uname") or target)
            else:
                # ② 非数字 → 在本群订阅里按名字匹配（精确优先，再模糊）
                gmap = self._store.group_map(origin) or {}
                key = raw.lower()
                for uid_k, item in gmap.items():
                    if str(item.get("uname") or "").lower() == key:
                        target = str(uid_k)
                        nm = str(item.get("uname") or target)
                        break
                if not target:
                    for uid_k, item in gmap.items():
                        if key and key in str(item.get("uname") or "").lower():
                            target = str(uid_k)
                            nm = str(item.get("uname") or target)
                            break

            if not target:
                yield event.plain_result(
                    f"❌ 本群没有订阅「{raw}」\n"
                    "查本群订阅：/订阅列表"
                )
                return

            self._store.remove(origin, target)
            yield event.plain_result(f"✅ 已取消订阅 {nm}(UID:{target})")

        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] 取消订阅失败: {e}", exc_info=True)
            yield event.plain_result("❌ 操作失败，请稍后重试")

    @filter.command("订阅列表")
    async def cmd_live_sub_list(self, event: AstrMessageEvent):
        """查看本群订阅了哪些主播（开播 / 下播通知）。

        用法：
            /订阅列表

        注意：这是「本群订阅了谁」。
        查汐汐在监听谁用 /监听列表。
        """
        if self._store is None:
            yield event.plain_result("❌ 订阅功能未初始化，请联系管理员重启插件")
            return

        origin = event.unified_msg_origin
        items = list((self._store.group_map(origin) or {}).values())

        if not items:
            yield event.plain_result(
                "本群还没有订阅任何主播。\n\n"
                "订阅开播/下播通知：/B站订阅 <UID|房间号>\n"
                "例：/B站订阅 6154037"
            )
            return

        # 拉一次房间状态，标出谁在播
        live_map: dict[str, int] = {}
        try:
            client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
            rooms = await client.get_rooms()
            for r in (rooms or []):
                if not isinstance(r, dict):
                    continue
                a = r.get("anchor") or {}
                u = str(a.get("uid") or "")
                if u:
                    live_map[u] = int(a.get("liveStatus") or 0)
        except Exception:  # noqa: BLE001
            pass

        live_n = sum(1 for it in items if live_map.get(str(it.get("uid") or "")) == 1)
        lines = [
            f"📋 本群订阅了 {len(items)} 个主播"
            + (f"（{live_n} 个正在直播）" if live_n else ""),
            "",
        ]
        for i, it in enumerate(items, 1):
            uid = str(it.get("uid") or "")
            nm = str(it.get("uname") or uid or "未知")
            rid = int(it.get("room_id") or 0)
            on = live_map.get(uid) == 1
            mark = "🔴" if on else "⚪"
            extra = "　@全体" if it.get("at_all") else ""
            lines.append(f"  {i}. {mark} {nm}（UID {uid}，房间 {rid}）{extra}")

        # ── 优先渲染成图片 ──
        # 图片能显示头像、通知开关、@全体标记，比纯文本直观
        try:
            avatars = {}
            face_list = []
            for it in items:
                rid = int(it.get("room_id") or 0)
                face = str(it.get("face") or "")
                if rid and face:
                    face_list.append((rid, face))
            face_list = face_list[:50]

            if face_list:
                async def _one(rid, url):
                    try:
                        b = await self._fetch_bytes(url)
                        if b:
                            avatars[rid] = b
                    except Exception:  # noqa: BLE001
                        pass

                await asyncio.gather(*[_one(rid, u) for rid, u in face_list])

            # 补齐渲染需要的字段（订阅数据里是 room_id / last_live）
            render_items = []
            for it in items:
                uid = str(it.get("uid") or "")
                render_items.append({
                    "uid": uid,
                    "uname": str(it.get("uname") or uid or "未知"),
                    "room_id": int(it.get("room_id") or 0),
                    "face": str(it.get("face") or ""),
                    "at_all": bool(it.get("at_all")),
                    "notify_live": int(it.get("notify_live", 1) or 0),
                    "notify_dynamic": int(it.get("notify_dynamic", 1) or 0),
                    "added_by": str(it.get("added_by") or ""),
                    "added_at": int(it.get("added_at") or 0),
                    "last_live": live_map.get(uid, int(it.get("last_live") or 0)),
                    "live_start": int(it.get("live_start") or 0),
                })

            png = render_live_sub_list(render_items, avatars=avatars)
            yield event.chain_result(
                [Image.fromBase64(base64.b64encode(png).decode("ascii"))]
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"[bili_live] 订阅列表渲染失败，退回文字: {exc}", exc_info=True
            )

        # ── 渲染失败退回纯文本 ──
        lines.extend([
            "",
            "取消订阅：/取消订阅 <UID|名字>",
            "添加订阅：/B站订阅 <UID|名字>",
        ])
        yield event.plain_result("\n".join(lines))

    async def _resolve_by_uid_or_name(
        self, client: XixiClient, raw: str,
    ) -> tuple[str, dict, str]:
        """把「主播 UID」或「主播名字」解析成 (uid, 房间信息, 错误提示)。

        ⚠️ 为什么不支持房间号（2026-11-30 改造）
        ─────────────────────────────────────────────
        UID 和房间号都是纯数字，无法从输入本身区分：
          · 输入 194484313 是 UID
          · 输入 6154037 是房间号
          · 但输入 22637261 既可能是某人的 UID，也可能是嘉然的房间号
        早期实现是「先按房间号查、再按 UID 查」，
        结果真正的 UID 被误当成房间号，订阅到错误的主播。

        现在只接受：
          · 纯数字 → 一律当 UID（用 B 站 Master/info 校验）

          · 非数字 → 当主播名字搜索

        Returns:
            (uid, {"uname","room_id","live_status","title","face"}, 错误提示)
            失败时 uid 为空串，错误提示给用户看。
        """
        raw = str(raw or "").strip()
        if not raw:
            return "", {}, "参数为空，请填主播 UID 或主播名字"

        # ── 纯数字：当 UID 处理 ──
        if raw.isdigit():
            uid = int(raw)
            # 先在汐汐已监听列表里找（最快，且能确认是主播）
            info = {}
            try:
                for r in (await client.get_rooms()) or []:
                    a = r.get("anchor") or {}
                    if int(a.get("uid") or 0) == uid:
                        info = {
                            "uid": str(uid),
                            "uname": str(a.get("uname") or ""),
                            "room_id": int(r.get("roomId") or 0),
                            "live_status": 1 if int(a.get("liveStatus") or 0) == 1 else 0,
                            "title": str(a.get("title") or ""),
                            "face": str(a.get("face") or ""),
                        }
                        break
            except Exception:  # noqa: BLE001
                pass

            if info and info.get("room_id"):
                return str(uid), info, ""

            # 不在监听列表 → 确认这个 UID 是真实用户
            # ⚠️ 先用直播接口（get_master_brief_by_uid），
            #    它对没开通直播的 UP主返回空 → 之前直接判「找不到主播」。
            #    所以再用空间接口（ProfileClient.get_user）兜底，
            #    空间接口对任何用户都有效。
            try:
                master = await client.get_master_brief_by_uid(uid)
            except Exception:  # noqa: BLE001
                master = None
            if not master or not master.get("uname"):
                # 直播接口查不到 → 试空间接口（UP主可能没开播/没直播间）
                try:
                    from .profile_analyzer import ProfileClient as _PC
                except ImportError:  # noqa: BLE001
                    try:
                        from profile_analyzer import ProfileClient as _PC  # type: ignore
                    except ImportError:  # noqa: BLE001
                        _PC = None  # type: ignore
                if _PC is not None:
                    try:
                        _ck = str(self._cfg("xl_bili_cookie", "") or "").strip()
                        _u = await _PC(cookie=_ck).get_user(int(uid))
                        if _u and _u.name:
                            master = {"uname": _u.name, "face": _u.face}
                            logger.info(
                                f"[bili_live] UID {uid} 无直播间，"
                                f"用空间接口确认：{_u.name}"
                            )
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"[bili_live] 空间接口查询失败: {e}")

            if not master or not master.get("uname"):
                return "", {}, (
                    f"❌ 找不到 UID {raw} 对应的用户。\n"
                    "请确认 UID 是否正确（个人空间地址里的数字）。\n\n"
                    "提示：本指令只认 UID 和用户名字，不再支持房间号。"
                )

            # 用 UID 反查房间号
            # ⚠️ 不要求必须有直播间！
            #   UP主可能没开通直播（rid=0），但动态通知照样要能订阅。
            #   之前这里没 rid 就直接报错「没有开通直播间，无法订阅」，
            #   导致不直播的 UP主订阅不了（用户反馈的问题）。
            #   现在 rid=0 也放行，只是开播通知不会触发（本来也没直播）。
            rid = 0
            try:
                rid = await client.resolve_uid_to_room(uid)
            except Exception:  # noqa: BLE001
                rid = 0
            if not rid:
                logger.info(
                    f"[bili_live] UID {uid}（{master.get('uname')}）没有直播间，"
                    f"只订阅动态通知"
                )

            # 防呆：确认这个 UID 真的是「主播」，不是普通用户
            # ─────────────────────────────────────────────
            # B 站的 get_status_info_by_uids 对任意数字都可能返回一个用户，
            # 实测把「嘉然的房间号 22637261」当 UID 查，
            # 会命中一个叫 hrdcbuub 的无关用户（房间 3187980）。
            #
            # 这种事情无法从输入本身分辨，但可以事后校验：
            # 用户输入的数字如果恰好是某个已监听房间的房间号，
            # 说明他大概率想填房间号 → 明确提示改用 UID/名字。
            try:
                for r in (await client.get_rooms()) or []:
                    if int(r.get("roomId") or 0) == uid:
                        a = r.get("anchor") or {}
                        return "", {}, (
                            f"⚠️ {raw} 看起来是**房间号**，不是 UID。\n\n"
                            f"它对应的是「{a.get('uname') or '未知'}」，"
                            f"该主播的 UID 是 {a.get('uid')}。\n\n"
                            "本指令只支持 UID 和主播名字。请改用：\n"
                            f"  /B站订阅 {a.get('uid') or '<UID>'}\n"
                            f"  /B站订阅 {a.get('uname') or '<主播名>'}"
                        )
            except Exception:  # noqa: BLE001
                pass

            return str(uid), {
                "uid": str(uid),
                "uname": str(master.get("uname") or ""),
                "room_id": int(rid),
                "live_status": 0,
                "title": "",
                "face": str(master.get("face") or ""),
            }, ""

        # ── 非数字：当主播名字处理 ──
        name = raw
        # 1) 先匹配汐汐已监听的
        try:
            for r in (await client.get_rooms()) or []:
                a = r.get("anchor") or {}
                uname = str(a.get("uname") or "")
                alias = str(r.get("alias") or "")
                if not uname:
                    continue
                if uname == name or alias == name or name.lower() in uname.lower():
                    uid = int(a.get("uid") or 0)
                    if not uid:
                        continue
                    return str(uid), {
                        "uid": str(uid),
                        "uname": uname,
                        "room_id": int(r.get("roomId") or 0),
                        "live_status": 1 if int(a.get("liveStatus") or 0) == 1 else 0,
                        "title": str(a.get("title") or ""),
                        "face": str(a.get("face") or ""),
                    }, ""
        except Exception:  # noqa: BLE001
            pass

        # 2) 走 B 站搜索
        # ⚠️ 不用 client.search_anchor_by_name！
        #   它请求 /x/web-interface/search/type（无 wbi 前缀、无 Cookie），
        #   会被 412 风控直接返回 HTML，搜不到任何人。
        #   profile_analyzer.ProfileClient.search_user 用的是
        #   /x/web-interface/wbi/search/type + Sec-Fetch-* 头 + Cookie，能搜到。
        uid2 = 0
        uname2 = ""
        try:
            from .profile_analyzer import ProfileClient
        except ImportError:  # noqa: BLE001
            try:
                from profile_analyzer import ProfileClient  # type: ignore
            except ImportError:  # noqa: BLE001
                ProfileClient = None  # type: ignore

        if ProfileClient is not None:
            try:
                _cookie = str(self._cfg("xl_bili_cookie", "") or "").strip()
                _pc = ProfileClient(cookie=_cookie)
                cands = await _pc.search_user(name, limit=5)
                if cands:
                    uid2 = int(cands[0].get("uid") or 0)
                    uname2 = str(cands[0].get("name") or "")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bili_live] 搜索用户失败: {e}")

        # 兜底：老接口（可能还是搜不到，但保留）
        if not uid2:
            try:
                _rid, uname2, uid2 = await client.search_anchor_by_name(name)
            except Exception:  # noqa: BLE001
                uid2, uname2 = 0, ""

        if uid2:
            # ⚠️ 不要求必须有直播间！
            #   UP主可能没开通直播（room_id = 0），但动态通知照样要能订阅。
            #   之前这里判断 `if rid2 and uid2`，没直播间就整个失败。
            face = ""
            try:
                # ⚠️ 不用 client.get_master_brief_by_uid！
                #   它走 get_status_info_by_uids（直播间接口），
                #   对没开通直播的 UP主返回空 → uname/face 都拿不到。
                #   ProfileClient.get_user 走空间卡片接口，任何用户都能查。
                if ProfileClient is not None:
                    _pc2 = ProfileClient(cookie=_cookie)
                    _u = await _pc2.get_user(int(uid2))
                    face = str(_u.face or "")
                    if _u.name and not uname2:
                        uname2 = _u.name
                else:
                    brief = await client.get_master_brief_by_uid(int(uid2)) or {}
                    face = str(brief.get("face") or "")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] 取用户信息失败: {e}")

            rid2 = 0
            try:
                rid2 = await client.resolve_uid_to_room(int(uid2))
            except Exception:  # noqa: BLE001
                rid2 = 0

            return str(uid2), {
                "uid": str(uid2),
                "uname": uname2 or name,
                "room_id": int(rid2 or 0),
                "live_status": 0,
                "title": "",
                "face": face,
            }, ""

        return "", {}, (
            f"❌ 没找到用户「{name}」。\n"
            "可能原因：\n"
            "· 名字拼写不对（注意繁简、大小写）\n"
            "· B站搜索被限流（稍后重试）\n"
            "· 插件没配 B站 Cookie（搜索需要登录态）\n\n"
            "建议改用 UID：/B站订阅 <用户UID>"
        )

    async def _resolve_uid_or_room(self, client: XixiClient, raw: str) -> tuple[str, dict]:
        """把「UID 或 房间号」统一解析成 (uid, 房间信息)。

        ⚠️ 必须先按房间号查、再按 UID 查：
           B 站 get_status_info_by_uids 对任意数字都可能返回数据，
           实测输入「22637261」（嘉然的房间号）当 UID 查，
           会命中一个叫 hrdcbuub 的无关用户、房间号还是 3187980。
           而 room/v1/Room/get_info 是精确查找，房间号不存在时
           code 非 0，不会误命中。

        Returns:
            (uid, {"uname","room_id","live_status","title"})；失败返回 ("", {})
        """
        raw = str(raw or "").strip()
        if not raw.isdigit():
            return "", {}

        # ① 先按「房间号」精确查（get_room_info 返回 B 站原始 data）
        #    注意：get_info 不返回 uname/face，要用 get_master_brief_by_uid 补
        try:
            d = await client.get_room_info(int(raw))
            if d:
                real_uid = str(d.get("uid") or "")
                rid = int(d.get("room_id") or d.get("roomid") or 0)
                if real_uid and rid:
                    uname = ""
                    face = ""
                    # 一次请求同时拿昵称 + 头像
                    try:
                        brief = await client.get_master_brief_by_uid(int(real_uid))
                        uname = str(brief.get("uname") or "")
                        face = str(brief.get("face") or "")
                    except Exception:  # noqa: BLE001
                        pass
                    # 头像兜底：从汐汐的房间列表里找（主播被监听时更稳）
                    if not face:
                        try:
                            for r in (await client.get_rooms()) or []:
                                if int(r.get("roomId") or 0) != rid:
                                    continue
                                face = str((r.get("anchor") or {}).get("face") or "")
                                break
                        except Exception:  # noqa: BLE001
                            pass
                    return real_uid, {
                        "uid": real_uid,
                        "room_id": rid,
                        "uname": uname,
                        "title": str(d.get("title") or ""),
                        "live_status": int(d.get("live_status") or 0),
                        "face": face,
                    }
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[bili_live] 房间号查询失败 {raw}: {e}")

        # ② 再按「UID」查（getRoomInfoOld，不会误命中）
        #    ⚠️ 这个接口返回的是 liveStatus（驼峰），不是 live_status，
        #       之前只取 live_status 导致订阅时 last_live 永远是 0，
        #       主播明明在播也被记成「未播」，下一轮轮询就误推开播通知。
        #       反过来若残留 last_live=1 而实际已下播，就误推下播通知。
        try:
            d2 = await client.get_room_by_uid(int(raw))
            if d2 and int(d2.get("room_id") or 0) > 0:
                # 昵称可能拿不到（B 站接口差异），有房间号就算解析成功
                if not d2.get("uname"):
                    d2["uname"] = f"UID {raw}"
                # 统一出 live_status 字段（兼容驼峰/下划线两种写法）
                if "live_status" not in d2:
                    d2["live_status"] = int(
                        d2.get("liveStatus")
                        if d2.get("liveStatus") is not None
                        else (d2.get("live_status") or 0)
                    )
                rid2 = int(d2.get("room_id") or 0)
                if not d2.get("face"):
                    try:
                        for r in (await client.get_rooms()) or []:
                            if int(r.get("roomId") or 0) != rid2:
                                continue
                            d2["face"] = str((r.get("anchor") or {}).get("face") or "")
                            break
                    except Exception:  # noqa: BLE001
                        pass
                if not d2.get("face"):
                    try:
                        face = await client.get_face_by_uid(int(raw))
                        if face:
                            d2["face"] = face
                    except Exception:  # noqa: BLE001
                        pass
                return raw, d2
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[bili_live] UID 查询失败 {raw}: {e}")

        return "", {}

    # ───────── 监听转发（礼物/SC/盲盒/上舰 → 群）─────────

    @filter.command("添加监听转发")
    async def cmd_relay_add(self, event: AstrMessageEvent):
        """把某个直播间的事件转发到本群。

        用法：
            /添加监听转发 6154037        房间号
            /添加监听转发 Asaki大人      主播名字

        ⚠️ 不接受 UID，理由同 /查直播：数字按房间号处理。
        """
        try:
            body = (self._strip_cmd(event.message_str) or "").strip()
            if not body:
                yield event.plain_result(
                    "用法：\n"
                    "  /添加监听转发 <房间号>    例：/添加监听转发 6154037\n"
                    "  /添加监听转发 <主播名字>  例：/添加监听转发 Asaki大人\n\n"
                    "说明：只支持房间号和主播名字，不支持 UID"
                )
                return
            if not self.relay:
                yield event.plain_result("❌ 监听转发未启用（配置项 xl_relay_enabled）")
                return

            # 房间号 或 主播名字 → 统一解析成房间号
            client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
            room_id, _alias = await self._resolve_target(client, body)
            if not room_id:
                hint = (
                    "⚠️ 纯数字按**房间号**处理，不是 UID。\n"
                    "如果填的是 UID，请改用主播名字。\n\n"
                    if body.isdigit() else ""
                )
                yield event.plain_result(
                    f"❌ 找不到「{body}」对应的直播间。\n\n"
                    + hint +
                    "只支持：房间号 或 主播名字。"
                )
                return
            group = self._event_group_id(event)
            if not group:
                yield event.plain_result("❌ 拿不到当前群号，请在群里使用")
                return

            ok = self.relay.add_rule(group, room_id)
            if not ok:
                yield event.plain_result(f"❌ 本群已经在转发房间 {room_id} 了")
                return

            # 顺手加进汐汐监听列表，否则没有事件来源（复用上面的 client）
            try:
                await client.add_room(room_id)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bili_live] 添加监听失败 {room_id}: {e}")

            yield event.plain_result(
                f"✅ 已添加监听转发：房间 {room_id} → 本群\n"
                "礼物 / 醒目留言 / 盲盒 / 上舰 会实时推送。"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] 添加监听转发失败: {e}", exc_info=True)
            yield event.plain_result("❌ 操作失败，请稍后重试")

    @filter.command("撤销监听转发")
    async def cmd_relay_remove(self, event: AstrMessageEvent):
        """取消某个直播间到本群的事件转发。

        用法：
            /撤销监听转发 6154037
        """
        try:
            body = (self._strip_cmd(event.message_str) or "").strip()
            if not body:
                yield event.plain_result(
                    "用法：\n"
                    "  /撤销监听转发 <房间号>    例：/撤销监听转发 6154037\n"
                    "  /撤销监听转发 <主播名字>  例：/撤销监听转发 Asaki大人\n\n"
                    "说明：只支持房间号和主播名字，不支持 UID"
                )
                return
            if not self.relay:
                yield event.plain_result("❌ 监听转发未启用")
                return

            # 房间号 或 主播名字 → 统一解析成房间号
            client = XixiClient(self.xixi_url, db_api_url=self.db_api_url)
            room_id, _alias = await self._resolve_target(client, body)
            if not room_id:
                hint = (
                    "⚠️ 纯数字按**房间号**处理，不是 UID。\n"
                    "如果填的是 UID，请改用主播名字。\n\n"
                    if body.isdigit() else ""
                )
                yield event.plain_result(
                    f"❌ 找不到「{body}」对应的直播间。\n\n"
                    + hint +
                    "只支持：房间号 或 主播名字。"
                )
                return

            group = self._event_group_id(event)
            if not group:
                yield event.plain_result("❌ 拿不到当前群号，请在群里使用")
                return

            ok = self.relay.remove_rule(group, room_id)
            if not ok:
                yield event.plain_result(f"❌ 本群没有转发房间 {room_id}")
                return
            yield event.plain_result(f"✅ 已撤销监听转发：房间 {room_id}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] 撤销监听转发失败: {e}", exc_info=True)
            yield event.plain_result("❌ 操作失败，请稍后重试")

    @staticmethod
    def _group_openid(group_id: str) -> str:
        """从各种形态的 group_id 里提取真正的 group_openid。

        ⚠️ 这是踩过的坑：
           AstrBot 的 qq_official 群会话 id 形如：
               <机器人ID>_<群openid>
           例如：
               84CE3133947756FCEA6EE89BA9FC2441_A13C979D1EE90713E3F294C903761CED
               ↑ 机器人自己的 ID（不是群）      ↑ 真正的群 openid

           之前只剥掉了 "qqbot:GroupMessage:" 前缀，
           把 `84CE..._A13C...` 整段当成 group_openid 发出去，
           QQ 官方 API 直接报「请求Query参数group_id无效」。

           所以必须取**最后一个下划线之后**的部分。

        Args:
            group_id: 可能是
                · 纯 openid：A13C979D1EE90713E3F294C903761CED
                · unified_msg_origin：qqbot:GroupMessage:84CE..._A13C...
                · 已带下划线的会话 id：84CE..._A13C...

        Returns:
            32 位左右的群 openid；解析不出来返回原值
        """
        s = str(group_id or "").strip()
        if not s:
            return ""
        # 去掉 platform:type: 前缀
        if ":" in s:
            s = s.rsplit(":", 1)[-1]
        # 去掉 "<机器人ID>_" 前缀，只留群 openid
        if "_" in s:
            s = s.rsplit("_", 1)[-1]
        return s

    @staticmethod
    def _event_group_id(event: AstrMessageEvent) -> str:
        """从事件里取「群会话 id」用于转发规则。

        RelayForwarder 的规则 key 是群维度，发送时也按这个 ID 发。

        注意这里返回的是**完整的 unified_msg_origin**
        （形如 qqbot:GroupMessage:84CE..._A13C...），
        因为：
          · 规则里存的 group 字段就是这个完整串（历史数据如此）
          · 真正发消息时用 _group_openid() 转成纯 openid
        """
        try:
            origin = str(event.unified_msg_origin or "")
            if origin:
                return origin
        except Exception:  # noqa: BLE001
            pass
        try:
            gid = str(event.get_group_id() or "")
            return gid
        except Exception:  # noqa: BLE001
            return ""

    @filter.command("查成分")
    async def cmd_profile(self, event: AstrMessageEvent):
        """查 B站用户成分：粉丝牌墙 + 关注列表。

        用法：
            /查成分 2060418999        UID
            /查成分 鬼汐酱             昵称（自动搜索）

        实现：profile_analyzer.ProfileClient 拉数据，
             profile_medal_card.render_medal_card 渲染成图片。
        """
        raw = (event.message_str or "").strip()
        body = self._strip_cmd(raw) if hasattr(self, "_strip_cmd") else ""
        if not body:
            body = raw.split(None, 1)[1] if " " in raw else ""
        body = body.strip()
        if not body:
            yield event.plain_result(
                "用法：/查成分 <UID|昵称>\n"
                "例：\n"
                "  /查成分 2060418999\n"
                "  /查成分 鬼汐酱"
            )
            return

        try:
            from .profile_analyzer import ProfileClient
            from .profile_medal_card import render_medal_card
        except ImportError:  # noqa: BLE001
            try:
                from profile_analyzer import ProfileClient
                from profile_medal_card import render_medal_card
            except ImportError as e:  # noqa: BLE001
                logger.error(f"[bili_live] 查成分模块缺失: {e}")
                yield event.plain_result("查成分模块加载失败，请检查插件文件是否完整")
                return

        # ① 解析成 UID（纯数字当 UID，否则按昵称搜）
        uid = 0
        name_hint = ""
        # ⚠️ 配置字段是 xl_bili_cookie（在 self.astrbot_config 里），
        #    之前写 getattr(self, "_bili_cookie", "") —— 这个属性不存在，
        #    所以永远是空字符串 → MedalWall 返回 -101「账号未登录」
        #    → 粉丝牌被误判成「用户已隐藏」。
        cookie = str(self._cfg("xl_bili_cookie", "") or "").strip()
        if not cookie:
            logger.warning("[bili_live] 未配置 xl_bili_cookie，粉丝牌/关注列表会拉不到")
        client = ProfileClient(cookie=cookie)
        if body.isdigit():
            uid = int(body)
        else:
            # 不发「正在搜索…」提示（用户要求去掉中间消息，只发最终结果）
            try:
                cands = await client.search_user(body, limit=5)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bili_live] 搜索用户失败: {e}")
                cands = []
            if not cands:
                yield event.plain_result(
                    f"没搜到「{body}」\n"
                    "· 昵称可能有特殊字符/空格\n"
                    "· 可以直接用 UID：/查成分 <UID>"
                )
                return
            # ⚠️ 默认取第一个（用户要求）。
            # 之前列候选让用户选，但昵称搜索本来就容易撞名，
            # 每次都要用户再发一次 UID 太麻烦。
            # 提示里会带上实际查到的名字和 UID，用户发现不对可以用 UID 重查。
            uid = int(cands[0].get("uid") or 0)
            name_hint = str(cands[0].get("name") or "")
            if len(cands) > 1:
                others = "、".join(str(c.get("name")) for c in cands[1:4])
                logger.info(f"[bili_live] 搜「{body}」有 {len(cands)} 个候选，取第一个 {name_hint}（其他：{others}）")

        if not uid:
            yield event.plain_result("没解析出有效的 UID")
            return

        # 不发「正在查询…」提示（用户要求去掉中间消息）

        # ② 拉数据
        try:
            result = await client.analyze(uid)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] 查成分失败: {e}", exc_info=True)
            yield event.plain_result(f"查询失败：{e}")
            return

        if result.error:
            yield event.plain_result(f"查询失败：{result.error}")
            return

        # ③ 拉头像（不传的话卡片上头像位置是空白）
        avatar_data = None
        if result.user.face:
            try:
                avatar_data = await self._fetch_bytes(result.user.face)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] 头像拉取失败: {e}")

        # ③ 拉粉丝牌上的主播头像
        # ⚠️ RelationItem.face 存的是 **URL 字符串**，
        #    而 render_medal_card 的 medal_faces 期望 {uid: bytes}，
        #    不转的话卡片上的主播头像全是空白。
        #    并发拉（最多 40 个），单个失败不影响其它。
        medal_faces: dict[int, bytes] = {}
        face_urls = {
            m.uid: m.face
            for m in result.medals
            if m.uid and m.face
        }
        if face_urls:
            async def _one(uid: int, url: str):
                try:
                    data = await self._fetch_bytes(url)
                    if data:
                        medal_faces[uid] = data
                except Exception:  # noqa: BLE001
                    pass  # 单个头像失败不影响整体

            try:
                import asyncio as _aio
                await _aio.gather(*[
                    _one(uid, url) for uid, url in list(face_urls.items())[:40]
                ])
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[bili_live] 粉丝牌头像批量拉取异常: {e}")
            logger.debug(f"[bili_live] 粉丝牌头像拉到 {len(medal_faces)}/{len(face_urls)} 个")

        # ④ 渲染成图
        try:
            png = render_medal_card(
                result,
                avatar_data=avatar_data,
                medal_faces=medal_faces,
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[bili_live] 渲染失败: {e}", exc_info=True)
            png = None

        u = result.user
        if png:
            import base64 as _b64
            from astrbot.api.message_components import Image as ImageComp
            yield event.chain_result([
                ImageComp.fromBase64(_b64.b64encode(png).decode()),
            ])
            return

        # 渲染失败就退回文字
        lines = [
            f"{u.name}  UID {u.uid}",
            f"粉丝 {self._fmt_num(u.fans)}  关注 {self._fmt_num(result.follow_total)}",
            f"粉丝牌 {result.medal_total} 个",
        ]
        if result.state_text:
            lines.append(f"状态：{result.state_text}")
        yield event.plain_result("\n".join(lines))

    # ───────── 工具 ─────────

    @staticmethod
    def _fmt_num(n) -> str:
        """数字转易读格式：1748125 -> 174.8万，1234 -> 1234。"""
        try:
            v = float(n or 0)
        except (TypeError, ValueError):
            return "0"
        if v >= 1e8:
            return f"{v / 1e8:.1f}".rstrip("0").rstrip(".") + "亿"
        if v >= 1e4:
            return f"{v / 1e4:.1f}".rstrip("0").rstrip(".") + "万"
        return f"{int(v)}"

    def _strip_cmd(self, message_str: str) -> str:
        """去掉命令前缀，返回剩余参数。"""
        raw = (message_str or "").strip()
        if raw.startswith("/"):
            return raw.split(None, 1)[1].strip() if " " in raw else ""
        if " " in raw:
            return raw.split(None, 1)[1].strip()
        return raw

    async def _resolve_target(self, client: XixiClient, body: str) -> tuple[int, str]:
        """把「房间号」或「主播名字」解析成 (room_id, 显示名)。

        ⚠️ 不接受 UID（2026-11-30 统一）
        ─────────────────────────────────────────────
        房间号和 UID 都是纯数字，无法从输入区分。
        早期实现「数字先当房间号、查不到再当 UID」，
        会把真人 UID 误解析成别人的房间。

        现在按指令体系严格分开：
          · 房间类指令（/查直播 /添加监听 /查盲盒 /查直播记录）
              纯数字 = 房间号；非数字 = 主播名字
          · 订阅类指令（/B站订阅 /取消订阅）
              纯数字 = UID；非数字 = 主播名字

        纯数字若不是已监听房间号，直接报错并提示改用 UID 类指令。
        """
        rooms = await client.get_rooms()
        tracked_rooms = {
            int(r.get("roomId") or 0) for r in rooms if isinstance(r, dict)
        }

        body = body.strip()

        # ── 纯数字：只当房间号 ──
        if body.isdigit():
            n = int(body)
            if n not in tracked_rooms:
                # 不在已监听列表 → 明确报错，不做 UID 兜底
                return 0, ""
            name = ""
            try:
                name = await self._peek_anchor_name(client, n, rooms)
            except Exception:  # noqa: BLE001
                name = ""
            return n, name

        # ── 非数字：当主播名字 ──
        rid, uname = await client.find_local_by_name(body)
        if rid:
            return rid, uname or body
        rid2, uname2, _uid2 = await client.search_anchor_by_name(body)
        if rid2:
            return rid2, uname2 or body
        return 0, ""

    async def _peek_anchor_name(
        self, client: XixiClient, room_id: int, rooms: list | None = None
    ) -> str:
        """在正式拉数据前，先快速取主播名（用于提示语）。

        优先级：
          1. 汐汐 /rooms 里的 anchor.uname（最快，无外网）
          2. B 站官方 Master/info
        拿不到就返回空字符串。
        """
        try:
            # 1. 本地房间列表
            if rooms is None:
                rooms = await client.get_rooms()
            for r in rooms:
                if not isinstance(r, dict):
                    continue
                try:
                    if int(r.get("roomId") or 0) != int(room_id):
                        continue
                except (TypeError, ValueError):
                    continue
                a = r.get("anchor") or {}
                nm = str(a.get("uname") or "").strip()
                if nm:
                    return nm

            # 2. B 站官方：先查房间拿 uid，再查主播信息
            info = await client.get_room_info(room_id)
            if info:
                uid = int(info.get("uid") or 0)
                if uid:
                    mi = await client.get_master_info(uid)
                    if mi:
                        nm = str((mi.get("info") or {}).get("uname") or "").strip()
                        if nm:
                            return nm
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[bili_live] 预取主播名失败: {exc}")
        return ""

    async def _fetch_bytes(self, url: str) -> bytes | None:
        try:
            import aiohttp
        except ImportError:
            return None
        try:
            tmo = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=tmo) as sess:
                async with sess.get(
                    url,
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Referer": "https://live.bilibili.com/",
                    },
                ) as resp:
                    if resp.status == 200:
                        return await resp.read()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[bili_live] 头像下载失败: {exc}")
        return None

