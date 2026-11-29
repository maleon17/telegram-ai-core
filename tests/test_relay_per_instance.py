"""Filesystem isolation checks without opening a socket."""
import importlib.util
import json
import os
import stat
import threading
from pathlib import Path

import pytest


LEAVES = ("ask_queue", "ask_result", "tool_queue", "tool_result",
          "tool_context", "xask_queue", "xask_result", "xask_reset")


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
