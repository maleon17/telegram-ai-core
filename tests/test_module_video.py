"""Video and document uploads without Telegram, a relay, or real ffmpeg."""
import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
import urllib.error
from unittest.mock import AsyncMock

import pytest

from test_module_claude_triggers import claude_ask, make_module as make_claude
from test_module_codex_triggers import codex_ask, make_module as make_codex


def test_workdir_selects_data_when_tmp_is_full(monkeypatch, tmp_path, caplog):
    temp_base = tmp_path / "tmp"
    data_dir = tmp_path / "data"
    temp_base.mkdir()
    data_dir.mkdir()
    monkeypatch.setattr(claude_ask.tempfile, "gettempdir", lambda: str(temp_base))
    monkeypatch.setattr(claude_ask, "_JARVIS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCKER", "true")
    seen = []

    def usage(path):
        seen.append(path)
        return SimpleNamespace(free=0 if path == str(temp_base) else 2 * 1024**3)

    monkeypatch.setattr(claude_ask.shutil, "disk_usage", usage)
    with caplog.at_level("INFO"):
        workdir = Path(claude_ask._make_workdir("jarvis_video_", need_bytes=100 * 1024**2))
    assert workdir.parent == data_dir / "jarvis_tmp"
    assert seen == [str(temp_base), str(data_dir / "jarvis_tmp")]
    assert str(data_dir / "jarvis_tmp") in caplog.text


def test_workdir_keeps_tmp_when_it_has_room(monkeypatch, tmp_path):
    temp_base = tmp_path / "tmp"
    data_dir = tmp_path / "data"
    temp_base.mkdir()
    data_dir.mkdir()
    monkeypatch.setattr(claude_ask.tempfile, "gettempdir", lambda: str(temp_base))
    monkeypatch.setattr(claude_ask, "_JARVIS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCKER", "true")
    monkeypatch.setattr(claude_ask.shutil, "disk_usage", lambda path: SimpleNamespace(free=2 * 1024**3))
    workdir = Path(claude_ask._make_workdir("jarvis_document_"))
    assert workdir.parent == temp_base


@pytest.mark.parametrize("tmp_error", [False, True])
def test_workdir_falls_back_or_skips_usage_error(monkeypatch, tmp_path, tmp_error):
    temp_base = tmp_path / "tmp"
    temp_base.mkdir()
    monkeypatch.setattr(claude_ask.tempfile, "gettempdir", lambda: str(temp_base))
    monkeypatch.delenv("DOCKER", raising=False)

    def usage(path):
        if tmp_error and path == str(temp_base):
            raise OSError("stat failed")
        return SimpleNamespace(free=0)

    monkeypatch.setattr(claude_ask.shutil, "disk_usage", usage)
    workdir = Path(claude_ask._make_workdir("jarvis_video_", need_bytes=100))
    assert workdir.parent == temp_base


def test_workdir_skips_usage_error_and_uses_data(monkeypatch, tmp_path):
    temp_base = tmp_path / "tmp"
    data_dir = tmp_path / "data"
    temp_base.mkdir()
    data_dir.mkdir()
    monkeypatch.setattr(claude_ask.tempfile, "gettempdir", lambda: str(temp_base))
    monkeypatch.setattr(claude_ask, "_JARVIS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCKER", "true")

    def usage(path):
        if path == str(temp_base):
            raise OSError("stat failed")
        return SimpleNamespace(free=2 * 1024**3)

    monkeypatch.setattr(claude_ask.shutil, "disk_usage", usage)
    assert Path(claude_ask._make_workdir("jarvis_video_")).parent == data_dir / "jarvis_tmp"


def test_workdir_data_cleanup_only_old_jarvis_directories(monkeypatch, tmp_path):
    temp_base = tmp_path / "tmp"
    data_dir = tmp_path / "data"
    base = data_dir / "jarvis_tmp"
    temp_base.mkdir()
    base.mkdir(parents=True)
    old = base / "jarvis_old"
    fresh = base / "jarvis_fresh"
    foreign = base / "other_old"
    for path in (old, fresh, foreign):
        path.mkdir()
    stale_time = time.time() - 25 * 60 * 60
    os.utime(old, (stale_time, stale_time))
    os.utime(foreign, (stale_time, stale_time))
    monkeypatch.setattr(claude_ask.tempfile, "gettempdir", lambda: str(temp_base))
    monkeypatch.setattr(claude_ask, "_JARVIS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCKER", "true")
    monkeypatch.setattr(claude_ask.shutil, "disk_usage", lambda path: SimpleNamespace(
        free=0 if path == str(temp_base) else 2 * 1024**3))
    claude_ask._make_workdir("jarvis_video_")
    assert not old.exists()
    assert fresh.is_dir() and foreign.is_dir()


def run(awaitable):
    return asyncio.run(awaitable)


def message(*, size=1024, filename="clip.mp4", duration=12, video=True, mime="video/mp4"):
    attrs = [SimpleNamespace(file_name=filename), SimpleNamespace(duration=duration)]
    document = SimpleNamespace(size=size, attributes=attrs, mime_type=mime)
    return SimpleNamespace(video=document if video else None, document=document,
                           photo=None, video_note=None, voice=None, audio=None, sticker=None)


def downloader(data=b"video bytes", error=None):
    async def download(media, file):
        assert isinstance(file, (str, os.PathLike))
        if error:
            raise error
        Path(file).write_bytes(data)
        return file
    return AsyncMock(side_effect=download)


def fake_ffmpeg(monkeypatch, module, *, extract_error=b"", extract_code=0, pieces=1):
    calls = []

    async def start(*args, **kwargs):
        calls.append(args)
        output = args[-1]
        segmented = "-segment_time" in args

        class Process:
            returncode = extract_code if not segmented else 0

            async def communicate(self):
                if not self.returncode:
                    if segmented:
                        for index in range(pieces):
                            Path(output % index).write_bytes(f"part {index}".encode())
                    else:
                        Path(output).write_bytes(b"audio")
                return b"", extract_error if self.returncode else b""

        return Process()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", start)
    return calls


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
def test_video_download_uses_path_and_uploads_stream(monkeypatch, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    bot._client = SimpleNamespace(download_file=downloader())
    seen = []

    async def upload(path, filename):
        seen.append((Path(path), filename, Path(path).read_bytes()))
        return "/remote/clip.mp4"

    bot._upload_file_to_relay = AsyncMock(side_effect=upload)
    bot._transcribe_voice = AsyncMock(return_value="spoken words")
    calls = fake_ffmpeg(monkeypatch, module)
    result = run(bot._describe_attachment(message()))

    assert bot._client.download_file.await_args.kwargs["file"] == str(seen[0][0])
    assert seen[0][1:] == ("clip.mp4", b"video bytes")
    assert not seen[0][0].exists()
    assert "/remote/clip.mp4" in result and "spoken words" in result
    assert "12 s" in result and "ffmpeg -i <path> -vf fps=1/5" in result
    assert any("libopus" in call for call in calls)
    assert any("-segment_time" in call for call in calls)
    bot._transcribe_voice.assert_awaited_once_with(b"part 0", filename="part_000.ogg")


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
def test_video_retries_with_download_media_and_continues(monkeypatch, caplog, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value="ignored path"),
                                  download_media=downloader(b"retried video"))
    bot._upload_file_to_relay = AsyncMock(return_value="/remote/clip.mp4")
    bot._transcribe_video_file = AsyncMock(return_value="spoken words")
    msg = message()
    msg.id = 314

    with caplog.at_level("INFO"):
        result = run(bot._describe_attachment(msg))

    assert "/remote/clip.mp4" in result and "spoken words" in result
    bot._client.download_media.assert_awaited_once()
    assert bot._client.download_media.await_args.args == (msg,)
    assert "video download_media succeeded for msg 314" in caplog.text


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
@pytest.mark.parametrize("retry_error", [None, OSError("broken\nconnection")])
def test_video_empty_downloads_report_reason_and_metadata(monkeypatch, caplog, module, factory, retry_error):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    bot._client = SimpleNamespace(
        download_file=AsyncMock(return_value=None),
        download_media=AsyncMock(side_effect=retry_error),
    )
    bot._upload_file_to_relay = AsyncMock()
    msg = message(size=4321)
    msg.id = 314
    msg.video.dc_id = 4
    msg.video.id = 987

    with caplog.at_level("WARNING"):
        result = run(bot._describe_attachment(msg))

    assert "could not download" in result and "\n" not in result
    assert ("OSError: broken connection" if retry_error else "file missing") in result
    assert "msg 314" in caplog.text
    for detail in ("result=None", "exists=False", "actual_size=0", "declared_size=4321",
                   "mime_type=video/mp4", "dc_id=4", "document_id=987"):
        assert detail in caplog.text
    if retry_error:
        assert "video download_media failed" in caplog.text and "OSError: broken" in caplog.text
    else:
        assert "video download_media produced no data" in caplog.text
    bot._client.download_media.assert_awaited_once()
    bot._upload_file_to_relay.assert_not_awaited()


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
@pytest.mark.parametrize("kind", ["video", "document", "audio_document", "voice", "audio"])
def test_attachment_download_failure_has_reason_and_log(monkeypatch, caplog, module, factory, kind):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    bot._client = SimpleNamespace(download_file=AsyncMock(side_effect=OSError("broken\nconnection")))
    msg = message(video=kind == "video", mime="audio/ogg" if kind == "audio_document" else "application/pdf")
    msg.id = 314
    if kind in ("voice", "audio"):
        msg.document = None
        setattr(msg, kind, SimpleNamespace(title="sound.ogg"))

    with caplog.at_level("WARNING"):
        result = run(bot._describe_attachment(msg))

    assert "OSError: broken connection" in result
    assert "\n" not in result
    assert "314" in caplog.text and "OSError: broken" in caplog.text


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
def test_reply_lookup_failure_has_reason_and_log(monkeypatch, caplog, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    bot._client = SimpleNamespace(get_messages=AsyncMock(side_effect=RuntimeError("lookup failed")))
    msg = SimpleNamespace(id=42, reply_to_msg_id=314, chat_id=1)
    with caplog.at_level("WARNING"):
        result = run(bot._get_reply_file(msg))
    assert result is None
    assert "42" in caplog.text and "314" in caplog.text
    assert "RuntimeError: lookup failed" in caplog.text


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
def test_video_status_order_and_status_failure(monkeypatch, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    events = []

    async def download(media, file):
        events.append("download")
        Path(file).write_bytes(b"video")

    async def transcribe(*args):
        events.append("transcribe")
        return "words"

    async def status(text):
        events.append(text)
        raise RuntimeError("edit failed")

    bot._client = SimpleNamespace(download_file=AsyncMock(side_effect=download))
    bot._upload_file_to_relay = AsyncMock(return_value="/remote/video")
    bot._transcribe_video_file = AsyncMock(side_effect=transcribe)
    result = run(bot._describe_attachment(message(), status=status))
    assert "words" in result
    assert events == [module._t("attach_status_loading"), "download",
                      module._t("attach_status_transcribing"), "transcribe"]


@pytest.mark.parametrize("kind", ["document", "audio_document", "voice", "photo"])
def test_nonvideo_loading_status_survives_edit_failure(monkeypatch, kind):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    msg = message(video=False, mime="audio/ogg" if kind == "audio_document" else "application/pdf")
    if kind == "voice":
        msg.document = None
        msg.voice = SimpleNamespace()
    elif kind == "photo":
        msg.document = None
        msg.photo = SimpleNamespace()
    events = []

    async def status(text):
        events.append("status")
        assert text == claude_ask._t("attach_status_loading")
        raise RuntimeError("edit failed")

    async def download(media, destination=None, *, file=None):
        events.append("download")
        destination = file if file is not None else destination
        if destination is bytes:
            return b"content"
        Path(destination).write_bytes(b"content")

    bot._client = SimpleNamespace(download_file=AsyncMock(side_effect=download))
    bot._upload_file_to_relay = AsyncMock(return_value="/remote/file")
    bot._upload_to_lightrag = AsyncMock(return_value="/remote/photo")
    bot._transcribe_voice = AsyncMock(return_value="words")
    result = run(bot._describe_attachment(msg, status=status))
    assert result and events == ["status", "download"]


class Response:
    def __init__(self, result):
        self.result = result

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.result).encode()


def test_stream_upload_passes_file_object_length_headers_and_proxy_opener(monkeypatch, tmp_path):
    bot = make_claude()
    path = tmp_path / "file"
    path.write_bytes(b"sample")
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append((request, timeout))
            assert hasattr(request.data, "read") and not isinstance(request.data, bytes)
            assert request.data.read() == b"sample"
            return Response({"status": "ok", "path": "/remote/file"})

    monkeypatch.setattr(claude_ask, "RELAY_OPENER", Opener())
    result = run(bot._upload_file_to_relay(str(path), "a b.txt"))
    assert result == "/remote/file"
    request, timeout = requests[0]
    assert request.full_url.endswith("/upload_stream?filename=a%20b.txt")
    assert request.get_header("Content-length") == "6"
    assert request.get_header("Content-type") == "application/octet-stream"
    assert request.get_header("Authorization") == "Bearer test-token"
    assert timeout == 300


def test_stream_404_falls_back_only_for_small_files(monkeypatch, tmp_path):
    bot = make_claude()
    bot._upload_to_lightrag = AsyncMock(return_value="/legacy/path")

    class OldRelay:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(claude_ask, "RELAY_OPENER", OldRelay())
    small = tmp_path / "small"
    small.write_bytes(b"small")
    assert run(bot._upload_file_to_relay(str(small), "small.txt")) == "/legacy/path"
    bot._upload_to_lightrag.assert_awaited_once_with(b"small", "small.txt")

    large = tmp_path / "large"
    with large.open("wb") as handle:
        handle.truncate(50 * 1024 * 1024 + 1)
    bot._upload_to_lightrag.reset_mock()
    assert run(bot._upload_file_to_relay(str(large), "large.bin")) is None
    assert bot._upload_stream_unsupported == str(large)
    bot._upload_to_lightrag.assert_not_awaited()


def test_old_relay_large_video_has_clear_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=downloader())

    async def unsupported(path, filename):
        bot._upload_stream_unsupported = path
        return None

    bot._upload_file_to_relay = AsyncMock(side_effect=unsupported)
    result = run(bot._describe_attachment(message(size=51 * 1024 * 1024)))
    assert "does not support streaming uploads" in result
    assert "50 MB" in result


def test_configured_video_limit_skips_download(monkeypatch):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot.config["video_max_mb"] = 10
    bot._client = SimpleNamespace(download_file=AsyncMock())
    result = run(bot._describe_attachment(message(size=10 * 1024 * 1024 + 1)))
    assert "configured limit 10 MB" in result
    bot._client.download_file.assert_not_awaited()


@pytest.mark.parametrize("failure", ["none", "download", "upload"])
def test_video_temp_directory_removed_after_failure(monkeypatch, failure):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=downloader(
        data=b"" if failure == "none" else b"video", error=OSError("failed") if failure == "download" else None,
    ), download_media=AsyncMock())
    bot._upload_file_to_relay = AsyncMock(side_effect=OSError("failed") if failure == "upload" else None)
    created = []
    original = claude_ask.tempfile.mkdtemp

    def track(*args, **kwargs):
        result = original(*args, **kwargs)
        created.append(result)
        return result

    monkeypatch.setattr(claude_ask.tempfile, "mkdtemp", track)
    result = run(bot._describe_attachment(message()))
    assert ("could not download" if failure != "upload" else "could not be uploaded") in result
    assert created and all(not Path(path).exists() for path in created)


def test_document_uses_disk_and_removes_temp_directory(monkeypatch):
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=downloader(b"document"))
    seen = []

    async def upload(path, filename):
        seen.append(Path(path))
        assert Path(path).read_bytes() == b"document"
        return "/remote/document"

    bot._upload_file_to_relay = AsyncMock(side_effect=upload)
    result = run(bot._describe_attachment(message(video=False, mime="application/pdf")))
    assert "/remote/document" in result
    assert not seen[0].exists()


def test_document_temp_directory_removed_after_upload_error(monkeypatch):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=downloader(b"document"))
    seen = []

    async def fail(path, filename):
        seen.append(Path(path))
        raise OSError("relay failed")

    bot._upload_file_to_relay = AsyncMock(side_effect=fail)
    result = run(bot._describe_attachment(message(video=False, mime="application/pdf")))
    assert "could not be uploaded" in result
    assert seen and not seen[0].exists()


def test_chunks_are_transcribed_in_order_and_one_failure_does_not_cancel_others(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    fake_ffmpeg(monkeypatch, claude_ask, pieces=3)
    bot._transcribe_voice = AsyncMock(side_effect=["first", claude_ask._t("transcript_failed", error="error"), "third"])
    result = run(bot._transcribe_video_file(str(source), str(tmp_path), duration=7300))
    assert result.index("first") < result.index("segment 2") < result.index("third")
    assert "first 2 hours" in result
    assert bot._transcribe_voice.await_count == 3


def test_video_transcript_is_bounded(monkeypatch):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=downloader())
    bot._upload_file_to_relay = AsyncMock(return_value="/remote/video")
    bot._transcribe_video_file = AsyncMock(return_value="a" * 6001)
    result = run(bot._describe_attachment(message()))
    assert "a" * 6000 in result
    assert "a" * 6001 not in result
    assert "truncated at 6000 characters" in result


def test_video_without_ffmpeg_is_described(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(claude_ask.asyncio, "create_subprocess_exec",
                        AsyncMock(side_effect=FileNotFoundError()))
    assert "ffmpeg is missing" in run(bot._transcribe_video_file(str(source), str(tmp_path)))


@pytest.mark.parametrize("stderr,expected", [
    (b"decoder failed", "could not extract audio"),
    (b"Stream map '0:a:0' matches no streams.", "no audio track"),
])
def test_video_ffmpeg_errors_are_described(monkeypatch, tmp_path, stderr, expected):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    fake_ffmpeg(monkeypatch, claude_ask, extract_error=stderr, extract_code=1)
    assert expected in run(bot._transcribe_video_file(str(source), str(tmp_path)))


def test_video_note_still_uses_existing_voice_path(monkeypatch):
    bot = make_claude()
    bot._transcribe_voice = AsyncMock(return_value="circle words")
    fake_ffmpeg(monkeypatch, claude_ask)
    result = run(bot._transcribe_video_note(b"circle"))
    assert result == "circle words"
    bot._transcribe_voice.assert_awaited_once_with(b"audio", filename="video_note.wav")
