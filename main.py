# main.py
import asyncio
import hashlib
import json
import uuid
from datetime import datetime
from functools import wraps

from werkzeug.exceptions import BadRequest

from astrbot.api.star import Star, Context
from astrbot.core import logger
from astrbot.core.config.astrbot_config import AstrBotConfig

# ── 热重启修复：恢复监听 socket 的 FD_CLOEXEC ──────────────────────────────
# hypercorn 为支持多 worker 在 _create_sockets 里对监听 socket 显式
# sock.set_inheritable(True)（去掉 FD_CLOEXEC，见 hypercorn/config.py）。
# AstrBot 热重启用 os.execv 替换进程映像（process_restart.py），无 FD_CLOEXEC
# 的 fd 会被原样带进新进程：6186 监听 socket 成为孤儿（仍在 LISTEN 但无人
# accept），新进程重新 bind 报 EADDRINUSE → 「端口在、服务死」。
# 这里 monkey-patch 恢复 FD_CLOEXEC，exec 时由内核自动关闭该 socket。
import socket as _socket

import hypercorn.config as _hypercorn_config

_orig_create_sockets = getattr(
    _hypercorn_config.Config._create_sockets, "_botapi_original",
    _hypercorn_config.Config._create_sockets,
)


def _patched_create_sockets(self, binds, type_=_socket.SOCK_STREAM):
    socks = _orig_create_sockets(self, binds, type_)
    for s in socks:
        try:
            s.set_inheritable(False)
        except Exception:
            pass
    return socks


_patched_create_sockets._botapi_original = _orig_create_sockets
_hypercorn_config.Config._create_sockets = _patched_create_sockets


# AstrBot 4.26 把 Response 类（astrbot.dashboard.routes.route）改为
# astrbot.dashboard.responses 的模块级 ok()/error() 函数。这里做兼容 shim，
# 4.26+ 走新函数、4.25.x 回退旧类，调用点仍沿用 Response().ok(...).__dict__ 形式。
try:
    from astrbot.dashboard.responses import ok as _ok_fn, error as _error_fn
    _RESP_NEW = True
except ImportError:  # 4.25.x
    from astrbot.dashboard.routes.route import Response as _OldResponse
    _RESP_NEW = False


class _RespObj:
    """把 dict 包成对象，使其 __dict__ == 该 dict（模拟旧 Response 实例的 .__dict__）。"""
    def __init__(self, d):
        self.__dict__.update(d)


class Response:
    if _RESP_NEW:
        def ok(self, data=None, message=None):
            return _RespObj(_ok_fn(data, message))

        def error(self, message, data=None):
            return _RespObj(_error_fn(message, data))
    else:
        def ok(self, data=None, message=None):
            return _OldResponse().ok(data, message)

        def error(self, message, data=None):
            return _OldResponse().error(message)


from .adapter import active_platform_ids
from .runtime import runtime
from .routes import json_body, valid_string


def admin_json(handler):
    """FastAPI's plugin bridge expects a response dict, even on invalid JSON."""
    @wraps(handler)
    async def wrapped(self, *args, **kwargs):
        try:
            data = await json_body()
        except BadRequest:
            return Response().error("请求体须为 JSON 对象").__dict__
        return await handler(self, *args, data=data, **kwargs)
    return wrapped


class BotApiStar(Star):
    # 类级服务器 task：插件激活时由 AstrBot 以类级静态调用 Star.initialize() 拉起，
    # 禁用时 Star.terminate() 停服。放类级（非实例）是因为 initialize/terminate 是类方法。
    _server_task = None

    def __init__(self, context: Context, config=None):
        super().__init__(context, config)
        rt = runtime()
        rt.context = context
        rt.conversation_manager = context.conversation_manager
        rt.message_history_manager = context.message_history_manager
        # 插件配置（插件配置页可编辑 host/port），AstrBotConfig 是 dict 子类
        if isinstance(config, AstrBotConfig):
            from .plugin_conf import use_config
            use_config(config)
        P = "astrbot_plugin_botapi"
        context.register_web_api(f"/{P}/stats", self._stats, ["GET"], "统计")
        context.register_web_api(f"/{P}/accounts", self._accounts, ["GET"], "账户列表")
        context.register_web_api(f"/{P}/accounts", self._create, ["POST"], "新增账户")
        context.register_web_api(
            f"/{P}/accounts/<token_hash>/delete", self._delete, ["POST"], "删除账户"
        )
        context.register_web_api(
            f"/{P}/accounts/<token_hash>/bind", self._bind, ["POST"], "绑定机器人"
        )
        context.register_web_api(
            f"/{P}/accounts/<token_hash>/unbind", self._unbind, ["POST"], "解绑机器人"
        )
        context.register_web_api(
            f"/{P}/accounts/<token_hash>/status", self._toggle, ["POST"], "启停账户"
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>/disconnect",
            self._disconnect,
            ["POST"],
            "断开会话",
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>/clear",
            self._clear,
            ["POST"],
            "清空历史",
        )
        context.register_web_api(
            f"/{P}/accounts/<token_hash>/export", self._export, ["POST"], "导出历史"
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>/chat", self._chat, ["POST"], "会话对话"
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>/history", self._history, ["POST"], "会话历史"
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>", self._sessions_web, ["GET"], "会话列表"
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>", self._create_session_web, ["POST"], "新建会话"
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>/<sid>/rename",
            self._rename_session_web,
            ["POST"],
            "重命名会话",
        )
        context.register_web_api(
            f"/{P}/sessions/<token_hash>/<sid>/delete",
            self._delete_session_web,
            ["POST"],
            "删除会话",
        )
        context.register_web_api(
            f"/{P}/platforms", self._platforms, ["GET"], "平台列表"
        )

    # ── 生命周期：AstrBot 以类级静态调用 Star.initialize()/terminate()（纯插件自管）──

    @classmethod
    async def initialize(cls):
        """插件激活时由 AstrBot 调用（star_cls.initialize()）。自建 adapter + 自起服务器。"""
        if runtime().adapter is not None:
            return                          # 已起过（重载等）
        rt = runtime()
        from .plugin_conf import get_host, get_port
        from .adapter import BotApiAdapter
        try:
            adapter = BotApiAdapter(
                {"id": "botapi", "_star_managed": True, "host": get_host() or "0.0.0.0",
                 "port": get_port() or 9000},
                {}, rt.context.get_event_queue())
        except Exception:
            rt.adapter = None               # 构造中途异常复位，允许重试
            raise
        rt.adapter = adapter
        def server_stopped(task):
            if rt.adapter is adapter:
                rt.adapter = None
            if not task.cancelled() and (exc := task.exception()):
                logger.error("[BotAPI] server stopped: %s", exc)

        cls._server_task = asyncio.create_task(adapter.run())
        cls._server_task.add_done_callback(server_stopped)

    @classmethod
    async def terminate(cls):
        """插件禁用/重载时由 AstrBot 调用。停服务器 + 复位 runtime。"""
        adapter = runtime().adapter
        if adapter is not None:
            await adapter.shutdown()
        task = getattr(cls, "_server_task", None)
        if task is not None:
            task.cancel()
            try:
                await asyncio.gather(task, return_exceptions=True)
            except Exception:
                pass
            cls._server_task = None

    # ── helpers ──

    def sync_active_platforms(self, platform_ids):
        """注入活跃平台集合到 adapter（供 binding_platform_for 校验目标平台是否在运行）。

        启动时序：plugin_manager.reload() 先于 platform_manager.initialize()，
        故 Star 初始化时 adapter 尚为 None；此方法由外部在平台就绪后延迟调用，
        为空时静默跳过（不抛异常）。
        """
        adapter = runtime().adapter
        if adapter is not None:
            adapter._active_platforms = set(platform_ids)

    def _refresh_active_platforms(self):
        """从 PlatformManager 拉取活跃平台并注入 adapter._active_platforms。

        生产路径：binding_platform_for 依赖 adapter._active_platforms 判定绑定是否生效，
        而该集合在 adapter __init__ 为空、又没有调用方填充时，会导致每次绑定都静默回退
        （pid 不在空集 → 返回 None）。此方法在需要准确活跃平台的入口（platforms/stats/bind）
        惰性调用：platform_manager 未就绪或 adapter 未就绪时静默跳过。
        """
        adapter = runtime().adapter
        if adapter is None:
            return
        pm = getattr(self.context, "platform_manager", None)
        if pm is None:
            return
        adapter._active_platforms = active_platform_ids(pm)

    @staticmethod
    def _hash_tok(t):
        return hashlib.sha256(t.encode()).hexdigest()[:16]

    @staticmethod
    def _preview(t):
        return f"{t[:4]}...{t[-4:]}" if len(t) > 12 else "***"

    def _persist_tokens(self, adapter, new_tokens):
        """写插件配置 tokens + 更新运行时缓存 + 落盘。"""
        from .plugin_conf import save
        save(tokens=new_tokens)
        adapter.cfg.tokens = list(new_tokens)

    # ── _do_* helpers（纯逻辑，可直接测试）──

    async def _do_stats(self):
        self._refresh_active_platforms()
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        from . import sessions as _sessions

        per = []
        for token in adapter.cfg.tokens or []:
            platform_id, tok = _sessions.bound_conversation_umo(adapter, token,
                                                                _sessions.DEFAULT_SESSION_ID)
            umo = f"{platform_id}:FriendMessage:{tok}"
            msg_count = 0
            try:
                cid = await rt.conversation_manager.get_curr_conversation_id(umo)
                if cid:
                    conv = await rt.conversation_manager.get_conversation(umo, cid)
                    if conv and conv.history:
                        msg_count = len(json.loads(conv.history))
            except Exception:
                pass
            sse = _sessions.sse_queues_for(adapter, token)
            per.append({
                "token_preview": self._preview(token),
                "token_hash": self._hash_tok(token),
                "bound_platform": adapter.binding_platform_for(token),   # 仅有效绑定（平台活跃/启用）才显示
                "online": bool(sse),
                "sse_connections": len(sse),
                "message_count": msg_count,
                "last_active": adapter._last_active.get(token),
            })
        return Response().ok({
            "total_accounts": len(per),
            "total_online": sum(1 for a in per if a["online"]),
            "total_messages": sum(a["message_count"] for a in per),
            "per_account": per,
        }).__dict__

    async def _do_create(self, token=None):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        from .plugin_conf import get_tokens
        if token not in (None, "") and (not valid_string(token, 4096)
                or token != token.strip() or not token.isprintable() or ":" in token):
            return Response().error("无效的 Token").__dict__
        token = token or uuid.uuid4().hex
        toks = list(get_tokens())
        if token not in toks:
            toks.append(token)
            self._persist_tokens(adapter, toks)
        return Response().ok({"token": token, "message": "账户创建成功"}).__dict__

    async def _do_delete(self, token_hash):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        from .plugin_conf import get_tokens, get_bindings, load_plugin_conf, save
        target = next(
            (t for t in get_tokens() if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        toks = [t for t in get_tokens() if t != target]
        disabled = adapter._disabled_tokens - {target}
        save(tokens=toks, disabled_tokens=sorted(disabled),
             bindings=[b for b in get_bindings() if b["token"] != target],
             sessions=[s for s in load_plugin_conf().get("sessions", []) if s["token"] != target])
        adapter.cfg.tokens = toks
        adapter._disabled_tokens = disabled
        adapter._last_active.pop(target, None)
        from . import sessions as _sessions

        for q in _sessions.sse_queues_for(adapter, target):
            adapter._put(q, None)
        # 逐个 scoped key 清理（token 及 token:*），保留旧默认行为
        for key in list(adapter._sse_clients):
            if key == target or key.startswith(f"{target}:"):
                adapter._sse_clients.pop(key, None)
        if hasattr(adapter, "_token_to_origin"):
            adapter._token_to_origin.pop(target, None)
        return Response().ok({"message": "账户已删除"}).__dict__

    async def _do_toggle(self, token_hash, disabled):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from .plugin_conf import save
        current = adapter._disabled_tokens
        updated = current | {target} if disabled else current - {target}
        save(disabled_tokens=sorted(updated))
        adapter._disabled_tokens = updated
        if disabled:
            from . import sessions as _sessions

            for q in _sessions.sse_queues_for(adapter, target):
                adapter._put(q, None)
            for key in list(adapter._sse_clients):
                if key == target or key.startswith(f"{target}:"):
                    adapter._sse_clients.pop(key, None)
        return Response().ok({"message": "状态已更新"}).__dict__

    async def _do_disconnect(self, token_hash):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到会话").__dict__
        from .models import SSEEvent
        from . import sessions as _sessions

        for q in _sessions.sse_queues_for(adapter, target):
            adapter._put(
                q,
                SSEEvent(
                    "error",
                    {"code": "SESSION_KICKED", "message": "管理员已断开此会话"},
                ),
            )
        for key in list(adapter._sse_clients):
            if key == target or key.startswith(f"{target}:"):
                adapter._sse_clients.pop(key, None)
        return Response().ok({"message": "会话已断开"}).__dict__

    async def _do_clear(self, token_hash, session_id=""):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到会话").__dict__
        from . import sessions as _sessions

        try:
            sid = _sessions.resolve_sid(adapter, target, session_id)
        except LookupError:
            return Response().error("未找到会话").__dict__
        platform_id, tok = _sessions.bound_conversation_umo(adapter, target, sid)
        await rt.conversation_manager.new_conversation(f"{platform_id}:FriendMessage:{tok}")
        return Response().ok({"message": "历史已清除"}).__dict__

    async def _do_export(self, token_hash, fmt):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from .history import get_export_rows, to_markdown
        rows = await get_export_rows(adapter.platform_id, target)
        meta = {
            "token_preview": self._preview(target),
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(rows),
        }
        safe_title = f"token-{token_hash}"
        if fmt == "json":
            content = json.dumps(rows, ensure_ascii=False, indent=2)
            return Response().ok({
                "content": content,
                "filename": f"botapi-history-{safe_title}.json",
                "mime": "application/json",
            }).__dict__
        if fmt == "md":
            content = to_markdown(rows, meta)
            return Response().ok({
                "content": content,
                "filename": f"botapi-history-{safe_title}.md",
                "mime": "text/markdown",
            }).__dict__
        return Response().error("不支持的格式，可选 md 或 json").__dict__

    async def _do_chat(self, token_hash, text, session_id=""):
        """管理页直接对话：以该 token 身份注入同一会话（与手机端 /message 共享）。
        消息经 commit_event 进 LLM pipeline，更新 conversation_manager；回复轮询
        sessions/<hash>/history 取（读 conversation_manager）。session_id 指定
        分会话（默认会话为空）。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        if not valid_string(text, 1_000_000) or not text.strip():
            return Response().error("消息不能为空").__dict__
        from .routes import submit_inbound

        try:
            message_id = await submit_inbound(adapter, target, text, session_id=session_id)
        except LookupError:
            return Response().error("未找到会话").__dict__
        return Response().ok({"message_id": message_id}).__dict__

    async def _do_history(self, token_hash, since=None, limit=50, session_id=""):
        """管理页拉某账户/会话历史。读 conversation_manager（LLM 真实对话上下文，
        稳定可用），不读 platform_message_history（部分 4.26 环境 insert 不落表）。
        前端全量重绘，since 仅作兼容占位。session_id 指定分会话，
        缺省取默认会话。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from .history import get_conversation_messages
        from . import sessions as _sessions

        try:
            sid = _sessions.resolve_sid(adapter, target, session_id)
        except LookupError:
            return Response().error("未找到会话").__dict__
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError, OverflowError):
            return Response().error("无效的 limit").__dict__
        platform_id, tok = _sessions.bound_conversation_umo(adapter, target, sid)
        msgs = await get_conversation_messages(rt, platform_id, tok, limit)
        return Response().ok({"messages": msgs, "has_more": False}).__dict__

    async def _do_sessions(self, token_hash):
        """某账户（token_hash）的会话列表，默认会话在最前。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from . import sessions as _sessions

        return Response().ok({
            "sessions": _sessions.sessions_list(adapter, target),
            "default_id": _sessions.DEFAULT_SESSION_ID,
        }).__dict__

    async def _do_create_session(self, token_hash, name):
        """为某账户新建会话。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from . import sessions as _sessions
        import time as _time

        raw_name = (name or "").strip() if isinstance(name, str) else ""
        if not raw_name or not valid_string(raw_name, 1024):
            return Response().error("会话名称不能为空").__dict__
        cur = _sessions.sessions_list(adapter, target)
        if len(cur) >= _sessions.MAX_SESSIONS:
            return Response().error("会话数量已达上限").__dict__
        new = {"id": uuid.uuid4().hex[:12], "name": raw_name,
               "created_at": int(_time.time())}
        cur.append(new)
        _sessions.save_sessions(adapter, target, cur)
        return Response().ok({"session": new}).__dict__

    async def _do_rename_session(self, token_hash, sid, name):
        """重命名某账户的某会话。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from . import sessions as _sessions

        raw_name = (name or "").strip() if isinstance(name, str) else ""
        if not raw_name or not valid_string(raw_name, 1024):
            return Response().error("会话名称不能为空").__dict__
        cur = _sessions.sessions_list(adapter, target)
        for x in cur:
            if x["id"] == sid:
                x["name"] = raw_name
                _sessions.save_sessions(adapter, target, cur)
                return Response().ok({"message": "会话已重命名"}).__dict__
        return Response().error("未找到会话").__dict__

    async def _do_delete_session(self, token_hash, sid):
        """删除某账户的某会话（默认会话不可删）。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        target = next(
            (t for t in (adapter.cfg.tokens or []) if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        from . import sessions as _sessions

        if sid == _sessions.DEFAULT_SESSION_ID:
            return Response().error("默认会话不可删除").__dict__
        if not any(x["id"] == sid for x in _sessions.sessions_list(adapter, target)):
            return Response().error("未找到会话").__dict__
        try:
            await _sessions.delete_session(adapter, target, sid)
        except _sessions.SessionDeleteError:
            return Response().error("会话删除失败，请稍后重试").__dict__
        return Response().ok({"message": "会话已删除"}).__dict__

    async def _do_platforms(self):
        """返回当前可绑定的活跃平台 id 列表（绑定下拉用）。"""
        self._refresh_active_platforms()
        rt = runtime()
        adapter = rt.adapter
        self_id = adapter.platform_id if adapter is not None else None
        platforms = []
        if adapter is not None:
            active = getattr(adapter, "_active_platforms", None)
            if active:
                platforms = [p for p in sorted(active) if p != self_id]
        return Response().ok({"platforms": platforms}).__dict__

    async def _do_bind(self, token_hash, platform_id):
        """绑定 token → 目标平台（多机器人路由）。校验目标在活跃集合。"""
        self._refresh_active_platforms()
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        from .plugin_conf import get_tokens
        target = next(
            (t for t in get_tokens() if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        if not platform_id:
            return Response().error("platform_id 不能为空").__dict__
        active = getattr(adapter, "_active_platforms", None)
        if not isinstance(platform_id, str) or not active or platform_id not in active:
            return Response().error("目标平台不在活跃集合").__dict__
        adapter.bind_token(target, platform_id)
        return Response().ok({"message": "绑定成功"}).__dict__

    async def _do_unbind(self, token_hash):
        """解绑 token（恢复默认单机路由）。"""
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        from .plugin_conf import get_tokens
        target = next(
            (t for t in get_tokens() if self._hash_tok(t) == token_hash),
            None,
        )
        if not target:
            return Response().error("未找到账户").__dict__
        adapter.unbind_token(target)
        return Response().ok({"message": "已解绑"}).__dict__

    # ── register_web_api handlers（薄封装：取参→调 _do_*）──

    async def _stats(self):
        return await self._do_stats()

    async def _accounts(self):
        rt = runtime()
        adapter = rt.adapter
        if not adapter:
            return Response().error("适配器未就绪").__dict__
        from . import sessions as _sessions

        accs = [
            {
                "token_preview": self._preview(t),
                "token_hash": self._hash_tok(t),
                "enabled": t not in adapter._disabled_tokens,
                "bound_platform": adapter.binding_platform_for(t),
                "online": bool(_sessions.sse_queues_for(adapter, t)),
                "sse_connections": len(_sessions.sse_queues_for(adapter, t)),
                "last_active": adapter._last_active.get(t),
            }
            for t in (adapter.cfg.tokens or [])
        ]
        return Response().ok({"accounts": accs, "total": len(accs)}).__dict__

    @admin_json
    async def _create(self, *, data):
        token = data.get("token")
        return await self._do_create(token)

    async def _delete(self, token_hash):
        return await self._do_delete(token_hash)

    @admin_json
    async def _toggle(self, token_hash, *, data):
        if not isinstance(data.get("disabled"), bool):
            return Response().error("无效的 disabled").__dict__
        return await self._do_toggle(token_hash, disabled=data["disabled"])

    async def _disconnect(self, token_hash):
        return await self._do_disconnect(token_hash)

    @admin_json
    async def _clear(self, token_hash, *, data):
        session_id = data.get("session_id", "")
        return await self._do_clear(token_hash, session_id)

    @admin_json
    async def _export(self, token_hash, *, data):
        fmt = data.get("format", "md")
        return await self._do_export(token_hash, fmt)

    @admin_json
    async def _chat(self, token_hash, *, data):
        text = data.get("text", "")
        session_id = data.get("session_id", "")
        return await self._do_chat(token_hash, text, session_id)

    @admin_json
    async def _history(self, token_hash, *, data):
        # 用 POST+body（与 export/chat 同构），避开 bridge apiGet 的 query/params 路径
        # （sandbox iframe null-origin 下 apiGet+query 会让父外壳 postMessage 失败）。
        since = data.get("since")
        limit = data.get("limit", 50)
        session_id = data.get("session_id", "")
        return await self._do_history(token_hash, since, limit, session_id)

    async def _sessions_web(self, token_hash):
        return await self._do_sessions(token_hash)

    @admin_json
    async def _create_session_web(self, token_hash, *, data):
        name = data.get("name", "")
        return await self._do_create_session(token_hash, name)

    @admin_json
    async def _rename_session_web(self, token_hash, sid, *, data):
        name = data.get("name", "")
        return await self._do_rename_session(token_hash, sid, name)

    async def _delete_session_web(self, token_hash, sid):
        return await self._do_delete_session(token_hash, sid)

    async def _platforms(self):
        return await self._do_platforms()

    @admin_json
    async def _bind(self, token_hash, *, data):
        platform_id = data.get("platform_id", "")
        return await self._do_bind(token_hash, platform_id)

    async def _unbind(self, token_hash):
        return await self._do_unbind(token_hash)
