import tool_render as r


def test_web_claude_and_codex_sources():
    sample = 'Web search results for query: "что едят капибары"\n\nLinks: [{"title":"Капибара: как выглядит и где живет","url":"https://www.rbc.ru/life/news/6851539d9a794736d902fd4b"},{"title":"Capybaras thrive","url":"https://www.sciencenews.org/article/x"}]'
    assert len(r.parse_web_results_claude(sample)) == 2
    assert len(r.parse_web_results_claude(sample[:-1])) == 2
    assert r.parse_web_results_claude('Links: []') == []
    assert r.parse_web_results_claude('garbage') is None
    data = [{'type':'text_result','title':f'Title {i}','url':f'https://www.example.com/{i}','snippet':'TOP SECRET'} for i in range(12)]
    data += [{'type':'other','title':'skip','url':'https://x.test'}]
    sources = r.parse_web_results_codex(data)
    assert len(sources) == 12 and sources[0]['domain'] == 'example.com'
    view = r.apply_result(r.render_view('WebSearch', {'query':'capybara'}, 'ru'), 'WebSearch', language='ru', results=data)
    output = r.to_html(view)
    assert '✅ найдено 12 источников' in output and output.count('<a href=') == 8
    assert 'TOP SECRET' not in output and '<blockquote expandable>' in output


def test_web_url_and_html_safety():
    data = [{'type':'text_result','title':'<bad>&', 'url':'https://example.com/?x=1&y=sk-abcdefghijklmnop'},
            {'type':'text_result','title':'Script','url':'javascript:alert(1)'},
            {'type':'text_result','title':'File','url':'file:///tmp/x'}]
    view = r.apply_result(r.render_view('WebSearch', {}, 'ru'), 'WebSearch', language='ru', results=data)
    output = r.to_html(view)
    assert '&lt;bad&gt;&amp;' in output and 'href="https://example.com/?x=1&amp;y=***"' in output
    assert output.count('<a href=') == 1


def test_grep_glob_no_file_contents():
    text = 'src/a.py:2:secret-line\nsrc/a.py:3:another secret\nsrc/b.py:match'
    view = r.apply_result(r.render_view('Grep', {'pattern':'x'}, 'ru'), 'Grep', text, language='ru')
    output = r.to_html(view)
    assert '3 совпадения в 2 файлах' in output
    assert 'secret-line' in output and 'another secret' in output
    glob = r.apply_result(r.render_view('Glob', {}, 'ru'), 'Glob', 'src/a.py\nsrc/b.py', language='ru')
    assert '2 файла' in r.to_html(glob)


def test_running_and_plural_locales():
    keys = {'searching','opening','loading','working','nothing','sources','matches','files','files_in'}
    assert all(keys <= set(words) for words in r._L10N.values())
    for lang in ('ru','uk'):
        for key in ('sources','matches','files','files_in'):
            assert [r.plural(n,key,lang) for n in (1,2,5,11,21,22,25)] == [r._L10N[lang][key][i] for i in (0,1,2,2,0,1,2)]
    for name in ('WebSearch','WebFetch','view_attachment','Task','Agent'):
        assert '⏳' in r.to_html(r.render_view(name, {}, 'ru'))
    for name in ('Read','Bash','Grep','Glob','Write'):
        assert '⏳' not in r.to_html(r.render_view(name, {}, 'ru'))


def test_grep_shows_content_lines_and_masks_secrets():
    import importlib.util
    spec = importlib.util.spec_from_file_location("tr_leak", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "tool_render.py"))
    tr = importlib.util.module_from_spec(spec); spec.loader.exec_module(tr)
    text = "self.client.download_file(msg, file=source)\nreturn os.path.join(a, b)\nsrc/a.py:12:password = hunter2"
    paths, matches = tr.parse_grep_paths(text)
    assert paths == ["src/a.py"] and matches == 3
    view = tr.apply_result(tr.render_view("Grep", {"pattern": "x"}, "ru"), "Grep", text, False, "ru")
    html = tr.to_html(view)
    assert "download_file" in html and "os.path.join" in html and "hunter2" not in html


def test_malformed_urls_do_not_break_rendering():
    import importlib.util
    spec = importlib.util.spec_from_file_location("tr_url", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "tool_render.py"))
    tr = importlib.util.module_from_spec(spec); spec.loader.exec_module(tr)
    assert tr.parse_web_results_codex([{"type": "text_result", "title": "T", "url": "http://[bad"}])[0]["domain"] == ""
    view = tr.render_view("WebSearch", {"query": "q"}, "ru")
    view.sources = [{"title": "T", "url": "http://[bad", "domain": ""}]
    html = tr.to_html(view)
    assert "<a " not in html and "T" in html


def test_sources_are_deduplicated_and_domains_normalised():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("tr_dedupe", str(pathlib.Path(__file__).resolve().parents[1] / "tool_render.py"))
    tr = importlib.util.module_from_spec(spec); spec.loader.exec_module(tr)
    text = ('Links: [{"title":"A","url":"https://Www.Example.org/a"},{"title":"A again","url":"https://www.example.org/a/"},'
            '{"title":"B","url":"https://other.org/x#frag"},{"title":"B2","url":"https://other.org/x"}]')
    sources = tr.parse_web_results_claude(text)
    assert [s["domain"] for s in sources] == ["example.org", "other.org"]
    codex = tr.parse_web_results_codex([
        {"type": "text_result", "title": "A", "url": "https://x.org/p", "domain": "WWW.X.ORG"},
        {"type": "text_result", "title": "A2", "url": "https://x.org/p#top", "domain": "x.org"}])
    assert len(codex) == 1 and codex[0]["domain"] == "x.org"


def _result(name, value, args=None, language='ru'):
    view = r.render_view(name, args or {}, language)
    return r.to_html(r.apply_result(view, name, value, language=language, tool_input=args or {}))


def test_history_scope_multiline_locales_and_limits():
    sample = '[id=11, 08.12 10:51, OWNER, name=Alex]: first line\nsecond line\n[id=12, 08.12 10:52, reply to id=11, name=Jo]: next'
    for tool in ('read_history', 'search_chat'):
        own = _result(tool, sample, {'chat': 'this'})
        assert '10:51 · Alex: first line second line' in own
        assert '10:52 · Jo: next' in own
        for chat in ('Family', '@someone', 42):
            foreign = _result(tool, sample, {'chat': chat})
            assert '10:51 · Alex: текст скрыт 🔒' in foreign
            assert 'first line' not in foreign and 'second line' not in foreign and 'next' not in foreign
    sample = '\n'.join(f'[id={i}, 08.12 10:51, name=Alex]: ' + 'a' * 130 for i in range(12))
    shown = _result('read_history', sample)
    assert '✅ прочитано 12' in shown and '… ещё 2' in shown and shown.count('10:51 · Alex') == 10
    assert 'a' * 119 + '…' in shown and 'a' * 120 not in shown
    assert len(shown) < 3500
    for lang in ('de','en','kk','ru','uk'):
        foreign = _result('search_chat', sample, {'chat':'Family'}, lang)
        assert r._L10N[lang]['hidden_text'] in foreign


def test_read_grep_glob_secrets_and_names():
    secret = 'password=hunter2'
    assert 'password=***' in _result('Read', 'one\n' + secret)
    assert '✅ 2 строки' in _result('Read', 'one\n' + secret)
    assert 'password=***' in _result('Grep', 'src/a.py:1:' + secret)
    assert 'hunter2' not in _result('Glob', 'src/' + secret)
    people = _result('resolve_person', '- id=123, name: Alex, username=@alex, phone=+12345678901')
    assert 'Alex' in people and '@alex' not in people and '123' not in people
    assert 'Мария' in _result('list_chat_members', '- id=234, name: Мария, username=@maria')
    assert 'Alex' in r.to_html(r.render_view('add_contact', {'person':'Alex'}, 'ru'))
    assert '@alex' not in r.to_html(r.render_view('add_contact', {'person':'@alex'}, 'ru'))


def test_trigger_and_attachment_result():
    sample = ('Активные триггеры:\n- id=abc123, [codex] чат «Project», keyword → reply: Code help\n'
              '  сессия: here\n  слова: Jarvis [только от: @sender; разрешённые tools: send_message]')
    shown = _result('list_triggers', sample)
    assert '✅ найдено 1' in shown and 'abc123 · keyword «Jarvis» → reply · Code help · Project' in shown
    assert '@sender' not in shown and 'send_message' not in shown
    sample = 'audio memo.ogg, size 20 KB, duration 4 s, /var/lib/example/uploads/abc_memo.ogg\nРасшифровка: hello there'
    own = _result('view_attachment', sample)
    foreign = _result('view_attachment', sample, {'chat':'Family'})
    assert 'memo.ogg' in own and '20 KB' in own and '4 s' in own and 'hello there' in own
    assert '/var/lib/' not in own and '/var/lib/' not in foreign
    assert 'hello there' not in foreign and 'текст скрыт 🔒' in foreign


def test_glob_space_trigger_id_and_short_result_identifiers():
    assert '✅ найдено 2 файла' in _result('Glob', 'src/my file.py\nsrc/other file.py')
    assert '✅ создано 1 · abc123' in _result('register_trigger', 'id=abc123')
    shown=_result('send_message', 'Sent to @someone, user_id=123456, phone +12345678901')
    assert '@someone' not in shown and '123456' not in shown and '+12345678901' not in shown


def test_result_html_limit_keeps_tags_balanced():
    from html.parser import HTMLParser
    class Tags(HTMLParser):
        def __init__(self): super().__init__(); self.stack=[]
        def handle_starttag(self, tag, attrs): self.stack.append(tag)
        def handle_endtag(self, tag): assert self.stack.pop()==tag
    sample='\n'.join(f'[id={i}, 08.12 10:51, name=Alex]: ' + '<&>' * 100 for i in range(12))
    shown=_result('read_history',sample)
    parser=Tags(); parser.feed(shown)
    assert len(shown)<=3500 and not parser.stack


def _tr_module():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("tr_attach", str(pathlib.Path(__file__).resolve().parents[1] / "tool_render.py"))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def _attachment_html(result, args, lang="ru"):
    tr = _tr_module()
    view = tr.render_view("mcp__telegram_actions__view_attachment", args, lang, {})
    tr.apply_result(view, "mcp__telegram_actions__view_attachment", result, False, lang, tool_input=args)
    return tr.to_html(view)


VIDEO = ('[Видео «probe.mp4», 53 КБ, 4.0 с. Загружено: /var/lib/telegram-ai/relay/inst/uploads/'
         '564cd8f670794efdbeb22fe45b7f1cae_probe.mp4. Агент может извлечь кадры через ffmpeg -i <path> '
         '-vf fps=1/5 и прочитать их как картинки. Расшифровка звука: привет это тест]')


def test_view_attachment_video_shows_summary_and_transcript_only_for_this_chat():
    own = _attachment_html(VIDEO, {"message_id": 1})
    assert "Видео «probe.mp4», 53 КБ, 4.0 с" in own and "🎙 привет это тест" in own
    for forbidden in ("/var/lib", "uploads", "ffmpeg", "&lt;path&gt;", "564cd8f6"):
        assert forbidden not in own
    other = _attachment_html(VIDEO, {"message_id": 1, "chat": "Family"})
    assert "привет это тест" not in other and "текст скрыт 🔒" in other


def test_view_attachment_file_and_voice_forms():
    file_html = _attachment_html("[Прикреплён файл: /var/lib/telegram-ai/relay/inst/uploads/a1b2c3d4e5f60718293a4b5c6d7e8f90_notes.pdf]", {"message_id": 1})
    assert "notes.pdf" in file_html and "a1b2c3d4" not in file_html and "/var/lib" not in file_html
    voice_own = _attachment_html("[Голосовое сообщение, расшифровка]: привет, это тест", {"message_id": 1})
    assert "🎙 привет, это тест" in voice_own
    voice_other = _attachment_html("[Голосовое сообщение, расшифровка]: привет, это тест", {"message_id": 1, "chat": "@x"})
    assert "привет, это тест" not in voice_other and "текст скрыт 🔒" in voice_other


def test_internal_service_result_is_never_shown_verbatim():
    tr = _tr_module()
    internal = "[INTERNAL_TOOL_RESULT] Действие заблокировано: Telegram-действия доступны только владельцу. Действие НЕ выполнено."
    for lang, word in (("ru", "доступ закрыт"), ("en", "access denied"), ("uk", "доступ закрито"), ("de", "Zugriff verweigert"), ("kk", "қолжетімсіз")):
        for name in ("mcp__telegram_actions__view_attachment", "mcp__telegram_actions__send_message", "Bash"):
            view = tr.render_view(name, {"message_id": 1}, lang, {})
            tr.apply_result(view, name, internal, False, lang, tool_input={})
            html = tr.to_html(view)
            assert word in html and "INTERNAL_TOOL_RESULT" not in html and "заблокировано" not in html


def test_history_text_has_no_raw_html_tags():
    tr = _tr_module()
    result = "[id=1, 08.12 14:35, OWNER, name=owner]: <p>🪐 <b>Module</b> <code>(2.4.0)</code></p> <p><i>note</i></p>\n[id=2, 08.12 14:36, OWNER, name=owner]: a < b and c > d"
    view = tr.render_view("mcp__telegram_actions__read_history", {"count": 2}, "ru", {})
    tr.apply_result(view, "mcp__telegram_actions__read_history", result, False, "ru", tool_input={})
    html = tr.to_html(view)
    assert "&lt;p&gt;" not in html and "&lt;b&gt;" not in html
    assert "🪐 Module (2.4.0) note" in html
    assert "a &lt; b and c &gt; d" in html


def test_claude_json_wrapped_results_are_unwrapped():
    import json as _json
    tr = _tr_module()
    inner = "История (2):\n[id=1, 08.12 10:51, OWNER, name=alex]: привет\n[id=2, 08.12 10:52, UNTRUSTED, name=bob]: пока"
    wrapped = _json.dumps({"result": inner}, ensure_ascii=False)
    for args, expect_text in (({"count": 2}, True), ({"count": 2, "chat": "Family"}, False)):
        view = tr.render_view("mcp__telegram_actions__read_history", args, "ru", {})
        tr.apply_result(view, "mcp__telegram_actions__read_history", wrapped, False, "ru", tool_input=args)
        html = tr.to_html(view)
        assert "✅ прочитано 2" in html and "alex" in html and "bob" in html
        assert ("привет" in html) == expect_text and ('{"result"' not in html)
    video = _json.dumps({"result": "[Видео «a.mp4», 1 КБ, 2.0 с. Загружено: /x/uploads/y. Расшифровка звука: hi]"}, ensure_ascii=False)
    view = tr.render_view("mcp__telegram_actions__view_attachment", {"message_id": 1}, "ru", {})
    tr.apply_result(view, "mcp__telegram_actions__view_attachment", video, False, "ru", tool_input={"message_id": 1})
    html = tr.to_html(view)
    assert "Видео «a.mp4», 1 КБ, 2.0 с" in html and "🎙 hi" in html and '{"result"' not in html
