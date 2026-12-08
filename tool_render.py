"""Privacy-aware views for live tool progress."""

import difflib
import html
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

_LEGACY_WORDS = {
    "en": ("done", "error", "chars", "current chat", "other chat", "messages"),
    "de": ("fertig", "Fehler", "Zeichen", "aktueller Chat", "anderer Chat", "Nachrichten"),
    "kk": ("дайын", "қате", "таңба", "ағымдағы чат", "басқа чат", "хабарлама"),
    "ru": ("готово", "ошибка", "симв.", "текущий чат", "другой чат", "сообщений"),
    "uk": ("готово", "помилка", "симв.", "поточний чат", "інший чат", "повідомлень"),
}
_MORE = {
    "en": ("people", "participants", "photo", "document", "text", "trigger"),
    "de": ("Personen", "Teilnehmer", "Foto", "Dokument", "Text", "Auslöser"),
    "kk": ("адам", "қатысушы", "фото", "құжат", "мәтін", "триггер"),
    "ru": ("человек", "участников", "фото", "документ", "текст", "триггер"),
    "uk": ("людей", "учасників", "фото", "документ", "текст", "тригер"),
}
_HIDDEN = set()
_HIDDEN_PARTS = ("sql", "db", "query", "lightrag", "memory", "ispro")
_UNCHANGED = {"Bash", "WebFetch", "Write",
              "Edit", "TodoWrite", "Task", "Agent", "Skill"}
_HISTORY = {"read_history", "search_chat", "view_attachment"}
_TELEGRAM = {
    "resolve_person", "create_group", "create_channel", "invite_to_group", "get_invite_link",
    "send_message", "send_message_as_bot", "send_file", "set_chat_photo", "edit_message",
    "pin_message", "unpin_message", "delete_chat_messages", "send_photo", "create_file",
    "add_contact", "remove_contact", "block_user", "unblock_user", "leave_chat",
    "list_chat_members", "register_trigger", "remove_trigger", "edit_trigger", "list_triggers",
    "delete_messages", "forward_message",
}
_SENSITIVE_KEYS = ("token", "secret", "password", "passwd", "key", "auth", "cookie", "credential")
_PRIVATE_KEYS = ("chat", "target", "to", "person", "user", "text", "message", "query", "keyword", "title", "members", "path", "content", "prompt", "question", "instruction")
_SERVICE = {"ToolSearch", "ScheduleWakeup", "Monitor", "CronCreate", "CronList",
            "CronDelete", "EnterWorktree", "ExitWorktree", "TaskStop",
            "ListMcpResourcesTool", "ReadMcpResourceTool"}


def _tail(name):
    return name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name


def _one(value):
    return " ".join(str(value).split())


def _scope(data, words):
    target = data.get("chat", data.get("target", data.get("to", data.get("group", ""))))
    if not isinstance(target, (str, int)) or isinstance(target, bool):
        return ""
    return words[3] if str(target).strip().lower() in ("", "this", "current") else words[4]


def _count(data, key, word):
    value = data.get(key)
    return f"{len(value)} {word}" if isinstance(value, list) else ""


def _telegram_call(tail, data, words, more):
    scope = _scope(data, words)
    if tail in ("send_message", "send_message_as_bot"):
        length = f"{len(data['text'])} {words[2]}" if isinstance(data.get("text"), str) else ""
        return "💬", [scope, length]
    if tail in ("send_file", "send_photo", "create_file", "set_chat_photo"):
        kind = more[2] if tail in ("send_photo", "set_chat_photo") else more[4] if tail == "create_file" else more[3]
        return "📎", [kind, scope] if tail != "create_file" else [kind]
    if tail in ("delete_messages", "delete_chat_messages"):
        return "🗑", [_count(data, "ids", words[5])]
    if tail in ("pin_message", "unpin_message", "edit_message"):
        return ("✏️" if tail == "edit_message" else "📌"), [scope]
    if tail in ("create_group", "create_channel"):
        return "➕", [_count(data, "members", more[1])]
    if tail == "invite_to_group":
        return "👥", [_count(data, "members", more[0])]
    if tail == "get_invite_link":
        return "🔗", []
    if tail in ("add_contact", "remove_contact", "block_user", "unblock_user"):
        return "👤", []
    if tail == "leave_chat":
        return "🚪", [scope]
    if tail in ("register_trigger", "edit_trigger", "remove_trigger", "list_triggers"):
        spec = data.get("specs") if tail == "register_trigger" else data.get("updates")
        kind = spec.get("kind") if isinstance(spec, dict) else None
        safe = kind if kind in ("keyword", "link", "button", "semantic", "any") else ""
        return "⚙️", [f"{more[5]}: {safe}" if safe else ""]
    if tail in ("resolve_person", "list_chat_members"):
        return "🔎", []
    if tail == "forward_message":
        return "↪️", [scope]
    return "💬", [scope]


def _call(name, tool_input, language):
    data = tool_input if isinstance(tool_input, dict) else {}
    words = _LEGACY_WORDS.get(language, _LEGACY_WORDS["en"])
    more = _MORE.get(language, _MORE["en"])
    tail = _tail(name)
    if tail == "Bash":
        return "Bash", str(data.get("command", "")), True
    builtins = {
        "Read": ("📖", "file_path"), "Write": ("✏️", "file_path"),
        "Edit": ("✏️", "file_path"), "Grep": ("🔍", "pattern"),
        "Glob": ("🔍", "pattern"), "WebSearch": ("🌐", "query"),
        "WebFetch": ("🌐", "url"), "Task": ("🤖", "description"),
        "Agent": ("🤖", "description"), "Skill": ("🔧", "skill"),
    }
    if tail in builtins:
        icon, field = builtins[tail]
        return f"{icon} {tail}", _one(data.get(field, "")), False
    if tail == "TodoWrite":
        todos = data.get("todos", [])
        lines = [f"{'☑' if t.get('status') == 'completed' else '☐'} {_one(t.get('content', ''))}"
                 for t in todos if isinstance(t, dict)] if isinstance(todos, list) else []
        return "☑ TodoWrite", "\n".join(lines), False
    if tail in _HISTORY:
        count = data.get("count", 50)
        count = count if isinstance(count, int) and 0 <= count <= 10000 else 50
        detail = f"{count} {words[5]}" if tail == "read_history" else _scope(data, words)
        return f"📜 {tail}", detail, False
    if tail in _TELEGRAM:
        icon, details = _telegram_call(tail, data, words, more)
        return f"{icon} {tail}", " · ".join(part for part in details if part), False
    if tail in _SERVICE or tail.startswith(("Cron", "Schedule", "ListMcp", "ReadMcp")):
        return f"🔧 {tail}", "", False
    if tail in ("delegate_to_codex", "delegate_to_claude", "delegate_to_bridge"):
        return f"🤝 {tail}", "", False
    if any(part in str(name).lower() for part in _HIDDEN_PARTS):
        # Same names whose results are hidden (SQL, memory, RAG, ...) must not
        # leak their query text through the call line either.
        return f"🔧 {tail}", "", False
    pairs = []
    for key, value in list(data.items())[:3]:
        field = str(key)
        lower = field.lower()
        shown = "***" if (any(s in lower for s in _SENSITIVE_KEYS + _PRIVATE_KEYS)
                          or isinstance(value, (dict, list, tuple, set))) else _one(value)[:60]
        pairs.append(f"{field}={shown}")
    return f"🔧 {tail}", " · ".join(pairs), False


def render_tool_call(name, tool_input, language):
    """Return (label, content, is_code); never expose input on failure."""
    try:
        return _call(name, tool_input, language)
    except Exception:
        try:
            safe_name = _tail(str(name))
        except Exception:
            safe_name = "tool"
        return f"🔧 {safe_name}", "", False


def _result(name, tool_input, result_text, is_error, language):
    tail = _tail(name)
    hidden = tail in _HIDDEN or any(part in name.lower() for part in _HIDDEN_PARTS)
    if tail in _UNCHANGED and not hidden:
        return None
    words = _LEGACY_WORDS.get(language, _LEGACY_WORDS["en"])
    value = str(result_text or "")
    if is_error:
        return [(f"❌ {words[1]}", "" if hidden or len(value) >= 120 else _clip(value,120))]
    if hidden or len(value) > 200:
        return [(f"✅ {words[0]} · {len(value)} {words[2]}", "")]
    return [(f"✅ {words[0]}", _clip(value,200))]


def render_tool_result(name, tool_input, result_text, is_error, language):
    """Return replacement result blocks, or None for the caller's legacy rendering."""
    try:
        if _tail(name) in ('WebSearch','Grep','Glob','read_history','search_chat','Read','resolve_person','list_chat_members','list_triggers','view_attachment','register_trigger','edit_trigger','remove_trigger'):
            view=apply_result(render_view(name,tool_input,language),name,result_text,is_error,language,tool_input=tool_input)
            return [(view.result, '')]
        return _result(name, tool_input, result_text, is_error, language)
    except Exception:
        try:
            words = _LEGACY_WORDS.get(language, _LEGACY_WORDS["en"])
        except Exception:
            words = _LEGACY_WORDS["en"]
        return [(f"❌ {words[1]}" if is_error else f"✅ {words[0]}", "")]

# The structured API is deliberately separate from the legacy tuple API above.
@dataclass
class ToolView:
    title: str
    quote: list[str] = field(default_factory=list)
    code: str = ""
    code_lang: str = ""
    expandable: bool = False
    footer: str = ""
    running: str = ""
    sources: list[dict] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    result: str = ""


_TITLES = {
    "read_history": ("📜 Reading history", "📜 Чтение истории"), "search_chat": ("🔎 Search history", "🔎 Поиск по истории"),
    "view_attachment": ("🖼 Viewing attachment", "🖼 Просмотр вложения"), "image_view": ("🖼 Viewing image", "🖼 Просмотр изображения"), "Read": ("📖 Reading file", "📖 Чтение файла"),
    "Write": ("✏️ Editing file", "✏️ Правка файла"), "Edit": ("✏️ Editing file", "✏️ Правка файла"),
    "Bash": ("🔧 Running command", "🔧 Выполнение команды"), "Grep": ("🔍 Search files", "🔍 Поиск по файлам"),
    "Glob": ("🔍 Search files", "🔍 Поиск по файлам"), "WebSearch": ("🌐 Search web", "🌐 Поиск в интернете"),
    "WebFetch": ("🌐 Opening page", "🌐 Открываю страницу"), "Task": ("🤖 Starting task", "🤖 Запуск задачи"),
    "Agent": ("🤖 Starting agent", "🤖 Запуск агента"), "TodoWrite": ("☑ Updating tasks", "☑ Обновление задач"),
    "Skill": ("🧩 Using skill", "🧩 Использование навыка"), "ToolSearch": ("🧰 Loading tool", "🧰 Подгружаю инструмент"),
    "register_trigger": ("⚙️ Creating trigger", "⚙️ Создание триггера"), "edit_trigger": ("✏️ Editing trigger", "✏️ Изменение триггера"),
    "remove_trigger": ("🗑 Removing trigger", "🗑 Удаление триггера"), "list_triggers": ("📋 Trigger list", "📋 Список триггеров"),
    "fileChange": ("✏️ File changes", "✏️ Правки файлов"),
}
_TG_TITLES = {
    "send_message": ("💬 Sending message", "💬 Отправка сообщения"), "send_message_as_bot": ("💬 Sending message", "💬 Отправка сообщения"),
    "send_file": ("📎 Sending file", "📎 Отправка файла"), "send_photo": ("🖼 Sending photo", "🖼 Отправка фото"),
    "create_file": ("📄 Creating file", "📄 Создание файла"), "set_chat_photo": ("🖼 Setting chat photo", "🖼 Установка фото чата"),
    "delete_messages": ("🗑 Deleting messages", "🗑 Удаление сообщений"), "delete_chat_messages": ("🗑 Deleting messages", "🗑 Удаление сообщений"),
    "pin_message": ("📌 Pinning message", "📌 Закрепление сообщения"), "unpin_message": ("📌 Unpinning message", "📌 Открепление сообщения"),
    "edit_message": ("✏️ Editing message", "✏️ Правка сообщения"), "create_group": ("➕ Creating group", "➕ Создание группы"),
    "create_channel": ("➕ Creating channel", "➕ Создание канала"), "invite_to_group": ("👥 Inviting people", "👥 Приглашение людей"),
    "get_invite_link": ("🔗 Getting invite link", "🔗 Получение ссылки"), "add_contact": ("👤 Adding contact", "👤 Добавление контакта"),
    "remove_contact": ("👤 Removing contact", "👤 Удаление контакта"), "block_user": ("🚫 Blocking user", "🚫 Блокировка пользователя"),
    "unblock_user": ("👤 Unblocking user", "👤 Разблокировка пользователя"), "leave_chat": ("🚪 Leaving chat", "🚪 Выход из чата"),
    "forward_message": ("↪️ Forwarding message", "↪️ Пересылка сообщения"), "resolve_person": ("🔎 Finding person", "🔎 Поиск человека"),
    "list_chat_members": ("🔎 Listing members", "🔎 Список участников"),
}
_SERVICE_TITLES = {n: ("🔧 " + n, "🔧 " + n) for n in _SERVICE}
_SERVICE_TITLES.update({"ScheduleWakeup": ("⏰ Scheduling wakeup", "⏰ Откладываю"), "Monitor": ("👁 Monitoring", "👁 Наблюдение"), "CronCreate": ("⏰ Creating schedule", "⏰ Создание расписания"), "CronList": ("📋 Listing schedules", "📋 Список расписаний"), "CronDelete": ("🗑 Deleting schedule", "🗑 Удаление расписания"), "EnterWorktree": ("🌿 Entering worktree", "🌿 Вход в рабочее дерево"), "ExitWorktree": ("🌿 Leaving worktree", "🌿 Выход из рабочего дерева"), "TaskStop": ("⏹ Stopping task", "⏹ Остановка задачи"), "ListMcpResourcesTool": ("📚 Listing resources", "📚 Список ресурсов"), "ReadMcpResourceTool": ("📖 Reading resource", "📖 Чтение ресурса")})
_L10N = {
    "en": {"done":"done","error":"error","found":"found","read":"read","created":"created","changed":"changed","removed":"removed","user":"user","other_chat":"other chat","this_chat":"this chat","all_chats":"all chats","lines":("line","lines"),"messages":("message","messages"),"deleted":"deleted","added":"added"},
    "de": {"done":"fertig","error":"Fehler","found":"gefunden","read":"gelesen","created":"erstellt","changed":"geändert","removed":"gelöscht","user":"Benutzer","other_chat":"anderer Chat","this_chat":"dieser Chat","all_chats":"alle Chats","lines":("Zeile","Zeilen"),"messages":("Nachricht","Nachrichten"),"deleted":"entfernt","added":"hinzugefügt"},
    "kk": {"done":"дайын","error":"қате","found":"табылды","read":"оқылды","created":"жасалды","changed":"өзгертілді","removed":"жойылды","user":"пайдаланушы","other_chat":"басқа чат","this_chat":"осы чат","all_chats":"барлық чаттар","lines":("жол",),"messages":("хабарлама",),"deleted":"жойылды","added":"қосылды"},
    "ru": {"done":"готово","error":"ошибка","found":"найдено","read":"прочитано","created":"создано","changed":"изменено","removed":"удалён","user":"пользователь","other_chat":"другой чат","this_chat":"этот чат","all_chats":"все чаты","lines":("строка","строки","строк"),"messages":("сообщение","сообщения","сообщений"),"deleted":"удалено","added":"добавлено"},
    "uk": {"done":"готово","error":"помилка","found":"знайдено","read":"прочитано","created":"створено","changed":"змінено","removed":"видалено","user":"користувач","other_chat":"інший чат","this_chat":"цей чат","all_chats":"усі чати","lines":("рядок","рядки","рядків"),"messages":("повідомлення","повідомлення","повідомлень"),"deleted":"видалено","added":"додано"},
}

_L10N_EXTRA = {
    'en': dict(characters=('character','characters'), participants=('participant','participants'), people=('person','people'), history_last='last', history_around='around message', history_today='today', photo='photo', file='file', document='document', text='text', reset='reset', yes='yes', no='no', created_file='📄 Created file', seconds='s', in_word='in'),
    'de': dict(characters=('Zeichen','Zeichen'), participants=('Teilnehmer','Teilnehmer'), people=('Person','Personen'), history_last='letzte', history_around='um die Nachricht', history_today='heute', photo='Foto', file='Datei', document='Dokument', text='Text', reset='zurückgesetzt', yes='ja', no='nein', created_file='📄 Datei erstellt', seconds='s', in_word='in'),
    'kk': dict(characters=('таңба',), participants=('қатысушы',), people=('адам',), history_last='соңғы', history_around='хабарлама маңында', history_today='бүгін', photo='фото', file='файл', document='құжат', text='мәтін', reset='қалпына келтірілді', yes='иә', no='жоқ', created_file='📄 Файл жасалды', seconds='с', in_word='ішінде'),
    'ru': dict(characters=('символ','символа','символов'), participants=('участник','участника','участников'), people=('человек','человека','человек'), history_last='последние', history_around='вокруг сообщения', history_today='за сегодня', photo='фото', file='файл', document='документ', text='текст', reset='сброшено', yes='да', no='нет', created_file='📄 Создан файл', seconds='с', in_word='в'),
    'uk': dict(characters=('символ','символи','символів'), participants=('учасник','учасники','учасників'), people=('людина','людини','людей'), history_last='останні', history_around='навколо повідомлення', history_today='за сьогодні', photo='фото', file='файл', document='документ', text='текст', reset='скинуто', yes='так', no='ні', created_file='📄 Створено файл', seconds='с', in_word='в'),
}
for _lang, _extra in _L10N_EXTRA.items():
    _L10N[_lang].update(_extra)
_NEW_WORDS = {
 'en': dict(searching='Searching…', opening='Opening…', loading='Loading…', working='Working…', nothing='Nothing found', sources=('source','sources'), matches=('match','matches'), files=('file','files'), in_word='in'),
 'de': dict(searching='Suche…', opening='Öffne…', loading='Lade…', working='Arbeite…', nothing='Nichts gefunden', sources=('Quelle','Quellen'), matches=('Treffer','Treffer'), files=('Datei','Dateien'), in_word='in'),
 'kk': dict(searching='Іздеп жатырмын…', opening='Ашып жатырмын…', loading='Жүктеп жатырмын…', working='Жұмыс істеп жатырмын…', nothing='Ештеңе табылмады', sources=('дереккөз',), matches=('сәйкестік',), files=('файл',), in_word='ішінде'),
 'ru': dict(searching='Ищу…', opening='Открываю…', loading='Загружаю…', working='Работаю…', nothing='Ничего не найдено', sources=('источник','источника','источников'), matches=('совпадение','совпадения','совпадений'), files=('файл','файла','файлов'), in_word='в'),
 'uk': dict(searching='Шукаю…', opening='Відкриваю…', loading='Завантажую…', working='Працюю…', nothing='Нічого не знайдено', sources=('джерело','джерела','джерел'), matches=('збіг','збіги','збігів'), files=('файл','файли','файлів'), in_word='у'),
}
for _lang, _extra in _NEW_WORDS.items():
    _L10N[_lang].update(_extra)
_FILES_IN = {
 'en': ('file','files'), 'de': ('Datei','Dateien'), 'kk': ('файл',),
 'ru': ('файле','файлах','файлах'), 'uk': ('файлі','файлах','файлах'),
}
for _lang, _forms in _FILES_IN.items():
    _L10N[_lang]['files_in'] = _forms
for _lang in _L10N:
    _L10N[_lang]['title_index'] = 1 if _lang == 'ru' else 0

_WORDS = _L10N

for _lang, _word in {"en": "access denied", "de": "Zugriff verweigert", "kk": "қолжетімсіз",
                     "ru": "доступ закрыт", "uk": "доступ закрито"}.items():
    _L10N[_lang]["denied"] = _word

def plural(n, key, language):
    forms = _L10N.get(language, _L10N['en'])[key]
    if len(forms) == 1: return forms[0]
    if len(forms) == 2: return forms[0 if n == 1 else 1]
    return forms[2 if 11 <= n % 100 <= 14 else 0 if n % 10 == 1 else 1 if 2 <= n % 10 <= 4 else 2]

_SECRET_PATTERNS = [
    (r'-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?-----END [^-\n]*PRIVATE KEY-----', '***'),
    (r'(?i)(://[^\s:/@]+:)[^\s/@]+(@)', r'\1***\2'),
    (r'\b\d{6,12}:[A-Za-z0-9_-]{30,}\b', '***'),
    (r'\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}|AKIA[A-Z0-9]{16})\b', '***'),
    (r'(?i)(\bBearer\s+)[A-Za-z0-9._~+/-]+', r'\1***'),
    (r'\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '***'),
    (r'(?i)(["\']?[^\s"\'=,:]*(?:token|secret|password|passwd|key|auth|cookie|credential|api)[^\s"\'=,:]*["\']?\s*(?:=|:)\s*["\']?)[^\s,"\'}]+', r'\1***'),
    (r'(?<![\w/.])(?=[A-Za-z0-9_+=-]{40,}(?![\w/.]))(?=[A-Za-z0-9_+=-]*[a-z])(?=[A-Za-z0-9_+=-]*[A-Z])(?=[A-Za-z0-9_+=-]*\d)[A-Za-z0-9_+=-]{40,}(?![\w/.])', '***'),
]
def mask_secrets(text):
    value = str(text or '')
    for pattern, replacement in _SECRET_PATTERNS:
        value = re.sub(pattern, replacement, value)
    return value

def _safe(value, limit=300):
    return mask_secrets(_one(value))[:limit]

def _source(item):
    if not isinstance(item, dict): return None
    title, url = item.get('title'), item.get('url')
    if not isinstance(title, str) or not title.strip() or not isinstance(url, str): return None
    try:
        domain = item.get('domain') or urlsplit(url).netloc
    except ValueError:
        domain = ''
    if not isinstance(domain, str): domain = ''
    domain = domain.lower()
    return dict(title=title, url=url, domain=domain.removeprefix('www.'))

def _dedupe_sources(sources):
    seen, out = set(), []
    for source in sources:
        key = source['url'].split('#', 1)[0].rstrip('/').lower()
        if key in seen: continue
        seen.add(key); out.append(source)
    return out

def parse_web_results_codex(results):
    return _dedupe_sources([source for item in (results if isinstance(results, list) else [])
            if isinstance(item, dict) and item.get('type') == 'text_result'
            if (source := _source(item))])

def parse_web_results_claude(text):
    if not isinstance(text, str) or 'Links:' not in text: return None
    part = text.split('Links:', 1)[1].lstrip()
    if not part.startswith('['): return None
    try:
        items, _ = json.JSONDecoder().raw_decode(part)
        if isinstance(items, list): return _dedupe_sources([s for item in items if (s := _source(item))])
    except (ValueError, TypeError): pass
    # A truncated array can still contain complete objects.
    items = []
    for match in re.finditer(r'\{[^{}]*\}', part):
        try: items.append(json.loads(match.group()))
        except ValueError: continue
    sources = _dedupe_sources([s for item in items if (s := _source(item))])
    return sources or None

_PATH_TOKEN = re.compile(r'^[A-Za-z0-9_@+~.\-/\\]+$')

def _looks_like_path(token):
    # Fail closed: a line of code or prose must never be shown as a file name.
    if not token or len(token) > 260 or not _PATH_TOKEN.match(token): return False
    return '/' in token or bool(re.search(r'\.[A-Za-z0-9]{1,8}$', token))

def parse_grep_paths(text):
    """Return (paths, match_count) or None. Paths come only from path-looking tokens."""
    if not isinstance(text, str): return None
    paths, matches = [], 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line: continue
        matches += 1
        token = line.split(':', 1)[0].strip()
        if _looks_like_path(token): paths.append(token)
    if not matches: return ([], 0)
    return (paths, matches)

def _visible_name(value, context, language):
    words = _L10N.get(language, _L10N['en'])
    hints = (context or {}).get('name_hints', {}) or {}
    hinted = isinstance(hints, dict) and str(value) in hints
    candidate = hints[str(value)] if hinted else value
    candidate = str(candidate or '')
    if candidate and not candidate.startswith('@') and not candidate.isdigit() and not re.fullmatch(r'\+?\d[\d\s()-]{5,}',candidate):
        return _safe(candidate, 80)
    return words['user']

def _chat(value, context, language):
    words = _L10N.get(language, _L10N['en'])
    if str(value or '').lower() in ('', 'this', 'current'): return words['this_chat']
    name = _visible_name(value, context, language)
    return words['other_chat'] if name == words['user'] else name

def _diff(lines, language, limit=20):
    changed = [line for line in lines if line.startswith(('+','-')) and not line.startswith(('+++','---'))]
    plus = sum(x.startswith('+') for x in changed); minus = len(changed)-plus
    code = '\n'.join(mask_secrets(x[:101]) for x in changed[:limit])
    if len(changed)>limit: code += f'\n… {len(changed)-limit} {plural(len(changed)-limit,"lines",language)}'
    w = _L10N.get(language, _L10N['en'])
    return code, f'{w["deleted"]} {minus} {plural(minus,"lines",language)}, {w["added"]} {plus} {plural(plus,"lines",language)}'

_KIND = {'keyword':'слово','link':'ссылка','button':'кнопка','semantic':'по смыслу','any':'любое сообщение'}
_ACTION = {'notify':'уведомить','reply':'ответить','delete':'удалить','confirm':'спросить подтверждение','agent':'запустить агента','post':'опубликовать'}
_FIELDS_RU = {'kind':'Вид','value':'Условие','action':'Действие','engine':'Движок','verify':'Проверка','instruction':'Инструкция','reply_text':'Текст ответа','label':'Метка','report_to':'Отчёт','allowed_tools':'Инструменты','include_chat_context':'Контекст чата','progress':'Прогресс','session':'Сессия','target':'Куда','template':'Шаблон','as_bot':'От имени бота','only_senders':'Отправители','trusted_senders':'Исключения','skip_admins':'Пропускать админов','confirm_users':'Подтверждают'}
def _trigger_lines(spec, language, context):
    if not isinstance(spec, dict): return []
    out=[]
    for key,value in spec.items():
        if key not in _FIELDS_RU: continue
        label = _TRIGGER_LABELS[language][key]
        if value is None: shown = _L10N[language]['reset']
        elif key=='kind': shown = _TRIGGER_KINDS[language].get(value, _safe(value))
        elif key=='action': shown = _TRIGGER_ACTIONS[language].get(value, _safe(value))
        elif key in ('only_senders','trusted_senders','confirm_users'): shown = str(len(value)) if isinstance(value,list) else '0'
        elif key=='target': shown = _chat(value,context,language)
        elif isinstance(value,bool): shown = _L10N[language]['yes' if value else 'no']
        elif isinstance(value,list): shown = ', '.join(_safe(x,80) for x in value[:10]) if key not in ('value',) else '«'+', '.join(_safe(x,80) for x in value[:10])+'»'
        else: shown = _safe(value,300)
        if key=='value' and value is not None and not isinstance(value,list): shown=f'«{shown}»'
        out.append(f'{label}: {shown}')
    return out

def render_view(name, tool_input, language='en', context=None):
    data = tool_input if isinstance(tool_input,dict) else {}
    context = context or {}; tail=_tail(str(name)); lang=language if language in _L10N else 'en'; w=_L10N[lang]
    title = (_TITLES.get(tail) or _TG_TITLES.get(tail) or _SERVICE_TITLES.get(tail) or (f'🔧 {tail}',f'🔧 {tail}'))[w['title_index']]
    if lang in _EXTRA_TITLES and tail in _EXTRA_TITLES[lang]: title = _EXTRA_TITLES[lang][tail]
    if lang in _EXTRA_TG and tail in _EXTRA_TG[lang]: title = _EXTRA_TG[lang][tail]
    if lang in _EXTRA_SERVICE and tail in _EXTRA_SERVICE[lang]: title = _EXTRA_SERVICE[lang][tail]
    if tail.startswith("delegate_to_"):
        title = {"ru":"🤝 Делегирование задачи","uk":"🤝 Делегування завдання","de":"🤝 Aufgabe delegieren","kk":"🤝 Тапсырманы тапсыру","en":"🤝 Delegating task"}[lang]
    v=ToolView(title)
    running_key = {'WebSearch':'searching','WebFetch':'opening','view_attachment':'loading','Task':'working','Agent':'working'}.get(tail)
    if running_key: v.running='⏳ '+w[running_key]
    if any(part in str(name).lower() for part in _HIDDEN_PARTS): return v
    if tail=='read_history':
        n=data.get('count',50); n=n if isinstance(n,int) else 50
        mode=data.get('direction') or 'last'; mode=w.get({'last':'history_last','after':'history_around','before':'history_around','today':'history_today'}.get(mode,''),_safe(mode))
        v.quote=[f'{n} {plural(n,"messages",lang)} · {mode} · {_chat(data.get("chat"),context,lang)}']
    elif tail=='search_chat': v.quote=[f'«{_safe(data.get("query",data.get("keyword","")))}» · {data.get("limit",data.get("count",20))} · {_chat(data.get("chat"),context,lang)}']
    elif tail in ('view_attachment','image_view'): pass
    elif tail=='Bash': v.code=mask_secrets(data.get('command',''))
    elif tail in ('WebSearch','ToolSearch'): v.quote=[_safe(data.get('query',''))] if data.get('query') else []
    elif tail=='WebFetch':
        p=urlsplit(str(data.get('url',''))); v.quote=[_safe(p.netloc+p.path)] if p.netloc else []
    elif tail in ('Grep','Glob'): v.quote=[_safe(data.get('pattern','')), _safe(data.get('path',data.get('directory','')))]
    elif tail=='Read':
        path=str(data.get('file_path',''))
        match=re.fullmatch(r'/var/lib/telegram-ai/relay/[^/]+/uploads/[a-fA-F0-9]{32}_(.+)',path)
        v.quote=[_safe(match.group(1) if match else path)]
    elif tail in ('Task','Agent') or tail.startswith('delegate_to_'): v.quote=[_safe(data.get('description') or data.get('prompt') or data.get('task'),150)]
    elif tail=='TodoWrite': v.quote=[('☑ ' if t.get('status')=='completed' else '☐ ')+_safe(t.get('content')) for t in data.get('todos',[]) if isinstance(t,dict)]
    elif tail=='Skill': v.quote=[_safe(data.get('skill') or data.get('name'))]
    elif tail in ('Edit','Write'):
        path=_safe(data.get('file_path','')); v.title += f' · {path}' if path else ''
        old=data.get('old_string','') if tail=='Edit' else data.get('old_content')
        new=data.get('new_string','') if tail=='Edit' else data.get('content','')
        if tail=='Write' and old is None: v.title=w['created_file']+ (f' · {path}' if path else '')
        old_lines=str(old or '').splitlines(); new_lines=str(new or '').splitlines()
        if max(len(old_lines),len(new_lines)) > 3000:
            from collections import Counter
            removed=sum((Counter(old_lines)-Counter(new_lines)).values())
            added=sum((Counter(new_lines)-Counter(old_lines)).values())
            v.footer=f'{w["deleted"]} {removed} {plural(removed,"lines",lang)}, {w["added"]} {added} {plural(added,"lines",lang)}'
        else:
            lines=list(difflib.ndiff(old_lines,new_lines))
            changes=[('+'+x[2:] if x.startswith('+ ') else '-'+x[2:]) for x in lines if x.startswith(('+ ','- '))]
            v.code,v.footer=_diff(changes,lang,15 if tail=='Write' and old is None else 20); v.code_lang='diff'
    elif tail=='fileChange':
        changes=data.get('changes') or []; changes=[dict(path=k,**(x if isinstance(x,dict) else {})) for k,x in changes.items()] if isinstance(changes,dict) else changes
        chunks=[]; totals=[]
        for change in changes[:3]:
            if not isinstance(change,dict): continue
            path=_safe(change.get('path','')); raw=change.get('unified_diff') or change.get('diff') or ''
            code,footer=_diff(str(raw).splitlines(),lang); chunks.append(path+'\n'+code); totals.append(path+': '+footer)
        v.code='\n'.join(chunks); v.code_lang='diff'; v.footer='\n'.join(totals)
    elif tail=='register_trigger':
        specs=data.get('specs',[]); specs=specs if isinstance(specs,list) else [specs]
        for i,spec in enumerate(specs):
            if len(specs)>1: v.quote.append(f'{i+1}.')
            v.quote.extend(_trigger_lines(spec,lang,context))
        if str(data.get('scope') or '').strip().lower()=='global': v.quote.append(w['all_chats'])
    elif tail=='edit_trigger': v.quote=_trigger_lines(data.get('updates'),lang,context)
    elif tail=='remove_trigger': v.quote=[_safe(data.get('trigger_id',''))]
    elif tail=='list_triggers': v.quote=[w['all_chats'] if str(data.get('scope') or '').strip().lower()=='global' or str(data.get('chat') or '').strip().lower() in ('all','everywhere','все','везде','всех','любой','любые') else _chat(data.get('chat'),context,lang)]
    elif tail in ('send_message','send_message_as_bot'):
        n=len(str(data.get('text',''))); v.quote=[_chat(data.get('target',data.get('chat')),context,lang),f'{n} {plural(n,"characters",lang)}']
    elif tail in ('send_file','send_photo','create_file','set_chat_photo'):
        v.quote=[w['photo' if tail in ('send_photo','set_chat_photo') else 'file']]
        if tail!='create_file': v.quote.append(_chat(data.get('target',data.get('chat')),context,lang))
    elif tail in ('delete_messages','delete_chat_messages'): v.quote=[str(len(data.get('ids',[]))) if isinstance(data.get('ids'),list) else '0']
    elif tail in ('pin_message','unpin_message','edit_message','leave_chat','forward_message','get_invite_link'): v.quote=[_chat(data.get('to',data.get('target',data.get('chat',data.get('group')))),context,lang)]
    elif tail in ('create_group','create_channel'):
        title_name=data.get('title') or data.get('name'); v.quote=[_chat(title_name,context,lang)] if title_name else []
        if isinstance(data.get('members'),list):
            n=len(data['members']); v.quote.append(f'{n} {plural(n,"participants",lang)}')
    elif tail=='invite_to_group':
        members=data.get('members',[]); v.quote=[', '.join(_visible_name(x,context,lang) for x in members) if isinstance(members,list) and members else w['user'],_chat(data.get('group',data.get('chat')),context,lang)]
    elif tail in ('add_contact','remove_contact','block_user','unblock_user'): v.quote=[_visible_name(data.get('person',data.get('target',data.get('user'))),context,lang)]
    elif tail in ('resolve_person','list_chat_members'): pass
    elif tail=='ScheduleWakeup':
        seconds=data.get('seconds',data.get('duration_seconds',0)); v.title += f' {seconds} {w["seconds"]}' if seconds else ''
    elif tail in ('Monitor','CronCreate'):
        v.quote=[_safe(data.get('description') or data.get('prompt') or data.get('query') or data.get('schedule') or data.get('cron') or '',150)]
    elif tail in ('ListMcpResourcesTool','ReadMcpResourceTool'):
        server=_safe(data.get('server') or data.get('server_name') or '',80)
        if server: v.title += ' · '+server
    elif tail in _SERVICE_TITLES: pass
    else:
        v.quote=[f'{_safe(k,50)}={"***" if any(s in str(k).lower() for s in _SENSITIVE_KEYS+_PRIVATE_KEYS) else _safe(val,60)}' for k,val in list(data.items())[:3]]
    if tail in ('edit_trigger','remove_trigger') and str(data.get('scope') or '').strip().lower()=='global':
        v.quote.append(w['all_chats'])
    v.quote=[x for x in v.quote if x]; v.expandable=len(v.quote)>3 or len('\n'.join(v.quote))>250
    return v

def render_result_line(name, tool_input=None, result_text='', is_error=False, language='en'):
    lang=language if language in _L10N else 'en'; w=_L10N[lang]; tail=_tail(str(name)); value=str(result_text or '')
    hidden=any(p in str(name).lower() for p in _HIDDEN_PARTS)
    if is_error: return '❌ '+w['error']+((': '+_safe(value,120)) if value and not hidden else '')
    if tail in ('read_history','search_chat'):
        n=len(re.findall(r'\[id=',value)); return f'✅ {w["read" if tail=="read_history" else "found"]} {n}'
    if tail=='register_trigger':
        specs=(tool_input or {}).get('specs',[]) if isinstance(tool_input,dict) else []
        count=len(specs) if isinstance(specs,list) and specs else (1 if specs or re.search(r'\bid=',value) else 0)
        return f'✅ {w["created"]} {count}'
    if tail=='edit_trigger': return '✅ '+w['changed']
    if tail=='remove_trigger': return '✅ '+w['removed']
    if tail=='list_triggers': return f'✅ {w["found"]} {len(re.findall(r"(?m)^- id=",value))}'
    if tail in ('resolve_person','list_chat_members'): return f'✅ {w["found"]} {len(_people(value))}'
    if tail=='Read': return f'✅ {len(value.splitlines())} {plural(len(value.splitlines()),"lines",lang)}'
    return '✅ '+w['done']

_RESULT_WORDS = {
    'en': ('text hidden 🔒', '… {n} more'), 'de': ('Text verborgen 🔒', '… noch {n}'),
    'kk': ('мәтін жасырылды 🔒', '… тағы {n}'), 'ru': ('текст скрыт 🔒', '… ещё {n}'),
    'uk': ('текст приховано 🔒', '… ще {n}'),
}
for _lang, (_hidden_text, _more_text) in _RESULT_WORDS.items():
    _L10N[_lang].update(hidden_text=_hidden_text, more_text=_more_text)

def _clip(value, limit):
    value = mask_secrets(_one(value))
    value = re.sub(r'(?<!\w)@\w+\b', '***', value)
    value = re.sub(r'(?<!\w)\+?\d[\d() -]{7,}\d\b', '***', value)
    value = re.sub(r'\b(?:user_id|sender_id|person_id)\s*[:=]\s*\d+\b', '***', value, flags=re.I)
    return value[:limit - 1] + '…' if len(value) > limit else value

def _other_chat(tool_input):
    chat = tool_input.get('chat', '') if isinstance(tool_input, dict) else ''
    return str(chat or '').strip().lower() not in ('', 'this', 'current')

def _history_rows(value):
    rows = []
    for line in str(value or '').splitlines():
        match = re.match(r'^\[id=\d+\b([^\]]*)\]:?\s*(.*)$', line)
        if match:
            header, body = match.groups()
            time = re.search(r'\b\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\s+\d{1,2}:\d{2}\b|\b\d{1,2}:\d{2}\b', header)
            name = re.search(r'\bname=([^,\]]+)', header)
            rows.append([time.group() if time else '', name.group(1).strip() if name else '', body])
        elif rows: rows[-1][2] += ' ' + line.strip()
    # Messages the userbot itself sent are stored with Telegram HTML markup: show them as plain text.
    for row in rows:
        row[2] = re.sub(r'\s+', ' ', re.sub(r'</?(?:p|b|i|u|s|em|strong|code|pre|a|br|blockquote|tg-spoiler)\b[^>]{0,200}>', ' ', row[2])).strip()
    return rows

def _people(value):
    rows = []
    for line in str(value or '').splitlines():
        name = re.search(r'\b(?:name|Name|имя|ім.я|аты)\s*[:=]\s*([^,\]\n]+)', line)
        if name: candidate = name.group(1).strip()
        elif re.match(r'^\s*[-•]\s*', line):
            candidate = re.sub(r'^\s*[-•]\s*', '', line)
            candidate = re.split(r'\s*(?:\bid=|@|\+?\d[\d() -]{6,})', candidate, 1)[0].strip(' ,:')
        else: continue
        candidate = re.sub(r'@\w+|\+?\d[\d() -]{6,}|\bid\s*[:=]\s*\d+', '', candidate).strip(' ,:')
        if candidate and not candidate.isdigit(): rows.append(_clip(candidate, 80))
    return rows

def _trigger_rows(value):
    rows = []
    for match in re.finditer(r'(?ms)^- id=([^,\s]+),\s*\[([^]]+)\]\s*([^\n]*)(.*?)(?=^- id=|\Z)', str(value or '')):
        ident, engine, first, rest = match.groups()
        kind_action = re.search(r'([\w-]+)\s*→\s*([^:]+):\s*([^\n]+)', first)
        words = re.search(r'(?m)^\s*(?:слова|words|Wörter|сөздер|слова)\s*:\s*([^\n\[]+)', rest)
        chat = re.search(r'чат\s+«([^»]+)»', first)
        kind = kind_action.group(1) if kind_action else engine
        action = kind_action.group(2).strip() if kind_action else ''
        label = kind_action.group(3).strip() if kind_action else ''
        word = _clip(words.group(1).strip(), 80) if words else ''
        rows.append(_clip(f'{ident} · {kind} «{word}» → {action} · {label}' + (f' · {chat.group(1)}' if chat else ''), 240))
    return rows

_UPLOAD_PATH = re.compile(r'/[^\s\]\[,;]*uploads/[^\s\]\[,;]*')
_UPLOADED_SEGMENT = re.compile(r'(?:Загружено|Uploaded|Hochgeladen|Завантажено|Жүктелді)\s*:\s*\S+', re.I)
_FFMPEG_HINT = re.compile(r'[^.\[\]]*ffmpeg[^.\]]*\.?')
_VIDEO_TRANSCRIPT = re.compile(r'(?:Расшифровка звука|Audio transcript|Audiotranskript|Розшифровка звуку|Дыбыс транскрипциясы|Расшифровка|Transcription|Transcript)\s*:\s*(.*?)\s*\]?\s*$', re.S | re.I)
_VOICE_TRANSCRIPT = re.compile(r'^\[([^\]]*(?:расшифр|transcr|Transkr|розшифр|транскрип)[^\]]*)\]\s*:\s*(.*)$', re.S | re.I)


def _attachment_parts(value):
    """Split a view_attachment result into a short description and the audio transcript."""
    text = str(value or '').strip()
    transcript = ''
    voice = _VOICE_TRANSCRIPT.match(text)
    if voice:
        head, transcript = voice.group(1), voice.group(2)
    else:
        found = _VIDEO_TRANSCRIPT.search(text)
        if found:
            transcript = found.group(1)
            text = text[:found.start()]
        text = _UPLOADED_SEGMENT.sub('', text)
        text = _FFMPEG_HINT.sub('', text)
        # What is left of a server path is only the file name, without the upload hash.
        text = _UPLOAD_PATH.sub(lambda m: re.sub(r'^[0-9a-fA-F]{32}_', '', m.group(0).rsplit('/', 1)[-1]), text)
        head = text
    head = re.sub(r'\s+', ' ', head).strip(' []:.')
    return head, transcript.strip()


def _unwrap_result(value):
    """Claude hands MCP results over as a JSON object {"result": "..."}; show the inner text."""
    text = str(value or '')
    stripped = text.strip()
    if stripped.startswith('{') and '"result"' in stripped[:30]:
        try:
            data = json.loads(stripped)
        except ValueError:
            return text
        if isinstance(data, dict) and isinstance(data.get('result'), str):
            return data['result']
    return text


def apply_result(view, name, result_text='', is_error=False, language='en', *, results=None, tool_input=None):
    lang=language if language in _L10N else 'en'; w=_L10N[lang]; tail=_tail(str(name))
    view.running=''; view.sources=[]; view.paths=[]
    value=_unwrap_result(result_text)
    hidden=any(p in str(name).lower() for p in _HIDDEN_PARTS)
    if hidden:
        view.quote=[]; view.result=f'✅ {w["done"]} · {len(value)} {plural(len(value),"characters",lang)}'
        if is_error: view.result='❌ '+w['error']
        return view
    if value.lstrip().startswith('[INTERNAL_TOOL_RESULT]') or value.lstrip().startswith('INTERNAL_TOOL_RESULT]'):
        view.quote=[]; view.result='⛔ '+w['denied']
        return view
    if is_error:
        view.result='❌ '+w['error']+(': '+_safe(result_text,120) if result_text else '')
    elif tail=='WebSearch':
        sources = parse_web_results_codex(results) if results is not None else parse_web_results_claude(result_text)
        if sources is None: view.result='✅ '+w['done']
        elif not sources: view.result='🔍 '+w['nothing']
        else:
            view.result=f'✅ {w["found"]} {len(sources)} {plural(len(sources),"sources",lang)}'
            view.sources=sources[:8]
    elif tail in ('Grep','Glob'):
        parsed=parse_grep_paths(result_text)
        if parsed is None: view.result='✅ '+w['done']
        else:
            paths, matches=parsed; unique=list(dict.fromkeys(paths)); view.paths=[_clip(x,140) for x in value.splitlines()[:8]]
            if tail=='Grep' and not unique: view.result=f'✅ {w["found"]} {matches} {plural(matches,"matches",lang)}'
            elif tail=='Grep': view.result=f'✅ {w["found"]} {matches} {plural(matches,"matches",lang)} {w["in_word"]} {len(unique)} {plural(len(unique),"files_in",lang)}'
            else:
                files=[line for line in value.splitlines() if line.strip()]
                view.result=f'✅ {w["found"]} {len(files)} {plural(len(files),"files",lang)}'
    elif tail in ('read_history','search_chat'):
        rows=_history_rows(value); view.result=f'✅ {w["read" if tail=="read_history" else "found"]} {len(rows)}'
        view.quote=[_chat((tool_input or {}).get('chat') if isinstance(tool_input,dict) else None, {}, lang)]; view.expandable=True
        for time, name, body in rows[:10]:
            safe_name=_visible_name(name, {}, lang) if name else w['user']
            view.quote.append(f'{time} · {safe_name}: {w["hidden_text"] if _other_chat(tool_input) else _clip(body,120)}')
        if len(rows)>10: view.quote.append(w['more_text'].format(n=len(rows)-10))
    elif tail=='Read':
        lines=value.splitlines(); view.result=f'✅ {len(lines)} {plural(len(lines),"lines",lang)}'
        view.quote=[_clip(line,120) for line in lines[:8]]; view.expandable=True
    elif tail in ('resolve_person','list_chat_members'):
        people=_people(value); view.result=f'✅ {w["found"]} {len(people)}'
        view.quote=people[:10]; view.expandable=True
    elif tail=='list_triggers':
        rows=_trigger_rows(value); view.result=f'✅ {w["found"]} {len(rows)}'
        view.quote=rows[:10]; view.expandable=True
        if len(rows)>10: view.quote.append(w['more_text'].format(n=len(rows)-10))
    elif tail=='view_attachment':
        head, transcript = _attachment_parts(value)
        if transcript:
            view.quote=[w['hidden_text'] if _other_chat(tool_input) else '🎙 '+_clip(transcript,200)]
            view.expandable=True
        view.result='✅ '+w['done']+(': '+_clip(head,160) if head else '')
    elif tail in ('register_trigger','edit_trigger','remove_trigger'):
        view.result=render_result_line(name,tool_input,value,False,lang)
        if tail=='register_trigger':
            ids=re.findall(r'\bid=([\w-]+)',value)
            if ids: view.result+=' · '+', '.join(ids[:5])
        else: view.result+=': '+_clip(value,200) if value else ''
    else:
        view.result='✅ '+w['done']+(': '+_clip(value,200) if value and len(value)<=200 else f' · {len(value)} {plural(len(value),"characters",lang)}' if value else '')
    return view

def to_html(view, result_line=''):
    pieces=['<b>'+html.escape(mask_secrets(view.title))+'</b>']
    if view.quote:
        tag='blockquote expandable' if view.expandable else 'blockquote'
        pieces.append('<'+tag+'>'+html.escape(mask_secrets('\n'.join(view.quote)))+'</blockquote>')
    if view.code:
        content=html.escape(mask_secrets(view.code))
        pieces.append('<pre><code class="language-diff">'+content+'</code></pre>' if view.code_lang=='diff' else '<pre>'+content+'</pre>')
    if view.footer: pieces.append(html.escape(mask_secrets(view.footer)))
    status=result_line or view.result or view.running
    if status: pieces.append(html.escape(mask_secrets(status)))
    if view.sources:
        rows=[]
        for n, source in enumerate(view.sources[:8],1):
            title=_safe(source['title'],81)
            if len(title)>80: title=title[:79]+'…'
            title=html.escape(title)
            url=mask_secrets(source['url'])
            try: scheme = urlsplit(url).scheme.lower()
            except ValueError: scheme = ''
            if scheme in ('http','https'):
                title=f'<a href="{html.escape(url,quote=True)}">{title}</a>'
            domain=html.escape(_safe(source['domain'],100))
            rows.append(f'{n}. {title}'+(f' · {domain}' if domain else ''))
        pieces.append('<blockquote expandable>'+'\n'.join(rows)+'</blockquote>')
    if view.paths:
        pieces.append('<blockquote expandable>'+'\n'.join(html.escape(_safe(p,300)) for p in view.paths[:8])+'</blockquote>')
    output='\n'.join(pieces)
    if len(output)>3500 and view.result:
        # Trim whole rows and render again so Telegram always gets closed tags.
        if view.quote:
            view.quote.pop()
            return to_html(view, result_line)
        if view.paths:
            view.paths.pop()
            return to_html(view, result_line)
        if view.sources:
            view.sources.pop()
            return to_html(view, result_line)
    return output

# Translations for the structured view. Kept as one table so completeness can
# be checked without depending on the product module's locale files.
_EXTRA_TITLES = {
 'uk': {'read_history':'📜 Читання історії','search_chat':'🔎 Пошук в історії','view_attachment':'🖼 Перегляд вкладення','image_view':'🖼 Перегляд зображення','Read':'📖 Читання файлу','Write':'✏️ Зміна файлу','Edit':'✏️ Зміна файлу','Bash':'🔧 Виконання команди','Grep':'🔍 Пошук у файлах','Glob':'🔍 Пошук у файлах','WebSearch':'🌐 Пошук в інтернеті','WebFetch':'🌐 Відкриття сторінки','Task':'🤖 Запуск завдання','Agent':'🤖 Запуск агента','TodoWrite':'☑ Оновлення завдань','Skill':'🧩 Використання навички','ToolSearch':'🧰 Завантаження інструмента','register_trigger':'⚙️ Створення тригера','edit_trigger':'✏️ Зміна тригера','remove_trigger':'🗑 Видалення тригера','list_triggers':'📋 Список тригерів','fileChange':'✏️ Зміни файлів'},
 'de': {'read_history':'📜 Verlauf lesen','search_chat':'🔎 Verlauf durchsuchen','view_attachment':'🖼 Anhang ansehen','image_view':'🖼 Bild ansehen','Read':'📖 Datei lesen','Write':'✏️ Datei bearbeiten','Edit':'✏️ Datei bearbeiten','Bash':'🔧 Befehl ausführen','Grep':'🔍 Dateien durchsuchen','Glob':'🔍 Dateien durchsuchen','WebSearch':'🌐 Im Web suchen','WebFetch':'🌐 Seite öffnen','Task':'🤖 Aufgabe starten','Agent':'🤖 Agent starten','TodoWrite':'☑ Aufgaben aktualisieren','Skill':'🧩 Fähigkeit verwenden','ToolSearch':'🧰 Werkzeug laden','register_trigger':'⚙️ Auslöser erstellen','edit_trigger':'✏️ Auslöser bearbeiten','remove_trigger':'🗑 Auslöser löschen','list_triggers':'📋 Auslöserliste','fileChange':'✏️ Dateiänderungen'},
 'kk': {'read_history':'📜 Тарихты оқу','search_chat':'🔎 Тарихтан іздеу','view_attachment':'🖼 Тіркемені қарау','image_view':'🖼 Суретті қарау','Read':'📖 Файлды оқу','Write':'✏️ Файлды өзгерту','Edit':'✏️ Файлды өзгерту','Bash':'🔧 Пәрменді орындау','Grep':'🔍 Файлдардан іздеу','Glob':'🔍 Файлдардан іздеу','WebSearch':'🌐 Интернеттен іздеу','WebFetch':'🌐 Бетті ашу','Task':'🤖 Тапсырманы бастау','Agent':'🤖 Агентті бастау','TodoWrite':'☑ Тапсырмаларды жаңарту','Skill':'🧩 Дағдыны қолдану','ToolSearch':'🧰 Құралды жүктеу','register_trigger':'⚙️ Триггер жасау','edit_trigger':'✏️ Триггерді өзгерту','remove_trigger':'🗑 Триггерді жою','list_triggers':'📋 Триггерлер тізімі','fileChange':'✏️ Файл өзгерістері'},
}
_TRIGGER_LABELS = {
 'en': dict(zip(_FIELDS_RU, ('Kind','Condition','Action','Engine','Check','Instruction','Reply text','Label','Report','Tools','Chat context','Progress','Session','Destination','Template','As bot','Senders','Exceptions','Skip admins','Confirmers'))),
 'de': dict(zip(_FIELDS_RU, ('Art','Bedingung','Aktion','Engine','Prüfung','Anweisung','Antworttext','Bezeichnung','Bericht','Werkzeuge','Chatkontext','Fortschritt','Sitzung','Ziel','Vorlage','Als Bot','Absender','Ausnahmen','Admins überspringen','Bestätiger'))),
 'kk': dict(zip(_FIELDS_RU, ('Түрі','Шарт','Әрекет','Қозғалтқыш','Тексеру','Нұсқау','Жауап мәтіні','Белгі','Есеп','Құралдар','Чат контексті','Барысы','Сессия','Қайда','Үлгі','Бот атынан','Жіберушілер','Ерекшеліктер','Әкімшілерді өткізу','Растаушылар'))),
 'uk': dict(zip(_FIELDS_RU, ('Вид','Умова','Дія','Рушій','Перевірка','Інструкція','Текст відповіді','Мітка','Звіт','Інструменти','Контекст чату','Прогрес','Сесія','Куди','Шаблон','Від імені бота','Відправники','Винятки','Пропускати адмінів','Підтверджують'))),
 'ru': _FIELDS_RU,
}
_TRIGGER_KINDS = {
 'en':dict(zip(_KIND,('word','link','button','by meaning','any message'))),
 'de':dict(zip(_KIND,('Wort','Link','Schaltfläche','nach Bedeutung','jede Nachricht'))),
 'kk':dict(zip(_KIND,('сөз','сілтеме','батырма','мағынасы бойынша','кез келген хабарлама'))),
 'uk':dict(zip(_KIND,('слово','посилання','кнопка','за змістом','будь-яке повідомлення'))),
 'ru':_KIND,
}
_TRIGGER_ACTIONS = {
 'en':dict(zip(_ACTION,('notify','reply','delete','ask confirmation','start agent','publish'))),
 'de':dict(zip(_ACTION,('benachrichtigen','antworten','löschen','Bestätigung anfordern','Agent starten','veröffentlichen'))),
 'kk':dict(zip(_ACTION,('хабарлау','жауап беру','жою','растауды сұрау','агентті іске қосу','жариялау'))),
 'uk':dict(zip(_ACTION,('сповістити','відповісти','видалити','запитати підтвердження','запустити агента','опублікувати'))),
 'ru':_ACTION,
}
_EXTRA_TG = {
 'uk': dict(zip(_TG_TITLES, ('💬 Надсилання повідомлення','💬 Надсилання повідомлення','📎 Надсилання файлу','🖼 Надсилання фото','📄 Створення файлу','🖼 Встановлення фото чату','🗑 Видалення повідомлень','🗑 Видалення повідомлень','📌 Закріплення повідомлення','📌 Відкріплення повідомлення','✏️ Зміна повідомлення','➕ Створення групи','➕ Створення каналу','👥 Запрошення людей','🔗 Отримання посилання','👤 Додавання контакту','👤 Видалення контакту','🚫 Блокування користувача','👤 Розблокування користувача','🚪 Вихід із чату','↪️ Пересилання повідомлення','🔎 Пошук людини','🔎 Список учасників'))),
 'de': dict(zip(_TG_TITLES, ('💬 Nachricht senden','💬 Nachricht senden','📎 Datei senden','🖼 Foto senden','📄 Datei erstellen','🖼 Chatfoto setzen','🗑 Nachrichten löschen','🗑 Nachrichten löschen','📌 Nachricht anheften','📌 Nachricht lösen','✏️ Nachricht bearbeiten','➕ Gruppe erstellen','➕ Kanal erstellen','👥 Personen einladen','🔗 Einladungslink abrufen','👤 Kontakt hinzufügen','👤 Kontakt entfernen','🚫 Benutzer sperren','👤 Benutzer entsperren','🚪 Chat verlassen','↪️ Nachricht weiterleiten','🔎 Person suchen','🔎 Mitgliederliste'))),
 'kk': dict(zip(_TG_TITLES, ('💬 Хабарлама жіберу','💬 Хабарлама жіберу','📎 Файл жіберу','🖼 Фото жіберу','📄 Файл жасау','🖼 Чат фотосын орнату','🗑 Хабарламаларды жою','🗑 Хабарламаларды жою','📌 Хабарламаны бекіту','📌 Хабарламаны босату','✏️ Хабарламаны өзгерту','➕ Топ құру','➕ Арна құру','👥 Адамдарды шақыру','🔗 Шақыру сілтемесін алу','👤 Контакт қосу','👤 Контактіні жою','🚫 Пайдаланушыны бұғаттау','👤 Бұғаттауды ашу','🚪 Чаттан шығу','↪️ Хабарламаны қайта жіберу','🔎 Адамды іздеу','🔎 Қатысушылар тізімі'))),
}
_EXTRA_SERVICE = {
 'uk': {'ScheduleWakeup':'⏰ Відкладаю','Monitor':'👁 Спостереження','CronCreate':'⏰ Створення розкладу','CronList':'📋 Список розкладів','CronDelete':'🗑 Видалення розкладу','EnterWorktree':'🌿 Вхід у робоче дерево','ExitWorktree':'🌿 Вихід із робочого дерева','TaskStop':'⏹ Зупинка завдання','ListMcpResourcesTool':'📚 Список ресурсів','ReadMcpResourceTool':'📖 Читання ресурсу'},
 'de': {'ScheduleWakeup':'⏰ Weckruf planen','Monitor':'👁 Überwachung','CronCreate':'⏰ Zeitplan erstellen','CronList':'📋 Zeitpläne auflisten','CronDelete':'🗑 Zeitplan löschen','EnterWorktree':'🌿 Arbeitsbaum betreten','ExitWorktree':'🌿 Arbeitsbaum verlassen','TaskStop':'⏹ Aufgabe stoppen','ListMcpResourcesTool':'📚 Ressourcen auflisten','ReadMcpResourceTool':'📖 Ressource lesen'},
 'kk': {'ScheduleWakeup':'⏰ Кейінге қалдыру','Monitor':'👁 Бақылау','CronCreate':'⏰ Кесте жасау','CronList':'📋 Кестелер тізімі','CronDelete':'🗑 Кестені жою','EnterWorktree':'🌿 Жұмыс ағашына кіру','ExitWorktree':'🌿 Жұмыс ағашынан шығу','TaskStop':'⏹ Тапсырманы тоқтату','ListMcpResourcesTool':'📚 Ресурстар тізімі','ReadMcpResourceTool':'📖 Ресурсты оқу'},
}
