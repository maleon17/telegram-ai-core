import pytest
import re

import tool_render as render


@pytest.mark.parametrize("name,args,label,content,code", [
    ("Bash", {"command": "echo hi"}, "Bash", "echo hi", True),
    ("Read", {"file_path": "/tmp/a"}, "📖 Read", "/tmp/a", False),
    ("Write", {"file_path": "/tmp/a"}, "✏️ Write", "/tmp/a", False),
    ("Edit", {"file_path": "/tmp/a"}, "✏️ Edit", "/tmp/a", False),
    ("Grep", {"pattern": "abc"}, "🔍 Grep", "abc", False),
    ("Glob", {"pattern": "*.py"}, "🔍 Glob", "*.py", False),
    ("WebSearch", {"query": "weather"}, "🌐 WebSearch", "weather", False),
    ("WebFetch", {"url": "https://example.org"}, "🌐 WebFetch", "https://example.org", False),
    ("Task", {"description": "inspect"}, "🤖 Task", "inspect", False),
    ("Agent", {"description": "inspect"}, "🤖 Agent", "inspect", False),
    ("Skill", {"skill": "review"}, "🔧 Skill", "review", False),
    ("TodoWrite", {"todos": [{"content": "one", "status": "completed"}, {"content": "two"}]},
     "☑ TodoWrite", "☑ one\n☐ two", False),
    ("mcp__telegram_actions__read_history", {"count": 50, "chat": "private"}, "📜 read_history", "50 сообщений", False),
    ("mcp__telegram_actions__send_message", {"target": "private", "text": "secret"}, "💬 send_message", "другой чат · 6 симв.", False),
    ("mcp__telegram_actions__view_attachment", {"chat": ""}, "📜 view_attachment", "текущий чат", False),
    ("mcp__telegram_actions__create_group", {"title": "secret"}, "➕ create_group", "", False),
    ("mcp__telegram_actions__invite_to_group", {"group": "private"}, "👥 invite_to_group", "", False),
    ("mcp__delegate__delegate_to_codex", {"prompt": "secret"}, "🤝 delegate_to_codex", "", False),
    ("mcp__telegram_actions__delegate_to_bridge", {"prompt": "secret"}, "🤝 delegate_to_bridge", "", False),
])
def test_calls(name, args, label, content, code):
    assert render.render_tool_call(name, args, "ru") == (label, content, code)


@pytest.mark.parametrize("name", [
    "search_chat", "forward_message", "resolve_person", "list_chat_members", "list_triggers",
    "send_file", "send_photo", "edit_message", "pin_message", "unpin_message",
    "delete_chat_messages", "add_contact", "remove_contact", "block_user", "unblock_user",
    "leave_chat", "register_trigger", "remove_trigger", "edit_trigger", "get_invite_link",
    "create_channel", "set_chat_photo", "send_message_as_bot", "delete_messages", "create_file",
])
def test_telegram_calls_hide_arguments(name):
    output = render.render_tool_call("mcp__telegram_actions__" + name,
                                     {"chat": "PRIVATE_CHAT", "target": "PRIVATE_CHAT", "text": "SECRET"}, "en")
    assert "PRIVATE_CHAT" not in str(output) and "SECRET" not in str(output)


def test_unknown_masks_and_truncates():
    label, content, code = render.render_tool_call("mcp__x__mystery", {
        "password": "SECRET", "api_key": "SECRET", "value": "a" * 100, "extra": "ignored"
    }, "en")
    assert label == "🔧 mystery" and not code
    assert content == "password=*** · api_key=*** · value=" + "a" * 60


@pytest.mark.parametrize("name", [
    "mcp__x__sql_select",
    "mcp__x__db_read", "mcp__x__query", "mcp__lightrag__search", "memory_get", "ispro_lookup",
])
def test_hidden_results(name):
    args = {"chat": "PRIVATE_CHAT", "query": "PRIVATE_CHAT"}
    output = render.render_tool_result(name, args, "SECRET", False, "ru")
    assert "SECRET" not in str(output) and "PRIVATE_CHAT" not in str(output)
    assert output == [("✅ готово · 6 симв.", "")]


def test_mcp_status_and_errors():
    name = "mcp__telegram_actions__send_message"
    assert render.render_tool_result(name, {}, "Sent", False, "en") == [("✅ done", "Sent")]
    assert render.render_tool_result(name, {}, "x" * 201, False, "en") == [("✅ done · 201 chars", "")]
    assert render.render_tool_result(name, {}, "bad", True, "en") == [("❌ error", "bad")]
    assert render.render_tool_result("read_history", {}, "SECRET", True, "en") == [("❌ error: SECRET", "")]


@pytest.mark.parametrize("language,word", [("de", "gelesen"), ("en", "read"), ("kk", "оқылды"),
                                            ("ru", "прочитано"), ("uk", "прочитано"), ("zz", "read")])
def test_languages(language, word):
    assert render.render_tool_result("read_history", {}, "secret", False, language)[0][0] == "✅ " + word + " 0"


def test_safe_fallback(monkeypatch):
    monkeypatch.setattr(render, "_call", lambda *a: 1 / 0)
    assert render.render_tool_call("Bad", {"secret": "SECRET"}, "en") == ("🔧 Bad", "", False)
    monkeypatch.setattr(render, "_result", lambda *a: 1 / 0)
    assert render.render_tool_result("Bad", {}, "SECRET", False, "en") == [("✅ done", "")]


@pytest.mark.parametrize("name", ["mcp__ispro-test__execute_sql", "mcp__lightrag__query_text", "mcp__memory__search"])
def test_hidden_name_tools_do_not_leak_arguments_in_call(name):
    label, content, code = render.render_tool_call(name, {"sql": "SELECT SECRET_ROW", "q": "SECRET_Q"}, "en")
    assert "SECRET" not in label and "SECRET" not in content
    assert code is False


@pytest.mark.parametrize("name,args,label,content", [
    ("send_message", {"target": "this", "text": "hello"}, "💬", "текущий чат · 5 симв."),
    ("send_message_as_bot", {"target": "private", "text": "hello"}, "💬", "другой чат · 5 симв."),
    ("send_file", {"path": "private", "target": "other"}, "📎", "документ · другой чат"),
    ("send_photo", {"path": "private", "chat": "this"}, "📎", "фото · текущий чат"),
    ("create_file", {"filename": "private", "content": "secret"}, "📎", "текст"),
    ("set_chat_photo", {"path": "private", "chat": "other"}, "📎", "фото · другой чат"),
    ("delete_messages", {"ids": [1, 2]}, "🗑", "2 сообщений"),
    ("delete_chat_messages", {"ids": [1], "chat": "other"}, "🗑", "1 сообщений"),
    ("pin_message", {"chat": "this", "message_id": 1}, "📌", "текущий чат"),
    ("unpin_message", {"chat": "other"}, "📌", "другой чат"),
    ("edit_message", {"chat": "other", "text": "secret"}, "✏️", "другой чат"),
    ("create_group", {"title": "private", "members": ["a", "b"]}, "➕", "2 участников"),
    ("create_channel", {"title": "private", "members": ["a"]}, "➕", "1 участников"),
    ("invite_to_group", {"members": ["a", "b"]}, "👥", "2 человек"),
    ("get_invite_link", {"group": "private"}, "🔗", ""),
    ("add_contact", {"target": "private"}, "👤", ""),
    ("remove_contact", {"target": "private"}, "👤", ""),
    ("block_user", {"target": "private"}, "👤", ""),
    ("unblock_user", {"target": "private"}, "👤", ""),
    ("leave_chat", {"target": "other"}, "🚪", "другой чат"),
    ("register_trigger", {"specs": {"kind": "keyword", "value": "private"}}, "⚙️", "триггер: keyword"),
    ("edit_trigger", {"updates": {"kind": "link", "value": "private"}}, "⚙️", "триггер: link"),
    ("remove_trigger", {"trigger_id": "private"}, "⚙️", ""),
    ("list_triggers", {"chat": "private"}, "⚙️", ""),
    ("resolve_person", {"query": "private"}, "🔎", ""),
    ("list_chat_members", {"chat": "private"}, "🔎", ""),
    ("forward_message", {"chat": "private", "to": "other", "message_id": 1}, "↪️", "другой чат"),
])
def test_telegram_action_formats(name, args, label, content):
    assert render.render_tool_call(name, args, "ru") == (f"{label} {name}", content, False)
    for bad in ({}, {key: object() for key in args}):
        shown = str(render.render_tool_call(name, bad, "ru"))
        assert "private" not in shown and "secret" not in shown


def test_telegram_sensitive_strings_never_appear():
    secret = "SENSITIVE_SENTINEL"
    args = {key: secret for key in ("chat", "target", "query", "text", "filename", "path", "url", "title", "group")}
    args.update(members=[secret], ids=[123], specs={"kind": secret, "value": secret}, updates={"kind": secret})
    for name in render._TELEGRAM | render._HISTORY:
        assert secret not in str(render.render_tool_call(name, args, "en"))


@pytest.mark.parametrize("name", sorted(render._SERVICE))
def test_service_calls_have_no_arguments(name):
    assert render.render_tool_call(name, {"query": "SECRET", "unexpected": "SECRET"}, "ru") == (f"🔧 {name}", "", False)


@pytest.mark.parametrize("language,expected", [
    ("de", "2 Personen"), ("en", "2 people"), ("kk", "2 адам"),
    ("ru", "2 человек"), ("uk", "2 людей"), ("unknown", "2 people"),
])
def test_new_words(language, expected):
    assert render.render_tool_call("invite_to_group", {"members": ["a", "b"]}, language)[1] == expected

@pytest.mark.parametrize('sample', [
    'sk-abcdefghijklmnopqrstuvwxyz', 'ghp_abcdefghijklmnopqrstuvwxyz',
    'github_pat_abcdefghijklmnopqrstuvwxyz', '123456789:abcdefghijklmnopqrstuvwxyzABCDEFG',
    'Bearer abcdefghijklmnop', 'eyJabc.eyJdef.abc123', 'AKIAABCDEFGHIJKLMNOP',
    'API_KEY=some_secret', '"api_key": "some_secret"', 'password: abcdef',
    'https://user:pass@host', 'aB3' * 14,
    '-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----',
])
def test_structured_secret_patterns(sample):
    assert sample not in render.mask_secrets(sample)
    assert '***' in render.mask_secrets(sample)


def test_structured_safe_text():
    assert render.mask_secrets('normal words and a short key') == 'normal words and a short key'


@pytest.mark.parametrize('sample', [
    'ls -la /srv/example-tenants/1234567890/workspace/dev/telegram-ai-core',
    'cat /var/lib/telegram-ai/relay/instance/uploads/564cd8f670794efdbeb22fe45b7f1cae_probe.mp4',
    'commit d9e045d1e0e06f2f8b0a1c7a5c3b9a0e8d7f6a5b4',
    '550e8400-e29b-41d4-a716-446655440000',
    '/tmp/aB3' * 14,
])
def test_non_secret_strings_preserved(sample):
    assert render.mask_secrets(sample) == sample


def test_hinted_names_and_short_argument_names():
    context={'visible_text':'Ян Al', 'name_hints':{'123':'Марина','456':'@hidden','789':'+380501234567'}}
    assert render._visible_name('123',context,'ru') == 'Марина'
    for value in ('456','789','@username','123456789'):
        assert render._visible_name(value,context,'ru') == 'пользователь'
    assert render._visible_name('Ян',{},'ru') == 'Ян'
    assert render._visible_name('Al',{},'ru') == 'Al'


def test_read_relay_upload_basename():
    path='/var/lib/telegram-ai/relay/instance/uploads/564cd8f670794efdbeb22fe45b7f1cae_probe.mp4'
    assert render.render_view('Read',{'file_path':path},'ru').quote == ['probe.mp4']
    assert render.render_view('Read',{'file_path':'/tmp/probe.mp4'},'ru').quote == ['/tmp/probe.mp4']


def test_diff_uses_actual_limit_and_large_file_summary(monkeypatch):
    view=render.render_view('Write',{'file_path':'a','content':'\n'.join(str(i) for i in range(18))},'ru')
    assert '… 3 строки' in view.code
    monkeypatch.setattr(render.difflib,'ndiff',lambda *a: pytest.fail('ndiff called'))
    view=render.render_view('Write',{'old_content':'\n'.join(str(i) for i in range(3001)), 'content':'\n'.join(str(i) for i in range(3000))},'ru')
    assert not view.code and 'удалено 1 строка' in view.footer


def test_structured_localized_output():
    blacklist=re.compile(r'\b(?:characters|people|photo|file|reset|yes|no|Created|today|last|lines|around)\b',re.I)
    cases=[('read_history',{'count':5,'direction':d}) for d in ('last','before','after','today')]
    cases += [('send_message',{'text':'hi','target':'x'}),('send_file',{}),('send_photo',{}),('create_file',{}),
              ('create_group',{'members':[1,2]}),('invite_to_group',{'members':[1]}),
              ('register_trigger',{'specs':[{'verify':None,'as_bot':True,'skip_admins':False,'allowed_tools':['Bash']}]}),
              ('Write',{'file_path':'a','content':'x'}),('ScheduleWakeup',{'seconds':5}),('delete_messages',{'ids':[1]})]
    for lang in ('ru','uk','de','kk'):
        for name,args in cases:
            view=render.render_view(name,args,lang)
            assert not blacklist.search(' '.join([view.title,*view.quote,view.footer])), (lang,name,view)
    for lang in ('ru','uk'):
        for key in ('characters','participants','people','lines','messages'):
            forms=render._L10N[lang][key]
            assert [render.plural(n,key,lang) for n in (1,2,5,11,21,22,25)] == [forms[i] for i in (0,1,2,2,0,1,2)]


def test_structured_names_and_html():
    context = {'visible_text': 'Пригласи Марину', 'name_hints': {'12345': 'Марину'}}
    view = render.render_view('invite_to_group', {'members': ['12345', '@secret'], 'group': '999'}, 'ru', context)
    html = render.to_html(view, '✅ готово')
    assert 'Марину' in html and '12345' not in html and '@secret' not in html and '999' not in html
    assert '<blockquote>' in html


def test_structured_triggers_and_diff():
    view = render.render_view('register_trigger', {'specs': [{'kind':'keyword','value':'кот','action':'reply'}, {'kind':'any','action':'agent'}]}, 'ru')
    assert '1.' in view.quote and '2.' in view.quote and 'Вид: слово' in view.quote
    assert 'Действие: ответить' in view.quote
    edit = render.render_view('edit_trigger', {'updates': {'verify': None}}, 'ru')
    assert edit.quote == ['Проверка: сброшено']
    diff = render.render_view('Edit', {'old_string':'old\n', 'new_string':'sk-abcdefghijklmnopqrstuvwxyz\n'}, 'ru')
    shown = render.to_html(diff)
    assert 'language-diff' in shown and '-old' in shown and '+***' in shown
    assert 'удалено 1 строка, добавлено 1 строка' in shown


@pytest.mark.parametrize('language,label', [
    ('de', 'Fortschritt'), ('en', 'Progress'), ('kk', 'Барысы'),
    ('ru', 'Прогресс'), ('uk', 'Прогрес'),
])
def test_trigger_progress_localized(language, label):
    words = render._L10N[language]
    for value, word in ((True, words['yes']), (False, words['no'])):
        view = render.render_view('edit_trigger', {'updates': {'progress': value}}, language)
        assert view.quote == [f'{label}: {word}']
    assert set(render._TRIGGER_LABELS[language]) == set(render._FIELDS_RU)


def test_structured_filechange_dict_and_list():
    for changes in ({'a.py': {'unified_diff':'@@ -1 +1 @@\n-old\n+new'}},
                    [{'path':'a.py','diff':'@@ -1 +1 @@\n-old\n+new'}]):
        view = render.render_view('fileChange', {'changes': changes}, 'ru')
        assert 'a.py' in view.code and '-old' in view.code and '+new' in view.code
        assert '@@' not in view.code


def test_structured_l10n_complete_and_plural():
    keys = set(render._L10N['en'])
    assert all(set(words) == keys for words in render._L10N.values())
    for lang in ('ru','uk'):
        assert [render.plural(n,'lines',lang) for n in (1,2,5,11,21,22,25)] == (
            ['строка','строки','строк','строк','строка','строки','строк'] if lang=='ru'
            else ['рядок','рядки','рядків','рядків','рядок','рядки','рядків'])

@pytest.mark.parametrize('name', sorted(set(render._TITLES) | render._TELEGRAM | render._SERVICE | {'delegate_to_claude','delegate_to_codex','image_view'}))
def test_structured_every_named_tool_has_localized_title(name):
    view = render.render_view(name, {}, 'ru')
    assert view.title
    assert not view.title.endswith(name), name
    assert '<b>' in render.to_html(view)


def test_trigger_scope_call_plate():
    assert "все чаты" in render.render_view("list_triggers", {"scope": "global"}, "ru").quote[0]
    assert "все чаты" in " ".join(render.render_view("edit_trigger", {"trigger_id": "sample", "updates": {}, "scope": "global"}, "ru").quote)
