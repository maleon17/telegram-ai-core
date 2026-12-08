"""Attachment lookup stays local to a fake Telegram client."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_module_claude_triggers import claude_ask, make_module as make_claude
from test_module_codex_triggers import codex_ask, make_module as make_codex


@pytest.mark.parametrize("module,factory", [(claude_ask, make_claude), (codex_ask, make_codex)])
def test_view_attachment_authorization_and_results(monkeypatch, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    assert "view_attachment" not in module.PUBLIC_TOOLS
    assert "view_attachment" not in module.HISTORY_TOOLS
    assert not asyncio.run(bot._tool_request_is_authorized(
        "other", "12", "view_attachment", {"message_id": 4}, False))
    assert asyncio.run(bot._tool_request_is_authorized(
        "owner", "12", "view_attachment", {"message_id": 4}, True))

    message = SimpleNamespace(id=4)
    bot._client = SimpleNamespace(get_messages=AsyncMock(return_value=[message]))
    bot._describe_attachment = AsyncMock(return_value="attachment details")
    assert asyncio.run(bot._view_attachment_action("", 4, "12")) == "attachment details"
    bot._client.get_messages.assert_awaited_once_with(12, ids=[4])
    bot._describe_attachment.assert_awaited_once_with(message)

    bot._client.get_messages.reset_mock()
    bot._client.get_messages.return_value = [None]
    assert "Message not found" in asyncio.run(bot._view_attachment_action("", 4, "12"))
    bot._client.get_messages.return_value = [message]
    bot._describe_attachment.return_value = None
    assert "no downloadable attachment" in asyncio.run(bot._view_attachment_action("", 4, "12"))
    bot._resolve_any_chat_target = AsyncMock(return_value=None)
    assert "Did not find the chat" in asyncio.run(bot._view_attachment_action("missing", 4, "12"))
    bot._client.get_messages.reset_mock()
    assert "Invalid attachment message id" in asyncio.run(bot._view_attachment_action("", 0, "12"))
    assert "Invalid attachment message id" in asyncio.run(bot._view_attachment_action("", "4", "12"))
    bot._client.get_messages.assert_not_awaited()


@pytest.mark.parametrize("module,factory", [(claude_ask, make_claude), (codex_ask, make_codex)])
def test_history_media_fetch_failure_is_logged_and_returns_none(monkeypatch, caplog, module, factory):
    bot = factory()
    bot._history_media_kind = lambda message: "photo"
    bot._client = SimpleNamespace(download_file=AsyncMock(side_effect=OSError("broken media")))
    message = SimpleNamespace(id=34, photo=object())
    with caplog.at_level("WARNING"):
        assert asyncio.run(bot._prefetch_history_media([message])) == {34: None}
    assert "kind=photo message_id=34 OSError: broken media" in caplog.text


@pytest.mark.parametrize("module,factory", [(claude_ask, make_claude), (codex_ask, make_codex)])
def test_view_attachment_runs_in_background_and_other_tool_proceeds(monkeypatch, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    monkeypatch.setattr(module, "_configured", lambda: True)
    bot = factory()
    bot._tool_request_is_authorized = AsyncMock(return_value=True)
    posted = []
    bot._post_tool_call_result = lambda request_id, result: posted.append((request_id, result))
    calls = iter([
        {"request_id": "video-1", "tool": "view_attachment", "args": {"message_id": 1}, "chat_id": "12"},
        {"request_id": "video-2", "tool": "view_attachment", "args": {"message_id": 2}, "chat_id": "12"},
        {"request_id": "other", "tool": "resolve_person", "args": {"query": "someone"}, "chat_id": "12"},
    ])
    bot._fetch_pending_tool_call = lambda: next(calls)
    bot._resolve_person = AsyncMock(return_value="person found")
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    async def view(chat, message_id, chat_id):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.set()
        try:
            await release.wait()
            return f"video {message_id}"
        finally:
            active -= 1

    bot._view_attachment_action = view

    async def exercise():
        await asyncio.wait_for(bot.tool_call_watcher(), 1)
        await started.wait()
        assert not posted
        assert len(bot._view_attachment_tasks) == 1
        await asyncio.wait_for(bot.tool_call_watcher(), 1)
        await asyncio.sleep(0)
        assert peak == 1 and active == 1
        assert len(bot._view_attachment_tasks) == 2
        await asyncio.wait_for(bot.tool_call_watcher(), 1)
        assert ("other", "person found") in posted
        assert not any(request_id.startswith("video") for request_id, _ in posted)
        release.set()
        await asyncio.wait_for(asyncio.gather(*bot._view_attachment_tasks), 1)
        assert peak == 1
        assert {item for item in posted if item[0].startswith("video")} == {
            ("video-1", "video 1"), ("video-2", "video 2"),
        }
        await asyncio.sleep(0)
        assert not bot._view_attachment_tasks

    asyncio.run(exercise())


@pytest.mark.parametrize("module,factory", [(claude_ask, make_claude), (codex_ask, make_codex)])
def test_view_attachment_background_exception_is_posted(monkeypatch, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    monkeypatch.setattr(module, "_configured", lambda: True)
    bot = factory()
    bot._tool_request_is_authorized = AsyncMock(return_value=True)
    bot._fetch_pending_tool_call = lambda: {
        "request_id": "video", "tool": "view_attachment", "args": {"message_id": 1}, "chat_id": "12",
    }
    posted = []
    bot._post_tool_call_result = lambda request_id, result: posted.append((request_id, result))

    async def fail(*args):
        raise RuntimeError("download failed")

    bot._view_attachment_action = fail

    async def exercise():
        await bot.tool_call_watcher()
        assert len(bot._view_attachment_tasks) == 1
        await asyncio.gather(*bot._view_attachment_tasks)

    asyncio.run(exercise())
    assert posted[0][0] == "video"
    assert "download failed" in posted[0][1]
