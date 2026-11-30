"""Owner chat actions with a fake Telegram client and no relay or network."""
import asyncio
import io
import types
from unittest.mock import AsyncMock, Mock

import pytest

from test_module_claude_triggers import claude_ask, make_module as make_claude
from test_module_codex_triggers import codex_ask, make_module as make_codex


ACTIONS = {
    "set_chat_photo": {"chat": "Project", "path": "/out/photo.jpg"},
    "edit_message": {"chat": "Project", "message_id": 4, "text": "literal **text**"},
    "pin_message": {"chat": "Project", "message_id": 4, "notify": False},
    "unpin_message": {"chat": "Project", "message_id": 4},
    "delete_chat_messages": {"chat": "Project", "ids": [4, 5]},
    "send_photo": {"chat": "Project", "path": "/out/photo.jpg", "caption": "literal **text**"},
}


class FakeClient:
    def __init__(self, module, duplicate=False, private=False, error=None):
        kind = types.SimpleNamespace if private else module.Channel
        self.entity = kind()
        self.entity.id = 12
        self.entity.title = "Project"
        self.entity.username = "project_one"
        self.duplicate = duplicate
        self.error = error
        self.calls = []
        self.send_file = AsyncMock(side_effect=self._record("send_file", types.SimpleNamespace(id=99)))
        self.upload_file = AsyncMock(side_effect=self._record("upload_file", "uploaded"))
        self.edit_message = AsyncMock(side_effect=self._record("edit_message"))
        self.pin_message = AsyncMock(side_effect=self._record("pin_message"))
        self.unpin_message = AsyncMock(side_effect=self._record("unpin_message"))
        self.delete_messages = AsyncMock(side_effect=self._record("delete_messages"))

    def _record(self, name, result=None):
        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if self.error:
                raise self.error
            return result
        return call

    async def __call__(self, request):
        self.calls.append(("request", (request,), {}))
        if self.error:
            raise self.error

    async def get_entity(self, value):
        if value in (12, -10012):
            return self.entity
        raise ValueError("unknown")

    async def iter_dialogs(self):
        yield types.SimpleNamespace(entity=self.entity, is_user=not hasattr(self.entity, "title"))
        if self.duplicate:
            another = types.SimpleNamespace(id=13, title="Project", username="project_two")
            yield types.SimpleNamespace(entity=another, is_user=False)


@pytest.fixture(params=[(claude_ask, make_claude), (codex_ask, make_codex)], ids=["claude", "codex"])
def bot_and_module(request, monkeypatch):
    module, maker = request.param
    bot = maker()
    monkeypatch.setattr(module, "LANG", "en")
    monkeypatch.setattr(module, "InputChatUploadedPhoto", lambda file: ("photo", file))
    monkeypatch.setattr(module, "EditPhotoRequest", lambda **kw: ("channel_photo", kw))
    monkeypatch.setattr(module, "EditChatPhotoRequest", lambda **kw: ("group_photo", kw))
    monkeypatch.setattr(module, "RELAY_OPENER", types.SimpleNamespace(open=lambda *a, **k: io.BytesIO(b"image")))
    return bot, module


@pytest.mark.parametrize("tool", ACTIONS)
def test_owner_action_success(bot_and_module, tool):
    bot, module = bot_and_module
    client = FakeClient(module)
    bot._client = client
    result = asyncio.run(bot._owner_chat_action(tool, ACTIONS[tool]))
    assert result.startswith("✅"), result
    assert client.calls
    if tool == "edit_message":
        client.edit_message.assert_awaited_once_with(client.entity, 4, "literal **text**", parse_mode=None)
    if tool == "send_photo":
        assert client.send_file.call_args.kwargs["parse_mode"] is None
        assert client.send_file.call_args.kwargs["force_document"] is False


@pytest.mark.parametrize("tool", ACTIONS)
def test_owner_action_no_rights(bot_and_module, tool):
    bot, module = bot_and_module
    error = type("ChatAdminRequiredError", (Exception,), {})()
    bot._client = FakeClient(module, error=error)
    result = asyncio.run(bot._owner_chat_action(tool, ACTIONS[tool]))
    assert "lacks the required rights" in result


@pytest.mark.parametrize("tool", ACTIONS)
def test_ambiguous_chat_rejected_before_action(bot_and_module, tool):
    bot, module = bot_and_module
    client = FakeClient(module, duplicate=True)
    bot._client = client
    result = asyncio.run(bot._owner_chat_action(tool, ACTIONS[tool]))
    assert "Several chats" in result
    assert not client.calls


@pytest.mark.parametrize("tool", ACTIONS)
def test_trigger_and_other_person_refused_even_with_explicit_allowlist(bot_and_module, tool):
    bot, module = bot_and_module
    assert tool not in module.PUBLIC_TOOLS
    assert tool not in module.TRIGGER_DEFAULT_ALLOWED_TOOLS
    bot._get_triggers = lambda: {"12": [{"id": "rule", "allowed_tools": [tool]}]}
    bot._find_trigger_by_id = lambda trig_id: {"id": "rule", "allowed_tools": [tool]}
    assert not asyncio.run(bot._tool_request_is_authorized("trigger:rule", "12", tool, ACTIONS[tool], False))
    assert not asyncio.run(bot._tool_request_is_authorized("other", "12", tool, ACTIONS[tool], False))
    assert not asyncio.run(bot._tool_request_is_authorized("1000000001", "12", tool, ACTIONS[tool], False))
    assert asyncio.run(bot._tool_request_is_authorized("owner", "12", tool, ACTIONS[tool], True))


@pytest.mark.parametrize("tool", ACTIONS)
@pytest.mark.parametrize("requester", ["trigger:rule", "other"])
def test_watcher_returns_denial_without_telegram_action(bot_and_module, tool, requester):
    bot, module = bot_and_module
    client = FakeClient(module)
    bot._client = client
    bot._fetch_pending_tool_call = Mock(return_value={
        "request_id": "request-1", "tool": tool, "args": ACTIONS[tool],
        "chat_id": "12", "requester_id": requester, "owner_authorized": False,
    })
    bot._post_tool_call_result = Mock()
    asyncio.run(bot.tool_call_watcher())
    assert bot._post_tool_call_result.call_args.args[1].startswith(module.INTERNAL_TOOL_RESULT_PREFIX)
    assert not client.calls


@pytest.mark.parametrize("tool", ["set_chat_photo", "delete_chat_messages"])
def test_private_dialog_rejected(bot_and_module, tool):
    bot, module = bot_and_module
    client = FakeClient(module, private=True)
    bot._client = client
    result = asyncio.run(bot._owner_chat_action(tool, ACTIONS[tool]))
    assert "private dialog" in result
    assert not client.calls


def test_delete_limit_and_invalid_ids(bot_and_module):
    bot, module = bot_and_module
    client = FakeClient(module)
    bot._client = client
    assert "1 and 20" in asyncio.run(bot._owner_chat_action("delete_chat_messages", {"chat": "Project", "ids": list(range(21))}))
    assert "positive integers" in asyncio.run(bot._owner_chat_action("delete_chat_messages", {"chat": "Project", "ids": [0]}))
    client.delete_messages.assert_not_awaited()


@pytest.mark.parametrize("tool", ["set_chat_photo", "send_photo"])
def test_photo_path_outside_outgoing_relay_refused(bot_and_module, tool, monkeypatch):
    bot, module = bot_and_module
    client = FakeClient(module)
    bot._client = client
    def forbidden(*args, **kwargs):
        raise PermissionError("artifact unavailable")
    monkeypatch.setattr(module, "RELAY_OPENER", types.SimpleNamespace(open=forbidden))
    result = asyncio.run(bot._owner_chat_action(tool, {"chat": "Project", "path": "/outside/photo.jpg"}))
    assert "artifact unavailable" in result
    assert not client.calls
