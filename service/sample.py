"""A short example conversation for an agent, so people can hear how it sounds before choosing it.

The doctor's lines are fixed recordings (service/sample/). Keya is the real voice model with this agent's own voice,
personality and speaking settings, so what is heard is what the agent does. The doctor and the event are invented.
"""
import array
import asyncio
import base64
import json
import os
import time
from pathlib import Path

import lameenc
import websockets

from server import gemini_cost

from . import money
from .gemini import Google
from .talk import begins_in, build_prompt, policy

import phone

RATE = 24_000
LONGEST = 100          # seconds
QUIET = 1.0            # the doctor answers when she has been silent this long
HERE = Path(__file__).parent / "sample"
PROMPT = (Path(__file__).parent / "prompt.txt").read_text(encoding="utf-8")
FIELDS = [
    {"key": "coming", "label": "Are they coming, and on which of the two days", "type": "text", "required": True},
    {"key": "travel", "label": "From which city and by what they travel", "type": "text", "required": True},
    {"key": "hotel", "label": "Needs hotel", "type": "yes_no", "required": True},
]
SAID = ("You are calling {name}, a speaker at Onco Update, to ask whether they are coming and to arrange their travel. "
        "The event is on 12 and 13 March 2027 in Hotel Lotus, Mumbai. Ask only the three questions, in the given order.")


def instructions(agent: dict) -> str:
    config = {"fields": FIELDS, "agent": agent, "spoken_name": "Onco Update", "prompt": SAID}
    text = build_prompt(PROMPT, config=config, person={"name": "Dr. Rao", "short": "Dr. Rao", "details": {"Role": "Speaker"}}, answers={}, test=False)
    return text + policy(agent.get("style") or {}) + "\n\nThis call has no tools. When it is over, only say goodbye."


def louder(pcm: bytes) -> int:
    return max(map(abs, array.array("h", pcm[:len(pcm) // 2 * 2])), default=0)


class GPT:
    """What the example needs from a voice company. gemini.py has the same for Google."""

    def __init__(self, key: str) -> None:
        self.key = key

    def connect(self):
        return websockets.connect(phone.GPT_URL, additional_headers={"Authorization": f"Bearer {self.key}"}, max_size=None, open_timeout=20)

    async def start(self, model, agent: dict, words: str, begin: str) -> None:
        await model.send(json.dumps({"type": "session.start", "session": {
            "model": agent["model"], "instructions": words,
            "speech_eagerness": (agent.get("style") or {}).get("reply_timing", "low"),
            "audio": {"format": {"type": "audio/pcm", "rate": RATE}, "output": {"voice": agent["voice"]}}}}))
        first = json.loads(await asyncio.wait_for(model.recv(), 20))
        if first["type"] != "session.started":
            raise RuntimeError(str((first.get("error") or {}).get("message"))[:200].replace(self.key, "***"))
        await model.send(json.dumps({"type": "session.instructions.append", "delegation_id": None, "content": begin}))

    def hear(self, pcm: bytes) -> str:
        return json.dumps({"type": "session.input_audio.append", "audio": base64.b64encode(pcm).decode()})

    def read(self, event: dict):
        if event["type"] == "session.output_audio.delta":
            yield "sound", base64.b64decode(event["delta"])
        elif event["type"] == "session.output_transcript.delta":
            yield "words", event["delta"]
        elif event["type"] == "error":
            raise RuntimeError(str(event.get("error"))[:200].replace(self.key, "***"))

    async def end(self, model) -> None:
        await model.send(json.dumps({"type": "session.close"}))


async def talk(agent: dict, side) -> tuple[bytes, list[str]]:
    """Both sides on one track, as 16 bit sound, and what she said."""
    lines = [p.read_bytes() for p in sorted(HERE.glob(f"{begins_in(agent.get('style') or {})}_*.pcm"))]
    track, words = array.array("h"), []
    waiting = bytearray()       # the doctor's sound still to be sent
    her_end = 0.0               # when her last loud sound ends, on the track's clock
    spoke = False               # she has said something since the doctor's last line

    def put(pcm: bytes, at: float) -> None:
        sound, start = array.array("h", pcm), int(at * RATE)
        if len(track) < start + len(sound):
            track.extend([0] * (start + len(sound) - len(track)))
        for i, v in enumerate(sound, start):
            track[i] = max(-32768, min(32767, track[i] + v))

    async with side.connect() as model:
        await side.start(model, agent, instructions(agent), (
                                     "They have picked up, you have asked for them by name, and they have said yes. Begin now with step 2 of your OPENING."))
        began = time.monotonic()
        now = lambda: time.monotonic() - began

        async def listen() -> None:
            nonlocal her_end, spoke
            cursor = 0.0
            async for raw in model:
                message = json.loads(raw)
                money.used("google", gemini_cost(message.get("usageMetadata") or {}))      # OpenAI sends none: its time counts, see below
                for kind, what in side.read(message):
                    if kind == "words":
                        words.append(what)
                        continue
                    cursor = max(cursor, now())
                    put(what, cursor)
                    cursor += len(what) / 2 / RATE
                    if louder(what) > 600:
                        her_end, spoke = cursor, True

        async def microphone() -> None:
            step, due = RATE // 50 * 2, time.monotonic()
            while True:
                piece = bytes(waiting[:step])
                del waiting[:step]
                await model.send(side.hear(piece.ljust(step, b"\0")))
                due += 0.02
                await asyncio.sleep(max(0, due - time.monotonic()))

        async def doctor() -> None:
            nonlocal spoke
            for line in lines:
                while not (spoke and now() - her_end > QUIET):
                    await asyncio.sleep(0.03)
                spoke = False
                words.append(f"\n[line {len(line) / 2 / RATE:.1f}s]\n")
                put(line, now())
                waiting.extend(line)
                await asyncio.sleep(len(line) / 2 / RATE)
            while not (spoke and now() - her_end > 2.5):    # her goodbye
                await asyncio.sleep(0.05)

        tasks = [asyncio.create_task(f()) for f in (doctor, listen, microphone)]
        done, _ = await asyncio.wait(tasks, timeout=LONGEST, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await side.end(model)
        if isinstance(side, GPT):
            money.used("openai", now() * phone.GPT_PRICE_PER_SECOND)
        for task in done:
            if not task.cancelled() and task.exception():
                raise task.exception()
        if not done:
            raise RuntimeError(f"the example did not finish in {LONGEST} seconds")
    return track[:int((her_end + 0.4) * RATE)].tobytes(), "".join(words).splitlines()


def mp3(pcm: bytes) -> bytes:
    maker = lameenc.Encoder()
    maker.set_bit_rate(48)
    maker.set_in_sample_rate(RATE)
    maker.set_channels(1)
    maker.set_quality(3)
    maker.silence()
    return bytes(maker.encode(pcm)) + bytes(maker.flush())


async def make_missing(pool, store, stopping: asyncio.Event) -> None:
    """One agent after the other. A new or changed agent has its example about a minute later."""
    while not stopping.is_set():
        try:
            agent = await asyncio.wait_for(store.agent_without_sample(pool), 30)
            google = bool(agent) and agent["provider"] == "google"
            if agent and (key := os.environ.get("GEMINI_API_KEY" if google else "VOICE_OPENAI_API_KEY")):
                sound, error = None, None
                for _ in range(2):
                    try:
                        sound = await asyncio.to_thread(mp3, (await talk(dict(agent), Google(key) if google else GPT(key)))[0])
                        break
                    except Exception as exc:
                        error = f"{type(exc).__name__}: {exc}".replace(key, "***")[:200]
                saved = await asyncio.wait_for(store.save_sample(pool, agent, sound, None if sound else error), 30)
                print("example for agent", agent["id"], "made" if sound and saved else error or "is already out of date", flush=True)
                continue
        except Exception as exc:
            print("examples:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), 5)
        except TimeoutError:
            pass
