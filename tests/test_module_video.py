"""Video attachment handling without Telegram, a relay, or real ffmpeg."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_module_claude_triggers import claude_ask, make_module as make_claude
from test_module_codex_triggers import codex_ask, make_module as make_codex


def run(awaitable):
    return asyncio.run(awaitable)


def message(*, size=1024, filename="clip.mp4", duration=12, video=True):
    attrs = [SimpleNamespace(file_name=filename), SimpleNamespace(duration=duration)]
    document = SimpleNamespace(size=size, attributes=attrs, mime_type="video/mp4")
    return SimpleNamespace(video=document if video else None, document=document,
                           photo=None, video_note=None, voice=None, audio=None, sticker=None)


def fake_ffmpeg(monkeypatch, module, *, stderr=b"", returncode=0, output=b"audio"):
    calls = []

    async def start(*args, **kwargs):
        calls.append(args)

        class Process:
            async def communicate(self):
                if output is not None:
                    with open(args[-1], "wb") as handle:
                        handle.write(output)
                return b"", stderr

        process = Process()
        process.returncode = returncode
        return process

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", start)
    return calls


@pytest.mark.parametrize("module,factory", [
    (claude_ask, make_claude), (codex_ask, make_codex),
])
def test_video_upload_path_and_transcript(monkeypatch, module, factory):
    monkeypatch.setattr(module, "LANG", "en")
    bot = factory()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value=b"video bytes"))
    bot._upload_to_lightrag = AsyncMock(return_value="/remote/clip.mp4")
    bot._transcribe_voice = AsyncMock(return_value="spoken words")
    calls = fake_ffmpeg(monkeypatch, module)

    result = run(bot._describe_attachment(message()))

    bot._client.download_file.assert_awaited_once()
    bot._upload_to_lightrag.assert_awaited_once_with(b"video bytes", "clip.mp4")
    bot._transcribe_voice.assert_awaited_once_with(b"audio", filename="video.wav")
    assert "/remote/clip.mp4" in result
    assert "spoken words" in result
    assert "12 s" in result
    assert "ffmpeg -i <path> -vf fps=1/5" in result
    assert calls and calls[0][0] == "ffmpeg"


def test_oversized_video_is_not_downloaded(monkeypatch):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock())
    bot._upload_to_lightrag = AsyncMock()

    result = run(bot._describe_attachment(message(size=50 * 1024 * 1024 + 1)))

    assert "limit 50 MB" in result
    bot._client.download_file.assert_not_awaited()
    bot._upload_to_lightrag.assert_not_awaited()


@pytest.mark.parametrize("stderr,returncode,expected", [
    (b"decoder failed", 1, "could not extract audio"),
    (b"Stream map '0:a:0' matches no streams.", 1, "no audio track"),
])
def test_video_ffmpeg_result_is_described(monkeypatch, stderr, returncode, expected):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value=b"video"))
    bot._upload_to_lightrag = AsyncMock(return_value="/remote/video")
    fake_ffmpeg(monkeypatch, claude_ask, stderr=stderr, returncode=returncode, output=None)

    result = run(bot._describe_attachment(message()))

    assert "/remote/video" in result
    assert expected in result


def test_video_without_ffmpeg_is_described(monkeypatch):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value=b"video"))
    bot._upload_to_lightrag = AsyncMock(return_value="/remote/video")
    bot._transcribe_voice = AsyncMock()
    monkeypatch.setattr(claude_ask.asyncio, "create_subprocess_exec",
                        AsyncMock(side_effect=FileNotFoundError()))

    result = run(bot._describe_attachment(message()))

    assert "/remote/video" in result
    assert "ffmpeg is missing" in result
    bot._transcribe_voice.assert_not_awaited()


@pytest.mark.parametrize("download,upload,expected", [
    (None, None, "could not download"),
    (b"video", None, "could not be uploaded"),
])
def test_video_transfer_errors_are_described(monkeypatch, download, upload, expected):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value=download))
    bot._upload_to_lightrag = AsyncMock(return_value=upload)

    result = run(bot._describe_attachment(message()))

    assert expected in result


@pytest.mark.parametrize("failure,expected", [
    ("download", "could not download"),
    ("upload", "could not be uploaded"),
])
def test_video_transfer_exceptions_are_described(monkeypatch, failure, expected):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock(
        side_effect=OSError("download failed") if failure == "download" else None,
        return_value=b"video",
    ))
    bot._upload_to_lightrag = AsyncMock(
        side_effect=OSError("upload failed") if failure == "upload" else None,
        return_value="/remote/video",
    )

    result = run(bot._describe_attachment(message()))

    assert expected in result


def test_video_transcript_is_bounded(monkeypatch):
    monkeypatch.setattr(claude_ask, "LANG", "en")
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value=b"video"))
    bot._upload_to_lightrag = AsyncMock(return_value="/remote/video")
    bot._transcribe_voice = AsyncMock(return_value="a" * 6001)
    fake_ffmpeg(monkeypatch, claude_ask)

    result = run(bot._describe_attachment(message()))

    assert "a" * 6000 in result
    assert "a" * 6001 not in result
    assert "truncated at 6000 characters" in result


def test_video_mime_document_keeps_file_path(monkeypatch):
    bot = make_claude()
    bot._client = SimpleNamespace(download_file=AsyncMock(return_value=b"document"))
    bot._upload_to_lightrag = AsyncMock(return_value="/remote/document.mp4")

    result = run(bot._describe_attachment(message(video=False)))

    bot._upload_to_lightrag.assert_awaited_once_with(b"document", "clip.mp4")
    assert "/remote/document.mp4" in result


def test_video_note_still_uses_voice_transcription(monkeypatch):
    bot = make_claude()
    bot._transcribe_voice = AsyncMock(return_value="circle words")
    fake_ffmpeg(monkeypatch, claude_ask)

    result = run(bot._transcribe_video_note(b"circle"))

    assert result == "circle words"
    bot._transcribe_voice.assert_awaited_once_with(b"audio", filename="video_note.wav")
