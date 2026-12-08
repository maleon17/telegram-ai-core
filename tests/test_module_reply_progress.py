"""Reply trigger progress and cleanup, exercised against both built modules."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import test_module_claude_triggers as claude
import test_module_codex_triggers as codex


@pytest.fixture(params=[claude, codex], ids=['claude', 'codex'])
def case(request):
    return request.param


def setup(case, *, progress=True, instruction='', allowed_tools=None):
    bot = case.make_module()
    msg = case.FakeMessage()
    plate = SimpleNamespace(id=900, text='⏳', edit=AsyncMock(), delete=AsyncMock())
    msg.reply = AsyncMock(return_value=plate)
    trig = case.trigger(action='reply', instruction=instruction, progress=progress,
                        include_chat_context=False)
    if allowed_tools is not None:
        trig['allowed_tools'] = allowed_tools
    bot._describe_attachment = AsyncMock(return_value='')
    bot._trigger_sender_field = AsyncMock(return_value='sender')
    bot._enqueue_async = AsyncMock(return_value=(True, None))
    bot._backend_failed = Mock(return_value=False)
    bot._message_link = Mock(return_value='')
    return bot, msg, plate, trig


def fire(bot, msg, trig):
    return asyncio.run(bot._fire_reply_via_agent(trig, msg, 'chat', 'sender'))


def test_progress_edits_reply_and_omits_question(case):
    bot, msg, plate, trig = setup(case)
    statuses = iter([{'progress': '<b>tool</b>', 'done': False},
                     {'done': True, 'answer': 'answer', 'thoughts': ['thought']}])
    bot._fetch_ask_status = Mock(side_effect=lambda req: dict(next(statuses), request_id=req))
    old_sleep = case.claude_ask.asyncio.sleep if case is claude else case.codex_ask.asyncio.sleep
    module = case.claude_ask if case is claude else case.codex_ask
    module.asyncio.sleep = AsyncMock()
    try:
        assert fire(bot, msg, trig) is True
    finally:
        module.asyncio.sleep = old_sleep
    msg.reply.assert_awaited_once_with('⏳')
    edits = [call.args[0] for call in plate.edit.await_args_list]
    assert '<b>tool</b>' in edits
    assert '🤔 thought' in edits[-1] and '🤖 answer' in edits[-1]
    assert '💬' not in edits[-1]
    assert not plate.delete.await_count
    assert not bot._active_requests


def test_dispatch_answer_default_keeps_question(case):
    bot, _, plate, _ = setup(case)
    asyncio.run(bot._dispatch_answer(None, 1, 'question', 'chat', 0, plate, 'answer', []))
    assert '💬 question' in plate.edit.await_args.args[0]


@pytest.mark.parametrize('outcome', ['sent', 'cancelled', 'empty'])
def test_plate_removed_on_non_answer_outcome(case, outcome):
    bot, msg, plate, trig = setup(case)
    module = case.claude_ask if case is claude else case.codex_ask
    answer = module.CANCELLED if outcome == 'cancelled' else None if outcome == 'empty' else 'ack'
    bot._poll_progress_and_result = AsyncMock(return_value=(plate, answer, [], []))
    if outcome == 'sent':
        bot._enqueue_async.side_effect = lambda *args, **kwargs: mark_sent(bot, msg.chat_id)
    result = fire(bot, msg, trig)
    assert result is (outcome != 'empty')
    plate.delete.assert_awaited_once()
    msg.reply.assert_awaited_once_with('⏳')
    if outcome != 'sent':
        assert bot._notify_topic.await_args.args[0] == 'moderation'
    else:
        bot._notify_topic.assert_not_awaited()


def mark_sent(bot, chat_id):
    bot._agent_turn_sent[str(chat_id)] = True
    return True, None


@pytest.mark.parametrize('mode', ['create_failed', 'disabled', 'edit_failed'])
def test_fallback_paths(case, mode):
    bot, msg, plate, trig = setup(case, progress=mode != 'disabled')
    if mode == 'create_failed':
        msg.reply.side_effect = [RuntimeError('no rights'), plate]
    if mode == 'disabled':
        trig['progress'] = False
    bot._poll_result_silent = AsyncMock(return_value=('answer', []))
    bot._poll_progress_and_result = AsyncMock(return_value=(plate, 'answer', [], []))
    if mode == 'edit_failed':
        plate.edit.side_effect = RuntimeError('edit denied')
    assert fire(bot, msg, trig) is True
    if mode == 'edit_failed':
        plate.delete.assert_awaited_once()
        msg.reply.assert_any_await('answer', link_preview=False)
        bot._poll_result_silent.assert_not_awaited()
    else:
        bot._poll_result_silent.assert_awaited_once()
        bot._poll_progress_and_result.assert_not_awaited()
        msg.reply.assert_any_await('answer', link_preview=False)


@pytest.mark.parametrize('instruction,tools,expected', [('', None, 60), ('do it', None, 600), ('', ['read_history'], 600)])
def test_timeout_is_preserved(case, instruction, tools, expected):
    bot, msg, plate, trig = setup(case, instruction=instruction, allowed_tools=tools)
    bot._poll_progress_and_result = AsyncMock(return_value=(plate, 'answer', [], []))
    fire(bot, msg, trig)
    module = case.claude_ask if case is claude else case.codex_ask
    assert bot._poll_progress_and_result.await_args.kwargs == {
        'animate': False, 'timeout_s': module.POLL_TIMEOUT_S if expected == 600 else 60}


def test_plate_creation_is_serialized_per_chat(case):
    bot, first, first_plate, trig = setup(case)
    second = case.FakeMessage(message_id=78)
    second_plate = SimpleNamespace(id=901, text='⏳', edit=AsyncMock(), delete=AsyncMock())
    second.reply = AsyncMock(return_value=second_plate)
    entered = asyncio.Event()
    release = asyncio.Event()
    async def poll(plate, req, **kwargs):
        if plate is first_plate:
            entered.set()
            await release.wait()
        return plate, 'answer', [], []
    bot._poll_progress_and_result = AsyncMock(side_effect=poll)
    async def check():
        a = asyncio.create_task(bot._fire_reply_via_agent(trig, first, 'chat', 'sender'))
        await entered.wait()
        b = asyncio.create_task(bot._fire_reply_via_agent(trig, second, 'chat', 'sender'))
        await asyncio.sleep(0)
        assert second.reply.await_count == 0
        release.set()
        await asyncio.gather(a, b)
    asyncio.run(check())
    second.reply.assert_awaited_once_with('⏳')


def test_progress_validation_on_create_and_edit(case):
    bot = case.make_module()
    base = {'kind': 'keyword', 'value': 'x', 'action': 'reply'}
    for value in (True, False):
        built, err = bot._build_trigger({**base, 'progress': value})
        assert err is None and built['progress'] is value
    default, err = bot._build_trigger(base)
    assert err is None and default['progress'] is True
    for value in (1, 'false', [], None):
        _, err = bot._build_trigger({**base, 'progress': value})
        assert err
        _, err = bot._build_trigger({**default, 'progress': value})
        assert err


def test_register_and_edit_persist_progress(case):
    bot = case.make_module()
    bot._chat_label = AsyncMock(return_value='chat')
    base = {'kind': 'keyword', 'value': 'x', 'action': 'reply', 'progress': False}
    result = asyncio.run(bot._register_trigger_action('', base, case.CURRENT_CHAT_ID))
    assert result.startswith('✅')
    key = str(int(case.CURRENT_CHAT_ID))
    stored = bot.db.triggers[key][0]
    assert stored['progress'] is False
    trigger_id = stored['id']
    asyncio.run(bot._edit_trigger_action(trigger_id, {'progress': True}, '', case.CURRENT_CHAT_ID))
    assert bot.db.triggers[key][0]['progress'] is True
    asyncio.run(bot._edit_trigger_action(trigger_id, {'progress': 'false'}, '', case.CURRENT_CHAT_ID))
    assert bot.db.triggers[key][0]['progress'] is True


@pytest.mark.parametrize('failing', ['context', 'enqueue'])
def test_plate_removed_when_setup_raises(case, failing):
    bot, msg, plate, trig = setup(case)
    if failing == 'context':
        trig['include_chat_context'] = True
        bot._build_trigger_chat_context = AsyncMock(side_effect=RuntimeError('boom'))
    else:
        bot._enqueue_async = AsyncMock(side_effect=RuntimeError('boom'))
    with pytest.raises(RuntimeError):
        fire(bot, msg, trig)
    plate.delete.assert_awaited_once()
    assert not bot._active_requests


def test_final_answers_disable_link_preview(case):
    bot, _, plate, _ = setup(case)
    asyncio.run(bot._dispatch_answer(SimpleNamespace(), 1, 'question', 'chat', 0, plate, 'see https://example.org/a', []))
    assert plate.edit.await_args.kwargs.get('link_preview') is False
