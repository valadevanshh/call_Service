"""Recordings and transcripts stored on local disk (CALL_RECORDINGS_DIR, shared volume with backend).

Replaces Azure Blob Storage so everything runs cleanly on Hostinger VPS / Docker.
While a call runs, a safety copy of its sound and words grows under "unfinished/".
If the service restarts mid-call, recover() turns abandoned safety copies into WAV + transcript.
"""
import asyncio
import io
import json
import os
import shutil
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import store

import phone

KEEP = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".txt": "text/plain; charset=utf-8", ".json": "application/json"}
UNFINISHED = "unfinished"
HOLD = "control/hold"
EVERY = 5
BEAT = 60
ABANDONED = timedelta(minutes=5)
LOOK_EVERY = 300
FRAME = 4
LARGEST = 1_000_000
keeping: set[str] = set()


def root_dir() -> Path | None:
    raw = (os.environ.get("CALL_RECORDINGS_DIR") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe(root: Path, rel: str) -> Path:
    clean = rel.strip().lstrip("/\\")
    if not clean or ".." in Path(clean).parts:
        raise ValueError("Invalid recording path")
    target = (root / clean).resolve()
    target.relative_to(root)
    return target


async def read(name: str) -> bytes | None:
    root = root_dir()
    if not root:
        return None
    try:
        path = _safe(root, name)
        return await asyncio.to_thread(path.read_bytes) if path.is_file() else None
    except (FileNotFoundError, ValueError):
        return None


async def write(name: str, data: bytes) -> None:
    root = root_dir()
    if not root:
        return
    path = _safe(root, name)

    def _put() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    await asyncio.to_thread(_put)


async def calls_open() -> bool:
    """In prod, calls are open unless CALLS_ENABLED=false or a control/hold marker exists."""
    if os.environ.get("CALLS_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        return False
    root = root_dir()
    if root and _safe(root, HOLD).exists():
        return False
    return True


async def store_call(folder: Path, name: str) -> bool:
    """Moves finished call recordings/transcripts from temp folder into CALL_RECORDINGS_DIR."""
    root = root_dir()
    if not root or not folder.is_dir():
        return False
    try:
        dest = _safe(root, name)

        def _copy() -> None:
            dest.mkdir(parents=True, exist_ok=True)
            for path in sorted(p for p in folder.iterdir() if p.suffix in KEEP):
                target = dest / path.name
                tmp = target.with_suffix(target.suffix + ".tmp")
                shutil.copyfile(path, tmp)
                tmp.replace(target)

        await asyncio.to_thread(_copy)
        shutil.rmtree(folder, ignore_errors=True)
        return True
    except Exception as exc:
        print("recording not stored yet:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        return False


class SafetyCopy:
    """One call's sound and words, flushed incrementally to CALL_RECORDINGS_DIR/unfinished/<name>/."""

    def __init__(self, job: dict, call, name: str) -> None:
        self.job, self.call, self.name = job, call, name
        self.at: int | None = None
        self.words, self.words_at = b"", 0.0
        self.ended = self.complained = False
        keeping.add(name)
        self.task = asyncio.create_task(self.run())

    def ready(self, over: bool) -> int:
        them, keya = (len(self.call.recorder.tracks[who]) // 2 for who in ("them", "keya"))
        if over:
            return max(them, keya)
        now = int((time.monotonic() - self.call.recorder.start) * phone.RATE)
        return min(max(them, keya), max(them, now - phone.LONGEST_WAIT * phone.RATE))

    async def send(self, root: Path, over: bool) -> None:
        call = self.call
        folder = _safe(root, f"{UNFINISHED}/{self.name}")
        folder.mkdir(parents=True, exist_ok=True)
        words = json.dumps(
            {
                "jobId": str(self.job["id"]),
                "callId": self.job["meta"]["callId"],
                "phone": self.job["phone"],
                "transcript": call.written(),
                "dollars": round(call.voice_seconds * phone.GPT_PRICE_PER_SECOND + call.helper_cost, 4),
            },
            ensure_ascii=False,
        ).encode()
        if words != self.words or time.monotonic() - self.words_at > BEAT:
            words_path = folder / "words.json"
            tmp = folder / "words.json.tmp"
            await asyncio.to_thread(tmp.write_bytes, words)
            await asyncio.to_thread(tmp.replace, words_path)
            self.words, self.words_at = words, time.monotonic()

        pcm_path = folder / "sound.pcm"
        if self.at is None:
            self.at = (pcm_path.stat().st_size // FRAME) if pcm_path.exists() else 0
        ready = self.ready(over)
        while self.at < ready:
            end = min(ready, self.at + LARGEST)
            chunk = call.recorder.piece(self.at, end)

            def _append(data: bytes) -> None:
                with pcm_path.open("ab") as fh:
                    fh.write(data)

            await asyncio.to_thread(_append, chunk)
            self.at = end

    async def run(self) -> None:
        root = root_dir()
        if not root:
            return
        while True:
            over = self.ended or self.call.over.is_set()
            if self.call.recorder:
                try:
                    async with asyncio.timeout(30):
                        await self.send(root, over)
                    self.complained = False
                except Exception as exc:
                    self.at = None
                    if not self.complained:
                        print("safety copy not stored:", self.name, type(exc).__name__, flush=True)
                    self.complained = True
            if over:
                return
            next_at = time.monotonic() + EVERY
            while time.monotonic() < next_at and not self.ended and not self.call.over.is_set():
                await asyncio.sleep(0.2)

    async def close(self, *, drop: bool) -> None:
        self.ended = True
        try:
            for problem in await asyncio.gather(self.task, return_exceptions=True):
                if problem:
                    print("safety copy stopped:", self.name, type(problem).__name__, flush=True)
            if drop and (root := root_dir()):
                await remove(root, self.name)
        except Exception as exc:
            print("safety copy not removed yet:", self.name, type(exc).__name__, flush=True)
        finally:
            keeping.discard(self.name)


async def remove(root: Path, name: str) -> None:
    try:
        folder = _safe(root, f"{UNFINISHED}/{name}")
        await asyncio.to_thread(shutil.rmtree, folder, True)
    except ValueError:
        pass


def as_wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(2)
        file.setsampwidth(2)
        file.setframerate(phone.RATE)
        file.writeframes(pcm[: len(pcm) // FRAME * FRAME])
    return out.getvalue()


async def recover(pool, root: Path | None = None) -> int:
    """Turns abandoned safety copies on disk into finished WAV + transcript recordings."""
    root = root or root_dir()
    if not root:
        return 0
    unfinished = root / UNFINISHED
    if not unfinished.is_dir():
        return 0
    old = (datetime.now(timezone.utc) - ABANDONED).timestamp()
    done = 0
    for words_file in list(unfinished.rglob("words.json")):
        if words_file.stat().st_mtime >= old:
            continue
        name = words_file.parent.relative_to(unfinished).as_posix()
        if name in keeping:
            continue
        try:
            async with asyncio.timeout(180):
                left = json.loads(await asyncio.to_thread(words_file.read_text, "utf-8"))
                if await store.on_call(pool, left["jobId"], left["callId"]):
                    continue
                pcm_file = words_file.parent / "sound.pcm"
                pcm = await asyncio.to_thread(pcm_file.read_bytes) if pcm_file.is_file() else b""
                dest = _safe(root, name)
                dest.mkdir(parents=True, exist_ok=True)
                if pcm and not (dest / "recording.wav").exists():
                    await asyncio.to_thread((dest / "recording.wav").write_bytes, await asyncio.to_thread(as_wav, pcm))
                if not (dest / "transcript.txt").exists():
                    await asyncio.to_thread((dest / "transcript.txt").write_bytes, left["transcript"].encode("utf-8"))
                await store.save_interrupted(
                    pool,
                    left,
                    seconds=len(pcm) // FRAME // phone.RATE,
                    recording=f"{name}/recording.wav" if pcm else None,
                    transcript=f"{name}/transcript.txt",
                )
                await remove(root, name)
            done += 1
            print("interrupted call recovered:", name, flush=True)
        except Exception as exc:
            print("interrupted call not recovered yet:", name, f"{type(exc).__name__}: {exc}"[:200], flush=True)
    return done


async def watch(pool, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            if not (root := root_dir()):
                return
            await recover(pool, root)
        except Exception as exc:
            print("interrupted calls:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), LOOK_EVERY)
        except TimeoutError:
            pass

class _LocalBox:
    def __init__(self, root: Path):
        self.root = root

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def exists(self) -> bool:
        """voices.make_samples() asks the storage box, the same way the old blob container did."""
        return self.root.is_dir()


def storage(**_options):
    root = root_dir()
    return _LocalBox(root) if root else None


async def put(box, name: str, data: bytes, *, overwrite: bool = True) -> None:
    root = getattr(box, "root", None) or root_dir()
    if not root:
        return
    path = _safe(root, name)
    if not overwrite and path.exists():
        return
    def _save() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    await asyncio.to_thread(_save)
