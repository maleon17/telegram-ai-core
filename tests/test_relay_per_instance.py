"""Filesystem isolation checks without opening a socket."""
import importlib.util
import io
import json
import os
import re
import stat
import threading
import time
import urllib.parse
from pathlib import Path

import pytest


LEAVES = ("ask_queue", "ask_result", "tool_queue", "tool_result",
          "tool_context", "xask_queue", "xask_result", "xask_reset", "personas", "uploads")


@pytest.fixture
def relay(monkeypatch, tmp_path):
    root = tmp_path / "relay"
    for instance in ("alpha", "beta"):
        for leaf in LEAVES:
            (root / instance / leaf).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JARVIS_RELAY_ROOT", str(root))
    spec = importlib.util.spec_from_file_location("isolated_relay", Path(__file__).parents[1] / "cmd_queue.py")
    q = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(q)
    q.RELAY_OWNER_IDS = {"alpha": "1", "beta": "2"}
    yield q, root
    for fd in q._QUEUE_FDS.values():
        q.os.close(fd)
    for fd in q._PERSONA_LANG_FDS.values():
        q.os.close(fd)
    for fd, _ in q._RETIRED_QUEUE_FDS:
        q.os.close(fd)


def handler(q, instance, path, body=None):
    h = object.__new__(q.Queue)
    h.path = path
    h.bridge_token = False
    h._authenticate = lambda: instance
    h._body = lambda: body or {}
    h._json = lambda data, status=200: setattr(h, "reply", (status, data))
    h._error = lambda status, message: setattr(h, "reply", (status, {"message": message}))
    return h


def run_without_blocking(call):
    result = []
    def invoke():
        try:
            result.append((call(), None))
        except BaseException as exc:
            result.append((None, exc))
    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    thread.join(1)
    assert not thread.is_alive(), "relay blocked on a tenant-owned file"
    value, error = result[0]
    if error is not None:
        raise error
    return value


def upload(q, instance, filename="report.txt", content=b"hello"):
    boundary = "upload-boundary"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n\r\n').encode() + content + f"\r\n--{boundary}--".encode()
    h = handler(q, instance, "/upload")
    h.headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Content-Length": str(len(body))}
    h.rfile = io.BytesIO(body)
    h.do_POST()
    return h.reply


def stream_upload(q, instance, filename="report.txt", content=b"hello", length=None):
    h = handler(q, instance, "/upload_stream?filename=" + urllib.parse.quote(filename, safe=""))
    h.headers = {"Content-Type": "application/octet-stream",
                 "Content-Length": str(len(content) if length is None else length)}
    h.rfile = io.BytesIO(content)
    h.do_POST()
    return h.reply


def test_stream_upload_is_chunked_registered_and_scoped(relay):
    q, root = relay
    content = b"a" * (q.UPLOAD_CHUNK_BYTES + 17)
    status, answer = stream_upload(q, "alpha", "report.bin", content)
    path = Path(answer["path"])
    assert status == 200 and answer["status"] == "ok" and answer["filename"] == "report.bin"
    assert path.parent == root / "alpha/uploads"
    assert re.fullmatch(r"[0-9a-f]{32}_report\.bin", path.name)
    assert path.read_bytes() == content
    assert stat.S_IMODE(path.stat().st_mode) == 0o660
    assert q._artifact_registered("alpha", str(path))
    assert not q._artifact_registered("beta", str(path))
    assert not list((root / "beta/uploads").iterdir())


def test_stream_upload_rejects_bad_name_linked_leaf_and_size(relay, monkeypatch):
    q, root = relay
    own = root / "alpha/uploads"
    for name in ("../escape", "a/../escape", "..", "a\x00b"):
        assert stream_upload(q, "alpha", name)[1]["status"] == "error"
    monkeypatch.setattr(q, "STREAM_UPLOAD_MAX_BYTES", 4)
    h = handler(q, "alpha", "/upload_stream?filename=report.txt")
    h.headers = {"Content-Type": "application/octet-stream", "Content-Length": "5"}
    h.rfile = type("Unreadable", (), {"read": lambda self, _: pytest.fail("body was read")})()
    h.do_POST()
    assert h.reply[1]["status"] == "error"
    assert not list(own.iterdir())
    monkeypatch.setattr(q, "STREAM_UPLOAD_MAX_BYTES", 4 * 1024 ** 3)
    fixed = "e" * 32
    monkeypatch.setattr(q.uuid, "uuid4", lambda: type("UUID", (), {"hex": fixed})())
    (own / f"{fixed}_report.txt").symlink_to(root / "beta/uploads/target")
    assert stream_upload(q, "alpha")[1]["status"] == "error"
    assert (own / f"{fixed}_report.txt").is_symlink()
    (own / f"{fixed}_report.txt").unlink()
    own.rmdir()
    own.symlink_to(root / "beta/uploads", target_is_directory=True)
    assert stream_upload(q, "alpha")[1]["status"] == "error"
    assert not list((root / "beta/uploads").iterdir())


def test_stream_upload_interruption_removes_partial_file(relay):
    q, root = relay
    status, answer = stream_upload(q, "alpha", content=b"short", length=10)
    assert status == 200 and answer["status"] == "error"
    assert not list((root / "alpha/uploads").iterdir())
    assert not (root / "_state/relay_state/artifacts/alpha").exists()


def test_stream_upload_quota_sweeps_expired_and_preserves_other_instance(relay, monkeypatch):
    q, root = relay
    monkeypatch.setattr(q, "UPLOAD_QUOTA_BYTES", 8)
    monkeypatch.setattr(q, "UPLOAD_TTL_S", 10)
    old = root / "alpha/uploads" / ("a" * 32 + "_old.bin")
    old.write_bytes(b"123456")
    q._register_artifact("alpha", str(old))
    os.utime(old, (time.time() - 20, time.time() - 20))
    other = root / "beta/uploads" / ("b" * 32 + "_other.bin")
    other.write_bytes(b"other")
    os.utime(other, (time.time() - 20, time.time() - 20))
    assert stream_upload(q, "alpha", content=b"new")[1]["status"] == "ok"
    assert not old.exists() and not Path(q._artifact_path("alpha", str(old))).exists()
    assert other.exists()
    assert stream_upload(q, "alpha", content=b"123456")[1]["status"] == "error"
    assert len(list((root / "alpha/uploads").iterdir())) == 1


def test_upload_sweep_only_removes_expired_regular_uploads(relay, monkeypatch):
    q, root = relay
    monkeypatch.setattr(q, "UPLOAD_TTL_S", 10)
    own = root / "alpha/uploads"
    old = own / ("a" * 32 + "_old")
    fresh = own / ("b" * 32 + "_fresh")
    foreign = own / "ordinary.txt"
    link = own / ("c" * 32 + "_link")
    directory = own / ("d" * 32 + "_dir")
    old.write_bytes(b"old")
    fresh.write_bytes(b"fresh")
    foreign.write_bytes(b"other")
    link.symlink_to(old)
    directory.mkdir()
    q._register_artifact("alpha", str(old))
    os.utime(old, (time.time() - 20, time.time() - 20))
    os.utime(foreign, (time.time() - 20, time.time() - 20))
    assert q._sweep_uploads() == 1
    assert not old.exists() and not Path(q._artifact_path("alpha", str(old))).exists()
    assert fresh.exists() and foreign.exists() and link.is_symlink() and directory.is_dir()
    monkeypatch.setattr(q, "UPLOAD_TTL_S", 0)
    os.utime(fresh, (time.time() - 20, time.time() - 20))
    assert q._sweep_uploads() == 0 and fresh.exists()


def test_legacy_stream_upload_and_sweep(monkeypatch, tmp_path):
    monkeypatch.delenv("JARVIS_RELAY_ROOT", raising=False)
    monkeypatch.setenv("JARVIS_STATE_DIR", str(tmp_path / "legacy"))
    spec = importlib.util.spec_from_file_location("legacy_stream_relay", Path(__file__).parents[1] / "cmd_queue.py")
    q = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(q)
    status, answer = stream_upload(q, "alpha", "legacy.bin", b"payload")
    path = Path(answer["path"])
    assert status == 200 and path.parent == Path(q.ARTIFACT_DIR) / "alpha/uploads"
    assert path.read_bytes() == b"payload" and q._artifact_registered("alpha", str(path))
    other = Path(q.ARTIFACT_DIR) / "beta/uploads" / ("b" * 32 + "_other")
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other")
    os.utime(path, (time.time() - 90000, time.time() - 90000))
    os.utime(other, (time.time() - 90000, time.time() - 90000))
    assert q._sweep_uploads() == 2
    assert not path.exists() and not other.exists()
    assert not Path(q._artifact_path("alpha", str(path))).exists()


def test_uploads_are_readable_and_scoped(relay):
    q, root = relay
    status, answer = upload(q, "alpha")
    assert status == 200
    path = Path(answer["path"])
    assert path.parent == root / "alpha/uploads"
    assert re.fullmatch(r"[0-9a-f]{32}_report\.txt", path.name)
    assert path.read_bytes() == b"hello"
    assert stat.S_IMODE(path.stat().st_mode) == 0o660
    assert not list((root / "beta/uploads").iterdir())
    assert q._artifact_registered("alpha", str(path))
    assert not q._artifact_registered("beta", str(path))
    assert Path(q._artifact_path("alpha", str(path))).is_file()


def test_upload_rejects_traversal_and_unsafe_leaves(relay, tmp_path):
    q, root = relay
    assert upload(q, "alpha", "../escape.txt")[1]["status"] == "error"
    assert not list((root / "alpha/uploads").iterdir())
    own = root / "alpha/uploads"
    own.rmdir()
    own.symlink_to(root / "beta/uploads", target_is_directory=True)
    with pytest.raises(OSError):
        upload(q, "alpha")
    assert not list((root / "beta/uploads").iterdir())
    own.unlink()
    os.mkfifo(own)
    with pytest.raises(OSError):
        run_without_blocking(lambda: upload(q, "alpha"))
    own.unlink()
    own.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (own / "link.txt").symlink_to(outside)
    os.mkfifo(own / "pipe.txt")
    assert not q._register_artifact("alpha", str(own / "link.txt"))
    assert not run_without_blocking(lambda: q._register_artifact("alpha", str(own / "pipe.txt")))


def test_trigger_send_file_uses_only_own_regular_uploads(relay, tmp_path):
    q, root = relay
    own = root / "alpha/uploads/report.txt"
    own.write_text("hello")
    other = root / "beta/uploads/report.txt"
    other.write_text("private")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (own.parent / "link.txt").symlink_to(outside)
    os.mkfifo(own.parent / "pipe.txt")

    def refusal(path):
        return q._trigger_send_file_refusal("alpha", {
            "tool": "send_file", "requester_id": "trigger:one", "args": {"path": str(path)},
        })

    assert refusal(own) is None
    assert not q._register_artifact("alpha", str(other))
    for path in (other, outside, own.parent / "link.txt", own.parent / "pipe.txt",
                 own.parent / "missing.txt", own.parent / "../uploads/report.txt"):
        assert run_without_blocking(lambda: refusal(path)) is not None


def test_personas_are_scoped_and_use_product_templates(relay, tmp_path, monkeypatch):
    q, root = relay
    product = tmp_path / "product"
    (product / "personas").mkdir(parents=True)
    (product / "personas/default.md.example").write_text("Hello {{OWNER_NAME}}")
    monkeypatch.setattr(q, "_persona_product", lambda path: {"path": str(product)})
    monkeypatch.setenv("JARVIS_PERSONA_DIR", str(root / "beta/personas"))
    get = handler(q, "alpha", "/persona?language=en")
    get.do_GET()
    assert get.reply[1]["persona"].startswith("Hello")
    (root / "alpha/personas/default.md.example").write_text("Tenant template")
    assert q._persona_read(q._persona_dir_for("/persona", "alpha"), "alpha")[1] == "missing"
    (root / "alpha/personas/default.md.example").unlink()
    write = handler(q, "alpha", "/persona", {"persona": "Alpha", "instance_id": "alpha", "language": "en"})
    write.do_POST()
    assert write.reply[1]["status"] == "ok"
    assert (root / "alpha/personas/alpha.md").read_text() == "Alpha\n"
    assert stat.S_IMODE((root / "alpha/personas/alpha.md").stat().st_mode) == 0o660
    assert stat.S_IMODE((root / "alpha/personas/.lang").stat().st_mode) == 0o2770
    assert stat.S_IMODE((root / "alpha/personas/.lang/alpha.json").stat().st_mode) == 0o660
    assert not list((root / "beta/personas").iterdir())
    other = handler(q, "beta", "/persona?language=en")
    other.do_GET()
    assert other.reply[1]["source"] == "template"


def test_persona_special_files_and_linked_directory_are_refused(relay, tmp_path):
    q, root = relay
    (root / "alpha/personas/.lang").symlink_to(root / "beta/personas", target_is_directory=True)
    with pytest.raises(OSError):
        q._persona_remember(q._persona_dir_for("/persona", "alpha"), "alpha", "en", source_text="safe")
    (root / "alpha/personas/.lang").unlink()
    persona = root / "alpha/personas/alpha.md"
    persona.symlink_to(root / "beta/personas/beta.md")
    assert q._persona_read(q._persona_dir_for("/persona", "alpha"), "alpha")[1] == "missing"
    persona.unlink()
    os.mkfifo(persona)
    assert run_without_blocking(lambda: q._persona_read(q._persona_dir_for("/persona", "alpha"), "alpha"))[1] == "missing"
    persona.unlink()
    with open(persona, "wb") as out:
        out.truncate(q.MAX_QUEUE_FILE_BYTES + 1)
    assert q._persona_read(q._persona_dir_for("/persona", "alpha"), "alpha")[1] == "missing"
    persona.unlink()
    (root / "alpha/personas").rmdir()
    (root / "alpha/personas").symlink_to(root / "beta/personas", target_is_directory=True)
    with pytest.raises(OSError):
        q._persona_dir_for("/persona", "alpha")


def test_translation_keeps_original_in_instance_lang(relay, tmp_path, monkeypatch):
    q, root = relay
    product = tmp_path / "product"
    (product / "personas").mkdir(parents=True)
    monkeypatch.setattr(q, "_persona_product", lambda path: {"path": str(product)})
    original = "# Original\nA detailed persona for the owner.\n"
    translated = "# Translated\nA detailed translated persona for the owner.\n"
    (root / "alpha/personas/alpha.md").write_text(original)
    assert q._persona_set_language("/persona", "alpha", "en", {})["action"] == "adopted"
    def answer():
        queue = root / "alpha/ask_queue"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            for item in queue.glob("*.json"):
                request = json.loads(item.read_text())
                (root / "alpha/ask_result" / item.name).write_text(json.dumps({"done": True, "answer": translated}))
                return
            time.sleep(0.01)
        raise AssertionError("translation request missing")
    worker = threading.Thread(target=answer)
    worker.start()
    started = q._persona_set_language("/persona", "alpha", "ru", {})
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = q._persona_language_job("/persona", "alpha", started["job"])
        if result["status"] != "translating":
            break
        time.sleep(0.01)
    worker.join(timeout=3)
    assert result == {"status": "ok", "action": "translated"}
    assert (root / "alpha/personas/.lang/alpha.source.md").read_text() == original
    assert not list((root / "beta/personas").iterdir())


def test_requests_results_cancel_and_reset_stay_in_instance(relay):
    q, root = relay
    a = handler(q, "alpha", "/ask", {"request_id": "one", "instance_id": "alpha", "requester_id": "1"})
    a.do_POST()
    assert a.reply[1]["status"] == "queued"
    assert (root / "alpha/ask_queue/one.json").exists()
    assert stat.S_IMODE((root / "alpha/ask_queue/one.json").stat().st_mode) == 0o660
    assert not (root / "beta/ask_queue/one.json").exists()
    (root / "alpha/ask_result/one.json").write_text('{"done": true, "answer": "alpha"}')
    b = handler(q, "beta", "/ask?request_id=one")
    b.do_GET()
    assert b.reply[0] == 403
    a = handler(q, "alpha", "/ask?request_id=one")
    a.do_GET()
    assert a.reply[1]["answer"] == "alpha"
    cancel = handler(q, "beta", "/cancel", {"request_id": "one"})
    cancel.do_POST()
    assert cancel.reply[0] == 403
    cancel = handler(q, "alpha", "/cancel", {"request_id": "one"})
    cancel.do_POST()
    assert cancel.reply[1]["state"] == "finished"
    reset = handler(q, "alpha", "/xreset", {"chat_id": "123"})
    reset.do_POST()
    assert len(list((root / "alpha/xask_reset").iterdir())) == 1
    assert not list((root / "beta/xask_reset").iterdir())


def test_xask_cancel_and_session_paths_stay_in_instance(relay):
    q, root = relay
    h = handler(q, "alpha", "/xask", {"request_id": "codex1", "instance_id": "alpha"})
    h.do_POST()
    assert h.reply[1]["status"] == "queued"
    assert (root / "alpha/xask_queue/codex1.json").exists()
    assert not (root / "beta/xask_queue/codex1.json").exists()
    h = handler(q, "alpha", "/xcancel", {"request_id": "codex1"})
    h.do_POST()
    assert h.reply[1]["state"] == "cancelled"
    assert (root / "alpha/xask_result/codex1.json").exists()
    assert not (root / "beta/xask_result/codex1.json").exists()
    assert Path(q._session_key_file("alpha")).resolve().parent == root / "alpha/ask_result"
    assert Path(q._session_key_file("beta")).resolve().parent == root / "beta/ask_result"


def test_invalid_ids_and_body_instance_cannot_route_to_beta(relay):
    q, root = relay
    for request_id in ("../beta", "x/y", "", ".hidden"):
        h = handler(q, "alpha", "/ask", {"request_id": request_id})
        h.do_POST()
        assert h.reply[1]["status"] == "error"
    h = handler(q, "alpha", "/ask", {"request_id": "safe", "instance_id": "beta"})
    h.do_POST()
    assert h.reply[0] == 403
    assert not list((root / "beta/ask_queue").iterdir())
    for instance in ("../beta", "alpha/beta", "_state"):
        with pytest.raises((ValueError, OSError)):
            q._queue_dir(instance, "ask_queue")


def test_tool_claim_result_and_symlinks_stay_in_instance(relay):
    q, root = relay
    q._atomic_json(str(root / "beta/tool_queue/beta.json"), {"instance_id": "beta", "tool": "send"})
    q._atomic_json(str(root / "alpha/tool_queue/alpha.json"), {"instance_id": "alpha", "tool": "send"})
    assert q._pop_pending_tool_call("alpha")["request_id"] == "alpha"
    assert (root / "beta/tool_queue/beta.json").exists()
    q._ack_tool_result("alpha", "ok", "alpha")
    assert json.loads((root / "alpha/tool_result/alpha.json").read_text())["result"] == "ok"
    assert not list((root / "beta/tool_result").iterdir())
    (root / "alpha/tool_queue/linked.json").symlink_to(root / "beta/tool_queue/beta.json")
    assert q._pop_pending_tool_call("alpha") is None
    q._record_request("ask", "linked", "alpha")
    (root / "alpha/ask_result/linked.json").symlink_to(root / "beta/tool_queue/beta.json")
    h = handler(q, "alpha", "/ask?request_id=linked")
    h.do_GET()
    assert h.reply[1] == {"done": False, "answer": None}


def test_symlinked_instance_or_leaf_is_refused(relay):
    q, root = relay
    (root / "alpha/tool_context").rmdir()
    (root / "alpha/tool_context").symlink_to(root / "beta/tool_context", target_is_directory=True)
    with pytest.raises(OSError):
        q._queue_dir("alpha", "tool_context")
    (root / "alpha/tool_context").unlink()
    (root / "alpha/tool_context").mkdir()
    (root / "alpha").rename(root / "alpha_original")
    (root / "alpha").symlink_to(root / "beta", target_is_directory=True)
    with pytest.raises(OSError):
        q._queue_dir("alpha", "tool_context")


def test_fifo_oversize_and_directory_results_are_absent(relay):
    q, root = relay
    for request_id, kind in (("fifo", "fifo"), ("large", "large"), ("directory", "directory")):
        q._record_request("ask", request_id, "alpha")
        result = root / "alpha/ask_result" / f"{request_id}.json"
        if kind == "fifo":
            os.mkfifo(result)
        elif kind == "large":
            with result.open("wb") as output:
                output.truncate(q.MAX_QUEUE_FILE_BYTES + 1)
        else:
            result.mkdir()
        h = handler(q, "alpha", f"/ask?request_id={request_id}")
        run_without_blocking(h.do_GET)
        assert h.reply[1] == {"done": False, "answer": None}


def test_tool_scan_skips_special_large_and_linked_entries(relay):
    q, root = relay
    queue = root / "alpha/tool_queue"
    os.mkfifo(queue / "a.json")
    (queue / "b.json").mkdir()
    with (queue / "c.json").open("wb") as output:
        output.truncate(q.MAX_QUEUE_FILE_BYTES + 1)
    (queue / "d.json").symlink_to(root / "beta/tool_queue")
    assert run_without_blocking(lambda: q._pop_pending_tool_call("alpha")) is None


def test_session_key_rejects_fifo_and_large_file(relay):
    q, root = relay
    key = root / "alpha/ask_result/.session_key_alpha"
    os.mkfifo(key)
    with pytest.raises(ValueError):
        run_without_blocking(lambda: q._get_session_key("alpha"))
    key.unlink()
    with key.open("wb") as output:
        output.truncate(q.MAX_QUEUE_FILE_BYTES + 1)
    with pytest.raises(ValueError):
        q._get_session_key("alpha")


def test_replaced_leaf_reopens_cached_descriptor(relay):
    q, root = relay
    old_path = q._queue_dir("alpha", "ask_queue")
    old_inode = os.stat(old_path).st_ino
    (root / "alpha/ask_queue").rename(root / "alpha/old_queue")
    (root / "alpha/ask_queue").mkdir()
    new_path = q._queue_dir("alpha", "ask_queue")
    assert os.stat(new_path).st_ino != old_inode
    q._atomic_json(os.path.join(new_path, "fresh.json"), {"done": True})
    assert (root / "alpha/ask_queue/fresh.json").exists()
    assert not (root / "alpha/old_queue/fresh.json").exists()


def test_deleted_and_recreated_leaf_reopens_cached_descriptor(relay):
    q, root = relay
    old_path = q._queue_dir("alpha", "ask_queue")
    old_inode = os.stat(old_path).st_ino
    (root / "alpha/ask_queue").rmdir()
    (root / "alpha/ask_queue").mkdir()
    new_path = q._queue_dir("alpha", "ask_queue")
    assert os.stat(new_path).st_ino != old_inode
    q._atomic_json(os.path.join(new_path, "fresh.json"), {"done": True})
    assert (root / "alpha/ask_queue/fresh.json").exists()


def test_replaced_descriptor_stays_valid_during_grace_then_closes(relay, monkeypatch):
    q, root = relay
    old_path = q._queue_dir("alpha", "ask_queue")
    old_inode = os.stat(old_path).st_ino
    old_fd = int(old_path.rsplit("/", 1)[1])
    (root / "alpha/ask_queue").rename(root / "alpha/old_queue")
    (root / "alpha/ask_queue").mkdir()
    new_path = q._queue_dir("alpha", "ask_queue")
    # a thread that still holds the old path must keep reaching the OLD directory, never a reused fd number
    assert os.stat(old_path).st_ino == old_inode
    assert new_path != old_path
    assert any(fd == old_fd for fd, _ in q._RETIRED_QUEUE_FDS)
    # after the grace period the retired descriptor is closed by the next replacement
    monkeypatch.setattr(q, "RETIRED_QUEUE_FD_GRACE_S", 0)
    (root / "alpha/ask_queue").rename(root / "alpha/old_queue2")
    (root / "alpha/ask_queue").mkdir()
    q._queue_dir("alpha", "ask_queue")
    assert not any(fd == old_fd for fd, _ in q._RETIRED_QUEUE_FDS)
    with pytest.raises(OSError):
        os.fstat(old_fd)


def test_legacy_paths_when_root_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("JARVIS_RELAY_ROOT", raising=False)
    monkeypatch.setenv("JARVIS_STATE_DIR", str(tmp_path / "legacy"))
    spec = importlib.util.spec_from_file_location("legacy_relay", Path(__file__).parents[1] / "cmd_queue.py")
    q = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(q)
    assert q._queue_dir("anything", "ask_queue") == q.ASK_QUEUE_DIR
    assert Path(q.ASK_QUEUE_DIR) == tmp_path / "legacy/ask_queue"
    assert Path(q.RELAY_STATE_DIR) == tmp_path / "legacy/relay_state"
