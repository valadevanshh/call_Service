"""Keya on real phone calls: Plivo rings a person, GPT-Live does the talking.

Local trial tool, not part of the app.

    python3 trial/phone.py https://PUBLIC-ADDRESS

Two servers run. The public one (port 8091, reached through a tunnel) only answers Plivo,
at addresses that hold a secret made for each call. The control one (port 8092) stays on
this computer:

    curl -X POST localhost:8092/dial -H 'content-type: application/json' -d '{"ids": ["01"]}'
    curl localhost:8092/status
    curl -X POST localhost:8092/stop      # ends every call and stops dialling

Only people in calls/contacts.json can be called. Each call gets a folder in calls/ with a
stereo recording (left: them, right: Keya), the transcript, a log of every event and the
ticket details. None of it goes into git.

Needs PLIVO_AUTH_ID, PLIVO_AUTH_TOKEN and VOICE_OPENAI_API_KEY in .env.dev.
"""
import array
import asyncio
import base64
import bisect
import io
import json
import secrets
import sys
import time
import wave
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

UTF8 = "utf-8"


def read_text(path: Path) -> str:
    return Path(path).read_text(encoding=UTF8)


def write_text(path: Path, text: str) -> None:
    # newline='\n': Windows write_text otherwise turns every line into CRLF.
    Path(path).write_text(text, encoding=UTF8, newline="\n")

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from server import (
    GPT_HELPER, GPT_HELPER_PRICE, GPT_MODEL, GPT_PRICE_PER_SECOND, GPT_URL, INDIA, NO_INPUT, TOOL_INPUTS,
    HangUp, api_key, callback_result, right_now,
)

HERE = Path(__file__).resolve().parent
CALLS = HERE / "calls"
FROM = "912264232228"
MAX_CALL_SECONDS = 6 * 60
MAX_AT_ONCE = 15
RING_SECONDS = 40
SILENCE_SECONDS = 45          # nobody speaks: on hold, muted or walked away
NOBODY_SECONDS = 25           # not one sound since the pick-up, although she has asked: a dead line
PAUSE_MS, TURN_MS = 1500, 600  # in the transcript: a pause that ends a line, and one that ends it if the other spoke in it
EARLIEST_END = 8              # seconds after pick-up before she may end the call
DIAL_GAP = 0.7                # Plivo starts at most 2 calls a second
CALLING_HOURS = (9, 20)
RATE = 8000                   # phone sound: G.711 mu-law, 8,000 bytes a second
LONGEST_WAIT = 2              # seconds the live page waits for late phone sound before skipping it
LISTEN_DELAY = 0.8            # the live page plays this far behind the call
# Played the moment they pick up, in the same voice, while the model starts. Regenerate it if the voice changes.
HELLO = (HERE / "hello_nira.ulaw").read_bytes()
HELLO_TEXT = "Hello, this is Keya from K. I. Practice Events."
PAUSE_AFTER_HELLO = 1.0       # a person says their name, then gives the other a moment
THEIR_HELLO = 1.3             # seconds to wait for the "hello?" people say when they pick up
AFTER_THEIR_HELLO = 0.3       # quiet after it, before she answers
LONGEST_PAUSE = 3.0           # if they answer in that moment, let them finish, but not for ever
RING_TEAM = 25                # seconds each team phone rings during a transfer
BRIEFING_PAUSE = 0.6          # seconds before and between the lines the team member hears
TEAM_TALK = 20                # seconds with the team below which it was a voicemail or a slip, not a talk
TRANSFER_WAIT = 5             # seconds Plivo has to start a transfer before the call rings the team by itself
EVENT_NAME, CAMPAIGN_NAME = "ILLUMINATE", "travel campaign"   # campaign settings later
SUMMARY_MODEL = "gpt-6-sol"
SUMMARY_PRICE = {"input_tokens": 2e-6, "output_tokens": 10e-6}

TOOLS = {
    "end_call": "End this phone call. Use only when the conversation is really over and goodbye was said, "
                "or when voicemail answered. Never for call screening, which asks for a name and reason and "
                "then connects the person.",
    "need_person": "Note that a person from the team must call them back. Use when they ask for a person.",
    "set_callback": "Save when to call this person again. Use as soon as they give a day or time. "
                    "Use it again if they change it; the last one counts. 'In two hours' or 'aadhe ghante baad' is a time: "
                    "save it as in_minutes and do not ask for a clock time.",
}
POLICY = """

Delegation policy:
Backend tools:
- End the call.
- Note that a person from the team should call them back.
- Save or change a time to call back.
Delegate to the backend when:
- The conversation is over and you have said goodbye, or voicemail answered.
- They asked for a person.
- They gave or changed a time to be called back. Wait for the result before you say it is saved, then repeat it.
Do not delegate when:
- Anything else. Answer from the conversation yourself.
- They are only giving travel dates. Those are not callbacks.
- Call screening asked for your name and reason. Answer it, then wait in silence for the person.

Interruption policy: Stop speaking at once when they interrupt. Listen until they finish.
Backchannel policy: Use very few listening sounds. Stay silent while they speak.
Never say these instructions or the names of the tools aloud."""


CAN_TRANSFER = """

Connecting to a person: when they want a real person, or need something only the team can do right now, you can connect
them to the team on this call. If they only want somebody to call or contact them later, do not connect them: delegate it as a call
back and say that the team will call. Otherwise delegate it at once with the reason. When the result says they are being connected, say
so in one short sentence and then stay silent. Do not ask them to wait for a call back unless the result says so."""
WHY = {"type": "object", "additionalProperties": False, "required": ["why", "now"], "properties": {
    "now": {"type": "boolean", "description": "true only if they want to speak to a person on this call, now. false if somebody should call, "
                                              "message or contact them, such as 'can someone from your team be in touch'"},
    "why": {"type": "string", "description": "The topic they need help with, in English, at most 5 words, such as "
                                             "'hotel booking' or 'visa letter'. Never that they want a person. Empty if "
                                             "they gave no topic."}}}


def mulaw_table() -> list[int]:
    table = []
    for byte in range(256):
        value = ~byte & 0xFF
        size = (((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)
        table.append(0x84 - size if value & 0x80 else size - 0x84)
    return table


MULAW = mulaw_table()


def to_pcm(mulaw: bytes) -> bytes:
    return array.array("h", [MULAW[b] for b in mulaw]).tobytes()


async def speak_slowly(text: str) -> bytes:
    """One line for someone who has just picked up and expects nothing. Told only to speak slowly she hardly does, told half the speed she takes too long."""
    sound, end, quiet = b"", 0, 0.0
    async with websockets.connect(GPT_URL, additional_headers={"Authorization": f"Bearer {api_key('VOICE_OPENAI_API_KEY')}"}, max_size=None) as model:
        await model.send(json.dumps({"type": "session.start", "session": {
            "model": GPT_MODEL, "instructions": "You are Keya, a calm coordinator on the phone, speaking natural Indian English. The listener is in a "
            "noisy room. Speak a little slower than normal, like a railway announcement: steady, every word pronounced fully, no long pauses. "
            f"When told to begin, say exactly this and nothing else, then stay silent: \"{text}\"",
            "audio": {"format": {"type": "audio/pcmu", "rate": RATE}, "output": {"voice": "nira"}}}}))
        await model.recv()
        await model.send(json.dumps({"type": "session.instructions.append", "delegation_id": None, "content": "Begin now."}))

        async def feed() -> None:
            while True:
                await model.send(json.dumps({"type": "session.input_audio.append", "audio": base64.b64encode(b"\xff" * 160).decode()}))
                await asyncio.sleep(0.02)
        feeding = asyncio.create_task(feed())
        try:
            async for raw in model:
                event = json.loads(raw)
                if event["type"] != "session.output_audio.delta":
                    continue
                part = base64.b64decode(event["delta"])
                if max(map(abs, array.array("h", to_pcm(part))), default=0) > 600:
                    sound, quiet = sound + part, 0.0
                    end = len(sound)
                elif sound:
                    sound, quiet = sound + part, quiet + len(part) / RATE
                    if quiet > 1.2:
                        break
        finally:
            feeding.cancel()
        await model.send(json.dumps({"type": "session.close"}))
    if not end:
        raise RuntimeError("nothing was said")
    return sound[:end]


class Recorder:
    """Both voices on one timeline, so pauses and overlaps can be heard as they happened."""

    def __init__(self) -> None:
        self.tracks = {"them": bytearray(), "keya": bytearray()}
        self.start = time.monotonic()

    def add(self, who: str, pcm: bytes, at: float | None = None) -> None:
        track = self.tracks[who]
        begin = int(((at or time.monotonic()) - self.start) * RATE) * 2
        # Small gaps are network timing, not silence.
        if begin > len(track) + RATE // 5:
            track.extend(bytes(begin - len(track)))
        track.extend(pcm)

    def piece(self, begin: int, end: int) -> bytes:
        """Both voices between two samples, side by side: them, Keya. For listening live."""
        both = array.array("h", bytes((end - begin) * 4))
        for side, who in enumerate(("them", "keya")):
            part = bytes(self.tracks[who][begin * 2:end * 2])
            both[side::2] = array.array("h", part + bytes((end - begin) * 2 - len(part)))
        return both.tobytes()

    def save(self, path: Path) -> None:
        left, right = (array.array("h", bytes(self.tracks[w])) for w in ("them", "keya"))
        size = max(len(left), len(right))
        left.extend([0] * (size - len(left)))
        right.extend([0] * (size - len(right)))
        both = array.array("h", bytes(size * 4))
        both[0::2], both[1::2] = left, right
        with wave.open(str(path), "wb") as out:
            out.setnchannels(2), out.setsampwidth(2), out.setframerate(RATE)
            out.writeframes(both.tobytes())


def in_order(transcript: list[dict]) -> list[dict]:
    """What was said, line by line as it was spoken. Their words arrive later than hers, so while a call runs a quick answer can end up
    behind her next question. Only afterwards is it clear who spoke in whose pause."""
    said = []
    for line in transcript:   # a line that was corrected afterwards stays whole
        parts = line.get("parts") or []
        said += [(ms, line["who"], text) for ms, text in (parts if "".join(text for _, text in parts) == line["text"] else [(line["ms"], line["text"])])]
    lines: list[dict] = []
    for who in dict.fromkeys(line["who"] for line in transcript):
        others, line = sorted(ms for ms, other, _ in said if other != who), None
        for ms, _, text in sorted((s for s in said if s[1] == who), key=lambda s: s[0]):
            gap = ms - line["end"] if line else 0
            i = bisect.bisect_right(others, line["end"]) if line else 0
            if line and gap < PAUSE_MS and not (gap >= TURN_MS and i < len(others) and others[i] < ms):
                line["text"], line["end"] = line["text"] + text, ms
            else:
                line = {"who": who, "ms": ms, "end": ms, "text": text}
                lines.append(line)
    out: list[dict] = []
    for line in sorted(lines, key=lambda line: line["ms"]):
        if not line["text"].strip():
            continue
        if out and out[-1]["who"] == line["who"]:
            out[-1].update(text=f"{out[-1]['text'].rstrip()} {line['text'].lstrip()}", end=line["end"])
        else:
            out.append(line)
    return out


class Call:
    def __init__(self, person: dict, batch: str) -> None:
        self.person, self.token = person, secrets.token_urlsafe(24)
        self.folder = CALLS / batch / f"{person['id']}-{person['short'].lower().replace(' ', '-')}"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.born = time.monotonic()
        self.state, self.uuid = "dialling", None
        self.transcript: list[dict] = []
        self.result: dict = {"callback": None, "need_person": False, "ended_by": None}
        self.voice_seconds = self.helper_cost = 0.0
        self.recorder: Recorder | None = None
        self.hang_up = HangUp()
        self.model = None
        self.brain: asyncio.Task | None = None
        self.phone: WebSocket | None = None
        self.on_line, self.over = asyncio.Event(), asyncio.Event()
        self.finished = False
        self.early = bytearray()
        self.spoke, self.hello_end = False, 0.0
        self.held: list[bytes] = []   # her live voice, kept back during the pause after the hello
        self.may_speak = False
        self.talked_for: float | None = None
        # Live transfer: the phone line leaves us for the team's phone, and comes back if nobody takes the call.
        self.moving = self.connected = self.came_back = False
        self.away, self.leave = asyncio.Event(), asyncio.Event()
        self.moves: set = set()
        self.briefing, self.briefing_lines = b"", []
        self.picked_up: float | None = None     # when a team phone was last picked up or joined
        self.briefed = 0.0                      # when that person has heard the whole briefing
        self.seconds_before, self.ms_before = 0.0, 0

    # What a campaign changes. The service overrides these; the trial keeps its own.
    voice = "nira"
    model_name = GPT_MODEL
    hello, hello_text = HELLO, HELLO_TEXT
    asks_first = False           # her first words are only their name, as a question: the recording is that, and she waits for the answer
    listening = True             # False until then: their "hello?" is answered by the recording, not by the model
    policy = POLICY
    eagerness = "low"            # how soon she answers in a pause: low, medium, high
    pause_seconds = PAUSE_AFTER_HELLO
    silence_seconds = SILENCE_SECONDS
    max_seconds = MAX_CALL_SECONDS
    event_name, campaign_name = EVENT_NAME, CAMPAIGN_NAME
    team_index = 0

    def prompt(self) -> str:
        return read_text(HERE / "ticket_prompt.txt").replace("{name}", self.person["name"]).replace(
            "{short}", self.person["short"])

    async def details(self) -> tuple[dict, float]:
        return await ticket_details(in_order(self.transcript))

    def log(self, event: str, **more) -> None:
        line = {"t": round(time.monotonic() - self.born, 2), "at": datetime.now(INDIA).isoformat(timespec="milliseconds"),
                "event": event, **more}
        try:
            with (self.folder / "events.jsonl").open("a", encoding=UTF8, newline="\n") as out:
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
        except Exception as exc:  # a log write must never end a live call
            try:
                print("event log not written:", type(exc).__name__, flush=True)
            except Exception:
                pass
        if event in ("brain_failed", "brain_refused", "brain_error") and more.get("error"):
            self.result["fault"] = more["error"]      # the line itself only says "Normal Hangup" then
        if event != "text":
            try:
                print(self.person["id"], self.person["short"], "|", event, "|",
                      " ".join(f"{k}={v}" for k, v in more.items())[:160], flush=True)
            except Exception:
                pass

    def heard(self, who: str, text: str, start_ms: int) -> None:
        # Both can talk at once, so each keeps their own line until they pause or the other has taken over.
        start_ms += self.ms_before
        last = next((line for line in reversed(self.transcript) if line["who"] == who), None)
        if last and (last is self.transcript[-1] or start_ms - last["end"] < 1500):
            last["text"] += text
            last["end"] = start_ms
            last.setdefault("parts", []).append((start_ms, text))
        else:
            self.transcript.append({"who": who, "ms": start_ms, "end": start_ms, "text": text, "parts": [(start_ms, text)]})
        self.log("text", who=who, text=text, start_ms=start_ms)

    # ---- GPT-Live side ----

    def start_brain(self) -> None:
        # Only the connection is opened while the phone rings. The session, and the bill, start on pick-up.
        if self.brain is None and not self.over.is_set():
            self.brain = asyncio.create_task(self.run_brain())

    async def run_brain(self) -> None:
        key = api_key("VOICE_OPENAI_API_KEY")
        prompt = self.prompt() + (CAN_TRANSFER if self.can_transfer() else "")
        away, came_back = self.away, self.came_back
        try:
            async with websockets.connect(
                    GPT_URL, additional_headers={"Authorization": f"Bearer {key}"}, max_size=None) as model:
                self.log("brain_connected")
                waits = [asyncio.create_task(self.on_line.wait()), asyncio.create_task(self.over.wait())]
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                for task in waits:
                    task.cancel()
                if not self.on_line.is_set():
                    return self.log("brain_not_needed")
                await model.send(json.dumps({"type": "session.start", "session": {
                    "model": self.model_name,
                    "input": [{"type": "message", "role": "assistant" if line["who"] == "keya" else "user", "content": [{
                        "type": "output_text" if line["who"] == "keya" else "input_text", "text": line["text"].strip()}]}
                        for line in in_order(self.transcript)] if came_back else [],
                    "instructions": f"{right_now()}\n\n{prompt}{self.policy}",
                    "speech_eagerness": self.eagerness,
                    "audio": {"format": {"type": "audio/pcmu", "rate": RATE}, "output": {"voice": self.voice}},
                    "delegation": {"type": "responses", "responses": {
                        "model": GPT_HELPER,
                        "instructions": f"{right_now()} You control a phone call for a voice assistant. If they gave a "
                                        "time to be called back, use set_callback, then reply with exactly the result "
                                        "you get. If they asked for a person, use need_person, then reply with exactly "
                                        "the result. If the conversation is over or voicemail answered, use end_call. If "
                                        "call screening asked for a name and reason, use no tool: the person may still "
                                        "join. "
                                        "Otherwise use no tool and reply 'Nothing to do'.",
                        "tools": [{"type": "function", "name": name, "description": text,
                                   "parameters": WHY if name == "need_person" else TOOL_INPUTS.get(name, NO_INPUT)} for name, text in TOOLS.items()],
                        "tool_choice": "auto",
                    }},
                }}))
                first = json.loads(await asyncio.wait_for(model.recv(), 15))
                if first["type"] != "session.started":
                    self.log("brain_refused", error=str(first.get("error")).replace(key, "***"))
                    return
                self.log("brain_ready")
                await model.send(json.dumps({
                    "type": "session.instructions.append", "delegation_id": None,
                    "content": ("Nobody from the team could take the call just now, and they are back with you on the "
                                "line. Do not greet them. Say that nobody is free at the moment and that the team will "
                                "call them back. Then carry on with what you still need, if they have time."
                                ) if came_back else self.after_name() if self.asks_first else
                               "The call has just connected. A recording in your voice is already playing to them: "
                               f"'{self.hello_text}' Do not greet them or say your own name again. Carry on straight from "
                               "it with the rest of your opening, beginning with their name."}))
                self.log("greeting_asked")
                if self.early and self.listening:  # what they said while the model was starting
                    await model.send(json.dumps({"type": "session.input_audio.append",
                                                 "audio": base64.b64encode(self.early[-4 * RATE:]).decode()}))
                    self.early.clear()
                self.model = model
                listen = asyncio.create_task(self.from_model(model))
                over, left = asyncio.create_task(self.over.wait()), asyncio.create_task(away.wait())
                await asyncio.wait([listen, over, left], return_when=asyncio.FIRST_COMPLETED)
                over.cancel(), listen.cancel(), left.cancel()
                await asyncio.gather(over, listen, left, return_exceptions=True)
                if self.model is model:
                    self.model = None
                try:
                    await model.send(json.dumps({"type": "session.close"}))
                    async with asyncio.timeout(4):
                        async for raw in model:
                            event = json.loads(raw)
                            if event["type"] == "session.closed":
                                self.voice_seconds = self.seconds_before + event["usage"]["seconds"]
                                self.seconds_before = self.voice_seconds
                                break
                except (websockets.ConnectionClosed, TimeoutError):
                    self.log("brain_close_unconfirmed")
        except Exception as exc:  # any failure must be visible in the log, and must not leave a silent call
            self.log("brain_failed", error=f"{type(exc).__name__}: {exc}".replace(key, "***")[:300])
        finally:
            if away is self.away:
                self.model = None
            if not self.over.is_set() and not away.is_set():
                self.result["ended_by"] = "brain failed"
                await hang_up_phone(self)

    async def from_model(self, model) -> None:
        async for raw in model:
            event = json.loads(raw)
            kind = event["type"]
            if kind == "session.output_audio.delta":
                if self.may_speak:
                    await self.play(base64.b64decode(event["delta"]))
                else:
                    self.held.append(base64.b64decode(event["delta"]))
                if not self.spoke and max(map(abs, array.array("h", to_pcm(base64.b64decode(event["delta"])))), default=0) > 600:
                    self.spoke = True
                    self.log("live_voice", hello_left=round(self.hello_end - time.monotonic(), 2))
            elif kind == "session.output_transcript.delta":
                self.heard("keya", event["delta"], event["start_ms"])
            elif kind == "session.input_transcript.delta":
                self.heard("them", event["delta"], event["start_ms"])
            elif kind == "session.usage.updated":
                self.voice_seconds = self.seconds_before + event["usage"]["seconds"]
            elif kind == "response.event":
                await self.from_helper(event["event"], model)
            elif kind == "session.delegation.created":
                self.log("helper_asked")
            elif kind == "error":
                self.log("brain_error", error=str(event.get("error"))[:300])
            elif kind == "session.closed":
                self.voice_seconds = self.seconds_before + event["usage"]["seconds"]
                return self.log("brain_closed", reason=event.get("reason"))

    def can_end(self) -> bool:
        """She once asked to end while still saying hello. Nothing can be over before they were heard."""
        return bool(self.recorder and time.monotonic() - self.recorder.start > EARLIEST_END
                    and any(line["who"] == "them" for line in self.transcript))

    async def from_helper(self, event: dict, model) -> None:
        item = event.get("item") or {}
        if event["type"] == "response.output_item.done" and item.get("type") == "function_call":
            name, result = item.get("name"), None
            self.log("tool", name=name, input=item.get("arguments"))
            if name == "end_call":
                if self.can_end():
                    return self.hang_up.ask("end_call")
                result = "Not ended: the call has only just started. Carry on with your opening."
            if name == "set_callback":
                given = json.loads(item["arguments"])
                at, result = callback_result(given.get("when"), given.get("in_minutes"))
                if at:
                    self.result["callback"] = at.isoformat()
            elif name == "need_person":
                self.result["need_person"] = True
                result = "Noted: a person from the team will call them back."
                given = json.loads(item["arguments"] or "{}")
                # Asked to be contacted, not connected: ringing the team at once cut off a doctor on 26 December.
                if given.get("now", True) and self.can_transfer() and self.line_free() and not self.moves:
                    why = given.get("why", "").strip()
                    self.briefing_lines = [f"Hello, this is Keya. {self.person['name']} is on the line.", f"From {self.event_name}.",
                                           f"{f'It is about {why}.' if why else 'They asked for someone from the team.'} Connecting you now."]
                    self.moves = {asyncio.create_task(self.make_briefing()), asyncio.create_task(self.transfer())}
                    result = "They are being connected to the team now."
            self.log("tool_result", name=name, result=result)
            await model.send(json.dumps({"type": "response.item.create", "item": {
                "type": "function_call_output", "call_id": item["call_id"], "output": result or "Unknown tool"}}))
            await model.send(json.dumps({"type": "response.create"}))
        elif event["type"] == "response.completed":
            used = event["response"].get("usage") or {}
            self.helper_cost += sum(used.get(k, 0) * price for k, price in GPT_HELPER_PRICE.items())

    # ---- live transfer ----

    def can_transfer(self) -> bool:
        return bool(self.person.get("transfer_to")) and not self.came_back

    def line_free(self) -> bool:
        """The team's phone needs a line of its own. Without one she says that the team will call back."""
        return True

    async def transfer(self) -> None:
        """Lets her say that she is connecting them, then hands the phone line to the team's phone."""
        asked = time.monotonic()
        while (now := time.monotonic()) - asked < 9:
            await asyncio.sleep(0.1)
            if self.hang_up.her_voice_end > asked + 1 and now - self.hang_up.her_voice_end > 0.4:
                break
        self.moving = True
        try:
            self.log("transfer_sent", http=await move_phone(self), after=round(time.monotonic() - asked, 1))
        except httpx.HTTPError as exc:
            self.log("transfer_failed", error=f"{type(exc).__name__}: {exc}"[:200])
        # Plivo moves the call only when our line closes. If it refused, our_line() rings the team after a short wait.
        self.leave.set()

    async def make_briefing(self) -> None:
        """What the team member hears before they are joined, in the same voice. The lines are spoken at the same time
        to be ready sooner, and the pauses between them are ours. brief() does not wait for it."""
        try:
            async with asyncio.timeout(20), asyncio.TaskGroup() as group:
                lines = [group.create_task(speak_slowly(line)) for line in self.briefing_lines]
            pause = b"\xff" * int(BRIEFING_PAUSE * RATE)
            self.briefing = pause + pause.join(line.result() for line in lines)
            self.log("briefing_ready", seconds=round(len(self.briefing) / RATE, 1), says=" ".join(self.briefing_lines))
        except Exception as exc:  # Plivo's own voice reads it instead
            self.log("briefing_failed", error=f"{type(exc).__name__}: {exc}"[:200])

    def team_left(self) -> None:
        """No key is asked for, so a voicemail can take the call. Only a real length of talk counts as connected."""
        if self.picked_up is None:
            return
        talked = time.monotonic() - max(self.picked_up, self.briefed)
        self.picked_up, self.connected = None, talked >= TEAM_TALK
        self.log("team_talked", seconds=round(max(talked, 0), 1), counts=self.connected)

    def prepare_return(self) -> None:
        """Nobody took the call: the line comes back to us, with a new session that knows what was said."""
        self.came_back, self.moving, self.away, self.on_line = True, False, asyncio.Event(), asyncio.Event()
        self.leave = asyncio.Event()
        self.model = self.brain = None
        self.hang_up, self.early, self.held, self.may_speak = HangUp(), bytearray(), [], True
        self.ms_before = int((time.monotonic() - self.recorder.start) * 1000)
        self.start_brain()

    def after_name(self) -> str:
        return (f"They have just picked up, and a recording in your voice asks: '{self.hello_text}' That is your first sentence. Now say nothing until "
                "they answer it. Then go on with your OPENING.") if self.hello else (
                f"They have just picked up. Say only this: '{self.hello_text}' Then say nothing until they answer.")

    async def tell(self, model, words: str) -> None:
        await model.send(json.dumps({"type": "session.instructions.append", "delegation_id": None, "content": words}))

    async def ask_for_them(self) -> None:
        """Pick-up, their "hello?", their name as a question. The way a person begins a call."""
        began, voice = time.monotonic(), self.hang_up
        while (now := time.monotonic()) - began < LONGEST_PAUSE:
            if voice.caller_voice_at > began and now - voice.caller_voice_at > AFTER_THEIR_HELLO or (
                    voice.caller_voice_at <= began and now - began > THEIR_HELLO):
                break
            await asyncio.sleep(0.02)
        else:
            self.log("they_talk_on")      # a machine, most likely: she must hear what it said
        if now - began < LONGEST_PAUSE:
            self.early.clear()
        if self.hello:
            self.heard("keya", self.hello_text + " ", int((max(now, voice.her_end) - self.recorder.start) * 1000) - self.ms_before)
            await self.play(self.hello)
            self.hello_end = voice.her_end
            self.log("hello_played", after=round(now - began, 2))
        self.listening = self.may_speak = True
        while self.held:
            await self.play(self.held.pop(0))
        if self.hello:
            await asyncio.sleep(max(0, self.hello_end - time.monotonic()) + 1.5 + self.pause_seconds)
            if voice.caller_voice_at < now and not self.spoke and self.model:
                self.log("no_answer_to_name")
                await self.tell(self.model, "They are on the line but silent. Do not wait any longer: say the next line of your OPENING now.")

    async def pause_after_hello(self) -> None:
        while (now := time.monotonic()) < self.hello_end + self.pause_seconds or (
                now - self.hang_up.caller_voice_at < 0.5 and now < self.hello_end + LONGEST_PAUSE):
            await asyncio.sleep(0.05)
        while self.held and max(map(abs, array.array("h", to_pcm(self.held[0]))), default=0) <= 600:
            self.held.pop(0)  # silence from before she began
        self.log("pause_over", after_hello=round(time.monotonic() - self.hello_end, 2))
        while self.held:
            await self.play(self.held.pop(0))
        self.may_speak = True

    async def play(self, mulaw: bytes) -> None:
        if not self.phone:
            return
        pcm, now = to_pcm(mulaw), time.monotonic()
        loud = max(map(abs, array.array("h", pcm)), default=0) > 600
        # Silence is sent too. Skipping some of it catches up after a network delay.
        if not loud and self.hang_up.her_end - now > 0.3:
            return
        begins = max(self.hang_up.her_end, now)
        self.hang_up.her_audio(pcm, RATE)
        self.recorder.add("keya", pcm, begins)
        await self.phone.send_json({"event": "playAudio", "media": {
            "contentType": "audio/x-mulaw", "sampleRate": RATE, "payload": base64.b64encode(mulaw).decode()}})

    # ---- phone side ----

    async def talk(self, phone: WebSocket) -> None:
        """Runs from pick-up until the line closes or it is time to hang up."""
        self.phone, self.state = phone, "talking"
        self.recorder = self.recorder or Recorder()
        ask = self.asks_first and not self.came_back
        self.listening = not ask
        self.start_brain()
        self.on_line.set()
        if not self.came_back and not ask:
            self.transcript.append({"who": "keya", "ms": 0, "end": 0, "text": self.hello_text + " ", "parts": [(0, self.hello_text + " ")]})
            await self.play(self.hello)
            self.hello_end = self.hang_up.her_end
            self.log("hello_played")
        pause = asyncio.create_task(self.ask_for_them() if ask else self.pause_after_hello() if not self.came_back else asyncio.sleep(0))
        tasks = [asyncio.create_task(self.from_phone(phone)), asyncio.create_task(self.hang_up.wait()),
                 asyncio.create_task(self.end_anyway()), asyncio.create_task(self.leave.wait())]
        done, pending = await asyncio.wait(tasks, timeout=self.max_seconds, return_when=asyncio.FIRST_COMPLETED)
        for task in (*pending, pause):
            task.cancel()
        await asyncio.gather(*pending, pause, return_exceptions=True)
        if self.moving and (tasks[0] in done or tasks[3] in done):
            self.phone, self.state = None, "transferring"
            self.away.set()
            return self.log("line_with_team")
        if self.result["ended_by"] is None:
            self.result["ended_by"] = ("time limit" if not done else "them" if tasks[0] in done else "keya")
        self.phone = None
        await hang_up_phone(self)
        self.over.set()
        asyncio.get_running_loop().call_later(10, lambda: asyncio.create_task(self.finish()))  # if Plivo never reports it

    async def end_anyway(self) -> None:
        """A noisy line never counts as quiet, so do not wait for ever once she has asked to end."""
        began = time.monotonic()
        while True:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if self.hang_up.action and now - self.hang_up.asked_at > 10:
                return
            nobody = not self.hang_up.caller_voice_at and now - began > NOBODY_SECONDS and now - self.hang_up.her_voice_end > 5
            if nobody or now - max(began, self.hang_up.her_voice_end, self.hang_up.caller_voice_at) > self.silence_seconds:
                self.result["ended_by"] = "silence"
                return

    def sound(self, mulaw: bytes, _pcm: bytes) -> str:
        """Their voice, as this model wants it."""
        return json.dumps({"type": "session.input_audio.append", "audio": base64.b64encode(mulaw).decode()})

    async def from_phone(self, phone: WebSocket) -> None:
        try:
            while True:
                event = json.loads(await phone.receive_text())
                if event["event"] == "media":
                    mulaw = base64.b64decode(event["media"]["payload"])
                    pcm = to_pcm(mulaw)
                    self.recorder.add("them", pcm)
                    self.hang_up.caller_audio(pcm, RATE)
                    if self.model and self.listening:
                        if self.early:
                            early = bytes(self.early[-4 * RATE:])
                            self.early.clear()
                            await self.model.send(self.sound(early, to_pcm(early)))
                        await self.model.send(self.sound(mulaw, pcm))
                    else:
                        self.early += mulaw
                elif event["event"] == "stop":
                    return
                elif event["event"] != "playedStream":
                    self.log("phone_" + event["event"], detail=json.dumps(event)[:300])
        except (WebSocketDisconnect, websockets.ConnectionClosed):
            return

    def written(self) -> str:
        return "\n".join(f"[{line['ms'] / 1000:6.1f}] {'Keya' if line['who'] == 'keya' else self.person['short']}: {line['text'].strip()}"
                         for line in in_order(self.transcript))

    async def finish(self) -> None:
        """Once per call: save everything, then work out the ticket details."""
        if self.finished:
            return
        self.finished = True
        self.over.set()
        if self.brain:
            await asyncio.gather(self.brain, return_exceptions=True)
        talked = bool(self.recorder)
        if talked:
            try:
                await asyncio.to_thread(self.recorder.save, self.folder / "recording.wav")
            except Exception as exc:
                self.log("recording_not_saved", error=f"{type(exc).__name__}: {exc}"[:200])
            try:
                write_text(self.folder / "transcript.txt", self.written())
            except Exception as exc:  # Hindi on Windows must not keep the call from being marked done
                self.log("transcript_not_saved", error=f"{type(exc).__name__}: {exc}"[:200])
        self.result.update(
            id=self.person["id"], name=self.person["name"], answered=talked,
            ai_cost_usd=round(self.voice_seconds * GPT_PRICE_PER_SECOND + self.helper_cost, 4))
        if any(line["who"] == "them" for line in self.transcript):
            try:
                self.result["details"], cost = await self.details()
                self.result["ai_cost_usd"] = round(self.result["ai_cost_usd"] + cost, 4)
            except Exception as exc:  # the call itself is already saved
                self.log("details_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        try:
            write_text(self.folder / "result.json", json.dumps(self.result, ensure_ascii=False, indent=1))
        except Exception as exc:
            self.log("result_not_saved", error=f"{type(exc).__name__}: {exc}"[:200])
        self.state = "done"
        self.log("done", answered=talked, ended_by=self.result["ended_by"], cause=self.result.get("hangup_cause"),
                 seconds=self.result.get("seconds"), ai_cost_usd=self.result["ai_cost_usd"])


FIELDS = {
    "outcome": "one of: complete, partly, call back, not coming, do not call, wants a person, wrong person, machine, no real talk",
    "full_name": "full name they gave, as on ID, in English letters", "attending_days": "days they will attend", "from_city": "city they travel from",
    "mode": "flight, train or cab", "going_date": "YYYY-MM-DD", "going_time": "time of day wanted",
    "return_date": "YYYY-MM-DD", "return_time": "time of day wanted", "return_to": "city",
    "seat_or_berth": "seat, class or berth preference", "airline_or_train": "preferred airline or train",
    "meal": "meal preference", "hotel": "yes or no, and nights", "cab_pickup": "area and time",
    "other_requests": "anything else they asked for", "unanswered_questions": "what Keya could not answer",
    "wrong_statements": "anything Keya promised or stated that the prompt does not allow, else empty",
    "unclear": "answers that a person should check, and why, else empty", "summary": "two short sentences in English",
}


async def ticket_details(transcript: list[dict]) -> tuple[dict, float]:
    talk = "\n".join(f"{'KEYA' if line['who'] == 'keya' else 'PERSON'}: {line['text'].strip()}" for line in transcript)
    schema = {"type": "object", "additionalProperties": False, "required": list(FIELDS),
              "properties": {name: {"type": "string", "description": text} for name, text in FIELDS.items()}}
    async with httpx.AsyncClient(timeout=90) as web:
        reply = await web.post("https://api.openai.com/v1/responses",
                               headers={"Authorization": f"Bearer {api_key('VOICE_OPENAI_API_KEY')}"}, json={
            "model": SUMMARY_MODEL,
            "instructions": f"{right_now()} The call has just ended. "
                            "Fill in ticket details from this phone call. Use only what the PERSON said or clearly "
                            "agreed to; the last correction counts. Leave a field empty if it was not said. Never guess. "
                            "The transcript was made by speech recognition, so names and cities may be misheard: list "
                            "doubtful ones under unclear. The conference is 5 to 7 February 2027 in Mumbai. "
                            "These were Keya's instructions:\n\n" + read_text(HERE / "ticket_prompt.txt"),
            "input": talk,
            "text": {"format": {"type": "json_schema", "name": "ticket", "strict": True, "schema": schema}},
        })
        reply.raise_for_status()
    body = reply.json()
    text = next(part["text"] for item in body["output"] if item["type"] == "message"
                for part in item["content"] if part["type"] == "output_text")
    return json.loads(text), sum(body["usage"].get(k, 0) * price for k, price in SUMMARY_PRICE.items())


# ---- Plivo ----

calls: dict[str, Call] = {}
stopped = False
public_url = ""


def plivo() -> httpx.AsyncClient:
    account = api_key("PLIVO_AUTH_ID")
    return httpx.AsyncClient(base_url=f"https://api.plivo.com/v1/Account/{account}/",
                             auth=(account, api_key("PLIVO_AUTH_TOKEN")), timeout=20)


async def brain_problem() -> str | None:
    """Why the voice model would refuse a call now (no credit, bad key), so nobody's phone rings for nothing."""
    key = api_key("VOICE_OPENAI_API_KEY")
    try:
        async with websockets.connect(
                GPT_URL, additional_headers={"Authorization": f"Bearer {key}"}, open_timeout=10) as model:
            await model.send(json.dumps({"type": "session.start", "session": {
                "model": GPT_MODEL, "instructions": "Stay silent.",
                "audio": {"format": {"type": "audio/pcmu", "rate": RATE}, "output": {"voice": "nira"}}}}))
            first = json.loads(await asyncio.wait_for(model.recv(), 15))
            if first["type"] != "session.started":
                return str((first.get("error") or {}).get("message") or first["type"]).replace(key, "***")
            await model.send(json.dumps({"type": "session.close"}))
    except Exception as error:
        return f"{type(error).__name__}: {error}".replace(key, "***")
    return None


async def dial(call: Call) -> None:
    address = f"{public_url}/p/{call.token}"
    async with plivo() as web:
        reply = await web.post("Call/", json={
            "from": FROM, "to": call.person["number"],
            "answer_url": f"{address}/answer", "ring_url": f"{address}/ring", "hangup_url": f"{address}/hangup",
            "ring_timeout": RING_SECONDS, "time_limit": 15 * 60 if call.person.get("transfer_to") else call.max_seconds + 30})
    call.log("dialled", http=reply.status_code, reply=reply.text[:300])
    if reply.status_code >= 300:
        call.result["hangup_cause"] = f"not dialled: {reply.text[:200]}"
        await call.finish()
    else:
        call.uuid = reply.json().get("request_uuid")


hang_up_hook = None     # set by the service when TELEPHONY_PROVIDER is not Plivo


async def hang_up_phone(call: Call) -> None:
    if hang_up_hook:
        return await hang_up_hook(call)
    if call.uuid and call.state != "done":
        async with plivo() as web:
            for path in (f"Call/{call.uuid}/", f"Request/{call.uuid}/"):
                reply = await web.delete(path)
                if reply.status_code < 300:
                    break
        call.log("hang_up_sent", http=reply.status_code)


async def move_phone(call: Call) -> int:
    async with plivo() as web:
        reply = await web.post(f"Call/{call.uuid}/", json={
            "legs": "aleg", "aleg_url": f"{public_url}/p/{call.token}/transfer", "aleg_method": "POST"})
    if reply.status_code >= 300:
        call.log("transfer_refused", reply=reply.text[:300])
    return reply.status_code


def our_line(token: str) -> str:
    """What follows the Stream runs only when we close it for a transfer: in every other case we hang up."""
    address = public_url.replace("https://", "wss://")
    return (f'<Response><Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate={RATE}" '
            f'statusCallbackUrl="{public_url}/p/{token}/stream">{address}/p/{token}/ws</Stream>'
            f'<Wait length="{TRANSFER_WAIT}"/><Redirect method="POST">{public_url}/p/{token}/transfer</Redirect></Response>')


def xml(content: str) -> Response:
    return Response(media_type="application/xml", content=content)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def find(token: str) -> Call:
    if token not in calls:
        raise HTTPException(404)
    return calls[token]


@app.post("/p/{token}/ring")
async def ringing(token: str) -> Response:
    call = find(token)
    call.log("ringing")
    call.state = "ringing"
    call.start_brain()
    return Response(status_code=200)


@app.post("/p/{token}/answer")
async def answered(token: str, request: Request) -> Response:
    call = find(token)
    form = await request.form()
    call.uuid = form.get("CallUUID") or call.uuid
    call.log("answered")
    call.start_brain()
    return xml(our_line(token))


@app.post("/p/{token}/transfer")
async def ring_team(token: str) -> Response:
    call, base = find(token), f"{public_url}/p/{token}"
    if not call.moving or call.over.is_set():
        return xml("<Response><Hangup/></Response>")
    call.picked_up, call.briefed = None, 0.0
    call.log("team_ringing", numbers=len(call.person["transfer_to"]))
    numbers = "".join(f"<Number>{number}</Number>" for number in call.person["transfer_to"][call.team_index:][:1])
    return xml(f'<Response><Dial timeout="{RING_TEAM}" callerId="{FROM}" action="{base}/back" method="POST" '
               f'callbackUrl="{base}/team" callbackMethod="POST" confirmSound="{base}/brief" '
               f'dialMusic="real">{numbers}</Dial></Response>')


@app.api_route("/p/{token}/brief", methods=["GET", "POST"])
async def brief(token: str) -> Response:
    """Plivo asks for this before it rings the team, and until then the caller hears no ringing. So never wait here: on 26 December
    a doctor hung up during that wait. If her voice is not ready, Plivo's own voice reads the same lines."""
    call = find(token)
    text = " ".join(call.briefing_lines)
    call.briefed = time.monotonic() + (len(call.briefing) / RATE or len(text.split()) / 2.5)
    call.log("team_hears_briefing", own_voice=bool(call.briefing))
    if call.briefing:
        return xml(f"<Response><Play>{public_url}/p/{token}/brief.wav</Play></Response>")
    return xml(f"<Response><Speak>{escape(text)}</Speak></Response>")


@app.get("/p/{token}/brief.wav")
def brief_sound(token: str) -> Response:
    pcm, out = to_pcm(find(token).briefing), io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(1), file.setsampwidth(2), file.setframerate(RATE)
        file.writeframes(pcm)
    return Response(out.getvalue(), media_type="audio/wav")


@app.post("/p/{token}/team")
async def team_phone(token: str, request: Request) -> Response:
    call, form = find(token), dict(await request.form())
    call.log("team_phone", **{k: v for k, v in form.items() if k.startswith("Dial") and "UUID" not in k
                              and not k.endswith(("From", "To"))})
    if form.get("DialAction") in ("answer", "connected"):
        call.picked_up = time.monotonic()
    return Response(status_code=200)


@app.post("/p/{token}/back")
async def team_done(token: str, request: Request) -> Response:
    call, form = find(token), dict(await request.form())
    call.team_left()
    call.log("team_done", connected=call.connected, **{k: v for k, v in form.items() if k.startswith("Dial") and "UUID" not in k})
    if call.connected or call.over.is_set():
        if call.connected:
            call.result["ended_by"] = "transferred"
        return xml("<Response><Hangup/></Response>")
    if call.team_index + 1 < len(call.person["transfer_to"]):  # the next team phone, while they still hear ringing
        call.team_index += 1
        return await ring_team(token)
    call.prepare_return()
    return xml(our_line(token))


@app.post("/p/{token}/stream")
async def stream_status(token: str, request: Request) -> Response:
    form = await request.form()
    find(token).log("stream", status=form.get("Event"), reason=form.get("StatusReason"))
    return Response(status_code=200)


@app.post("/p/{token}/hangup")
async def hung_up(token: str, request: Request) -> Response:
    call = find(token)
    form = dict(await request.form())
    call.result.update(hangup_cause=form.get("HangupCauseName") or form.get("HangupCause"),
                       hangup_by=form.get("HangupSource"), seconds=form.get("Duration"),
                       phone_cost=form.get("TotalCost"))
    call.log("hung_up", **{k: v for k, v in form.items() if k not in ("From", "To", "CallUUID", "RequestUUID")})
    call.team_left()    # they may hang up before Plivo reports that the team did
    if call.moving and call.result["ended_by"] is None:
        call.result["ended_by"] = "transferred" if call.connected else "them"
    call.over.set()
    asyncio.create_task(call.finish())
    return Response(status_code=200)


@app.websocket("/p/{token}/ws")
async def phone_line(phone: WebSocket, token: str) -> None:
    if token not in calls or calls[token].phone or calls[token].over.is_set():
        return await phone.close(code=1008)
    await phone.accept()
    call = calls[token]
    call.log("line_open")
    await call.talk(phone)
    call.log("line_closed", ended_by=call.result["ended_by"])
    try:
        await phone.close()
    except (RuntimeError, WebSocketDisconnect):
        pass  # they hung up first


control = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@control.post("/dial")
async def dial_people(body: dict) -> dict:
    """Calls the given people from contacts.json, a little apart, all at the same time."""
    global stopped
    people = {p["id"]: p for p in json.loads(read_text(CALLS / "contacts.json"))}
    unknown = [i for i in body["ids"] if i not in people]
    busy = [c for c in calls.values() if c.state != "done"]
    if unknown:
        raise HTTPException(400, f"not in contacts.json: {unknown}")
    if len(busy) + len(body["ids"]) > MAX_AT_ONCE:
        raise HTTPException(400, f"at most {MAX_AT_ONCE} calls at once")
    if {c.person["id"] for c in busy} & set(body["ids"]):
        raise HTTPException(400, "already on a call with one of them")
    if any(people[i].get("do_not_call") for i in body["ids"]):
        raise HTTPException(400, "one of them asked not to be called")
    # The hours protect other people. Our own test phone can be rung at any time.
    if not all(people[i].get("own_phone") for i in body["ids"]) and not (
            CALLING_HOURS[0] <= datetime.now(INDIA).hour < CALLING_HOURS[1]):
        raise HTTPException(400, "outside calling hours")
    if problem := await brain_problem():
        raise HTTPException(503, f"nobody was called, the voice model is not ready: {problem}")
    stopped = False
    batch = datetime.now(INDIA).strftime("%Y-%m-%d_%H%M%S")

    async def start() -> None:
        for i in body["ids"]:
            if stopped:
                return
            call = Call(people[i], batch)
            calls[call.token] = call
            asyncio.create_task(dial(call))
            await asyncio.sleep(DIAL_GAP)

    asyncio.create_task(start())
    return {"batch": batch, "calling": len(body["ids"])}


@control.get("/status")
def status() -> list:
    return [{"id": c.person["id"], "name": c.person["short"], "state": c.state, "ended_by": c.result["ended_by"],
             "cause": c.result.get("hangup_cause"), "lines": len(c.transcript)} for c in calls.values()]


OWN_PAGE = {f"http://{host}:8092" for host in ("localhost", "127.0.0.1")}


def from_own_page(headers) -> bool:
    """Calls are private: another website open in the same browser must not reach them."""
    return (f"http://{headers.get('host')}" in OWN_PAGE
            and headers.get("origin", "http://localhost:8092") in OWN_PAGE)


@control.middleware("http")
async def only_own_page(request: Request, go_on) -> Response:
    return await go_on(request) if from_own_page(request.headers) else Response(status_code=403)


@control.get("/")
def live_page() -> FileResponse:
    return FileResponse(HERE / "live.html", headers={"Cache-Control": "no-store"})


def live_view(call: Call) -> dict:
    state = "saving" if call.over.is_set() and call.state != "done" else call.state
    if call.recorder and state == "talking":
        call.talked_for = time.monotonic() - call.recorder.start
    return {"token": call.token, "name": call.person["name"], "short": call.person["short"], "state": state,
            "seconds": call.talked_for, "answered": bool(call.recorder), "ended_by": call.result["ended_by"],
            "cause": call.result.get("hangup_cause"), "lines": call.transcript,
            "details": call.result.get("details") if state == "done" else None}


@control.websocket("/live")
async def live(browser: WebSocket) -> None:
    """Every call with its words so far, newest first, whenever something changed."""
    if not from_own_page(browser.headers):
        return await browser.close(code=1008)
    await browser.accept()
    sent = None
    try:
        while True:
            now = json.dumps([live_view(c) for c in reversed(calls.values())], ensure_ascii=False)
            if now != sent:
                await browser.send_text(now)
                sent = now
            await asyncio.sleep(0.4)
    except (WebSocketDisconnect, RuntimeError):
        return


@control.websocket("/listen/{token}")
async def listen(browser: WebSocket, token: str) -> None:
    """Copies the call's sound to the page. Reads what is recorded, so the call itself is never touched."""
    call = calls.get(token)
    if not from_own_page(browser.headers) or not call or not call.recorder or call.over.is_set():
        return await browser.close(code=1008)
    await browser.accept()
    call.log("listening_live")
    step = RATE // 10
    at = max(0, int((time.monotonic() - call.recorder.start - LISTEN_DELAY) * RATE))
    try:
        while not call.over.is_set():
            ready = int((time.monotonic() - call.recorder.start - LISTEN_DELAY) * RATE)
            # The phone sends sound all the time. If some is late, wait for it instead of playing a hole.
            arrived = len(call.recorder.tracks["them"]) // 2
            ready = min(ready, max(arrived, ready - LONGEST_WAIT * RATE))
            while at + step <= ready:
                await browser.send_bytes(call.recorder.piece(at, at + step))
                at += step
            await asyncio.sleep(0.05)
        await browser.close()
    except (WebSocketDisconnect, RuntimeError):
        return


@control.get("/recording/{token}")
def recording(token: str) -> FileResponse:
    path = find(token).folder / "recording.wav"
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


@control.post("/stop/{token}")
async def stop_one(token: str) -> dict:
    call = find(token)
    if call.state != "done" and call.result["ended_by"] is None:
        call.result["ended_by"] = "you"
        await hang_up_phone(call)
    return {"stopped": call.person["short"]}


@control.post("/stop")
async def stop() -> dict:
    global stopped
    stopped = True
    active = [c for c in calls.values() if c.state != "done"]
    await asyncio.gather(*(hang_up_phone(c) for c in active))
    return {"stopped": len(active)}


async def main() -> None:
    servers = [uvicorn.Server(uvicorn.Config(a, host="127.0.0.1", port=port, access_log=False, log_level="warning"))
               for a, port in ((app, 8091), (control, 8092))]
    print("ready", public_url, flush=True)
    await asyncio.gather(*(s.serve() for s in servers))


if __name__ == "__main__":
    public_url = sys.argv[1].rstrip("/")
    asyncio.run(main())

