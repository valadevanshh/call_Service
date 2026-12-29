"""Listening live: while someone listens, a copy of the call's sound and words goes to the backend WebSocket ingest.

Reads only what the call has already recorded, in a task of its own, so the call never waits for it.
Who listens is written into the job by the backend.
"""
import array
import asyncio
import base64
import hashlib
import hmac
import json
import operator
import os
import time
from datetime import datetime, timezone

import websockets

from . import store

import phone

HUB = "calls"
STEP = phone.RATE // 5       # 200 ms: 1,600 bytes, so one message is one of the free 2 KB messages
LARGEST = 1900               # bytes of one text message
CHECK = 2                    # seconds between looking who listens
WORDS_EVERY = 1.0            # seconds; both voices together make at most about 2 messages a second
JOINING = 1.0                # seconds a new listener's browser gets to connect before the words so far are sent
TOO_OLD = 3                  # seconds a message may wait. Then all waiting ones are dropped
IDLE = 60                    # seconds without listeners before the connection closes
LONGEST_BACKOFF = 30


def encode(sample: int) -> int:
    """One sample as G.711 mu-law."""
    size = min(abs(sample), 32635) + 132
    power = size.bit_length() - 8
    return ~((0x80 if sample < 0 else 0) | power << 4 | size >> power + 3 & 15) & 0xFF


# For every possible sum of two samples. A negative sum counts from the end, as Python's own indexes do.
ENCODED = bytes(encode(s) for s in (*range(65536), *range(-65536, 0)))


def mix(both: bytes) -> bytes:
    """Two voices side by side become one, as phone sound."""
    voices = array.array("h", both)
    return bytes(map(ENCODED.__getitem__, map(operator.add, voices[0::2], voices[1::2])))


def as_text(message) -> str:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def size(message) -> int:
    return len(as_text(message).encode())


def cut(text: str, room: int) -> list[str]:
    """Pieces that take at most `room` bytes inside JSON, cut at spaces where possible. Joined, they are the text again."""
    pieces = []
    while size(text) > room:
        end = min(len(text), room)
        while size(text[:end]) > room:
            end = end * 9 // 10
        end = text.rfind(" ", 1, end) + 1 or end
        pieces.append(text[:end])
        text = text[end:]
    return [*pieces, text]


def so_far(transcript: list[dict]) -> list[dict]:
    room = LARGEST - 100     # the rest is for the words around the lines
    parts, used = [[]], 0
    for line in transcript:
        for text in cut(line["text"], room - 30) if line["text"].strip() else ():
            new = {"who": line["who"], "text": text}
            if used and used + size(new) + 1 > room:
                parts.append([])
                used = 0
            parts[-1].append(new)
            used += size(new) + 1
    return [{"kind": "so_far", "part": n, "of": len(parts), "lines": lines} for n, lines in enumerate(parts, 1)]


class Line:
    """One persistent WebSocket to backend /api/calling/ws/ingest, open only while someone listens."""

    def __init__(self, backend_url: str, secret: str) -> None:
        base = (backend_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://", "ws://", "wss://")) or not (secret or "").strip():
            raise ValueError("BACKEND_INTERNAL_URL and CALL_INTERNAL_SECRET are required for live listening")
        ws_base = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        self.ws_url = f"{ws_base}/api/calling/ws/ingest"
        self.secret = secret.strip()
        self.waiting: asyncio.Queue = asyncio.Queue(500)
        self.open, self.number = False, 0
        self.wanted_at, self.wake = 0.0, asyncio.Event()
        self.complained = False

    def want(self) -> None:
        self.wanted_at = time.monotonic()
        self.wake.set()

    def idle(self) -> bool:
        return time.monotonic() - self.wanted_at > IDLE

    def send(self, group: str, data: bytes | dict) -> None:
        """Never waits. Without a connection the message is dropped."""
        if not self.open:
            return
        kind, body = ("binary", base64.b64encode(data).decode()) if isinstance(data, bytes) else ("text", as_text(data))
        try:
            self.waiting.put_nowait((time.monotonic(), as_text({"type": "sendToGroup", "group": group, "dataType": kind, "data": body})))
        except asyncio.QueueFull:
            self.start_afresh()

    def start_afresh(self) -> None:
        while not self.waiting.empty():
            self.waiting.get_nowait()
        self.number += 1

    async def run(self) -> None:
        backoff = 1
        while True:
            await self.wake.wait()
            if self.idle():
                self.wake.clear()
                continue
            began = time.monotonic()
            try:
                await self.connection()
            except Exception as exc:
                if not self.complained:
                    status = getattr(getattr(exc, "response", None), "status_code", "")
                    print("listening live: backend WebSocket unavailable:", type(exc).__name__, status, flush=True)
                self.complained = True
            finally:
                self.open = False
                self.start_afresh()
            if time.monotonic() - began > 60:
                backoff, self.complained = 1, False
            if not self.idle():
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, LONGEST_BACKOFF)

    async def connection(self) -> None:
        async with websockets.connect(
            self.ws_url,
            additional_headers={"Authorization": f"Bearer {self.secret}"},
            compression=None,
            open_timeout=10,
            close_timeout=2,
        ) as web:
            reader = asyncio.create_task(self.read(web))
            try:
                self.open = True
                while not reader.done():
                    try:
                        since, message = await asyncio.wait_for(self.waiting.get(), 1)
                    except TimeoutError:
                        if self.idle():
                            return
                        continue
                    if time.monotonic() - since > TOO_OLD:
                        self.start_afresh()
                        continue
                    async with asyncio.timeout(TOO_OLD):
                        await web.send(message)
                raise ConnectionError("closed")
            finally:
                self.open = False
                reader.cancel()

    async def read(self, web) -> None:
        try:
            async for _ in web:
                pass
        except websockets.ConnectionClosed:
            pass


class Copy:
    """What one call sends while someone listens to it."""

    def __init__(self, line: Line, job: dict, call) -> None:
        self.line, self.call, self.job_id, self.group = line, call, job["id"], job["meta"]["callId"]
        # The same person may be rung again within minutes: someone who listened to the last call does not hear this one.
        self.earlier = job["meta"].get("listenJoin")
        self.until, self.join, self.ended = 0.0, None, False
        self.sent: list[int] | None = None    # how much of each line of the transcript was sent. None: they get it all first

    def asked(self, until: str | None, join: str | None) -> None:
        self.until, self.join = 0.0, join
        if until and not (join and join == self.earlier):
            try:
                when = datetime.fromisoformat(until)
            except ValueError:
                return
            self.until = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()

    def send(self, data: bytes | dict) -> None:
        self.line.send(self.group, data)

    def send_so_far(self) -> None:
        for message in so_far(self.call.transcript):
            self.send(message)
        self.sent = [len(line["text"]) for line in self.call.transcript]

    def send_words(self) -> None:
        # Both can talk at once, so an earlier line may still grow.
        self.sent += [0] * (len(self.call.transcript) - len(self.sent))
        for n, line in enumerate(self.call.transcript):
            new = line["text"][self.sent[n]:]
            self.sent[n] = len(line["text"])
            if new:
                for text in cut(new, LARGEST - 60):
                    self.send({"kind": "text", "who": line["who"], "text": text})

    async def run(self) -> None:
        call, line = self.call, self.line
        number = join = greet_at = last = None
        at, words_at = 0, 0.0
        while True:
            over, now = self.ended or call.over.is_set(), time.monotonic()
            listened = time.time() < self.until
            if listened:
                line.want()
            if not listened or not line.open or not (call.recorder or over):
                if over:
                    return
                number = None
                await asyncio.sleep(0.1 if listened else 0.3)
                continue
            begin = call.recorder.start if call.recorder else now
            ready = int((now - begin - phone.LISTEN_DELAY) * phone.RATE)
            if number != line.number:
                number, join, at, words_at, greet_at = line.number, self.join, max(0, ready), now, now + JOINING
                self.sent = None
            elif join != self.join:
                join, greet_at = self.join, greet_at or now + JOINING
            if over:  # she says goodbye in the last second: send up to the end, not a moment less
                last = int((now - begin) * phone.RATE) if last is None else last
                ready = min(ready, last)
            else:     # late phone sound: wait a little for it instead of sending a hole
                ready = min(ready, max(len(call.recorder.tracks["them"]) // 2, ready - phone.LONGEST_WAIT * phone.RATE))
            while call.recorder and at + STEP <= ready:
                self.send(mix(call.recorder.piece(at, at + STEP)))
                at += STEP
            finished = over and at + STEP > last
            if self.sent is not None and (now >= words_at or finished):
                self.send_words()
                words_at = now + WORDS_EVERY
            if greet_at and (now >= greet_at or finished):
                self.send_so_far()
                greet_at = None
            if finished:
                return self.send({"kind": "end"})
            await asyncio.sleep(0.05)


class Listening:
    def __init__(self, backend_url: str | None = None, secret: str | None = None) -> None:
        self.line, self.copies, self.complained = None, {}, False
        try:
            self.line = Line(backend_url, secret) if (backend_url and secret) else None
        except Exception:
            print("listening live is off: BACKEND_INTERNAL_URL / CALL_INTERNAL_SECRET invalid", flush=True)

    def follow(self, job: dict, call) -> None:
        """From now on this call can be listened to."""
        if self.line:
            copy = self.copies[job["id"]] = Copy(self.line, job, call)
            copy.task = asyncio.create_task(self.copy(copy))

    def over(self, job: dict) -> None:
        """Also for a call that failed and never said so itself."""
        if copy := self.copies.get(job["id"]):
            copy.ended = True

    async def copy(self, copy: Copy) -> None:
        try:
            await copy.run()
        except Exception as exc:
            print("listening live: stopped for one call:", copy.group, type(exc).__name__, flush=True)
        finally:
            if self.copies.get(copy.job_id) is copy:
                del self.copies[copy.job_id]

    async def look(self, pool) -> None:
        """Who listens now? One question for all calls. Without an answer, listening ends by itself at its time."""
        try:
            async with asyncio.timeout(20):
                rows = await store.listeners(pool, list(self.copies))
            for row in rows:
                if copy := self.copies.get(row["id"]):
                    copy.asked(row["until"], row["joined"])
            self.complained = False
        except Exception as exc:
            if not self.complained:
                print("listening live: cannot see who listens:", type(exc).__name__, flush=True)
            self.complained = True

    async def run(self, pool, stopping: asyncio.Event) -> None:
        if not self.line:
            return
        line = asyncio.create_task(self.line.run())
        try:
            while self.copies or not stopping.is_set():
                if self.copies:
                    await self.look(pool)
                await asyncio.sleep(CHECK)   # also long enough for the last messages to leave
        finally:
            line.cancel()
            await asyncio.gather(line, return_exceptions=True)


live = Listening(os.environ.get("BACKEND_INTERNAL_URL"), os.environ.get("CALL_INTERNAL_SECRET"))
