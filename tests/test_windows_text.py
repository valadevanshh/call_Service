"""Hindi and other Indian scripts must survive Windows cp1252 default encodings."""
import asyncio
from pathlib import Path

import pytest
import test_service  # noqa: F401
import phone


HINDI = "नमस्ते, मैं केया बोल रही हूँ।"
GUJARATI = "નમસ્તે, હું કેયા બોલું છું."


def test_write_and_read_text_keep_indian_scripts(tmp_path):
    path = tmp_path / "transcript.txt"
    phone.write_text(path, HINDI + "\n" + GUJARATI)
    assert phone.read_text(path) == HINDI + "\n" + GUJARATI
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert raw.decode("utf-8") == HINDI + "\n" + GUJARATI


def test_windows_default_encoding_cannot_write_devanagari(tmp_path):
    path = tmp_path / "bad.txt"
    with pytest.raises(UnicodeEncodeError):
        path.write_text(HINDI, encoding="cp1252")


def test_finish_saves_hindi_transcript_and_never_dies_on_a_write_error(monkeypatch, tmp_path):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    call = phone.Call({"id": "1", "name": "मीरा", "short": "मीरा", "number": "919800000001"}, "t")
    call.recorder = phone.Recorder()
    call.transcript = [{"who": "keya", "ms": 0, "end": 0, "text": HINDI}]
    asyncio.run(call.finish())
    assert call.state == "done"
    assert HINDI in phone.read_text(call.folder / "transcript.txt")
    assert "मीरा" in phone.read_text(call.folder / "result.json")

    call2 = phone.Call({"id": "2", "name": "A", "short": "A", "number": "919800000001"}, "t")
    call2.recorder = phone.Recorder()
    call2.transcript = [{"who": "keya", "ms": 0, "end": 0, "text": HINDI}]

    def boom(*_a, **_k):
        raise UnicodeEncodeError("charmap", HINDI, 0, 1, "character maps to <undefined>")

    monkeypatch.setattr(phone, "write_text", boom)
    asyncio.run(call2.finish())
    assert call2.state == "done" and call2.finished


def test_event_log_accepts_hindi(monkeypatch, tmp_path):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    call = phone.Call({"id": "3", "name": "A", "short": "A", "number": "91"}, "t")
    call.log("text", who="keya", text=HINDI)
    written = phone.read_text(call.folder / "events.jsonl")
    assert HINDI in written
