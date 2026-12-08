"""Telegram-action MCP server: per-turn context and relay request shaping.

The MCP SDK is replaced by a local stub: these tests run from a clean checkout
without the SDK, Telegram or a live relay.
"""
import importlib.util
import json
import pytest
import sys
import types
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_mcp(monkeypatch, tmp_path):
    class Server:
        def __init__(self, name):
            self.name = name
        def tool(self):
            return lambda function: function

    mcp = types.ModuleType("mcp")
    server = types.ModuleType("mcp.server")
    mcpserver = types.ModuleType("mcp.server.mcpserver")
    mcpserver.MCPServer = Server
    monkeypatch.setitem(sys.modules, "mcp", mcp)
    monkeypatch.setitem(sys.modules, "mcp.server", server)
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", mcpserver)
    monkeypatch.setenv("CODEX_TELEGRAM_INSTANCE_ID", "instance")
    monkeypatch.setenv("CODEX_TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("CODEX_TELEGRAM_CONTEXT_DIR", str(tmp_path))
    for key in ("CODEX_TELEGRAM_TOPIC_ID", "CODEX_TELEGRAM_EXCLUDE_MSG_ID", "TOPIC_ID", "EXCLUDE_MSG_ID"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("review_mcp", ROOT / "telegram_actions_mcp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_view_attachment_calls_relay_with_long_timeout(monkeypatch, tmp_path):
    module = load_mcp(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(module, "_call_tool", lambda *args, **kwargs: calls.append((args, kwargs)) or "viewed")
    assert module.view_attachment(42, "Project") == "viewed"
    assert calls == [(("view_attachment", {"message_id": 42, "chat": "Project"}), {"timeout_s": 660})]


def test_mcp_reads_topic_and_excluded_message_from_dynamic_turn_context(monkeypatch, tmp_path):
    module = load_mcp(monkeypatch, tmp_path)
    path = tmp_path / (module.hashlib.sha256(b"instance\0" + b"42").hexdigest() + ".json")
    seen = []
    monkeypatch.setattr(module, "_call_tool", lambda tool, args: seen.append((tool, args)) or "ok")

    path.write_text(json.dumps({"requester_id": "owner", "topic_id": 11, "message_id": 101}))
    module.read_history()
    path.write_text(json.dumps({"requester_id": "owner", "topic_id": 22, "message_id": 202}))
    module.read_history()

    assert seen == [
        ("read_history", {"count": 50, "direction": None, "reply_id": None, "until_id": None,
                          "topic_id": 11, "exclude_id": 101, "chat": ""}),
        ("read_history", {"count": 50, "direction": None, "reply_id": None, "until_id": None,
                          "topic_id": 22, "exclude_id": 202, "chat": ""}),
    ]


def test_mcp_uses_observed_chat_from_turn_context_with_env_fallback(monkeypatch, tmp_path):
    module = load_mcp(monkeypatch, tmp_path)
    path = tmp_path / (module.hashlib.sha256(b"instance\0" + b"42").hexdigest() + ".json")
    bodies = []

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b"{}"

    monkeypatch.setattr(module, "POLL_TIMEOUT_S", 0)
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda request, **_: bodies.append(request.data) or Response())

    path.write_text(json.dumps({"chat_id": "99"}))
    module._call_tool("send_message", {})
    path.unlink()
    module._call_tool("send_message", {})

    assert [json.loads(body)["chat_id"] for body in bodies] == ["99", "42"]


def test_photo_tools_register_outgoing_artifact_before_queue(monkeypatch, tmp_path):
    module = load_mcp(monkeypatch, tmp_path)
    requests = []

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b"{}"

    monkeypatch.setattr(module, "POLL_TIMEOUT_S", 0)
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda request, **_: requests.append(request) or Response())
    module.set_chat_photo("project", "/out/photo.jpg")
    module.send_photo("project", "/out/photo.jpg", "caption")

    assert [request.full_url.rsplit("/", 1)[-1] for request in requests] == [
        "artifact", "tool_call", "artifact", "tool_call",
    ]
    assert [json.loads(request.data)["tool"] for request in (requests[1], requests[3])] == [
        "set_chat_photo", "send_photo",
    ]



def _relay_stub(monkeypatch, handler):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            handler(self)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_relay_file_path_registers_a_file_the_relay_can_read(monkeypatch, tmp_path):
    mcp = load_mcp(monkeypatch, tmp_path)
    seen = []

    def handler(request):
        seen.append(request.path)
        request.rfile.read(int(request.headers["Content-Length"]))
        request.send_response(200)
        request.end_headers()
        request.wfile.write(b'{"status":"ok"}')

    server = _relay_stub(monkeypatch, handler)
    try:
        monkeypatch.setattr(mcp, "CMDQ", f"http://127.0.0.1:{server.server_port}")
        target = tmp_path / "report.txt"
        target.write_text("data")
        assert mcp._relay_file_path(str(target)) == str(target)
        assert seen == ["/artifact"]
    finally:
        server.shutdown()


def test_relay_file_path_uploads_a_file_the_relay_cannot_read(monkeypatch, tmp_path):
    mcp = load_mcp(monkeypatch, tmp_path)
    seen = {}

    def handler(request):
        length = int(request.headers["Content-Length"])
        body = request.rfile.read(length)
        if request.path == "/artifact":
            request.send_response(404)
            request.end_headers()
            request.wfile.write(b'{"status":"error"}')
            return
        seen["path"] = request.path
        seen["type"] = request.headers["Content-Type"]
        seen["body"] = body
        request.send_response(200)
        request.end_headers()
        request.wfile.write(b'{"status":"ok","path":"/relay/inst/uploads/abc_report.txt","filename":"report.txt"}')

    server = _relay_stub(monkeypatch, handler)
    try:
        monkeypatch.setattr(mcp, "CMDQ", f"http://127.0.0.1:{server.server_port}")
        target = tmp_path / "my report.txt"
        target.write_text("payload")
        assert mcp._relay_file_path(str(target)) == "/relay/inst/uploads/abc_report.txt"
        assert seen["path"] == "/upload_stream?filename=my%20report.txt"
        assert seen["type"] == "application/octet-stream"
        assert seen["body"] == b"payload"
    finally:
        server.shutdown()


def test_trigger_mcp_wrappers_forward_scope(monkeypatch, tmp_path):
    module = load_mcp(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(module, "_call_tool", lambda tool, args: seen.append((tool, args)) or "ok")
    module.list_triggers(scope="global")
    module.register_trigger({"kind": "any"}, scope="here")
    module.edit_trigger("sample", {"label": "changed"}, scope="global")
    module.remove_trigger("sample", scope="global")
    assert [args["scope"] for _, args in seen] == ["global", "here", "global", "global"]


def test_trigger_scope_locales_and_persona_templates():
    import json
    keys = {"trig_hidden", "trig_bad_scope", "trig_use_global", "trig_more_chars",
            "trig_more_words", "trig_hidden_skipped", "trig_field_instruction",
            "trig_field_verify", "trig_field_reply_text", "trig_field_template",
            "trig_field_include_chat_context", "trig_field_as_bot"}
    for lang in ("en", "ru", "uk", "de", "kk"):
        locale = json.loads((ROOT / "module" / "locales" / f"{lang}.json").read_text())
        assert keys <= locale.keys()


def test_persona_templates_explain_trigger_scope():
    """Needs the product checkouts next to this one; skipped in a CI run of the core alone."""
    checked = 0
    for lang in ("en", "ru", "uk", "de", "kk"):
        name = "default.md.example" if lang == "en" else f"default.{lang}.md.example"
        for repo in ("claude-jarvis", "codex-jarvis"):
            path = ROOT.parent / repo / "personas" / name
            if path.is_file():
                assert "scope=here" in path.read_text(encoding="utf-8")
                checked += 1
    if not checked:
        pytest.skip("product repository checkouts not found next to telegram-ai-core")
