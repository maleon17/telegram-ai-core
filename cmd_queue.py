#!/usr/bin/env python3
"""Authenticated HTTP queue relay shared by ClaudeAsk and CodexAsk."""

import json
import os
import re
import time
import base64
import hashlib
import hmac
import secrets
import socketserver
import stat
import sys
import tempfile
import threading
import urllib.request
import urllib.parse
import uuid
from http.server import HTTPServer, BaseHTTPRequestHandler

from cryptography.fernet import Fernet

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import registry  # noqa: E402  (sibling module of this file)

# Mirrors claude_watcher.py's _key_file/_get_key/_encrypt/_decrypt/
# _sessions_file exactly (duplicated, not imported -- separate processes).
# See that file for the full rationale/caveats; short version: this is a
# casual "don't read as a plain chat_id->session_id map at a glance"
# measure, not a defense against someone with root on this box.
def _claude_sessions_dir(instance_id=None):
    """Where the ClaudeAsk worker keeps its per-instance session maps.

    In the legacy layout, $JARVIS_ASK_DIR wins, then the worker's registry
    entry. The instance layout shares the instance's ask_result leaf with
    its watcher so /reset can update that same encrypted map.
    """
    if os.environ.get("JARVIS_RELAY_ROOT"):
        return _queue_dir(instance_id, "ask_result")
    override = os.environ.get("JARVIS_ASK_DIR")
    if override:
        return override
    entry = registry.component("claude-ask") or {}
    return entry.get("sessions_dir") or os.path.join(entry.get("path") or "", "runtime")


def _session_key_file(instance_id):
    return os.path.join(_claude_sessions_dir(instance_id), f".session_key_{instance_id}")


def _get_session_key(instance_id):
    path = _session_key_file(instance_id)
    if RELAY_ROOT:
        return _read_instance_file(path).strip()
    with open(path, "rb") as handle:
        return handle.read().strip()


def _sessions_enc_file(instance_id):
    # No special case for any instance name -- mirrors claude_watcher.py's
    # _sessions_file after the 2026-08-04 naming-symmetry fix.
    return os.path.join(_claude_sessions_dir(instance_id), f"ask_sessions_{instance_id}.enc")


def _state_base_dir():
    """Private runtime state shared by the relay, both workers and the
    Telegram-action MCP server.

    Deliberately not /tmp: queue items carry chat text and uploaded media, so
    the tree is created 0700 for the service user and survives tmp cleaners.
    """
    base = os.environ.get("JARVIS_STATE_DIR")
    if not base:
        base = os.path.join(
            os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
            "telegram-ai",
        )
    return os.path.abspath(os.path.expanduser(base))


def _state_dir(env_name, leaf):
    """One state subdirectory; an explicit per-directory override still wins."""
    override = os.environ.get(env_name)
    if override:
        path = override
    else:
        base = _state_base_dir()
        os.makedirs(base, mode=0o700, exist_ok=True)
        os.chmod(base, 0o700)
        path = os.path.join(base, leaf)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


# Per-request_id files (not single shared files) -- claude_watcher.py now
# processes multiple .ask calls concurrently (one thread per chat), so a
# single shared queue/result file would let concurrent requests clobber
# each other's state.
RELAY_ROOT = os.environ.get("JARVIS_RELAY_ROOT")
if RELAY_ROOT:
    RELAY_ROOT = os.path.abspath(os.path.expanduser(RELAY_ROOT))

ASK_QUEUE_DIR = None if RELAY_ROOT else _state_dir("JARVIS_ASK_QUEUE_DIR", "ask_queue")
ASK_RESULT_DIR = None if RELAY_ROOT else _state_dir("JARVIS_ASK_RESULT_DIR", "ask_result")
# CodexAsk uses a separate queue so Claude and Codex workers can never race
# to claim each other's requests. The HTTP server remains shared because it
# is transport infrastructure, not a model backend.
XASK_QUEUE_DIR = None if RELAY_ROOT else _state_dir("JARVIS_XASK_QUEUE_DIR", "xask_queue")
XASK_RESULT_DIR = None if RELAY_ROOT else _state_dir("JARVIS_XASK_RESULT_DIR", "xask_result")
XASK_RESET_DIR = None if RELAY_ROOT else _state_dir("JARVIS_XASK_RESET_DIR", "xask_reset")

# Real tool-call relay (2026-08-11), opposite direction from /ask: a local
# MCP server (mcp_group_tools.py, spawned by `claude -p --mcp-config=...`
# on THIS host) enqueues a tool call here, and the REMOTE userbot host
# (claude_ask.py's tool_call_watcher loop, the only place with a live
# Telethon session) polls /tool_call_pending for it, executes the real
# action, and posts the result to /tool_call_result. Per-request_id files,
# same reasoning as ASK_QUEUE_DIR/ASK_RESULT_DIR -- concurrent tool calls
# (e.g. two different chats both mid-.ask) must not clobber each other.
TOOL_QUEUE_DIR = None if RELAY_ROOT else _state_dir("JARVIS_TOOL_QUEUE_DIR", "tool_queue")
TOOL_RESULT_DIR = None if RELAY_ROOT else _state_dir("JARVIS_TOOL_RESULT_DIR", "tool_result")
_TOOL_QUEUE_LOCK = threading.Lock()
TOOL_CLAIM_LEASE_S = float(os.environ.get("JARVIS_TOOL_CLAIM_LEASE_S", "45"))
TOOL_TIMEOUT_S = float(os.environ.get("JARVIS_TOOL_TIMEOUT_S", "30"))
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SAFE_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
STREAM_UPLOAD_MAX_BYTES = int(os.environ.get("JARVIS_UPLOAD_MAX_BYTES", str(4 * 1024 ** 3)))
UPLOAD_QUOTA_BYTES = int(os.environ.get("JARVIS_UPLOAD_QUOTA_BYTES", str(10 * 1024 ** 3)))
UPLOAD_TTL_S = int(os.environ.get("JARVIS_UPLOAD_TTL_S", "86400"))
UPLOAD_SWEEP_S = int(os.environ.get("JARVIS_UPLOAD_SWEEP_S", "600"))
UPLOAD_CHUNK_BYTES = 1024 * 1024
UPLOAD_SWEEP_LIMIT = 5000
_UPLOAD_NAME_RE = re.compile(r"^[0-9a-f]{32}_.+$", re.DOTALL)
_UPLOAD_LOCKS = {}
_UPLOAD_LOCKS_LOCK = threading.Lock()
MAX_QUEUE_FILE_BYTES = 8 * 1024 * 1024

# Authentication is intentionally loaded only by the relay entry point.  The
# module is also imported by isolated tests, which provide these maps directly.
# The token file contains only {sha256(token): instance_id}; a bearer token is
# never written to this repository or to a queue item.
RELAY_TOKENS = {}
RELAY_OWNER_IDS = {}
# Tokens of a second, narrower kind: issued to a Telegram bridge so that the
# owner of an instance can use that instance's Telegram actions from their
# own bridge chat. A bridge token can only place tool calls (always as the
# instance's owner) and read their results -- never read a chat's requests,
# personas or another client's tool calls. Same {sha256(token): instance_id}
# layout, in relay-bridge-tokens.json; the file is optional.
RELAY_BRIDGE_TOKENS = {}
RELAY_STATE_DIR = os.path.join(RELAY_ROOT, "_state", "relay_state") if RELAY_ROOT else _state_dir("JARVIS_RELAY_STATE_DIR", "relay_state")
ARTIFACT_DIR = os.path.join(RELAY_ROOT, "_state", "artifacts") if RELAY_ROOT else _state_dir("JARVIS_RELAY_ARTIFACT_DIR", "artifacts")

_QUEUE_LEGACY_NAMES = {
    "ask_queue": "ASK_QUEUE_DIR", "ask_result": "ASK_RESULT_DIR",
    "xask_queue": "XASK_QUEUE_DIR", "xask_result": "XASK_RESULT_DIR",
    "xask_reset": "XASK_RESET_DIR", "tool_queue": "TOOL_QUEUE_DIR",
    "tool_result": "TOOL_RESULT_DIR", "tool_context": None,
}
_QUEUE_FDS = {}
_QUEUE_FDS_LOCK = threading.Lock()
_PERSONA_LANG_FDS = {}


RETIRED_QUEUE_FD_GRACE_S = 120
_RETIRED_QUEUE_FDS = []


def _retire_queue_fd(fd):
    """Close a replaced directory fd only after a grace period (caller holds _QUEUE_FDS_LOCK).

    Callers hold a "/proc/self/fd/<n>" path, not the fd itself. Closing at once would let the kernel hand the
    same number to another open file and a thread still using the old path could then reach another
    instance's directory.
    """
    now = time.monotonic()
    _RETIRED_QUEUE_FDS.append((fd, now))
    while _RETIRED_QUEUE_FDS and now - _RETIRED_QUEUE_FDS[0][1] > RETIRED_QUEUE_FD_GRACE_S:
        os.close(_RETIRED_QUEUE_FDS.pop(0)[0])


def _queue_dir(instance_id, leaf):
    """Return a stable Linux directory-fd path; never follow tenant links."""
    if leaf not in (*_QUEUE_LEGACY_NAMES, "personas", "uploads") or (RELAY_ROOT and not _safe_instance_id(instance_id)):
        raise ValueError("invalid queue instance or leaf")
    if not RELAY_ROOT:
        if leaf in ("personas", "uploads") or _QUEUE_LEGACY_NAMES[leaf] is None:
            raise ValueError("tool context is managed by the watcher")
        return globals()[_QUEUE_LEGACY_NAMES[leaf]]
    key = (instance_id, leaf)
    with _QUEUE_FDS_LOCK:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            root_fd = os.open(RELAY_ROOT, flags)
            try:
                instance_fd = os.open(instance_id, flags, dir_fd=root_fd)
                try:
                    leaf_fd = os.open(leaf, flags, dir_fd=instance_fd)
                finally:
                    os.close(instance_fd)
            finally:
                os.close(root_fd)
        except OSError:
            old_fd = _QUEUE_FDS.pop(key, None)
            if old_fd is not None:
                _retire_queue_fd(old_fd)
            raise
        old_fd = _QUEUE_FDS.get(key)
        if old_fd is not None:
            try:
                old = os.fstat(old_fd)
                current = os.fstat(leaf_fd)
            except OSError:
                os.close(leaf_fd)
                _retire_queue_fd(old_fd)
                del _QUEUE_FDS[key]
                raise
            if old.st_nlink > 0 and (old.st_dev, old.st_ino) == (current.st_dev, current.st_ino):
                os.close(leaf_fd)
                return f"/proc/self/fd/{old_fd}"
            _retire_queue_fd(old_fd)
        _QUEUE_FDS[key] = leaf_fd
        return f"/proc/self/fd/{_QUEUE_FDS[key]}"


def _read_instance_file(path):
    """Bound reads from tenant-owned leaves; special files must never block."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_QUEUE_FILE_BYTES:
            raise ValueError("invalid instance file")
        data = handle.read(MAX_QUEUE_FILE_BYTES + 1)
        if len(data) > MAX_QUEUE_FILE_BYTES:
            raise ValueError("instance file too large")
        return data


def _read_queue_json(path):
    if RELAY_ROOT:
        return json.loads(_read_instance_file(path))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _relay_config_dir():
    """Where the token and owner maps live unless a file is named explicitly."""
    base = os.environ.get("JARVIS_RELAY_CONFIG_DIR")
    if not base:
        return registry.config_dir()  # the same directory the registry uses
    return os.path.abspath(os.path.expanduser(base))


def _relay_tokens_file():
    return os.environ.get("JARVIS_RELAY_TOKENS_FILE") or os.path.join(
        _relay_config_dir(), "relay-tokens.json")


def _relay_owners_file():
    return os.environ.get("JARVIS_RELAY_OWNERS_FILE") or os.path.join(
        _relay_config_dir(), "relay-owners.json")


def _relay_bridge_tokens_file():
    return os.environ.get("JARVIS_RELAY_BRIDGE_TOKENS_FILE") or os.path.join(
        _relay_config_dir(), "relay-bridge-tokens.json")


# (tokens mtime_ns, owners mtime_ns) of the maps currently loaded, so a token
# or owner added by setup takes effect without restarting the relay (a restart
# would drop every request in flight).
_RELAY_CONFIG_STAMP = None
_RELAY_CONFIG_LOCK = threading.Lock()


def _load_mapping(path, label):
    if not path:
        raise RuntimeError(f"{label}: не задан путь к файлу")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{label}: не удалось прочитать {path}: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"{label}: файл {path} пуст или имеет неверный JSON-формат")
    return data


def _relay_config_stamp():
    try:
        bridge_stamp = os.stat(_relay_bridge_tokens_file()).st_mtime_ns
    except OSError:
        bridge_stamp = None  # optional file
    try:
        return (
            os.stat(_relay_tokens_file()).st_mtime_ns,
            os.stat(_relay_owners_file()).st_mtime_ns,
            bridge_stamp,
        )
    except OSError:
        return None


def _load_relay_config():
    global RELAY_TOKENS, RELAY_OWNER_IDS, RELAY_BRIDGE_TOKENS, _RELAY_CONFIG_STAMP
    stamp = _relay_config_stamp()
    tokens = _load_mapping(_relay_tokens_file(), "JARVIS_RELAY_TOKENS_FILE")
    owners = _load_mapping(_relay_owners_file(), "JARVIS_RELAY_OWNERS_FILE")
    checked_tokens = {}
    for digest, instance_id in tokens.items():
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError("JARVIS_RELAY_TOKENS_FILE: ключи должны быть sha256(token) в hex")
        if not _safe_instance_id(instance_id):
            raise RuntimeError("JARVIS_RELAY_TOKENS_FILE: неверный instance_id")
        if instance_id not in owners or not str(owners[instance_id]).strip():
            raise RuntimeError(f"JARVIS_RELAY_OWNERS_FILE: нет owner id для instance {instance_id!r}")
        checked_tokens[digest] = instance_id
    bridge_tokens = {}
    try:
        with open(_relay_bridge_tokens_file(), encoding="utf-8") as handle:
            raw_bridge = json.load(handle)
    except FileNotFoundError:
        raw_bridge = {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"JARVIS_RELAY_BRIDGE_TOKENS_FILE: не удалось прочитать: {exc}") from exc
    if not isinstance(raw_bridge, dict):
        raise RuntimeError("JARVIS_RELAY_BRIDGE_TOKENS_FILE: ожидался JSON-объект")
    for digest, instance_id in raw_bridge.items():
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError("JARVIS_RELAY_BRIDGE_TOKENS_FILE: ключи должны быть sha256(token) в hex")
        if not _safe_instance_id(instance_id) or not str(owners.get(instance_id, "")).strip():
            # A bridge token acts as the instance's owner; without a
            # registered owner there is nobody for it to act as.
            raise RuntimeError(f"JARVIS_RELAY_BRIDGE_TOKENS_FILE: у instance {instance_id!r} нет владельца")
        if digest in checked_tokens:
            raise RuntimeError("JARVIS_RELAY_BRIDGE_TOKENS_FILE: токен уже выдан юзерботу")
        bridge_tokens[digest] = instance_id
    RELAY_TOKENS = checked_tokens
    RELAY_BRIDGE_TOKENS = bridge_tokens
    RELAY_OWNER_IDS = {str(key): str(value) for key, value in owners.items()}
    _RELAY_CONFIG_STAMP = stamp


def _reload_relay_config_if_changed():
    """Pick up an edited token/owner map. A half-written or invalid edit keeps
    the maps already in memory rather than locking every instance out."""
    if _RELAY_CONFIG_STAMP is None:
        return  # maps were injected directly (tests) or never loaded from disk
    stamp = _relay_config_stamp()
    if stamp is None or stamp == _RELAY_CONFIG_STAMP:
        return
    with _RELAY_CONFIG_LOCK:
        if stamp == _RELAY_CONFIG_STAMP:
            return
        try:
            _load_relay_config()
        except RuntimeError as exc:
            print(f"cmd_queue: relay config reload skipped: {exc}", file=sys.stderr, flush=True)


def _atomic_json(path, data, mode=None):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        elif RELAY_ROOT and directory.startswith("/proc/self/fd/"):
            os.fchmod(fd, 0o660)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _manifest_path(kind, request_id):
    if kind not in ("ask", "xask", "tool") or not _safe_request_id(request_id):
        raise ValueError("invalid request record")
    return os.path.join(RELAY_STATE_DIR, "requests", kind, request_id + ".json")


def _record_request(kind, request_id, instance_id, requester_id=None):
    _atomic_json(_manifest_path(kind, request_id), {
        "instance_id": instance_id,
        "requester_id": "" if requester_id is None else str(requester_id),
        # This is deliberately server-derived.  JSON flags from a client are
        # ignored; the userbot remains the trusted source of requester_id.
        "owner_authorized": hmac.compare_digest(
            "" if requester_id is None else str(requester_id),
            str(RELAY_OWNER_IDS.get(instance_id, "")),
        ),
    })


def _request_record(kind, request_id):
    if kind not in ("ask", "xask", "tool") or not _safe_request_id(request_id):
        return None
    try:
        with open(_manifest_path(kind, request_id), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


CANCEL_MARKER_TTL_S = 600


def _cancel_request(kind, request_id, instance_id=None):
    """Stop one request on behalf of the instance that owns it.

    Returns its state: "finished" (a result already exists -- nothing to
    stop), "cancelled" (it was still queued and has been withdrawn here), or
    "cancelling" (a worker has claimed it; the "<id>.cancel" marker tells that
    worker to stop and publish the cancelled result itself).
    """
    queue_dir = _queue_dir(instance_id, "xask_queue" if kind == "xask" else "ask_queue")
    result_dir = _queue_dir(instance_id, "xask_result" if kind == "xask" else "ask_result")
    result_path = os.path.join(result_dir, request_id + ".json")
    try:
        if _read_queue_json(result_path).get("done"):
            return "finished"
    except (OSError, ValueError, AttributeError):
        pass
    queued = os.path.join(queue_dir, request_id + ".json")
    withdrawn = queued + ".withdrawn"
    try:
        # Atomic against a worker's own claim (rename to .processing):
        # exactly one of the two renames succeeds.
        os.rename(queued, withdrawn)
    except FileNotFoundError:
        now = time.time()
        for name in os.listdir(queue_dir):  # markers no worker ever consumed
            if name.endswith(".cancel"):
                stale = os.path.join(queue_dir, name)
                try:
                    if now - os.path.getmtime(stale) > CANCEL_MARKER_TTL_S:
                        os.unlink(stale)
                except FileNotFoundError:
                    pass
        _atomic_json(os.path.join(queue_dir, request_id + ".cancel"), {"ts": now})
        return "cancelling"
    try:
        os.unlink(withdrawn)
    except FileNotFoundError:
        pass
    _atomic_json(result_path, {
        "done": True, "request_id": request_id, "cancelled": True, "answer": "", "thoughts": [],
    })
    return "cancelled"


def _artifact_path(instance_id, path):
    key = hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()
    return os.path.join(RELAY_STATE_DIR, "artifacts", instance_id, key + ".json")


def _uploads_path(instance_id):
    return os.path.join(RELAY_ROOT if RELAY_ROOT else ARTIFACT_DIR, instance_id, "uploads")


def _upload_lock(instance_id):
    with _UPLOAD_LOCKS_LOCK:
        return _UPLOAD_LOCKS.setdefault(instance_id, threading.RLock())


def _upload_dir_fd(instance_id, create=False):
    if RELAY_ROOT:
        path = _queue_dir(instance_id, "uploads")
        # _queue_dir returns the relay's own /proc/self/fd link to a safely
        # opened leaf; O_NOFOLLOW would reject that link itself.
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    else:
        path = _uploads_path(instance_id)
        if create:
            os.makedirs(path, mode=0o700, exist_ok=True)
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _upload_bytes_used(dir_fd):
    total = 0
    with os.scandir(dir_fd) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _sweep_instance_uploads(instance_id, now, limit):
    if UPLOAD_TTL_S <= 0 or limit <= 0:
        return 0
    removed = 0
    try:
        with _upload_lock(instance_id):
            dir_fd = _upload_dir_fd(instance_id)
            try:
                with os.scandir(dir_fd) as entries:
                    for entry in entries:
                        if removed >= limit:
                            break
                        if not _UPLOAD_NAME_RE.fullmatch(entry.name):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode) or now - info.st_mtime <= UPLOAD_TTL_S:
                                continue
                            os.unlink(entry.name, dir_fd=dir_fd)
                            removed += 1
                            try:
                                os.unlink(_artifact_path(instance_id, os.path.join(_uploads_path(instance_id), entry.name)))
                            except FileNotFoundError:
                                pass
                        except (OSError, ValueError):
                            continue
            finally:
                os.close(dir_fd)
    except (OSError, ValueError):
        pass
    return removed


def _upload_instances():
    base = RELAY_ROOT or ARTIFACT_DIR
    try:
        with os.scandir(base) as entries:
            instances = []
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False) and _safe_instance_id(entry.name):
                        instances.append(entry.name)
                except OSError:
                    continue
            return instances
    except OSError:
        # A deployed relay root may be searchable but not listable. Its
        # configured instances are still reachable by their known names.
        if RELAY_ROOT:
            return [name for name in set(RELAY_OWNER_IDS) | set(RELAY_TOKENS.values())
                    | set(RELAY_BRIDGE_TOKENS.values()) if _safe_instance_id(name)]
        return []


def _sweep_uploads():
    if UPLOAD_TTL_S <= 0:
        return 0
    removed = 0
    now = time.time()
    for instance_id in _upload_instances():
        if removed >= UPLOAD_SWEEP_LIMIT:
            break
        removed += _sweep_instance_uploads(instance_id, now, UPLOAD_SWEEP_LIMIT - removed)
    if removed:
        print(f"cmd_queue: upload sweep removed {removed} files", file=sys.stderr, flush=True)
    return removed


def _upload_sweep_loop():
    while True:
        try:
            _sweep_uploads()
        except Exception:
            pass
        time.sleep(max(1, UPLOAD_SWEEP_S))


def _open_upload(instance_id, path):
    """Open one regular file in this instance's uploads leaf without following links."""
    uploads = _uploads_path(instance_id)
    if os.path.dirname(path) != uploads or os.path.basename(path) in ("", ".", ".."):
        raise ValueError("file is outside instance uploads")
    leaf = _queue_dir(instance_id, "uploads")
    fd = os.open(os.path.join(leaf, os.path.basename(path)),
                 os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except BaseException:
        os.close(fd)
        raise
    if not regular:
        os.close(fd)
        raise ValueError("invalid upload file")
    return fd


def _upload_artifact_path(instance_id, path):
    """Return an uploads path only when it is a direct child of this instance."""
    uploads = _uploads_path(instance_id)
    return path if path.startswith(uploads + os.sep) else None


def _is_instance_upload(path):
    if not RELAY_ROOT or not path.startswith(RELAY_ROOT + os.sep):
        return False
    parts = os.path.relpath(path, RELAY_ROOT).split(os.sep)
    return len(parts) >= 3 and parts[1] == "uploads"


def _register_artifact(instance_id, path):
    if RELAY_ROOT and _upload_artifact_path(instance_id, path):
        try:
            os.close(_open_upload(instance_id, path))
        except (OSError, ValueError):
            return False
        resolved = path
    else:
        resolved = os.path.realpath(path)
        if _is_instance_upload(resolved):
            return False
        if not os.path.isabs(resolved) or not os.path.isfile(resolved):
            return False
    _atomic_json(_artifact_path(instance_id, resolved), {"path": resolved})
    return True


def _artifact_registered(instance_id, path):
    resolved = path if RELAY_ROOT and _upload_artifact_path(instance_id, path) else os.path.realpath(path)
    if RELAY_ROOT and not _upload_artifact_path(instance_id, path) and _is_instance_upload(resolved):
        return False
    if RELAY_ROOT and _upload_artifact_path(instance_id, resolved):
        try:
            os.close(_open_upload(instance_id, resolved))
        except (OSError, ValueError):
            return False
    try:
        with open(_artifact_path(instance_id, resolved), encoding="utf-8") as handle:
            record = json.load(handle)
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(record, dict) and hmac.compare_digest(str(record.get("path", "")), resolved)


def _safe_request_id(value):
    return isinstance(value, str) and bool(_SAFE_ID_RE.fullmatch(value))


def _safe_instance_id(value):
    return (isinstance(value, str) and bool(_SAFE_INSTANCE_RE.fullmatch(value))
            and (not RELAY_ROOT or value != "_state"))


# Editable persona files, shared with the watchers' load_persona(). Each
# backend keeps its own directory: /persona is ClaudeAsk's, /xpersona is
# CodexAsk's. They are found through the component registry (written by each
# product's setup.sh); $JARVIS_PERSONA_DIR / $JARVIS_XPERSONA_DIR override it.
_PERSONA_MAX_BYTES = 64 * 1024
_PERSONA_READ_CAP = 256 * 1024


def _persona_has_control_chars(text):
    # A persona is fed to the model as a system prompt / prompt prefix and, on
    # the Claude side, passed as a --system-prompt argv value. A NUL makes that
    # Popen call fail on every later request; other C0 controls have no place
    # in a persona. Tab / newline / CR are fine.
    return any(ord(c) < 0x20 and c not in "\t\n\r" for c in text)


def _persona_product(path):
    """Registry entry of the product behind /persona (ClaudeAsk) or /xpersona
    (CodexAsk); {} when it is not registered."""
    name = "codex-ask" if path.startswith("/xpersona") else "claude-ask"
    return registry.component(name) or {}


def _persona_dir_for(path, instance_id=None):
    """That product's persona directory, or None when it is not installed."""
    if RELAY_ROOT:
        return _queue_dir(instance_id, "personas")
    codex = path.startswith("/xpersona")
    override = os.environ.get("JARVIS_XPERSONA_DIR" if codex else "JARVIS_PERSONA_DIR")
    if override:
        return override
    entry = _persona_product(path)
    if not entry:
        return None
    return entry.get("persona_dir") or os.path.join(entry["path"], "personas")


def _persona_template_dir_for(path, persona_dir):
    if not RELAY_ROOT:
        return persona_dir
    entry = _persona_product(path)
    return os.path.join(entry["path"], "personas") if entry.get("path") else None


def _persona_lang_dir(persona_dir, create=False):
    """Keep a stable descriptor for .lang in instance mode."""
    if not RELAY_ROOT:
        return os.path.join(persona_dir, ".lang")
    with _QUEUE_FDS_LOCK:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent = os.dup(int(persona_dir.rsplit("/", 1)[1]))
        try:
            made = False
            if create:
                try:
                    os.mkdir(".lang", 0o2770, dir_fd=parent)
                    made = True
                except FileExistsError:
                    pass
            child = os.open(".lang", flags, dir_fd=parent)
            if made:
                os.fchmod(child, 0o2770)
            elif create and stat.S_IMODE(os.fstat(child).st_mode) != 0o2770:
                os.close(child)
                raise ValueError("unsafe persona language directory")
        finally:
            os.close(parent)
        old = _PERSONA_LANG_FDS.get(persona_dir)
        if old is not None:
            info, current = os.fstat(old), os.fstat(child)
            if info.st_nlink and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino):
                os.close(child)
                return f"/proc/self/fd/{old}"
            _retire_queue_fd(old)
        _PERSONA_LANG_FDS[persona_dir] = child
        return f"/proc/self/fd/{child}"


def _persona_owner_for(path):
    """(owner name, owner Telegram id) the product's worker substitutes into
    its persona template, so a GET shows exactly what the model receives."""
    entry = _persona_product(path)
    return (
        os.environ.get("JARVIS_OWNER_NAME") or str(entry.get("owner_name") or "владелец"),
        os.environ.get("JARVIS_OWNER_TG_ID") or str(entry.get("owner_tg_id") or ""),
    )


def _persona_path(persona_dir, instance_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", instance_id or "default")
    return os.path.join(persona_dir, safe + ".md")


def _persona_open_regular(path):
    """Read a persona file, refusing to follow a symlink -- a persona file must
    be a regular file, never a pointer to something else."""
    if RELAY_ROOT and "/proc/self/fd/" in path:
        return _read_instance_file(path).decode("utf-8")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        return fh.read(_PERSONA_READ_CAP + 1)


def _persona_templates(persona_dir, language=None):
    """The shipped persona templates to try for a language, best first:
    default.<lang>.md.example, then default.md.example (English)."""
    names = []
    if language in PERSONA_LANGUAGES and language != "en":
        names.append(f"default.{language}.md.example")
    names.append("default.md.example")
    return [os.path.join(persona_dir, name) for name in names]


def _persona_read(persona_dir, instance_id, owner=("владелец", ""), language=None, template_dir=None):
    """Return (text, source): source is 'instance', 'default', 'template' or
    'missing' -- the same lookup order and {{OWNER_*}} filling the watchers use,
    so a GET shows exactly what the model receives."""
    template_root = template_dir if RELAY_ROOT else (template_dir or persona_dir)
    templates = _persona_templates(template_root, language) if template_root else ()
    for path, source in (
        (_persona_path(persona_dir, instance_id), "instance"),
        (os.path.join(persona_dir, "default.md"), "default"),
        *((template, "template") for template in templates),
    ):
        try:
            text = _persona_open_regular(path)
        except (OSError, UnicodeError, ValueError):
            continue
        if len(text) > _PERSONA_READ_CAP:
            continue
        text = (text.replace("{{OWNER_NAME}}", owner[0])
                    .replace("{{OWNER_TG_ID}}", owner[1]))
        if not text.strip():
            continue  # empty -> fall through, matching the watchers' load_persona
        return text, source
    return "", "missing"


# --- Persona language --------------------------------------------------------
# The userbot module's `language` setting also moves the persona. An instance
# without its own persona file simply gets the shipped template of its
# language (the module names it on every request). An instance file that is
# just a shipped template is removed, so the right template takes over; an
# edited one is translated by the backend's model. The text the owner last
# wrote is kept next to it (.lang/<instance>.source.md, with its language in
# .lang/<instance>.json), and translations always start from it: switching
# back to its language restores it byte for byte, and switching on never
# translates a translation.
PERSONA_LANGUAGES = {
    "en": "English", "ru": "Russian", "uk": "Ukrainian", "kk": "Kazakh", "de": "German",
}
PERSONA_TRANSLATE_TIMEOUT_S = 600
_PERSONA_JOBS = {}  # job id -> {"instance_id", "language", "response" (None while running)}
_PERSONA_JOBS_LOCK = threading.Lock()
# What the MCP tools themselves answer on a timeout -- quoted by the shipped
# personas, so a translation must keep it in step (see telegram_actions_mcp.py).
PERSONA_TIMEOUT_MARKER = {
    "en": "Timeout: result unknown", "ru": "Таймаут: результат неизвестен",
    "uk": "Тайм-аут: результат невідомий", "kk": "Күту уақыты бітті: нәтиже белгісіз",
    "de": "Zeitüberschreitung: Ergebnis unbekannt",
}


def _persona_meta_paths(persona_dir, instance_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", instance_id or "default")
    folder = _persona_lang_dir(persona_dir)
    return folder, os.path.join(folder, safe + ".json"), os.path.join(folder, safe + ".source.md")


def _persona_meta(persona_dir, instance_id):
    try:
        _, meta_path, _ = _persona_meta_paths(persona_dir, instance_id)
        if RELAY_ROOT:
            meta = json.loads(_persona_open_regular(meta_path))
        else:
            with open(meta_path, encoding="utf-8") as handle:
                meta = json.load(handle)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _persona_write_private(path, text):
    """Write a persona file atomically with the layout's required mode."""
    tmp = f"{path}.tmp{uuid.uuid4().hex}"
    mode = 0o660 if RELAY_ROOT else 0o600
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        if RELAY_ROOT:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _persona_remember(persona_dir, instance_id, language, source_text=None):
    """Record the instance file's language. With source_text (the owner just
    wrote it), that text becomes the original translations start from."""
    if RELAY_ROOT:
        _persona_lang_dir(persona_dir, create=True)
    folder, meta_path, source_path = _persona_meta_paths(persona_dir, instance_id)
    if not RELAY_ROOT:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    meta = _persona_meta(persona_dir, instance_id)
    meta["language"] = language
    if source_text is not None:
        meta["source_language"] = language
        _persona_write_private(source_path, source_text)
    _persona_write_private(meta_path, json.dumps(meta))


def _persona_forget(persona_dir, instance_id):
    """Drop the language record and the kept original."""
    try:
        _, meta_path, source_path = _persona_meta_paths(persona_dir, instance_id)
    except FileNotFoundError:
        return
    for path in (meta_path, source_path):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _persona_normalized(text):
    return "\n".join(line.rstrip() for line in (text or "").strip().splitlines())


def _persona_is_shipped(persona_dir, text, owner):
    """True when an instance file is word for word one of the shipped
    templates (raw, or with the owner filled in as the editor shows it)."""
    wanted = _persona_normalized(text)
    try:
        names = os.listdir(persona_dir)
    except OSError:
        return False
    for name in names:
        if not (name.startswith("default") and name.endswith(".md.example")):
            continue
        try:
            template = _persona_open_regular(os.path.join(persona_dir, name))
        except (OSError, UnicodeError):
            continue
        filled = template.replace("{{OWNER_NAME}}", owner[0]).replace("{{OWNER_TG_ID}}", owner[1])
        if wanted in (_persona_normalized(template), _persona_normalized(filled)):
            return True
    return False


def _persona_translation_prompt(text, source, target, markers):
    """The instruction for the model that translates a custom persona."""
    pairs = []
    source_markers = (markers or {}).get(source) or []
    target_markers = (markers or {}).get(target) or []
    for before, after in zip(source_markers, target_markers):
        if isinstance(before, str) and isinstance(after, str) and before and after and before != after:
            pairs.append(f"«{before}» -> «{after}»")
    if PERSONA_TIMEOUT_MARKER[source] != PERSONA_TIMEOUT_MARKER[target]:
        pairs.append(f"«{PERSONA_TIMEOUT_MARKER[source]}» -> «{PERSONA_TIMEOUT_MARKER[target]}»")
    marker_note = (
        "The program inserts some literal strings into the assistant's context, and "
        "the persona may quote them. Wherever the persona quotes one of these, use "
        "exactly its counterpart:\n" + "\n".join(pairs) + "\n\n"
    ) if pairs else ""
    return (
        f"Translate the persona below (the system prompt of an AI assistant) from "
        f"{PERSONA_LANGUAGES[source]} into {PERSONA_LANGUAGES[target]}. Translate all "
        "of it, faithfully, keeping its structure, tone, emphasis and meaning; do not "
        "summarize, shorten, soften or add anything. Keep unchanged: the placeholders "
        "{{OWNER_NAME}} and {{OWNER_TG_ID}}, tool and parameter names, code, HTML tags "
        "and command syntax.\n\n" + marker_note +
        "Output only the translated persona text and nothing else: no commentary, "
        "no headings of your own, no code fences.\n\n"
        "The persona follows.\n\n" + text
    )


def _persona_translation_problem(original, translated):
    """Why a model's translation must not replace the persona, or None."""
    translated = (translated or "").strip()
    if len(translated) < max(12, len(original.strip()) // 3):
        return "too short"
    if translated.startswith("```") or translated.endswith("```"):
        return "wrapped in a code fence"
    if re.match(r"(?i)^(?:sorry|i cannot|i can't|unable to|извини|не могу)\b", translated):
        return "a refusal"
    if any(line.startswith("#") for line in original.splitlines()) and not any(
        line.startswith("#") for line in translated.splitlines()
    ):
        return "headings were lost"
    for placeholder in ("{{OWNER_NAME}}", "{{OWNER_TG_ID}}"):
        if placeholder in original and placeholder not in translated:
            return f"{placeholder} was lost"
    if _persona_has_control_chars(translated):
        return "control characters"
    return None


def _run_persona_translation(job_id, queue_dir, result_dir, persona_dir, instance_id,
                             source_text, source, target, markers):
    """Background thread: one translation through the product's worker."""
    req_id = str(uuid.uuid4())
    response = {"status": "error", "code": "persona_translate_bad"}
    try:
        _atomic_json(os.path.join(queue_dir, f"{req_id}.json"), {
            "question": _persona_translation_prompt(source_text, source, target, markers),
            "chat_id": "persona", "instance_id": instance_id, "request_id": req_id,
            "mode": "persona_translate", "language": target, "ts": time.time(), "done": False,
        })
        result_path = os.path.join(result_dir, f"{req_id}.json")
        deadline = time.time() + PERSONA_TRANSLATE_TIMEOUT_S
        data = None
        while time.time() < deadline:
            if os.path.exists(result_path):
                try:
                    data = _read_queue_json(result_path)
                except (OSError, ValueError):
                    data = None
                if data and data.get("done"):
                    break
            time.sleep(1)
        try:
            os.remove(result_path)
        except FileNotFoundError:
            pass
        if not data or not data.get("done"):
            response = {"status": "error", "code": "persona_lang_timeout"}
        else:
            answer = str(data.get("answer") or "")
            if answer.startswith("[[backend_error:") or data.get("cancelled"):
                response = {"status": "error", "code": "persona_translate_backend",
                            "values": {"error": answer[:300] or "cancelled"}}
            elif _persona_translation_problem(source_text, answer) is None:
                payload = answer.strip() + "\n"
                if len(payload.encode("utf-8")) <= _PERSONA_MAX_BYTES:
                    _persona_write_private(_persona_path(persona_dir, instance_id), payload)
                    _persona_remember(persona_dir, instance_id, target)
                    response = {"status": "ok", "action": "translated"}
    except Exception as exc:
        response = {"status": "error", "code": "persona_translate_backend", "values": {"error": str(exc)[:300]}}
    with _PERSONA_JOBS_LOCK:
        _PERSONA_JOBS[job_id]["response"] = response


def _persona_set_language(path, instance_id, language, markers):
    """POST /persona_language: the response the module acts on."""
    if language not in PERSONA_LANGUAGES:
        return {"status": "error", "code": "bad_language", "message": "Неизвестный язык"}
    persona_dir = _persona_dir_for(path, instance_id)
    if persona_dir is None:
        return {"status": "error", "code": "product_missing", "message": "Этот продукт не установлен на сервере"}
    with _PERSONA_JOBS_LOCK:
        for job_id, job in _PERSONA_JOBS.items():
            if job["instance_id"] == f"{path}:{instance_id}" and job["response"] is None:
                if job["language"] == language:
                    return {"status": "translating", "job": job_id}
    target = _persona_path(persona_dir, instance_id)
    try:
        text = _persona_open_regular(target)
    except FileNotFoundError:
        # No own persona: the template of the request's language is used.
        _persona_forget(persona_dir, instance_id)
        return {"status": "ok", "action": "template"}
    template_dir = _persona_template_dir_for(path, persona_dir)
    if template_dir and _persona_is_shipped(template_dir, text, _persona_owner_for(path)):
        os.remove(target)
        _persona_forget(persona_dir, instance_id)
        return {"status": "ok", "action": "swapped"}
    meta = _persona_meta(persona_dir, instance_id)
    current = meta.get("language")
    if current not in PERSONA_LANGUAGES:
        # A persona from before languages existed: it is taken to be in the
        # language the module has been using, never translated blindly.
        _persona_remember(persona_dir, instance_id, language, source_text=text)
        return {"status": "ok", "action": "adopted"}
    if current == language:
        return {"status": "ok", "action": "unchanged"}
    _, _, source_path = _persona_meta_paths(persona_dir, instance_id)
    source = meta.get("source_language") if meta.get("source_language") in PERSONA_LANGUAGES else current
    try:
        source_text = _persona_open_regular(source_path)
    except OSError:
        source_text, source = text, current
    if source == language:
        _persona_write_private(target, source_text)
        _persona_remember(persona_dir, instance_id, language)
        return {"status": "ok", "action": "restored"}
    codex = path.startswith("/xpersona")
    job_id = uuid.uuid4().hex
    with _PERSONA_JOBS_LOCK:
        _PERSONA_JOBS[job_id] = {"instance_id": f"{path}:{instance_id}", "language": language, "response": None}
    threading.Thread(
        target=_run_persona_translation, daemon=True,
        args=(job_id, _queue_dir(instance_id, "xask_queue" if codex else "ask_queue"), _queue_dir(instance_id, "xask_result" if codex else "ask_result"),
              persona_dir, instance_id, source_text, source, language, markers),
    ).start()
    return {"status": "translating", "job": job_id}


def _persona_language_job(path, instance_id, job_id):
    """GET /persona_language?job=: the job's response while it is known."""
    with _PERSONA_JOBS_LOCK:
        job = _PERSONA_JOBS.get(job_id)
        if job is None or job["instance_id"] != f"{path}:{instance_id}":
            # A relay restart forgets its jobs; the module retries later.
            return {"status": "error", "code": "job_lost"}
        if job["response"] is None:
            return {"status": "translating", "job": job_id}
        return _PERSONA_JOBS.pop(job_id)["response"]


def _pop_pending_tool_call(instance_id: str, now=None):
    """Atomically claim one pending tool call for this instance -- under
    ThreadingHTTPServer, two overlapping /tool_call_pending polls (unlikely
    at this scale, but not impossible) must not both grab the same file."""
    with _TOOL_QUEUE_LOCK:
        queue_dir = _queue_dir(instance_id, "tool_queue")
        try:
            names = sorted(os.listdir(queue_dir))
        except FileNotFoundError:
            return None
        now = time.time() if now is None else now
        for name in names:
            if not (name.endswith(".json") or name.endswith(".claimed")):
                continue
            path = os.path.join(queue_dir, name)
            try:
                data = _read_queue_json(path)
            except Exception:
                continue
            if data.get("instance_id") != instance_id:
                continue
            request_id = name.rsplit(".", 1)[0]
            if data.get("cancelled") or float(data.get("expires_at", float("inf"))) <= now:
                data["cancelled"] = True
                data["cancel_reason"] = "expired"
                _atomic_json(path, data)
                continue
            if name.endswith(".claimed") and float(data.get("lease_until", 0)) > now:
                continue
            claimed = os.path.join(queue_dir, request_id + ".claimed")
            data["lease_until"] = now + TOOL_CLAIM_LEASE_S
            data["claimed_at"] = now
            _atomic_json(claimed, data)
            if path != claimed:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    continue
            data["request_id"] = request_id
            return data
        return None


def _ack_tool_result(request_id, result, instance_id=None):
    """Persist a result exactly once, then retire any outstanding claim."""
    result_dir = _queue_dir(instance_id, "tool_result")
    queue_dir = _queue_dir(instance_id, "tool_queue")
    result_path = os.path.join(result_dir, f"{request_id}.json")
    if not os.path.exists(result_path):
        _atomic_json(result_path, {"done": True, "request_id": request_id, "result": result})
    for suffix in (".claimed", ".json"):
        try:
            os.unlink(os.path.join(queue_dir, request_id + suffix))
        except FileNotFoundError:
            pass


# --- delegate_to_bridge: a task for the owner's coding agent -----------------
# Handled here rather than by the userbot: it is not a Telegram action. The
# relay hands the task to a Telegram bridge installed on this host (found in
# the component registry), for the bridge tenant with the same Telegram id as
# the instance's owner, through the bridge's own cross-delegation queue. The
# bridge applies its own checks on top (whitelist, logged-in account).
BRIDGE_COMPONENTS = {"claude": "claude-bridge", "codex": "codex-bridge"}
DELEGATE_ACCEPT_TIMEOUT_S = 20
# The userbot module itself gives up on a request after ten minutes, so a
# delegation that should report back inside the same answer must fit well
# within that; anything longer is sent off with wait_seconds=0.
DELEGATE_DEFAULT_WAIT_S = 240
DELEGATE_MAX_WAIT_S = 480
DELEGATE_POLL_S = 0.5
DELEGATE_FINAL_MAX_BYTES = 1024 * 1024


def _delegation_refusal(call_data):
    """Why this tool call may not delegate, or None if it may.

    Only an interactive request from the instance's owner qualifies. The
    owner flag was derived by this relay from the authenticated request, so a
    trigger-fired run (its requester is the trigger, not the owner) and any
    other sender are refused no matter what the model was told.
    """
    if call_data.get("direct"):
        return "Не выполнено: из бриджа задачи другим агентам передаются его собственным инструментом."
    if not call_data.get("owner_authorized"):
        return (
            "Не выполнено: передавать задачи кодовому агенту может только владелец "
            "этого юзербота в собственном запросе; из триггеров и для других людей это недоступно."
        )
    return None


def _trigger_send_file_refusal(instance_id, call_data):
    """Why a trigger-fired run may not send this file, or None if it may.

    A trigger acts on behalf of whoever wrote in a chat, so it may only send
    files that live in the instance's own uploads folder: what create_file
    made and what people attached in the chat. Any other path on this host
    stays out of reach, whatever the model was talked into.
    """
    if call_data.get("tool") != "send_file":
        return None
    if not str(call_data.get("requester_id") or "").startswith("trigger:"):
        return None
    args = call_data.get("args") if isinstance(call_data.get("args"), dict) else {}
    path = str(args.get("path") or "")
    if RELAY_ROOT:
        try:
            os.close(_open_upload(instance_id, path))
            return None
        except (OSError, ValueError):
            pass
    else:
        path = os.path.realpath(path)
        uploads = os.path.realpath(_uploads_path(instance_id))
        if path.startswith(uploads + os.sep) and os.path.isfile(path):
            return None
    return (
        "Не выполнено: из триггера можно отправлять только файлы, созданные инструментом "
        "create_file или присланные в чат."
    )


def _delegate_to_bridge(owner_id, args):
    """Run one delegation to completion; returns the tool result text."""
    agent = str(args.get("agent") or "claude").strip().lower()
    component = BRIDGE_COMPONENTS.get(agent)
    if component is None:
        return "Не выполнено: agent должен быть «claude» или «codex»."
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return "Не выполнено: текст задачи пуст."
    try:
        chat_id = int(owner_id)
    except (TypeError, ValueError):
        return "Не выполнено: у этого instance нет владельца."
    entry = registry.component(component)
    if not entry:
        return f"Не выполнено: {agent}-бридж на этом сервере не установлен."
    delegate_dir = entry.get("delegate_dir")
    if not isinstance(delegate_dir, str) or not os.path.isabs(delegate_dir):
        delegate_dir = None
    if delegate_dir:
        queue_dir = os.path.join(delegate_dir, "queue")
        result_dir = os.path.join(delegate_dir, "result")
    else:
        queue_dir = os.path.join(entry["path"], "cross_delegate_queue")
        result_dir = os.path.join(entry["path"], "cross_delegate_result")
    if not os.path.isdir(queue_dir) or not os.path.isdir(result_dir):
        # Never create directories inside another product's checkout.
        return f"Не выполнено: {agent}-бридж установлен, но ещё ни разу не запускался."
    request_id = str(uuid.uuid4())
    request_path = os.path.join(queue_dir, request_id + ".json")
    result_path = os.path.join(result_dir, request_id + ".json")
    try:
        _atomic_json(request_path, {"chat_id": chat_id, "text": prompt},
                     mode=0o660 if delegate_dir else None)
    except OSError as exc:
        return f"Не выполнено: не удалось передать задачу бриджу: {exc}"

    accepted = None
    deadline = time.monotonic() + DELEGATE_ACCEPT_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with open(result_path, encoding="utf-8") as handle:
                accepted = json.load(handle)
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        try:
            os.unlink(result_path)
        except OSError:
            pass
        break
    if not isinstance(accepted, dict):
        try:
            os.unlink(request_path)
        except FileNotFoundError:
            return (
                f"{agent}-бридж забрал задачу, но не подтвердил её за "
                f"{DELEGATE_ACCEPT_TIMEOUT_S} с. Она могла начаться; не отправляй её повторно."
            )
        return (
            f"Не выполнено: {agent}-бридж не ответил за {DELEGATE_ACCEPT_TIMEOUT_S} с — "
            "похоже, его сервис не запущен. Задача НЕ начата."
        )
    text = accepted.get("text") if isinstance(accepted.get("text"), str) else ""
    if not accepted.get("ok"):
        return f"Не выполнено: {agent}-бридж отклонил задачу: {text or 'без объяснения'}"

    try:
        wait = float(args.get("wait_seconds", DELEGATE_DEFAULT_WAIT_S))
    except (TypeError, ValueError):
        wait = DELEGATE_DEFAULT_WAIT_S
    wait = max(0.0, min(wait, DELEGATE_MAX_WAIT_S))
    final = accepted.get("final")
    still_running = (
        f"Задача принята ({text}). Она ещё выполняется; итоговый ответ придёт "
        f"владельцу в чат {agent}-бота, сюда он уже не вернётся."
    )
    if wait <= 0 or not isinstance(final, dict) or not isinstance(final.get("path"), str):
        return still_running if wait > 0 else f"Задача принята: {text}"
    if delegate_dir:
        try:
            final_root = os.path.join(os.path.realpath(delegate_dir), "final")
            final_path = os.path.realpath(final["path"])
            inside_final = (os.path.realpath(final_root) == final_root
                            and os.path.commonpath((final_root, final_path)) == final_root
                            and final_path != final_root)
        except (OSError, ValueError):
            inside_final = False
        if not inside_final:
            return still_running
    after_ts = float(final.get("after_ts") or 0)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            if delegate_dir:
                fd = os.open(final["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                with os.fdopen(fd, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > DELEGATE_FINAL_MAX_BYTES:
                        data = None
                    else:
                        payload = handle.read(DELEGATE_FINAL_MAX_BYTES + 1)
                        data = json.loads(payload) if len(payload) <= DELEGATE_FINAL_MAX_BYTES else None
            else:
                with open(final["path"], encoding="utf-8") as handle:
                    data = json.load(handle)
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and float(data.get("ts") or 0) >= after_ts:
            if final.get("consume"):
                try:
                    os.unlink(final["path"])
                except OSError:
                    pass
            answer = data.get("text") if isinstance(data.get("text"), str) and data["text"].strip() else "(пустой ответ)"
            if data.get("ok") is False:
                return f"{agent}-агент завершил задачу с ошибкой:\n{answer}"
            return f"Ответ {agent}-агента (он же отправлен владельцу в чат бота):\n{answer}"
        time.sleep(DELEGATE_POLL_S)
    return still_running


def _start_delegation(request_id, owner_id, args, instance_id=None):
    """Run a delegation in the background and publish its outcome as the
    tool call's result (the MCP client polls for it like any other)."""
    def run():
        try:
            result = _delegate_to_bridge(owner_id, args)
        except Exception as exc:  # the caller must always get an answer
            result = f"Не выполнено: ошибка при передаче задачи: {exc}"
        _ack_tool_result(request_id, result, instance_id)

    threading.Thread(target=run, daemon=True).start()


# Distinct from a genuine "unsure" verdict: "unsure" means the model looked
# at the condition and text and couldn't confidently say yes/no -- a real
# answer that still escalates to a human via the confirm flow. This sentinel
# means the classify call itself never got a real answer at all (queue write
# failed, or claude_watcher.py/codex_ask_watcher.py never produced a result
# within the timeout -- e.g. the account's flat-subscription limit is hit).
# claude_ask.py/codex_ask.py's _classify_condition checks for this and
# retries via the OTHER engine's classify endpoint before ever collapsing to
# a real "unsure" -- see the 2026-08-30 engine-routing unification.
CLASSIFY_UNAVAILABLE = "__unavailable__"


def classify_semantic(text: str, condition: str, instance_id: str, timeout: float = 25.0) -> str:
    """Tier 1 trigger classifier (Phase 4): a cheap 3-way call ("yes"/"no"/
    "unsure") for conditions that don't reduce to a keyword/link/button
    check. Returns "unsure", not just "no", on genuine ambiguity -- that's
    load-bearing, not decorative: a keyword-prefiltered "verify" trigger
    (see claude_ask.py's _resolve_verified_action) auto-acts on a confident
    yes/no but escalates an "unsure" to a human via confirm buttons, per
    the owner directly (2026-08-09) -- "delete/ignore automatically only
    when actually confident, ask a human only for genuinely doubtful
    cases" was the whole point, not "keyword hit -> always ask".

    Deliberately NOT a direct external API call (tried OpenRouter first,
    even with an Anthropic model on it -- wrong call, per the owner
    directly: the entire point of this project running on `claude -p`
    subscription auth instead of metered API billing is to never pay per
    token anywhere in the pipeline, and OpenRouter bills per token
    regardless of which model you pick on it). Routed through the SAME
    queue/result files claude_watcher.py already polls for /ask, tagged
    mode="classify" -- that mode uses --model haiku (cheapest/fastest,
    still flat-subscription) and no session resume (stateless, matching
    search/translate). This function just blocks synchronously inside its
    own request thread (ThreadingHTTPServer, so it doesn't stall other
    endpoints) waiting for claude_watcher.py to pick it up and answer --
    from claude_ask.py's side, /classify still looks like one plain
    request/response call, same as before."""
    if not condition or not text:
        return "unsure"
    req_id = str(uuid.uuid4())
    prompt = (
        "Условие: " + condition + "\n\nСообщение: " + text[:2000]
    )
    try:
        _atomic_json(os.path.join(_queue_dir(instance_id, "ask_queue"), f"{req_id}.json"), {
                "question": prompt, "chat_id": "classify", "request_id": req_id,
                "instance_id": instance_id, "mode": "classify", "ts": time.time(), "done": False,
            })
    except Exception:
        return CLASSIFY_UNAVAILABLE

    result_path = os.path.join(_queue_dir(instance_id, "ask_result"), f"{req_id}.json")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(result_path):
            try:
                data = _read_queue_json(result_path)
            except Exception:
                data = None
            if data and data.get("done"):
                try:
                    os.remove(result_path)
                except FileNotFoundError:
                    pass
                answer = (data.get("answer") or "").strip().lower()
                # "нет" and "не уверен" both start with "не" -- order
                # matters here, "да"/"нет" are checked as whole-prefix
                # first, anything else (including a genuine "не уверен",
                # empty, or unparseable) falls through to "unsure" as the
                # safe default rather than silently guessing either way.
                if answer.startswith(("да", "yes")):
                    return "yes"
                if answer.startswith(("нет", "no")):
                    return "no"
                return "unsure"
        time.sleep(0.3)
    return CLASSIFY_UNAVAILABLE


def classify_semantic_codex(text: str, condition: str, instance_id: str, timeout: float = 25.0) -> str:
    """Codex-side sibling of classify_semantic above -- same Tier 1 trigger
    classifier contract (3-way yes/no/unsure), same reasoning for why it's
    routed through the flat-subscription queue instead of a metered API
    (Codex CLI is ChatGPT-subscription auth too, not per-token billing).
    There's no Haiku equivalent on the Codex side, so this uses whatever
    codex_ask_watcher.py's CODEX_CLASSIFY_MODEL is configured to (gpt-5.4
    as of 2026-08-29) -- routed through XASK_QUEUE_DIR/XASK_RESULT_DIR
    (codex_ask_watcher.py's own queue, not claude_watcher.py's) tagged
    mode="classify", which codex_ask_watcher.py handles with a bare
    classify prompt, no persona, no session resume. Kept as a fully
    separate function rather than parameterizing classify_semantic --
    matches this file's existing convention of duplicating client-specific
    logic rather than sharing it."""
    if not condition or not text:
        return "unsure"
    req_id = str(uuid.uuid4())
    prompt = (
        "Условие: " + condition + "\n\nСообщение: " + text[:2000]
    )
    try:
        _atomic_json(os.path.join(_queue_dir(instance_id, "xask_queue"), f"{req_id}.json"), {
                "question": prompt, "chat_id": "classify", "instance_id": instance_id,
                "request_id": req_id, "mode": "classify", "ts": time.time(), "done": False,
            })
    except Exception:
        return CLASSIFY_UNAVAILABLE

    result_path = os.path.join(_queue_dir(instance_id, "xask_result"), f"{req_id}.json")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(result_path):
            try:
                data = _read_queue_json(result_path)
            except Exception:
                data = None
            if data and data.get("done"):
                try:
                    os.remove(result_path)
                except FileNotFoundError:
                    pass
                answer = (data.get("answer") or "").strip().lower()
                if answer.startswith(("да", "yes")):
                    return "yes"
                if answer.startswith(("нет", "no")):
                    return "no"
                return "unsure"
        time.sleep(0.3)
    return CLASSIFY_UNAVAILABLE


def _multipart_file_part(content_type, raw):
    """Return one multipart part's headers and exact payload bytes.

    A multipart delimiter is a complete line, not every occurrence of a
    boundary-looking byte sequence.  In particular, a CRLFCRLF in a file is
    data, and the closing CRLF after a file is optional after ``--boundary--``.
    """
    match = re.search(r"(?:^|;)\s*boundary=(?:\"([^\"]+)\"|([^;\s]+))", content_type, re.I)
    boundary = (match.group(1) or match.group(2)).encode("ascii") if match else b""
    if not boundary or b"\r" in boundary or b"\n" in boundary:
        raise ValueError("Некорректный multipart boundary")
    delimiter = b"--" + boundary
    prefix = delimiter + b"\r\n"
    if not raw.startswith(prefix):
        raise ValueError("Некорректное multipart тело")
    header_start = len(prefix)
    header_end = raw.find(b"\r\n\r\n", header_start)
    if header_end < 0:
        raise ValueError("В multipart нет заголовков файла")
    cursor = header_end + 4
    marker = b"\r\n" + delimiter
    while True:
        end = raw.find(marker, cursor)
        if end < 0:
            raise ValueError("В multipart нет завершающего boundary")
        suffix = raw[end + len(marker):]
        if suffix.startswith(b"--") or suffix.startswith(b"\r\n"):
            return raw[header_start:header_end], raw[cursor:end]
        # A boundary-like sequence inside a file is data unless it ends a
        # delimiter line.  Continue after its leading CRLF without copying.
        cursor = end + 2


class Queue(BaseHTTPRequestHandler):
    def do_POST(self):
        instance_id = self._authenticate()
        if instance_id is None:
            return
        if self.path.startswith("/upload_stream?"):
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
            names = params.get("filename", [])
            raw_fname = names[0] if len(names) == 1 else ""
            normalized_fname = raw_fname.replace("\\", "/")
            fname = os.path.basename(normalized_fname)
            if (not fname or fname in (".", "..") or "\x00" in fname
                    or ".." in normalized_fname.split("/")):
                self._json({"status": "error", "message": "Некорректное имя файла"})
                return
            fname = fname[:180]
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
                self._json({"status": "error", "message": "Ожидался application/octet-stream"})
                return
            try:
                raw_length = self.headers["Content-Length"]
                content_length = int(raw_length)
            except (KeyError, TypeError, ValueError):
                self._json({"status": "error", "message": "Некорректный Content-Length"})
                return
            if content_length < 0 or content_length > STREAM_UPLOAD_MAX_BYTES:
                self._json({"status": "error", "message": "Файл слишком большой"})
                return
            outbox = _uploads_path(instance_id)
            name = f"{uuid.uuid4().hex}_{fname}"
            save_path = os.path.join(outbox, name)
            try:
                dir_fd = _upload_dir_fd(instance_id, create=True)
            except (OSError, ValueError):
                self._json({"status": "error", "message": "Каталог загрузок недоступен"})
                return
            created = False
            registered = False
            try:
                # The lock covers only the quota check and the file creation, so a long
                # upload does not block other uploads or the sweeper of this instance.
                with _upload_lock(instance_id):
                    if _upload_bytes_used(dir_fd) + content_length > UPLOAD_QUOTA_BYTES:
                        removed = _sweep_instance_uploads(instance_id, time.time(), UPLOAD_SWEEP_LIMIT)
                        if removed:
                            print(f"cmd_queue: upload sweep removed {removed} files", file=sys.stderr, flush=True)
                        if _upload_bytes_used(dir_fd) + content_length > UPLOAD_QUOTA_BYTES:
                            self._json({"status": "error", "message": "Превышена квота загрузок"})
                            return
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o660 if RELAY_ROOT else 0o666, dir_fd=dir_fd)
                    created = True
                connection = getattr(self, "connection", None)
                if connection is not None:
                    connection.settimeout(120)  # per read: a stalled client must not hold the thread forever
                with os.fdopen(fd, "wb") as output:
                    if RELAY_ROOT:
                        os.fchmod(output.fileno(), 0o660)
                    remaining = content_length
                    while remaining:
                        chunk = self.rfile.read(min(UPLOAD_CHUNK_BYTES, remaining))
                        if not chunk:
                            raise EOFError("incomplete upload")
                        output.write(chunk)
                        remaining -= len(chunk)
                registered = _register_artifact(instance_id, save_path)
                if not registered:
                    raise OSError("artifact registration failed")
            except (OSError, EOFError):
                self._json({"status": "error", "message": "Загрузка прервана"})
                return
            finally:
                if created and not registered:
                    try:
                        os.unlink(name, dir_fd=dir_fd)
                    except FileNotFoundError:
                        pass
                os.close(dir_fd)
            self._json({"status": "ok", "path": save_path, "filename": fname})
            return
        if self.path == "/upload":
            content_type = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in content_type.lower():
                self._error(400, "Ожидался multipart/form-data")
                return
            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                self._json({"status": "error", "message": "Некорректный Content-Length"})
                return
            if content_length < 0 or content_length > MAX_UPLOAD_BYTES:
                self._json({"status": "error", "message": "Файл слишком большой"})
                return
            body_raw = self.rfile.read(content_length)
            try:
                headers_raw, file_data = _multipart_file_part(content_type, body_raw)
            except ValueError as exc:
                self._error(400, str(exc))
                return
            fname_match = re.search(rb'(?:^|;)\s*filename="([^"]*)"', headers_raw, re.I)
            raw_fname = fname_match.group(1).decode("utf-8", "replace") if fname_match else "uploaded_file"
            normalized_fname = raw_fname.replace("\\", "/")
            fname = os.path.basename(normalized_fname)
            if (
                not fname or fname in (".", "..") or "\x00" in fname
                or ".." in normalized_fname.split("/")
            ):
                self._json({"status": "error", "message": "Некорректное имя файла"})
                return
            fname = fname[:180]
            outbox = _uploads_path(instance_id)
            if RELAY_ROOT:
                leaf = _queue_dir(instance_id, "uploads")
                name = f"{uuid.uuid4().hex}_{fname}"
                save_path = os.path.join(outbox, name)
                fd = os.open(os.path.join(leaf, name),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o660)
                with os.fdopen(fd, "wb") as f:
                    os.fchmod(f.fileno(), 0o660)
                    f.write(file_data)
            else:
                os.makedirs(outbox, mode=0o700, exist_ok=True)
                save_path = os.path.join(outbox, f"{uuid.uuid4().hex}_{fname}")
                with open(save_path, "wb") as f:
                    f.write(file_data)
            _register_artifact(instance_id, save_path)
            self._json({"status": "ok", "path": save_path, "filename": fname})
            return

        body = self._body()

        if self.path in ("/ask", "/xask"):
            if not self._body_instance_is_current(body, instance_id):
                return
            req_id = body.get("request_id", "")
            if not _safe_request_id(req_id):
                self._json({"status": "error", "message": "Некорректный request_id"})
                return
            request_kind = "xask" if self.path == "/xask" else "ask"
            existing = _request_record(request_kind, req_id)
            if existing and not hmac.compare_digest(str(existing.get("instance_id", "")), instance_id):
                self._error(403, "request_id уже принадлежит другому instance")
                return
            ask_data = {
                "question": body.get("question", ""),
                "ts": time.time(),
                "done": False,
            }
            for k in (
                "chat_id", "request_id", "message_id", "topic_id", "mode", "requester_id",
            ):
                if k in body:
                    ask_data[k] = body[k]
            chat_context = body.get("chat_context")
            if isinstance(chat_context, str):
                max_context_len = 200000
                if len(chat_context) > max_context_len:
                    truncated_marker = "[контекст обрезан]\n"
                    chat_context = truncated_marker + chat_context[-(max_context_len - len(truncated_marker)):]
                ask_data["chat_context"] = chat_context
            session_chat_id = body.get("session_chat_id")
            if isinstance(session_chat_id, str) and re.fullmatch(r"-?\d+", session_chat_id):
                ask_data["session_chat_id"] = session_chat_id
            if body.get("language") in PERSONA_LANGUAGES:
                ask_data["language"] = body["language"]
            ask_data["instance_id"] = instance_id
            if existing:
                self._json({"status": "accepted", "request_id": req_id})
                return
            _record_request(request_kind, req_id, instance_id, body.get("requester_id"))
            ask_data["owner_authorized"] = _request_record(
                request_kind, req_id
            )["owner_authorized"]
            queue_dir = _queue_dir(instance_id, "xask_queue" if self.path == "/xask" else "ask_queue")
            _atomic_json(os.path.join(queue_dir, f"{req_id}.json"), ask_data)
            self._json({"status": "queued"})

        elif self.path in ("/cancel", "/xcancel"):
            # .stop / .xstop: only the instance that enqueued a request may
            # stop it.
            if not self._body_instance_is_current(body, instance_id):
                return
            req_id = body.get("request_id", "")
            kind = "xask" if self.path == "/xcancel" else "ask"
            if not self._owns_request(kind, req_id, instance_id):
                return
            self._json({"status": "ok", "state": _cancel_request(kind, req_id, instance_id)})

        elif self.path == "/tool_call":
            if not self._body_instance_is_current(body, instance_id):
                return
            req_id = body.get("request_id", "")
            if not _safe_request_id(req_id):
                self._json({"status": "error", "message": "Некорректный request_id"})
                return
            direct = self.bridge_token
            if direct:
                # No chat request stands behind a bridge's call: it is the
                # instance's owner acting from their own bridge chat. Who
                # that is comes from the owners map, never from the caller.
                parent = {
                    "requester_id": str(RELAY_OWNER_IDS.get(instance_id, "")),
                    "owner_authorized": True,
                }
            else:
                parent_request_id = body.get("parent_request_id", "")
                parent = next(
                    (
                        record for record in (
                            _request_record("ask", parent_request_id),
                            _request_record("xask", parent_request_id),
                        )
                        if record and hmac.compare_digest(str(record.get("instance_id", "")), instance_id)
                    ),
                    None,
                )
            if not parent or not parent.get("requester_id"):
                self._error(403, "Запрос инструмента не принадлежит instance")
                return
            call_data = {
                "instance_id": instance_id,
                # A direct call has no "current chat" to default to.
                "direct": direct,
                "chat_id": "" if direct else body.get("chat_id", ""),
                "tool": body.get("tool", ""),
                "args": body.get("args", {}),
                "requester_id": parent.get("requester_id", ""),
                "owner_authorized": bool(parent.get("owner_authorized")),
                "ts": time.time(),
                "expires_at": min(
                    float(body.get("expires_at", time.time() + TOOL_TIMEOUT_S)),
                    time.time() + TOOL_TIMEOUT_S,
                ),
            }
            existing = _request_record("tool", req_id)
            if existing:
                self._json({"status": "accepted", "request_id": req_id})
                return
            _record_request("tool", req_id, instance_id, parent.get("requester_id"))
            refusal = _trigger_send_file_refusal(instance_id, call_data)
            if refusal:
                _ack_tool_result(req_id, refusal, instance_id)
                self._json({"status": "queued"})
                return
            if call_data["tool"] == "delegate_to_bridge":
                # Served by the relay itself; it never reaches the userbot.
                refusal = _delegation_refusal(call_data)
                if refusal:
                    _ack_tool_result(req_id, refusal, instance_id)
                else:
                    _start_delegation(
                        req_id, RELAY_OWNER_IDS.get(instance_id, ""),
                        call_data["args"] if isinstance(call_data["args"], dict) else {}, instance_id,
                    )
                self._json({"status": "queued"})
                return
            _atomic_json(os.path.join(_queue_dir(instance_id, "tool_queue"), f"{req_id}.json"), call_data)
            self._json({"status": "queued"})

        elif self.path == "/tool_call_result":
            req_id = body.get("request_id", "")
            if not _safe_request_id(req_id):
                self._json({"status": "error", "message": "Некорректный request_id"})
                return
            if not self._owns_request("tool", req_id, instance_id):
                return
            _ack_tool_result(req_id, body.get("result", ""), instance_id)
            self._json({"status": "ok"})

        elif self.path == "/classify":
            if not self._body_instance_is_current(body, instance_id):
                return
            result = classify_semantic(body.get("text", ""), body.get("condition", ""), instance_id)
            self._json({"result": result})

        elif self.path == "/xclassify":
            if not self._body_instance_is_current(body, instance_id):
                return
            result = classify_semantic_codex(body.get("text", ""), body.get("condition", ""), instance_id)
            self._json({"result": result})

        elif self.path == "/xreset":
            chat_id = body.get("chat_id", "")
            if not self._body_instance_is_current(body, instance_id):
                return
            if not chat_id:
                self._json({"status": "error", "message": "Некорректные chat_id или instance_id"})
                return
            reset_id = f"reset_{uuid.uuid4().hex}"
            _atomic_json(os.path.join(_queue_dir(instance_id, "xask_reset"), reset_id + ".json"), {"chat_id": str(chat_id), "instance_id": instance_id})
            self._json({"status": "ok", "message": f"Codex-сессия чата {chat_id} будет сброшена", "code": "relay_xsession_reset", "values": {"chat": str(chat_id)}})

        elif self.path in ("/persona", "/xpersona"):
            # Write (or reset) an instance's editable persona file. The watcher
            # re-reads it on mtime change, so the change lands on the next
            # .ask/.xask with no restart. Owner-only in practice: the only
            # caller is the userbot's own owner-scoped .persona/.xpersona
            # command.
            if not self._body_instance_is_current(body, instance_id):
                return
            # Replies carry a `code` the module shows in its own language;
            # `message` stays for older modules.
            persona_dir = _persona_dir_for(self.path, instance_id)
            if persona_dir is None:
                self._error(404, "Этот продукт не установлен на сервере")
                return
            if not RELAY_ROOT:
                os.makedirs(persona_dir, exist_ok=True)
            target = _persona_path(persona_dir, instance_id)
            if body.get("reset"):
                _persona_forget(persona_dir, instance_id)
                try:
                    os.remove(target)
                    self._json({"status": "ok", "code": "persona_reset", "message": "Персона сброшена к шаблону"})
                except FileNotFoundError:
                    self._json({"status": "ok", "code": "persona_already_default", "message": "Персона уже дефолтная"})
                return
            text = body.get("persona")
            if not isinstance(text, str) or not text.strip():
                self._json({"status": "error", "code": "persona_empty", "message": "Пустая персона"})
                return
            if _persona_has_control_chars(text):
                self._json({"status": "error", "code": "persona_control_chars", "message": "Недопустимые управляющие символы в персоне"})
                return
            payload = text.strip() + "\n"
            try:
                payload_bytes = len(payload.encode("utf-8"))
            except UnicodeEncodeError:
                self._json({"status": "error", "code": "persona_bad_unicode", "message": "Персона содержит недопустимые символы Unicode"})
                return
            if payload_bytes > _PERSONA_MAX_BYTES:
                self._json({"status": "error", "code": "persona_too_big_relay", "message": "Персона слишком большая"})
                return
            _persona_write_private(target, payload)
            # What the owner writes is the original later translations start
            # from, in the language the module is using now. A module too old
            # to say leaves the language unknown: the next language sync
            # adopts the text as it is.
            language = body.get("language")
            if language in PERSONA_LANGUAGES:
                _persona_remember(persona_dir, instance_id, language, source_text=payload)
            else:
                _persona_forget(persona_dir, instance_id)
            self._json({"status": "ok", "code": "persona_updated_relay", "message": "Персона обновлена, применится со следующего запроса"})

        elif self.path in ("/persona_language", "/xpersona_language"):
            # The module's language changed: bring the persona along.
            if not self._body_instance_is_current(body, instance_id):
                return
            markers = body.get("markers") if isinstance(body.get("markers"), dict) else {}
            self._json(_persona_set_language(
                self.path, instance_id, str(body.get("language") or ""), markers,
            ))

        elif self.path == "/reset":
            chat_id = body.get("chat_id", "")
            if chat_id:
                # claude_watcher.py now uses real Claude Code sessions
                # (--resume) per chat_id, tracked in this file -- clearing
                # the entry here is what makes the next .ask start a
                # genuinely fresh session instead of resuming the old one.
                #
                # One sessions file per userbot instance (mirrors
                # claude_watcher.py's _sessions_file -- kept duplicated here
                # rather than imported, these run as two separate processes):
                # a Telegram chat_id is the PEER's id, not scoped to which
                # account is asking, so two different userbots messaging the
                # same mutual contact would otherwise share -- and a /reset
                # from one would wipe -- the other's session with that
                # contact. Missing/default instance_id keeps the original
                # filename so the existing deployed client needs no change.
                if not self._body_instance_is_current(body, instance_id):
                    return
                sessions_file = _sessions_enc_file(instance_id)
                cleared = False
                if os.path.exists(sessions_file):
                    try:
                        key = _get_session_key(instance_id)
                        if RELAY_ROOT:
                            token = base64.urlsafe_b64encode(_read_instance_file(sessions_file))
                        else:
                            with open(sessions_file, "rb") as f:
                                token = base64.urlsafe_b64encode(f.read())
                        sessions = json.loads(Fernet(key).decrypt(token))
                    except Exception:
                        sessions = {}
                    if sessions.pop(str(chat_id), None) is not None:
                        raw = base64.urlsafe_b64decode(Fernet(key).encrypt(json.dumps(sessions).encode()))
                        if RELAY_ROOT:
                            fd, temporary = tempfile.mkstemp(dir=os.path.dirname(sessions_file))
                            try:
                                os.fchmod(fd, 0o660)
                                with os.fdopen(fd, "wb") as f:
                                    f.write(raw)
                                os.replace(temporary, sessions_file)
                            finally:
                                if os.path.exists(temporary):
                                    os.unlink(temporary)
                        else:
                            with open(sessions_file, "wb") as f:
                                f.write(raw)
                            os.chmod(sessions_file, 0o600)
                        cleared = True
                msg = f"Сессия чата {chat_id} сброшена" if cleared else "Сессия уже пуста"
                self._json({
                    "status": "ok", "message": msg,
                    "code": "relay_session_reset" if cleared else "relay_session_empty",
                    "values": {"chat": str(chat_id)},
                })
            else:
                self._json({"status": "error", "message": "Нет chat_id"})

        elif self.path == "/artifact":
            if not self._body_instance_is_current(body, instance_id):
                return
            if not _register_artifact(instance_id, str(body.get("path") or "")):
                self._error(404, "Артефакт не найден")
                return
            self._json({"status": "ok"})

        else:
            self._error(404, "Неизвестный endpoint")

    def do_GET(self):
        instance_id = self._authenticate()
        if instance_id is None:
            return
        if self.path.startswith("/download"):
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            filepath = params.get("path", [None])[0]
            resolved = (filepath if RELAY_ROOT and filepath and _upload_artifact_path(instance_id, filepath)
                        else os.path.realpath(filepath) if filepath else None)
            if not resolved or not _artifact_registered(instance_id, resolved):
                # A manifest belonging to another instance gets a distinct
                # forbidden response; an unregistered path never discloses
                # whether any file exists at that location.
                other_owner = any(
                    _artifact_registered(candidate, resolved)
                    for candidate in set(RELAY_TOKENS.values()) if candidate != instance_id
                )
                self._error(403 if other_owner else 404, "Артефакт недоступен")
                return
            if os.path.isfile(resolved):
                filepath = resolved
                if RELAY_ROOT and _upload_artifact_path(instance_id, filepath):
                    with os.fdopen(_open_upload(instance_id, filepath), "rb") as f:
                        data = f.read()
                else:
                    with open(filepath, "rb") as f:
                        data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                fname = os.path.basename(filepath)
                # BaseHTTPRequestHandler.send_header encodes header VALUES
                # as latin-1 -- any non-latin1 filename (Cyrillic, emoji,
                # etc, which Jarvis routinely generates) raises
                # UnicodeEncodeError mid-response, which breaks the HTTP
                # response the Tailscale funnel is proxying and surfaces to
                # the caller as a bare 502 with no useful error anywhere
                # (caught live 2026-08-13, jarvis-ask's send_file tool).
                # RFC 5987: plain ASCII fallback filename= plus the real
                # name percent-encoded in filename*=UTF-8''... -- nothing
                # downstream here actually reads this header at all
                # (_send_file_action gets its filename from the request
                # path client-side, not this response), so correctness of
                # the fallback name doesn't matter, only that it's ASCII.
                try:
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                except UnicodeEncodeError:
                    self.send_header(
                        "Content-Disposition",
                        f"attachment; filename=\"file\"; filename*=UTF-8''{urllib.parse.quote(fname)}",
                    )
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._error(404, "Артефакт не найден")
            return

        if self.path == "/whoami":
            # Connectivity probe for a client's "is my setup right?" check:
            # reaching this line already proves the token is valid.
            self._json({
                "status": "ok", "instance_id": instance_id,
                "owner_registered": bool(str(RELAY_OWNER_IDS.get(instance_id, "")).strip()),
                "role": "bridge" if self.bridge_token else "userbot",
            })

        elif self.path.startswith(("/persona_language", "/xpersona_language")):
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if not self._query_instance_is_current(params, instance_id):
                return
            self._json(_persona_language_job(parsed.path, instance_id, params.get("job", [""])[0]))

        elif self.path.startswith("/persona") or self.path.startswith("/xpersona"):
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            if not self._query_instance_is_current(params, instance_id):
                return
            persona_dir = _persona_dir_for(self.path, instance_id)
            if persona_dir is None:
                self._error(404, "Этот продукт не установлен на сервере")
                return
            text, source = _persona_read(
                persona_dir, instance_id, _persona_owner_for(self.path), params.get("language", [""])[0],
                _persona_template_dir_for(self.path, persona_dir),
            )
            self._json({"status": "ok", "persona": text, "source": source})

        elif self.path.startswith("/ask") or self.path.startswith("/xask"):
            # Always return the file's actual contents, not just when
            # done -- lets a "progress" field (live thought/tool-call
            # updates from claude_watcher.py) flow through to the poller
            # on the other host. The done:true contract is unchanged.
            # Keyed by request_id now (query param) -- concurrent .ask
            # calls each poll their own result file, not a shared one.
            qs = urllib.parse.urlparse(self.path).query
            req_id = urllib.parse.parse_qs(qs).get("request_id", [""])[0]
            result_dir = _queue_dir(instance_id, "xask_result" if self.path.startswith("/xask") else "ask_result")
            kind = "xask" if self.path.startswith("/xask") else "ask"
            if not self._owns_request(kind, req_id, instance_id):
                return
            result_path = os.path.join(result_dir, f"{req_id}.json") if _safe_request_id(req_id) else None
            if result_path and os.path.exists(result_path):
                try:
                    data = _read_queue_json(result_path)
                    self._json(data)
                    return
                except Exception:
                    pass
            self._json({"done": False, "answer": None})

        elif self.path.startswith("/tool_call_pending"):
            # Polled by the REMOTE userbot host (claude_ask.py's
            # tool_call_watcher loop, through the funnel) -- pops and
            # returns the oldest pending call for this instance_id, or
            # {"tool": None} if the queue's empty for it.
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            if not self._query_instance_is_current(params, instance_id):
                return
            data = _pop_pending_tool_call(instance_id)
            self._json(data or {"tool": None})

        elif self.path.startswith("/tool_call"):
            # Polled LOCALLY by mcp_group_tools.py (same host as this
            # process, no funnel involved) for the result the remote host
            # posts back via POST /tool_call_result.
            qs = urllib.parse.urlparse(self.path).query
            req_id = urllib.parse.parse_qs(qs).get("request_id", [""])[0]
            if not self._owns_request("tool", req_id, instance_id):
                return
            result_path = os.path.join(_queue_dir(instance_id, "tool_result"), f"{req_id}.json") if _safe_request_id(req_id) else None
            if result_path and os.path.exists(result_path):
                try:
                    data = _read_queue_json(result_path)
                    self._json(data)
                    return
                except Exception:
                    pass
            self._json({"done": False, "result": None})

        else:
            self._error(404, "Неизвестный endpoint")

    _MAX_JSON_BODY = 1 * 1024 * 1024  # every JSON endpoint here takes small bodies

    def _body(self):
        # Bound and validate before parsing: an unbounded Content-Length would
        # let a client tie up a thread / memory, and a malformed or non-object
        # body used to raise straight out of the handler. Callers already treat
        # a missing field as an error, so {} is a safe "bad body" return.
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return {}
        if length <= 0 or length > self._MAX_JSON_BODY:
            return {}
        try:
            parsed = json.loads(self.rfile.read(length))
        except (ValueError, OSError, RecursionError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _authenticate(self):
        _reload_relay_config_if_changed()
        value = self.headers.get("Authorization", "")
        if not value.startswith("Bearer ") or not value[7:]:
            self._error(401, "Требуется Authorization: Bearer <token>")
            return None
        digest = hashlib.sha256(value[7:].encode("utf-8")).hexdigest()
        matched = None
        self.bridge_token = False
        # Do not use a direct dictionary lookup for a credential comparison.
        # All configured digests have the same fixed length, so every compare
        # is constant-time with respect to the token value.
        for stored_digest, candidate_instance in RELAY_TOKENS.items():
            if hmac.compare_digest(digest, stored_digest):
                matched = candidate_instance
        for stored_digest, candidate_instance in RELAY_BRIDGE_TOKENS.items():
            if hmac.compare_digest(digest, stored_digest):
                matched = candidate_instance
                self.bridge_token = True
        if matched is None:
            self._error(401, "Недействительный relay token")
            return None
        if self.bridge_token and not self._bridge_may_use(self.command, self.path):
            self._error(403, "Этот токен выдан бриджу: доступны только вызовы Telegram-действий")
            return None
        return matched

    @staticmethod
    def _bridge_may_use(method, path):
        """The whole surface a bridge token can reach."""
        if method == "POST":
            return path in ("/tool_call", "/artifact")
        return path == "/whoami" or path.startswith("/tool_call?")

    def _body_instance_is_current(self, body, instance_id):
        if "instance_id" in body and not hmac.compare_digest(str(body["instance_id"]), instance_id):
            self._error(403, "instance_id не соответствует relay token")
            return False
        return True

    def _query_instance_is_current(self, params, instance_id):
        values = params.get("instance_id")
        if values and not hmac.compare_digest(str(values[0]), instance_id):
            self._error(403, "instance_id не соответствует relay token")
            return False
        return True

    def _owns_request(self, kind, request_id, instance_id):
        if not _safe_request_id(request_id):
            self._error(404, "Запрос не найден")
            return False
        record = _request_record(kind, request_id)
        if record is None:
            self._error(404, "Запрос не найден")
            return False
        if not hmac.compare_digest(str(record.get("instance_id", "")), instance_id):
            self._error(403, "Запрос принадлежит другому instance")
            return False
        return True

    def _error(self, status, message):
        self._json({"status": "error", "message": message}, status=status)

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def log_message(self, fmt, *args):
        pass


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True


def _read_mapping_for_edit(path, label):
    try:
        with open(path, encoding="utf-8") as handle:
            entries = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{label}: не удалось прочитать {path}: {exc}") from exc
    if not isinstance(entries, dict):
        raise RuntimeError(f"{label}: файл {path} должен быть JSON-объектом")
    return entries


def _write_private_mapping(path, entries):
    """Atomically replace a token/owner map, readable only by the relay user.

    The relay runs unprivileged, so a map written by root would lock it out;
    when invoked as root, hand the file to whoever owns its directory.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # An existing map keeps its group and group-read bit: the relay may run as
    # a separate service account that can read but not write these files.
    mode, group = 0o600, None
    try:
        existing = os.stat(path)
        mode, group = stat.S_IMODE(existing.st_mode) & 0o640, existing.st_gid
    except FileNotFoundError:
        pass
    _atomic_json(path, entries)
    os.chmod(path, mode | 0o600)
    if os.geteuid() == 0:
        owner = os.stat(directory)
        os.chown(path, owner.st_uid, owner.st_gid)
    elif group is not None:
        try:
            os.chown(path, -1, group)
        except PermissionError:
            pass


def _add_token(instance_id):
    if not _safe_instance_id(instance_id):
        raise RuntimeError("Некорректный instance_id")
    path = _relay_tokens_file()
    entries = _read_mapping_for_edit(path, "JARVIS_RELAY_TOKENS_FILE")
    token = secrets.token_urlsafe(32)
    entries[hashlib.sha256(token.encode("utf-8")).hexdigest()] = instance_id
    _write_private_mapping(path, entries)
    return token


def _merge_worker_token(env_file, instance_id, token):
    """Record a worker's own token in its systemd EnvironmentFile.

    The file carries JARVIS_RELAY_TOKENS_JSON, an instance_id -> token map, so
    one worker can serve several instances; other lines are left untouched.
    """
    env_file = os.path.abspath(os.path.expanduser(env_file))
    key = "JARVIS_RELAY_TOKENS_JSON="
    lines, tokens = [], {}
    try:
        with open(env_file, encoding="utf-8") as handle:
            for line in handle.read().splitlines():
                if line.startswith(key):
                    try:
                        loaded = json.loads(line[len(key):])
                    except ValueError:
                        loaded = {}
                    if isinstance(loaded, dict):
                        tokens.update(loaded)
                elif line.startswith("JARVIS_RELAY_TOKEN="):
                    continue  # superseded by the map, which wins per instance
                else:
                    lines.append(line)
    except FileNotFoundError:
        pass
    tokens[instance_id] = token
    lines.append(key + json.dumps(tokens))
    directory = os.path.dirname(env_file)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, env_file)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    if os.geteuid() == 0:
        owner = os.stat(directory)
        os.chown(env_file, owner.st_uid, owner.st_gid)


def _add_bridge_token(instance_id):
    """Mint a bridge token for an instance that has a registered owner."""
    if not _safe_instance_id(instance_id):
        raise RuntimeError("Некорректный instance_id")
    owners = _read_mapping_for_edit(_relay_owners_file(), "JARVIS_RELAY_OWNERS_FILE")
    if not str(owners.get(instance_id, "")).strip():
        raise RuntimeError(f"У instance {instance_id!r} нет зарегистрированного владельца")
    path = _relay_bridge_tokens_file()
    entries = _read_mapping_for_edit(path, "JARVIS_RELAY_BRIDGE_TOKENS_FILE")
    token = secrets.token_urlsafe(32)
    entries[hashlib.sha256(token.encode("utf-8")).hexdigest()] = instance_id
    _write_private_mapping(path, entries)
    return token


def _instances_owned_by(owner_id):
    """Instance ids whose registered owner is this Telegram id, sorted."""
    owners = _read_mapping_for_edit(_relay_owners_file(), "JARVIS_RELAY_OWNERS_FILE")
    return sorted(
        instance_id for instance_id, owner in owners.items()
        if str(owner).strip() == str(owner_id).strip() and _safe_instance_id(instance_id)
    )


def _set_owner(instance_id, owner_id):
    if not _safe_instance_id(instance_id):
        raise RuntimeError("Некорректный instance_id")
    if not re.fullmatch(r"[0-9]{1,20}", str(owner_id)):
        raise RuntimeError("Telegram ID владельца должен быть числом")
    path = _relay_owners_file()
    entries = _read_mapping_for_edit(path, "JARVIS_RELAY_OWNERS_FILE")
    entries[instance_id] = int(owner_id)
    _write_private_mapping(path, entries)


def _revoke_tokens(instance_id):
    """Drop every token of one instance; returns how many were removed."""
    if not _safe_instance_id(instance_id):
        raise RuntimeError("Некорректный instance_id")
    path = _relay_tokens_file()
    entries = _read_mapping_for_edit(path, "JARVIS_RELAY_TOKENS_FILE")
    kept = {digest: value for digest, value in entries.items() if value != instance_id}
    removed = len(entries) - len(kept)
    if removed:
        _write_private_mapping(path, kept)
    bridge_path = _relay_bridge_tokens_file()
    bridge_entries = _read_mapping_for_edit(bridge_path, "JARVIS_RELAY_BRIDGE_TOKENS_FILE")
    bridge_kept = {digest: value for digest, value in bridge_entries.items() if value != instance_id}
    if len(bridge_kept) != len(bridge_entries):
        removed += len(bridge_entries) - len(bridge_kept)
        _write_private_mapping(bridge_path, bridge_kept)
    return removed


def _list_instances():
    """Human-readable summary; never prints a token or a full digest."""
    tokens = _read_mapping_for_edit(_relay_tokens_file(), "JARVIS_RELAY_TOKENS_FILE")
    owners = _read_mapping_for_edit(_relay_owners_file(), "JARVIS_RELAY_OWNERS_FILE")
    bridge = _read_mapping_for_edit(_relay_bridge_tokens_file(), "JARVIS_RELAY_BRIDGE_TOKENS_FILE")
    lines = []
    for instance_id in sorted(set(tokens.values()) | set(owners)):
        count = sum(1 for value in tokens.values() if value == instance_id)
        bridge_count = sum(1 for value in bridge.values() if value == instance_id)
        lines.append(
            f"{instance_id}\towner={owners.get(instance_id, '-')}\ttokens={count}"
            + (f"\tbridge_tokens={bridge_count}" if bridge_count else "")
        )
    return "\n".join(lines) or "(no instances)"


_USAGE = (
    "Использование: cmd_queue.py [--check-config | --list | "
    "--add-token <instance_id> [--worker-env <file>] | "
    "--set-owner <instance_id> <telegram_id> | --revoke-tokens <instance_id> | "
    "--add-bridge-token <instance_id> | --owned-by <telegram_id>]"
)


def _bind_addresses():
    raw = os.environ.get("JARVIS_RELAY_BIND") or os.environ.get("JARVIS_QUEUE_BIND") or "127.0.0.1"
    addresses = [value.strip() for value in raw.split(",") if value.strip()]
    if not addresses:
        raise RuntimeError("JARVIS_RELAY_BIND не содержит адресов")
    return addresses


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else ""
    if command == "--add-token" and (
        len(argv) == 2 or (len(argv) == 4 and argv[2] == "--worker-env")
    ):
        token = _add_token(argv[1])
        if len(argv) == 4:
            _merge_worker_token(argv[3], argv[1], token)
        print(token)  # printed once; the relay itself persists only its hash
        return 0
    if command == "--add-bridge-token" and len(argv) == 2:
        print(_add_bridge_token(argv[1]))
        return 0
    if command == "--owned-by" and len(argv) == 2:
        for instance_id in _instances_owned_by(argv[1]):
            print(instance_id)
        return 0
    if command == "--set-owner" and len(argv) == 3:
        _set_owner(argv[1], argv[2])
        return 0
    if command == "--revoke-tokens" and len(argv) == 2:
        print(_revoke_tokens(argv[1]))
        return 0
    if command == "--list" and len(argv) == 1:
        print(_list_instances())
        return 0
    if argv not in ([], ["--check-config"]):
        raise RuntimeError(_USAGE)
    _load_relay_config()
    if argv == ["--check-config"]:
        print("relay configuration OK")
        return 0
    servers = [
        ThreadingHTTPServer((address, int(os.environ.get("JARVIS_QUEUE_PORT", "9092"))), Queue)
        for address in _bind_addresses()
    ]
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers[1:]]
    for thread in threads:
        thread.start()
    threading.Thread(target=_upload_sweep_loop, daemon=True).start()
    try:
        servers[0].serve_forever()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"cmd_queue: {exc}", file=sys.stderr)
        raise SystemExit(1)
