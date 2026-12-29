"""Tests for local-disk SafetyCopy and abandoned call recovery (Hostinger)."""
import asyncio
import json
import os
import time
from types import SimpleNamespace

from service import files


class FakeRecorder:
    def __init__(self, frames: int = 8000):
        self.start = time.monotonic() - 10.0
        self.tracks = {"them": b"\x01\x00" * frames, "keya": b"\x02\x00" * frames}

    def piece(self, a: int, b: int) -> bytes:
        return b"\x01\x00\x02\x00" * max(0, b - a)


class FakeCall:
    def __init__(self):
        self.recorder = FakeRecorder()
        self.over = asyncio.Event()
        self.voice_seconds = 12.0
        self.helper_cost = 0.01

    def written(self) -> str:
        return "Keya: Hello\nThem: Hi"


def test_safety_copy_writes_and_recovers_on_local_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("CALL_RECORDINGS_DIR", str(tmp_path))
    saved = []

    async def fake_on_call(_pool, _job_id, _call_id):
        return False

    async def fake_save_interrupted(_pool, left, *, seconds, recording, transcript):
        saved.append((left, seconds, recording, transcript))

    monkeypatch.setattr(files.store, "on_call", fake_on_call)
    monkeypatch.setattr(files.store, "save_interrupted", fake_save_interrupted)

    async def run():
        job = {"id": "job-1", "phone": "+919800000001", "meta": {"callId": "call-99"}}
        call = FakeCall()
        sc = files.SafetyCopy(job, call, "call-99")
        await asyncio.sleep(0.1)
        call.over.set()
        await sc.close(drop=False)

        words_file = tmp_path / "unfinished" / "call-99" / "words.json"
        assert words_file.is_file()
        # Age mtime so recover() treats it as abandoned
        old_ts = time.time() - 600
        os.utime(words_file, (old_ts, old_ts))

        recovered = await files.recover(None, tmp_path)
        assert recovered == 1
        assert len(saved) == 1
        assert (tmp_path / "call-99" / "recording.wav").is_file()
        assert (tmp_path / "call-99" / "transcript.txt").read_text(encoding="utf-8") == "Keya: Hello\nThem: Hi"
        assert not words_file.exists()

    asyncio.run(run())
