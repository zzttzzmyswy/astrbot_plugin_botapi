"""Wire contracts from the published botapi_http/client.dart and history_row.dart."""

import asyncio
import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot_plugin_botapi import adapter, history, plugin_conf, routes
from astrbot_plugin_botapi.runtime import runtime
from quart.datastructures import FileStorage

API = "/api/v1/botapi"
AUTH = {"Authorization": "Bearer alice"}
OTHER = {"Authorization": "Bearer bob"}
UID = "1759119600123_123456789"


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(adapter, "astrbot_config", {"data_path": str(tmp_path)})
    monkeypatch.setattr(plugin_conf, "_conf", None)
    plugin_conf.set_tokens(["alice", "bob"])
    return adapter.BotApiAdapter({"_star_managed": True}, {}, asyncio.Queue())


def upload(data):
    return {
        "file": FileStorage(
            stream=io.BytesIO(data), filename="chunk", content_type="application/octet-stream"
        )
    }


async def chunk(client, data=b"abc", offset=0, headers=AUTH):
    return await client.post(
        API + "/upload/chunk",
        headers=headers,
        files=upload(data),
        form={"upload_id": UID, "offset": str(offset)},
    )


async def complete(client, headers=AUTH, **kwargs):
    return await client.post(
        API + "/upload/complete",
        headers=headers,
        json={"upload_id": UID, "filename": "a.bin", **kwargs},
    )


@pytest.mark.parametrize("tag", ["1.8.1", "1.9.0", "1.10.0", "1.11.0", "1.11.1"])
async def test_released_clients(bot, tag):
    c = bot.app.test_client()
    auth = await c.post(API + "/auth", json={"token": "alice"})
    assert await auth.get_json() == {"user_id": "alice", "session_id": "botapi:FriendMessage:alice"}
    assert await (await c.post(API + "/auth", json={"token": "wrong"})).get_json() == {
        "error": "invalid_token"
    }
    denied = await c.get(API + "/sessions")
    assert denied.status_code == 401 and (await denied.get_json())["code"] == "INVALID_TOKEN"
    sessions = await (await c.get(API + "/sessions", headers=AUTH)).get_json()
    assert sessions["sessions"][0]["id"] == sessions["default_id"] == "default"
    created = await c.post(API + "/sessions", headers=AUTH, json={"name": "工作"})
    sid = (await created.get_json())["session"]["id"]
    assert (
        await c.post(f"{API}/sessions/{sid}/rename", headers=AUTH, json={"name": "A"})
    ).status_code == 200
    single = await c.post(API + "/upload", headers=AUTH, files=upload(b"1"))
    info = await single.get_json()
    assert info == {
        "file_id": info["file_id"],
        "size": 1,
        "name": "chunk",
        "mime_type": "application/octet-stream",
    }
    assert (await (await chunk(c)).get_json()) == {"upload_id": UID, "offset": 3}
    if tag != "1.8.1":  # v1.9+ probes an ambiguous write and retries completion
        assert (await (await chunk(c, b"", -1)).get_json())["offset"] == 3
    assert (await (await chunk(c, b"d", 3)).get_json())["offset"] == 4
    large = await (await complete(c)).get_json()
    assert large["size"] == 4
    if tag != "1.8.1":
        assert await (await complete(c)).get_json() == large
    msg = await c.post(
        API + "/message",
        headers=AUTH,
        json={"text": "", "file_ids": [info["file_id"], large["file_id"]], "session_id": sid},
    )
    event = bot._event_queue.get_nowait()
    assert await msg.get_json() == {"message_id": event.message_obj.message_id}
    assert len(event.message_obj.message) == 2 and event.get_extra("enable_streaming")
    assert (await c.post(f"{API}/sessions/{sid}/delete", headers=AUTH)).status_code == 200
    assert (await c.get(API + "/history?session_id=" + sid, headers=AUTH)).status_code == 404


async def test_part_is_private(bot):
    c = bot.app.test_client()
    await chunk(c)
    assert (await complete(c, OTHER)).status_code == 400
    assert (await chunk(c, b"overwrite", headers=OTHER)).status_code != 200
    assert (await (await complete(c)).get_json())["size"] == 3


@pytest.mark.parametrize("multipart", [False, True])
async def test_attachment_ownership(bot, multipart):
    c = bot.app.test_client()
    if multipart:
        res = await c.post(API + "/upload", headers=AUTH, files=upload(b"abc"))
    else:
        await chunk(c)
        res = await complete(c)
    fid = (await res.get_json())["file_id"]
    res = await c.post(API + "/message", headers=OTHER, json={"file_ids": [fid]})
    assert res.status_code == 400 and bot._event_queue.empty()


async def test_bad_offset_does_not_truncate(bot):
    c = bot.app.test_client()
    await chunk(c)
    assert (await chunk(c, b"x", "oops")).status_code == 400
    assert (await (await complete(c)).get_json())["size"] == 3


async def test_probe_does_not_create_parts_and_expired_parts_removed(bot):
    old = bot._upload_dir / ".stale.part"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    await chunk(bot.app.test_client(), b"", -1)
    assert not list(bot._upload_dir.iterdir())


async def test_cumulative_upload_limit_before_truncation(bot):
    c = bot.app.test_client()
    bot._conf["max_upload_mb"] = 1
    await chunk(c, b"x" * 1000000)
    assert (await chunk(c, b"y" * 100000, 990000)).status_code == 413
    assert (await (await complete(c)).get_json())["size"] == 1000000


async def test_filename_and_mime(bot):
    c = bot.app.test_client()
    await chunk(c)
    assert (await complete(c, mime_type="text/plain\r\nX: x")).status_code == 400
    result = await complete(c, filename="x" * 300 + ".jpg")
    name = (await result.get_json())["name"]
    assert name.endswith(".jpg") and len(name) < 240


@pytest.mark.parametrize(
    "path,body",
    [
        ("/auth", ["x"]),
        ("/message", [1]),
        ("/message", {"text": []}),
        ("/message", {"text": "\ud800"}),
        ("/message", {"file_ids": [[]]}),
        ("/message", {"session_id": 1}),
        ("/message", {"text": " "}),
        ("/sessions", [1]),
        ("/sessions/default/rename", [1]),
        ("/upload/complete", {"upload_id": 1}),
        ("/upload/complete", ["a"]),
    ],
)
async def test_malformed_payloads(bot, path, body):
    res = await bot.app.test_client().post(API + path, headers=AUTH, json=body)
    assert res.status_code in (400, 401) and bot._event_queue.empty()


async def test_auth_rejects_empty_config_entry_and_raw_header(bot):
    bot.cfg.tokens.append("")
    c = bot.app.test_client()
    for headers in ({}, {"Authorization": "alice"}):
        assert (await c.get(API + "/sessions", headers=headers)).status_code == 401


@pytest.mark.parametrize("cursor", ["since=x", "before=-1", "since=" + "9" * 50])
async def test_invalid_cursor(bot, cursor):
    res = await bot.app.test_client().get(API + "/history?" + cursor, headers=AUTH)
    assert res.status_code == 400


async def test_history_can_page_back_beyond_first_200(bot):
    async def get(page, page_size, **kw):
        end = 441 - (page - 1) * page_size
        return [
            SimpleNamespace(
                id=i,
                content={"role": "user", "text": str(i)},
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
            for i in range(max(1, end - page_size), end)
        ]

    runtime().message_history_manager = SimpleNamespace(get=get)
    c = bot.app.test_client()
    res = await c.get(API + "/history?before=245&limit=10", headers=AUTH)
    data = await res.get_json()
    assert data["has_more"] is True
    assert [m["message_id"] for m in data["messages"]] == [str(i) for i in range(235, 245)]
    assert data["messages"][0] == {
        "message_id": "235",
        "type": "text",
        "role": "user",
        "content": "235",
        "timestamp": 1767225600,
    }
    msgs, more = await history.get_history("botapi", "alice", since="38", before="42")
    assert [m["message_id"] for m in msgs] == ["39", "40", "41"] and not more


@pytest.mark.parametrize(
    "body,status",
    [(b"\xff", 400), (b"[" * 1200 + b"]" * 1200, 400), (b'{"text":"' + b"a" * 2100000 + b'"}', 413)],
    ids=["utf8", "depth", "size"],
)
async def test_json_bounds(bot, body, status):
    r = await bot.app.test_client().post(
        API + "/message", data=body, headers={**AUTH, "Content-Type": "application/json"}
    )
    assert r.status_code == status


async def test_stream_contract_and_kick_closes_both_devices(bot):
    from astrbot_plugin_botapi.main import BotApiStar
    from astrbot_plugin_botapi.models import SSEEvent

    star = BotApiStar.__new__(BotApiStar)
    async with bot.app.test_request_context(API + "/stream?since=1", headers=AUTH):
        streams = [await bot.app.full_dispatch_request() for _ in range(2)]
    for stream in streams:
        assert stream.mimetype == "text/event-stream" and stream.timeout is None
    await bot._broadcast_to(
        "alice", SSEEvent("message", {"type": "text", "content": "你好", "final": True})
    )
    for stream in streams:
        line, data, *_ = (await anext(aiter(stream.response))).splitlines()
        assert line == "event: message" and json.loads(data[6:])["content"] == "你好"
    await star._do_disconnect(star._hash_tok("alice"))
    for stream in streams:
        assert "SESSION_KICKED" in await anext(aiter(stream.response))
        end = asyncio.create_task(anext(aiter(stream.response)))
        await asyncio.wait([end], timeout=0.2)
        if not end.done():
            end.cancel()
            await asyncio.gather(end, return_exceptions=True)
            pytest.fail("kicked stream remained open")
        with pytest.raises(StopAsyncIteration):
            await end


async def test_head_stream_does_not_leak_queue(bot):
    async with bot.app.test_request_context(API + "/stream", method="HEAD", headers=AUTH):
        await bot.app.full_dispatch_request()
    assert not bot._sse_clients


async def test_rename_default_survives_delete(bot):
    c = bot.app.test_client()
    await c.post(API + "/sessions/default/rename", headers=AUTH, json={"name": "home"})
    r = await c.post(API + "/sessions", headers=AUTH, json={"name": "tmp"})
    sid = (await r.get_json())["session"]["id"]
    await c.post(f"{API}/sessions/{sid}/delete", headers=AUTH)
    assert (await (await c.get(API + "/sessions", headers=AUTH)).get_json())["sessions"][0][
        "name"
    ] == "home"


async def test_stale_completed_uploads_do_not_accumulate(bot, monkeypatch):
    c = bot.app.test_client()
    r = await c.post(API + "/upload", headers=AUTH, files=upload(b"old"))
    fid = (await r.get_json())["file_id"]
    path = Path(bot._uploaded_files[fid]["path"])
    old = routes.time.time()
    monkeypatch.setattr(routes, "time", SimpleNamespace(time=lambda: old + 90000))
    os.utime(path, (old, old))
    await chunk(c)
    assert fid not in bot._uploaded_files and not path.exists()


async def test_disabled_during_slow_body_is_rechecked(bot):
    c = bot.app.test_client()
    async with c.request(
        API + "/message", method="POST", headers={**AUTH, "Content-Type": "application/json"}
    ) as request:
        await request.send(b'{"text":')
        async with asyncio.timeout(1):
            while "alice" not in bot._last_active:
                await asyncio.sleep(0)
        bot._disabled_tokens.add("alice")
        await request.send(b'"too late"}')
        await request.send_complete()
    assert (await request.as_response()).status_code == 401 and bot._event_queue.empty()


async def test_sqlite_history_roundtrip(bot, tmp_path):
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager

    db = SQLiteDatabase(str(tmp_path / "chat.db"))
    try:
        await db.initialize()
        runtime().message_history_manager = PlatformMessageHistoryManager(db)
        await history.persist_inbound_text("alice", "m", "question")
        await history.persist_assistant_thinking("alice", "m", "reason")
        await history.persist_assistant_text("alice", "m", "tool", "tool_status")
        await history.persist_assistant_text("alice", "m", "reply", "final")
        c = bot.app.test_client()
        r = await c.get(API + "/history?since=0", headers=AUTH)
        rows = (await r.get_json())["messages"]
        assert [row["type"] for row in rows] == ["text", "thinking", "tool_status", "text"]
        assert rows[0]["role"] == "user" and rows[-1]["content"] == "reply"
        assert (await (await c.get(API + "/history", headers=OTHER)).get_json())["messages"] == []
    finally:
        await db.engine.dispose()


async def test_session_delete_failure_keeps_retry_target(bot):
    c = bot.app.test_client()
    created = await c.post(API + "/sessions", headers=AUTH, json={"name": "retry"})
    sid = (await created.get_json())["session"]["id"]

    async def fail(umo):
        raise OSError("db unavailable")

    runtime().conversation_manager = SimpleNamespace(delete_conversations_by_user_id=fail)
    r = await c.post(f"{API}/sessions/{sid}/delete", headers=AUTH)
    assert r.status_code == 503
    sessions = (await (await c.get(API + "/sessions", headers=AUTH)).get_json())["sessions"]
    assert sessions[-1]["id"] == sid


async def test_legacy_chunk_total_may_exceed_per_request_limit(bot):
    c = bot.app.test_client()
    await chunk(c)
    size = 200 * 1024 * 1024
    with next(bot._upload_dir.glob(".*.part")).open("r+b") as part:
        part.truncate(size)
    assert (await chunk(c, b"x", size)).status_code == 200


async def test_low_disk_space_rejects_before_write(bot, monkeypatch):
    monkeypatch.setattr("shutil.disk_usage", lambda path: SimpleNamespace(free=1))
    c = bot.app.test_client()
    assert (await chunk(c)).status_code == 413
    assert (await c.post(API + "/upload", headers=AUTH, files=upload(b"ab"))).status_code == 413
    assert not list(bot._upload_dir.iterdir())
