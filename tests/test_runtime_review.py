import asyncio
import importlib
from types import SimpleNamespace

import pytest
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot_plugin_botapi import adapter, main, plugin_conf, routes
from astrbot_plugin_botapi.runtime import runtime
from astrbot_plugin_botapi.serializer import MessageSerializer


@pytest.fixture
def star(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(adapter, "astrbot_config", {"platform": []})
    monkeypatch.setattr(plugin_conf, "_conf", None)
    cfg = plugin_conf.load_plugin_conf()
    plugin_conf.set_tokens(["a", "botapi_a"])
    plugin_conf.save()
    ctx = SimpleNamespace(
        conversation_manager=None,
        message_history_manager=None,
        get_event_queue=asyncio.Queue,
        register_web_api=lambda *a: None,
        platform_manager=SimpleNamespace(platform_insts=[]),
    )
    inst = main.BotApiStar(ctx, cfg)
    adapter.BotApiAdapter({"_star_managed": True}, {}, asyncio.Queue())
    return inst


def test_upload_respects_astrbot_root(star, tmp_path):
    assert runtime().adapter._upload_dir.parent == tmp_path / "data"


async def test_dashboard_config_uses_injected_instance(star, tmp_path):
    injected = AstrBotConfig(
        config_path=str(tmp_path / "custom_config.json"), schema=plugin_conf._load_schema()
    )
    second = main.BotApiStar(star.context, injected)
    await second._do_create("fresh")
    assert injected["tokens"] == ["fresh"]


async def test_failed_save_does_not_grant_access(star, monkeypatch):
    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(AstrBotConfig, "save_config", fail)
    with pytest.raises(OSError):
        await star._do_create("unsaved")
    assert "unsaved" not in runtime().adapter.cfg.tokens
    assert "unsaved" not in plugin_conf.get_tokens()


async def test_disable_survives_reload_then_delete_resets(star):
    await star._do_toggle(star._hash_tok("a"), True)
    plugin_conf.reset_plugin_conf()
    bot = adapter.BotApiAdapter({"_star_managed": True}, {}, asyncio.Queue())
    assert "a" in bot._disabled_tokens
    await star._do_delete(star._hash_tok("a"))
    assert "a" not in bot._disabled_tokens


def test_migration_runs_only_once(star):
    entry = {"id": "botapi", "type": "botapi", "enable": False, "tokens": ["legacy"]}
    adapter.astrbot_config["platform"].append(entry)
    bot = runtime().adapter
    bot._migrate_accounts()
    entry["enable"] = False
    plugin_conf.set_tokens([])
    bot._migrate_accounts()
    assert not entry["enable"] and not plugin_conf.get_tokens()


async def test_live_platform_removed(star):
    bot = runtime().adapter
    plugin_conf.set_bindings([{"token": "a", "platform_id": "custom"}])
    platforms = star.context.platform_manager.platform_insts
    platforms.append(SimpleNamespace(meta=lambda: SimpleNamespace(id="custom")))
    star._refresh_active_platforms()
    assert bot.binding_platform_for("a") == "custom"
    platforms.clear()
    assert bot.binding_platform_for("a") is None
    assert (await star._do_bind(star._hash_tok("a"), "custom"))["status"] == "error"


async def test_entry_terminate_does_not_stop_server(star):
    bot = runtime().adapter
    entry = adapter.BotApiAdapter({"id": "custom"}, {}, asyncio.Queue())
    await entry.terminate()
    assert entry._shutdown.is_set() and runtime().adapter is bot


async def test_server_failure_allows_retry(star, monkeypatch):
    runtime().adapter = None

    async def fail(self):
        raise OSError("address in use")

    monkeypatch.setattr(adapter.BotApiAdapter, "run", fail)
    await star.initialize()
    try:
        await asyncio.gather(star._server_task, return_exceptions=True)
        assert runtime().adapter is None
    finally:
        await star.terminate()


def test_reload_preserves_socket_patch():
    import hypercorn.config as hc

    importlib.reload(main)
    sockets = hc.Config()._create_sockets(["127.0.0.1:0"])
    try:
        assert not sockets[0].get_inheritable()
    finally:
        for sock in sockets:
            sock.close()


async def test_proactive_id_scope_and_persistence(star, monkeypatch):
    bot = runtime().adapter
    q = asyncio.Queue()
    bot._sse_clients["botapi_a"].append(q)
    stored = []

    async def insert(**record):
        stored.append(record)

    async def noop(**kwargs):
        pass

    monkeypatch.setattr(adapter.Metric, "upload", noop)
    runtime().message_history_manager = SimpleNamespace(insert=insert)
    session = SimpleNamespace(session_id="botapi_a", platform_name="botapi")
    await bot.send_by_session(session, MessageChain([Plain("notice")]))
    assert stored[0]["user_id"] == "botapi_a"
    assert q.get_nowait().data["message_id"] == stored[0]["content"]["message_id"]


async def test_colon_token_does_not_redirect_replies(star):
    bot = runtime().adapter
    await routes.submit_inbound(bot, "a:b", "hi")
    event = bot._event_queue.get_nowait()
    assert event.sid == "default" and event.scoped_key == "a:b"


async def test_failed_registration_never_sends_local_path():
    async def fail():
        raise OSError()

    async def local():
        return "/private/audio.wav"

    comp = SimpleNamespace(register_to_file_service=fail, convert_to_file_path=local)
    assert await MessageSerializer(True)._media_url(comp) is None


async def test_video_as_legacy_file(star):
    async def register():
        return "https://example.org/api/file/token"

    bot = runtime().adapter
    bot._serializer = MessageSerializer(True)
    q = asyncio.Queue()
    bot._sse_clients["a"].append(q)
    video = SimpleNamespace(type="Video", name="clip.mp4", register_to_file_service=register)
    await bot._push_media(MessageChain([video]), "a", "mid")
    evt = q.get_nowait()
    assert evt.data["type"] == "file" and evt.data["content"]["name"] == "clip.mp4"


async def test_admin_validates_payloads(star):
    key = star._hash_tok("a")
    for call in [
        star._do_create({"bad": "value"}),
        star._do_chat(key, 12),
        star._do_history(key, limit="abc"),
        star._do_clear(key, session_id=[]),
    ]:
        assert (await call)["status"] == "error"


def test_short_token_not_exposed(star):
    assert star._preview("1234567890abcdef") != "1234567890abcdef"
    assert star._preview("abc") != "abc"


async def test_export_uses_hash_instead_of_credential(star):
    secret = "secret-user-12"
    await star._do_create(secret)
    key = star._hash_tok(secret)
    exported = (await star._do_export(key, "md"))["data"]
    assert key in exported["filename"] and secret not in str(exported)


async def test_stream_failure_does_not_prefix_next_response(star, monkeypatch):
    async def noop(**kwargs):
        pass

    monkeypatch.setattr(adapter.Metric, "upload", noop)
    bot = runtime().adapter
    await routes.submit_inbound(bot, "a", "hi")
    event = bot._event_queue.get_nowait()
    q = asyncio.Queue()
    bot._sse_clients["a"].append(q)

    async def generator(fail):
        yield MessageChain([Plain("partial" if fail else "new")])
        if fail:
            raise RuntimeError("provider")

    with pytest.raises(RuntimeError):
        await event.send_streaming(generator(True))
    await event.send_streaming(generator(False))
    events = [q.get_nowait() for _ in range(q.qsize())]
    assert [item.data["content"] for item in events if item.data.get("final")] == ["new"]


async def test_disabled_device_cannot_receive_pending_data(star):
    bot = runtime().adapter
    q = asyncio.Queue(maxsize=2)
    bot._sse_clients["a"].append(q)
    q.put_nowait("private")
    await star._do_toggle(star._hash_tok("a"), True)
    assert q.get_nowait() is None


async def test_dashboard_invalid_json_is_a_bridge_error(star):
    app = runtime().adapter.app
    async with app.test_request_context("/", method="POST", json=["bad"]):
        assert (await star._create())["status"] == "error"


def test_selfcheck_does_not_print_credentials(tmp_path, monkeypatch):
    import os
    import subprocess

    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
case "$*" in
  *wrong_token*) echo 401;;
  */auth*) echo '{"session_id":"botapi:FriendMessage:sample-secret"}';;
  */history*) echo '{"messages":[]}';;
  */stream*) echo 'event: ping';;
esac
""")
    curl.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    output = subprocess.check_output(
        ["bash", "scripts/selfcheck.sh", "--token", "sample-secret"], text=True
    )
    assert "sample-secret" not in output
