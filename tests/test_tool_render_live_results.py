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
    assert 'secret-line' not in output and 'another secret' not in output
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


def test_grep_never_shows_content_lines_as_paths():
    import importlib.util
    spec = importlib.util.spec_from_file_location("tr_leak", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "tool_render.py"))
    tr = importlib.util.module_from_spec(spec); spec.loader.exec_module(tr)
    text = "self.client.download_file(msg, file=source)\nreturn os.path.join(a, b)\nsrc/a.py:12:password = hunter2"
    paths, matches = tr.parse_grep_paths(text)
    assert paths == ["src/a.py"] and matches == 3
    view = tr.apply_result(tr.render_view("Grep", {"pattern": "x"}, "ru"), "Grep", text, False, "ru")
    html = tr.to_html(view)
    assert "download_file" not in html and "os.path.join" not in html and "hunter2" not in html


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
