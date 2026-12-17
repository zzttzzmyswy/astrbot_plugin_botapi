# adapter.py
import asyncio
import time
import uuid
from collections import defaultdict
from pathlib import Path

from astrbot.api.platform import (register_platform_adapter, Platform,
    PlatformMetadata, AstrBotMessage, MessageMember, MessageType)
from astrbot.api.event import MessageChain
from astrbot.core import astrbot_config, logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.metrics import Metric

from .models import BotApiConfig, SSEEvent
from .serializer import MessageSerializer
from .runtime import runtime
from . import sessions as _sessions


def active_platform_ids(manager):
    ids = set()
    for inst in manager.platform_insts:
        try:
            pid = inst.meta().id if hasattr(inst, "meta") else inst.config.get("id")
        except Exception:
            continue
        if pid and pid != "botapi":
            ids.add(pid)
    return ids


@register_platform_adapter(
    "botapi",
    "BotAPI 自定义移动端适配器 — 一人一 Bot 极简移动端接入，支持弱网断连恢复",
    # 模板须非空：AstrBot config_service 用 `if not platform.default_config_tmpl: continue`
    # 跳过空模板，空 dict 会导致新建平台下拉看不到 botapi。tokens 不入模板
    # （账户注册表在插件配置，靠 _star_managed 分支区分布建流程，无则回落条目模式）。
    default_config_tmpl={"id": "botapi", "type": "botapi", "enable": False},
    adapter_display_name="BotAPI 移动端",
    support_streaming_message=True,
)
class BotApiAdapter(Platform):
    def __init__(self, platform_config, platform_settings, event_queue) -> None:
        super().__init__(platform_config, event_queue)
        self.platform_id = platform_config.get("id", "botapi")
        # _shutdown 需在 _is_entry 分支前设置：条目模式的 run() 返回 _shutdown.wait()。
        self._shutdown = asyncio.Event()
        self._is_entry = not platform_config.get("_star_managed")
        if self._is_entry:
            # 条目模式：极简占位壳，仅记录 id 作为绑定目标。不建 app、不设 runtime、不读插件配置。
            return
        # 插件模式：完整初始化
        self.client_self_id = uuid.uuid4().hex
        self.cfg = BotApiConfig(tokens=[], sessions={})
        self._token_to_origin: dict = {}
        self._sse_clients: dict = defaultdict(list)
        self._active_platforms: set = set()
        self._last_active: dict = {}
        self._uploaded_files: dict = {}
        self._upload_dir = Path(astrbot_config.get("data_path") or get_astrbot_data_path()) / "botapi_uploads"
        self._upload_dir.mkdir(parents=True, exist_ok=True)
        self._media_enabled = bool(astrbot_config.get("callback_api_base"))
        self._serializer = MessageSerializer(_media_enabled=self._media_enabled)
        from quart import Quart
        self.app = Quart(__name__)
        from .routes import _setup_routes
        self._setup_routes = lambda: _setup_routes(self)
        self._setup_routes()
        from .plugin_conf import load_plugin_conf, get_tokens, get_host, get_port
        self._conf = load_plugin_conf()
        self._host = get_host() or "0.0.0.0"
        self._port = get_port() or 9000
        self._migrate_accounts()
        self.cfg.tokens = get_tokens()
        self._disabled_tokens = set(self._conf.get("disabled_tokens") or [])
        runtime().adapter = self

    def _migrate_accounts(self):
        """只执行一次 v3.0.3 旧配置迁移，避免重启时复活已禁用平台或已删账户。"""
        from .plugin_conf import load_plugin_conf, get_tokens, save
        platforms = astrbot_config.get("platform")
        if not isinstance(platforms, list) or load_plugin_conf().get("accounts_migrated"):
            return
        entries = [p for p in platforms if p.get("type") == "botapi"]
        if not entries:
            return
        tokens = get_tokens()
        migrated = None
        if not tokens:
            migrated = next((p for p in entries if p.get("id") == "botapi" and p.get("tokens")), None)
            if migrated:
                tokens = list(migrated["tokens"])
        # Persist credentials before removing them from the old config.
        save(tokens=tokens, accounts_migrated=True)
        if migrated:
            migrated.pop("tokens")
        for entry in entries:
            for key in ("botapi_bindings", "nicknames", "host", "port", "sessions"):
                entry.pop(key, None)
            entry["enable"] = True
        if getattr(astrbot_config, "save_config", None):
            astrbot_config.save_config()

    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            name="botapi",
            description="BotAPI 自定义移动端适配器",
            id=self.platform_id,
            adapter_display_name="BotAPI 移动端",
            support_streaming_message=True,
            support_proactive_message=True,
        )

    def run(self):
        if self._is_entry:
            # 条目模式：仅等 shutdown（占位壳，不建 server）。
            return self._shutdown.wait()
        # 插件模式：host/port 来自插件配置（插件配置页）。服务器生命周期由 Star 拉起。
        return self.app.run_task(host=self._host, port=self._port,
                                 shutdown_trigger=self._shutdown.wait)

    async def terminate(self) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        self._shutdown.set()
        if getattr(self, "_is_entry", False):
            return
        if runtime().adapter is self:
            runtime().adapter = None
        for token, queues in list(self._sse_clients.items()):
            for q in queues:
                self._put(q, None)

    async def send_by_session(self, session, message_chain) -> None:
        if getattr(self, "_is_entry", False):
            # 条目占位壳：无 SSE 客户端/序列化器（__init__ 早退），本身无法投递。
            # AstrBot context.send_message 按 platform.meta().id 在 platform_insts 找
            # 回复目标，绑定账户 UMO 前缀 = 条目 id → 命中的是壳实例。转发到插件实例
            # （跑服务器、持有 SSE 客户端），否则主动消息被基类 no-op 静默丢弃。
            # PlatformManager may retain the shell across a plugin module reload.
            from .runtime import runtime as current_runtime
            rt_adapter = current_runtime().adapter
            if rt_adapter is not None and rt_adapter is not self:
                await rt_adapter.send_by_session(session, message_chain)
            else:
                logger.warning("[BotAPI] server unavailable for proactive delivery")
            return
        # 原 Platform.send_by_session 的指标埋点（去 Platform 继承后自实现）：
        # create_task 调度 Metric.upload（不阻塞本次发送）。
        asyncio.create_task(
            Metric.upload(msg_event_tick=1, adapter_name=self.meta().name)
        )
        # session.session_id 是 MessageSession 的第三段（裸 scoped key）：
        # 默认会话="{token}"，分会话="{token}:{sid}"（完整 umo 由 __str__ 拼前缀）。
        sess_id = session.session_id
        # 绑定平台 UMO：第三段带 botapi_ 前缀 → 反向解析回 botapi token
        if sess_id.startswith("botapi_") and getattr(session, "platform_name", None) != self.platform_id:
            sess_id = sess_id[len("botapi_"):]
        tokens = getattr(getattr(self, "cfg", None), "tokens", [])
        token, sep, sid = sess_id.rpartition(":")
        if not sep or sess_id in tokens:
            token, sid = sess_id, "default"
        mid = f"botapi_proactive_{uuid.uuid4().hex[:12]}"
        payload = await self._serializer.serialize_chain(message_chain, None)
        scoped = _sessions.scoped_key_for(self, token, sid)
        evt = SSEEvent("message", {**payload, "message_id": mid, "streaming": False, "final": True,
                                   "session_id": "" if sid == "default" else sid})
        await self._broadcast_to(scoped, evt)
        await self._push_media(message_chain, token, mid, sid)
        # 主动消息（定时提醒等）同样落 platform_message_history：否则只存在于
        # 当时在线的 SSE 连接里，断线期间错过或其它设备都无法经 /history 补回。
        # （AstrBot 的 context.send_message 只为群聊落历史，botapi 是私聊。）
        text = payload.get("content", "")
        if text:
            from . import history as _history
            await _history.persist_assistant_text(scoped, mid, text, kind="final")

    # ── 非阻塞 SSE 投递（spec §4.2）──
    def _put(self, q: asyncio.Queue, evt):
        if evt is None or evt.event_type == "error":
            # Revoke immediately, even if a slow device has queued private data.
            while not q.empty():
                q.get_nowait()
        try:
            q.put_nowait(evt)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(evt)
            except Exception:
                pass

    async def _broadcast_to(self, token: str, evt: SSEEvent):
        for q in list(self._sse_clients.get(token, [])):
            self._put(q, evt)

    async def _push_media(self, chain, token: str, message_id: str, sid="default"):
        if chain is None:
            return
        scoped = _sessions.scoped_key_for(self, token, sid)
        queues = list(self._sse_clients.get(scoped, []))
        for comp in (chain.chain or []):
            ct = comp.type.value.lower() if hasattr(comp.type, "value") else str(comp.type).lower()
            if ct not in ("image", "record", "file", "video"):
                continue
            mtype = {"image": "image", "record": "audio", "file": "file", "video": "file"}[ct]
            for q in queues:   # 每队列铸独立 token
                url = await self._serializer._media_url(comp)
                if not url:
                    continue
                name = getattr(comp, "name", None) or ("video.mp4" if ct == "video" else "file")
                data = {"message_id": message_id, "type": mtype,
                        "content": ({"name": name, "url": url}
                                    if mtype == "file" else url),
                        "streaming": False, "final": False, "timestamp": int(time.time()),
                        "session_id": "" if sid == "default" else sid}
                self._put(q, SSEEvent("message", data))

    # ── token→platform 绑定（多机器人）──
    # 绑定存插件配置 bindings 列表（[{token, platform_id}]，一对一）。全局数据不存
    # 平台条目（update_bot 会整体覆盖导致丢失）。插件做 token→平台索引，
    # 平台→abconf 路由交给 AstrBot（用户在配置文件管理页配 umop_config_routing）。

    def commit_event(self, event) -> None:
        self._event_queue.put_nowait(event)

    def binding_platform_for(self, token: str) -> str | None:
        """返回 token 绑定的 platform_id；未绑定或平台不活跃返回 None。"""
        from .plugin_conf import get_bindings
        pid = None
        for item in get_bindings():
            if item.get("token") == token and item.get("platform_id"):
                pid = item["platform_id"]
                break
        if not pid:
            return None
        pm = getattr(runtime().context, "platform_manager", None)
        if pm is not None:
            return pid if pid in active_platform_ids(pm) else None
        active = getattr(self, "_active_platforms", None)
        if active is not None and active:
            return pid if pid in active else None
        try:
            for p in astrbot_config.get("platform", []):
                if p.get("id") == pid:
                    return pid if p.get("enable") else None
        except Exception:
            pass
        return None

    def unbind_token(self, token: str) -> None:
        """从插件配置 bindings 移除该 token 条目；有变更才落盘。"""
        from .plugin_conf import get_bindings, save
        binds = [b for b in get_bindings() if b.get("token") != token]
        if len(binds) != len(get_bindings()):
            save(bindings=binds)

    def bind_token(self, token: str, platform_id: str) -> None:
        """绑定 token → 目标平台（含 botapi 条目）：先移除旧条目（一对一），再追加。"""
        from .plugin_conf import get_bindings, save
        binds = [b for b in get_bindings() if b.get("token") != token]
        binds.append({"token": token, "platform_id": platform_id})
        save(bindings=binds)
