import asyncio
import json
from pathlib import Path

import pytest

from service import files, listening


def test_local_disk_read_write_and_store_call(tmp_path, monkeypatch):
    rec_dir = tmp_path / "recordings"
    monkeypatch.setenv("CALL_RECORDINGS_DIR", str(rec_dir))

    asyncio.run(files.write("voices/openai/gpt/nira.mp3", b"ID3-test"))
    assert asyncio.run(files.read("voices/openai/gpt/nira.mp3")) == b"ID3-test"
    assert asyncio.run(files.read("../escape.txt")) is None

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "recording.wav").write_bytes(b"RIFF-test")
    (staging / "transcript.txt").write_text("Keya: Hello", encoding="utf-8")
    (staging / "ignore.tmp").write_text("skip", encoding="utf-8")

    ok = asyncio.run(files.store_call(staging, "call-42"))
    assert ok is True
    assert not staging.exists()
    assert (rec_dir / "call-42" / "recording.wav").read_bytes() == b"RIFF-test"
    assert (rec_dir / "call-42" / "transcript.txt").read_text(encoding="utf-8") == "Keya: Hello"
    assert not (rec_dir / "call-42" / "ignore.tmp").exists()


def test_calls_open_flag_and_hold_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CALL_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("CALLS_ENABLED", "true")
    assert asyncio.run(files.calls_open()) is True

    hold = tmp_path / "control" / "hold"
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.write_text("paused", encoding="utf-8")
    assert asyncio.run(files.calls_open()) is False


def test_local_box_exists_for_voice_samples(tmp_path, monkeypatch):
    rec_dir = tmp_path / "recordings"
    monkeypatch.setenv("CALL_RECORDINGS_DIR", str(rec_dir))
    box = files.storage()
    assert box is not None

    async def check():
        async with box:
            assert await box.exists() is True
        missing = files._LocalBox(tmp_path / "no-such-dir")
        assert await missing.exists() is False

    asyncio.run(check())


def test_listening_line_builds_backend_ws_url_and_enqueues():
    line = listening.Line("https://api.example.com", "secret-123")
    assert line.ws_url == "wss://api.example.com/api/calling/ws/ingest"
    line.open = True
    line.send("call-1", {"kind": "text", "who": "keya", "text": "Hi"})
    _, raw = line.waiting.get_nowait()
    msg = json.loads(raw)
    assert msg["type"] == "sendToGroup"
    assert msg["group"] == "call-1"
    assert msg["dataType"] == "text"
