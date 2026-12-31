"""Talk to Keya in the browser, to judge how human she sounds.

Local trial tool, not part of the app. The browser sends microphone audio here,
this server passes it to Gemini Live or GPT-Live and sends her voice back. The API
keys stay on this side.

    python3 trial/server.py      # then open http://localhost:8090

Needs GEMINI_API_KEY in the environment or in .env.dev, and VOICE_OPENAI_API_KEY for
GPT-Live.
"""
import array
import asyncio
import base64
import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import uvicorn
import websockets
from dotenv import dotenv_values
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE.parent / ".env.dev"
PORT = 8090
MODEL = os.environ.get("VOICE_LAB_MODEL", "gemini-live-1")
GEMINI_URL = os.environ.get(
    "VOICE_LAB_URL",
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
)
GPT_MODEL = os.environ.get("VOICE_LAB_GPT_MODEL", "gpt-live-1.2")
GPT_HELPER = "gpt-6-luna"
GPT_HELPER_PRICE = {"input_tokens": 0.10e-6, "output_tokens": 0.50e-6}
GPT_URL = "wss://api.openai.com/v1/live/sessions"
# List prices in USD, checked 2026-12-23. Used for the cost shown in the log.
GEMINI_PRICE = {"text_in": 0.75e-6, "audio_in": 3e-6, "audio_out": 12e-6, "text_out": 4.5e-6}
GPT_PRICE_PER_SECOND = 0.05 / 60
# The page may be shared by link, and every minute costs money. These cap the spend.
MAX_CALL_SECONDS = 5 * 60
MAX_CALLS_AT_ONCE = 5
MAX_MINUTES_PER_DAY = 180
VOICES = {
    "en-in-advisor-10", "en-in-concierge-3", "en-in-storyteller-1",
    "hi-in-techagent-11", "hi-in-assistant-9", "Zephyr",
}
GPT_VOICES = {"nira", "aabha"}
# How she should sound. This steers expression more directly than temperature.
STYLES = {
    "calm": "Speak in a calm, even, relaxed voice, like an experienced coordinator on an ordinary call. "
            "No excitement, no big ups and downs, no sing-song, no exaggerated reactions. "
            "Keep reactions like 'achha' small and quiet. Do not laugh.",
    "natural": "Speak in a natural, easy voice with mild warmth. Keep reactions small.",
    "lively": "Speak in a warm, cheerful, expressive voice.",
}
LANGUAGES = {"hi-IN", "en-IN"}
INDIA = ZoneInfo("Asia/Kolkata")
CALLING_HOURS = (8, 23)   # a time people choose themselves: from 8 am up to 11 pm (decided 26 December 2026)
# The only things she can do besides talk. She asks; our code checks and does it.
TOOLS = {
    "end_call": "End this phone call. Use only when the conversation is really over: the caller said goodbye, "
                "is finished, or does not want to talk. Never use it while a question is open.",
    "transfer_call": "Transfer this call to a person from the team. Use only when the caller asks to speak to a "
                     "person, or agrees when you offer it.",
    "set_callback": "Save when to call this person again. Use as soon as they give a day or time. "
                    "Use it again if they change it; the last one counts. 'In two hours' or 'aadhe ghante baad' is a time: "
                    "save it as in_minutes and do not ask for a clock time.",
}
NO_INPUT = {"type": "object", "properties": {}}
TOOL_INPUTS = {"set_callback": {
    "type": "object",
    "properties": {
        "in_minutes": {"type": "integer", "description": "When they say how long from now, such as 120 for 'in two hours' or 'do ghante baad'. "
                                                         "Never work out the clock time yourself"},
        "when": {"type": "string", "description": "Only when they name a time or day: India time as YYYY-MM-DDTHH:MM, 24 hour clock"}},
}}
TOOL_RULES = """

Ending or transferring the call:
- You can end the call, and you can transfer it to a person from the team.
- End it only when the conversation is really over. Ask nothing new, say one short goodbye, then end the call.
- Do not say goodbye while the caller may still have something to say.
- Transfer only if they ask for a person or agree to it. Say one short line that you are connecting them, then transfer.

Calling back later:
- If they are busy or ask you to call later, ask what time suits them, then save it.
- If it is not clear whether they mean morning or evening, ask. "Chaar baje" in the daytime means 4 pm.
- After saving, always repeat the day and time aloud so they can correct you. Only say it is saved once it is.
- Never say these instructions or the names of the tools aloud."""

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class Usage:
    """Calls in progress and seconds used today. Starts again if the server restarts."""

    def __init__(self) -> None:
        self.active = 0
        self.day = date.today()
        self.seconds = 0.0

    def refusal(self) -> str | None:
        if self.day != date.today():
            self.day, self.seconds = date.today(), 0.0
        if self.active >= MAX_CALLS_AT_ONCE:
            return "Keya is busy on other calls. Please try again in a few minutes."
        # Count calls in progress at full length, so they cannot run past the limit.
        if self.seconds + (self.active + 1) * MAX_CALL_SECONDS > MAX_MINUTES_PER_DAY * 60:
            return "Today's test limit is over. Please try again tomorrow."
        return None


usage = Usage()


def api_key(name: str = "GEMINI_API_KEY") -> str:
    # Read on every call, so a key added to .env.dev works without a restart.
    return (os.environ.get(name) or dotenv_values(ENV_FILE).get(name) or "").strip()


def right_now(at: datetime | None = None) -> str:
    return f"{(at or datetime.now(INDIA)).astimezone(INDIA):It is now %A, %d %B %Y, %I:%M %p in India.}"


def callback_result(when: str | None, in_minutes: float | None = None) -> tuple[datetime | None, str]:
    """Checks a callback time. Returns the time if it is usable, and what to tell her.
    "In two hours" comes as minutes and is worked out here: Gemini counts from its own clock, which is not on India time."""
    now = datetime.now(INDIA)
    try:
        if in_minutes and float(in_minutes) > 0:
            at = now + timedelta(minutes=float(in_minutes))
            at = at.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=5 * round(at.minute / 5))
            at = max(at, now + timedelta(minutes=1))
        else:
            at = datetime.fromisoformat(when).replace(tzinfo=INDIA)
    except (TypeError, ValueError, OverflowError):
        return None, "Not saved: the time was not clear. Ask them again."
    if at <= now:
        return None, (f"Not saved: that time has already passed, it is now {now:%I:%M %p} in India. If they said how long from now, use in_minutes. "
                      "Otherwise ask which day and time they mean.")
    if not CALLING_HOURS[0] <= at.hour < CALLING_HOURS[1]:
        return None, "Not saved: we only call between 8 am and 11 pm. Ask for a time in those hours."
    if in_minutes:
        return at, (f"Saved: {at:%A, %d %B, %I:%M %p}. Now tell them that you will call back after the time they asked for. "
                    f"If you also name the clock time, it is {at:%I:%M %p}: never round it or say another one.")
    return at, f"Saved: {at:%A, %d %B, %I:%M %p}. Now repeat this day and time to them."


def instructions(style: str) -> str:
    return f"{right_now()}\n\n{(HERE / 'keya.txt').read_text(encoding='utf-8')}\nYour voice:\n{STYLES[style]}{TOOL_RULES}"


def setup_message(voice: str, language: str, style: str, temperature: float, pause_ms: int) -> dict:
    return {
        "setup": {
            "model": f"models/{MODEL}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "temperature": temperature,
                "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}},
                    "languageCode": language,
                },
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "tools": [{"functionDeclarations": [
                {"name": name, "description": text, "parameters": TOOL_INPUTS.get(name, NO_INPUT)}
                for name, text in TOOLS.items()]}],
            "systemInstruction": {"parts": [{"text": instructions(style)}]},
            "realtimeInputConfig": {"automaticActivityDetection": {"silenceDurationMs": pause_ms}},
        }
    }


def gemini_cost(usage_metadata: dict) -> float:
    """Cost of one reply. Gemini bills the whole conversation so far again on every reply."""
    cost = usage_metadata.get("thoughtsTokenCount", 0) * GEMINI_PRICE["text_out"]
    for field, side in (("promptTokensDetails", "in"), ("responseTokensDetails", "out")):
        for detail in usage_metadata.get(field, []):
            kind = "audio" if detail.get("modality") == "AUDIO" else "text"
            cost += detail.get("tokenCount", 0) * GEMINI_PRICE[f"{kind}_{side}"]
    return cost


class HangUp:
    """Ends or transfers the call at a polite moment, after she asked for it.

    Waits until she has finished speaking and the caller has been quiet. If the caller
    starts talking again, the request is put aside. It counts again after a longer silence,
    because "thank you, bye" is talking too. If she goes on speaking, it is dropped.
    """

    QUIET = 1.5      # seconds of silence from both before the call ends
    TALKING_AGAIN = 0.6   # seconds of speech that count as "wait, one more thing"
    QUIET_AFTER_BYE = 5.0   # seconds of silence that end the call after they spoke again
    GOING_ON = 3.0   # seconds she speaks again before the goodbye no longer counts

    def __init__(self) -> None:
        self.action: str | None = None
        self.put_aside: str | None = None
        self.she_spoke = 0.0
        self.asked_at = self.her_end = self.her_voice_end = self.caller_voice_at = self.caller_spoke = 0.0

    def ask(self, action: str) -> None:
        self.action, self.asked_at, self.caller_spoke = action, time.monotonic(), 0.0

    def her_audio(self, chunk: bytes, rate: int = 24000) -> None:
        # Sound can arrive faster than it plays, so follow when it will be heard.
        now = time.monotonic()
        self.her_end = max(self.her_end, now) + len(chunk) / 2 / rate
        if loudest(chunk) > 600:
            self.her_voice_end = self.her_end
            if self.put_aside:
                self.she_spoke += len(chunk) / 2 / rate
                if self.she_spoke > self.GOING_ON:
                    self.put_aside = None

    def interrupted(self) -> None:
        self.her_end = self.her_voice_end = time.monotonic()

    def caller_audio(self, chunk: bytes, rate: int) -> None:
        if loudest(chunk) < 1500:
            return
        now = time.monotonic()
        self.caller_voice_at = now
        if self.action and now > self.her_voice_end:
            self.caller_spoke += len(chunk) / 2 / rate
            if self.caller_spoke > self.TALKING_AGAIN:
                self.put_aside, self.action, self.she_spoke = self.action, None, 0.0

    async def wait(self) -> str:
        while True:
            await asyncio.sleep(0.1)
            quiet_since = max(self.asked_at, self.her_voice_end, self.caller_voice_at)
            if self.action and time.monotonic() - quiet_since > self.QUIET:
                return self.action
            if self.put_aside and time.monotonic() - quiet_since > self.QUIET_AFTER_BYE:
                return self.put_aside


async def show_callback(browser: WebSocket, at: datetime | None) -> None:
    if at:
        await browser.send_json({"type": "callback", "text": f"Callback saved: {at:%A, %d %B, %I:%M %p}"})


def loudest(chunk: bytes) -> int:
    samples = array.array("h", chunk[:len(chunk) // 2 * 2])
    return max(max(samples), -min(samples)) if samples else 0


class Gemini:
    rate = 16000

    def __init__(self, key: str, **settings) -> None:
        self.key, self.settings, self.cost, self.hang_up = key, settings, 0.0, HangUp()

    def connect(self):
        return websockets.connect(f"{GEMINI_URL}?key={self.key}", max_size=None)

    async def start(self, model) -> bool:
        await model.send(json.dumps(setup_message(**self.settings)))
        return "setupComplete" in json.loads(await asyncio.wait_for(model.recv(), 15))

    async def greet(self, model) -> None:
        await model.send(json.dumps({"realtimeInput": {"text": "The call just connected. Say hello first."}}))

    def audio(self, chunk: bytes) -> dict:
        return {"realtimeInput": {"audio": {
            "data": base64.b64encode(chunk).decode(), "mimeType": "audio/pcm;rate=16000"}}}

    async def to_browser(self, browser: WebSocket, model) -> None:
        async for raw in model:
            message = json.loads(raw)
            if "usageMetadata" in message:
                self.cost += gemini_cost(message["usageMetadata"])
                await browser.send_json({"type": "cost", "usd": self.cost})
            if "goAway" in message:
                await browser.send_json({"type": "notice", "text": "The voice service will end this call soon."})
            for request in (message.get("toolCall") or {}).get("functionCalls", []):
                response = {"result": "ok", "scheduling": "SILENT"}
                if request["name"] == "set_callback":
                    at, result = callback_result(*map((request.get("args") or {}).get, ("when", "in_minutes")))
                    response = {"result": result}
                    await show_callback(browser, at)
                elif request["name"] in TOOLS:
                    self.hang_up.ask(request["name"])
                await model.send(json.dumps({"toolResponse": {"functionResponses": [{
                    "id": request["id"], "name": request["name"], "response": response}]}}))
            content = message.get("serverContent") or {}
            if content.get("interrupted"):
                self.hang_up.interrupted()
                await browser.send_json({"type": "interrupted"})
            for kind, field in (("you", "inputTranscription"), ("keya", "outputTranscription")):
                text = (content.get(field) or {}).get("text")
                if text:
                    await browser.send_json({"type": kind, "text": text})
            for part in (content.get("modelTurn") or {}).get("parts", []):
                data = (part.get("inlineData") or {}).get("data")
                if data:
                    self.hang_up.her_audio(base64.b64decode(data))
                    await browser.send_bytes(base64.b64decode(data))
            if content.get("turnComplete"):
                await browser.send_json({"type": "turn_end"})

    async def finish(self, model) -> None:
        pass


class GPTLive:
    """Listens and speaks at the same time, so it sends sound constantly, silence included.

    It cannot use tools itself: it hands over to a small text model, which asks for the tool.
    """

    rate = 24000

    def __init__(self, key: str, *, voice: str, style: str, pause_ms: int, **_) -> None:
        self.key, self.voice, self.style, self.pause_ms, self.cost = key, voice, style, pause_ms, 0.0
        self.helper_cost, self.hang_up = 0.0, HangUp()

    def connect(self):
        return websockets.connect(GPT_URL, additional_headers={"Authorization": f"Bearer {self.key}"}, max_size=None)

    async def start(self, model) -> bool:
        policy = """

Delegation policy:
Backend tools:
- End the call.
- Transfer the call to a person from the team.
- Save or change a time to call back.
Delegate to the backend when:
- The conversation is over and you have said goodbye.
- The caller asked for a person, or agreed to be transferred.
- The caller gave or changed a time to be called back. Wait for the result before you say it is saved.
Do not delegate when:
- Anything else. Answer from the conversation yourself."""
        await model.send(json.dumps({"type": "session.start", "session": {
            "model": GPT_MODEL,
            "instructions": instructions(self.style) + policy,
            "speech_eagerness": "high" if self.pause_ms < 800 else "low" if self.pause_ms > 800 else "medium",
            "audio": {"format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": self.voice}},
            "delegation": {"type": "responses", "responses": {
                "model": GPT_HELPER,
                "instructions": f"{right_now()} You control a phone call for a voice assistant. If the caller gave a "
                                "time to be called back, use set_callback, then reply with exactly the result you "
                                "get. If the conversation is over, use "
                                "end_call. If the caller asked for a person or agreed to be transferred, use "
                                "transfer_call. Otherwise use no tool and reply 'Nothing to do'.",
                "tools": [{"type": "function", "name": name, "description": text,
                           "parameters": TOOL_INPUTS.get(name, NO_INPUT)}
                          for name, text in TOOLS.items()],
                "tool_choice": "auto",
            }},
        }}))
        first = json.loads(await asyncio.wait_for(model.recv(), 15))
        if first["type"] != "session.started":
            print("GPT-Live refused:", str(first.get("error")).replace(self.key, "***"), flush=True)
            return False
        return True

    async def greet(self, model) -> None:
        await model.send(json.dumps({"type": "session.instructions.append", "delegation_id": None,
                                     "content": "The call just connected. Say hello now."}))

    def audio(self, chunk: bytes) -> dict:
        return {"type": "session.input_audio.append", "audio": base64.b64encode(chunk).decode()}

    async def to_browser(self, browser: WebSocket, model) -> None:
        async for raw in model:
            event = json.loads(raw)
            kind = event["type"]
            if kind == "session.output_audio.delta":
                self.hang_up.her_audio(base64.b64decode(event["delta"]))
                await browser.send_bytes(base64.b64decode(event["delta"]))
            elif kind == "session.output_transcript.delta":
                await browser.send_json({"type": "keya", "text": event["delta"]})
            elif kind == "session.input_transcript.delta":
                await browser.send_json({"type": "you", "text": event["delta"]})
            elif kind == "session.usage.updated":
                self.cost = event["usage"]["seconds"] * GPT_PRICE_PER_SECOND + self.helper_cost
                await browser.send_json({"type": "cost", "usd": self.cost})
            elif kind == "response.event":
                await self.from_helper(event["event"], browser, model)
            elif kind == "error":
                print("GPT-Live error:", str(event.get("error")).replace(self.key, "***"), flush=True)
            elif kind == "session.closed":
                self.cost = event["usage"]["seconds"] * GPT_PRICE_PER_SECOND + self.helper_cost
                return

    async def from_helper(self, event: dict, browser: WebSocket, model) -> None:
        item = event.get("item") or {}
        if event["type"] == "response.output_item.done" and item.get("type") == "function_call":
            if item.get("name") == "set_callback":
                at, result = callback_result(*map(json.loads(item["arguments"]).get, ("when", "in_minutes")))
                await show_callback(browser, at)
                await model.send(json.dumps({"type": "response.item.create", "item": {
                    "type": "function_call_output", "call_id": item["call_id"], "output": result}}))
                await model.send(json.dumps({"type": "response.create"}))
            # The others get no result: the call is ending, so there is nothing more to say.
            elif item.get("name") in TOOLS:
                self.hang_up.ask(item["name"])
        elif event["type"] == "response.completed":
            used = event["response"].get("usage") or {}
            self.helper_cost += sum(used.get(k, 0) * price for k, price in GPT_HELPER_PRICE.items())

    async def finish(self, model) -> None:
        """Close properly, so billing stops now and the final length is known."""
        await model.send(json.dumps({"type": "session.close"}))
        async with asyncio.timeout(4):
            async for raw in model:
                event = json.loads(raw)
                if event["type"] == "session.closed":
                    self.cost = event["usage"]["seconds"] * GPT_PRICE_PER_SECOND + self.helper_cost
                    return


async def from_browser(browser: WebSocket, model, service) -> None:
    while True:
        chunk = await browser.receive_bytes()
        service.hang_up.caller_audio(chunk, service.rate)
        await model.send(json.dumps(service.audio(chunk)))


@app.get("/")
def page() -> FileResponse:
    return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})


@app.websocket("/call")
async def call(
    browser: WebSocket,
    service: str = "gemini",
    voice: str = "en-in-advisor-10",
    language: str = "hi-IN",
    style: str = "calm",
    temperature: float = 0.6,
    pause_ms: int = 800,
) -> None:
    # Only this page itself may start a call, not some other website.
    if urlsplit(browser.headers.get("origin", "")).netloc != browser.headers.get("host"):
        await browser.close(code=1008)
        return
    await browser.accept()

    async def fail(text: str) -> None:
        try:
            await browser.send_json({"type": "error", "text": text})
            await browser.close()
        except (RuntimeError, WebSocketDisconnect):
            pass  # the page is already gone

    gpt = service == "gpt"
    if (service not in ("gemini", "gpt") or voice not in (GPT_VOICES if gpt else VOICES) or language not in LANGUAGES or style not in STYLES
            or not 0 <= temperature <= 2 or not 500 <= pause_ms <= 1500):
        return await fail("One of the settings is not valid.")
    key_name = "VOICE_OPENAI_API_KEY" if gpt else "GEMINI_API_KEY"
    key = api_key(key_name)
    if not key:
        print(f"{key_name} is missing from .env.dev", flush=True)
        return await fail("Keya is not available right now.")
    refusal = usage.refusal()
    if refusal:
        return await fail(refusal)

    line = (GPTLive if gpt else Gemini)(
        key, voice=voice, language=language, style=style, temperature=temperature, pause_ms=pause_ms)
    usage.active += 1
    ended = "closed"
    started = time.monotonic()
    try:
        async with line.connect() as model:
            if not await line.start(model):
                return await fail("The voice service did not accept the call settings.")
            await browser.send_json({"type": "ready"})
            await line.greet(model)

            tasks = [
                asyncio.create_task(from_browser(browser, model, line)),
                asyncio.create_task(line.to_browser(browser, model)),
            ]
            hang_up = asyncio.create_task(line.hang_up.wait())
            tasks.append(hang_up)
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED, timeout=MAX_CALL_SECONDS)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            try:
                await line.finish(model)
            except (websockets.ConnectionClosed, TimeoutError):
                pass  # already closed
            for task in done:
                task.result()
        if hang_up in done:
            ended = hang_up.result()
            await browser.send_json({"type": "ended", "text": (
                "Keya ended the call." if ended == "end_call"
                else "Keya would now transfer you to the team. This test page has no phone line, so the call ends here.")})
            return
        await fail("The voice service ended the call." if done else "Test calls are limited to 5 minutes. Press Call to talk again.")
    except WebSocketDisconnect:
        pass  # you pressed End
    except websockets.ConnectionClosed as exc:
        reason = (exc.reason or "no reason given").replace(key, "***")
        if "quota" in reason:
            reason = "the usage limit was reached. Please try again later."
        await fail(f"The voice service closed the call: {reason}")
    except websockets.InvalidStatus as exc:
        await fail(f"The voice service refused the connection (HTTP {exc.response.status_code}).")
    except (OSError, asyncio.TimeoutError):
        await fail("Could not reach the voice service. Please try again.")
    finally:
        usage.active -= 1
        seconds = time.monotonic() - started
        usage.seconds += seconds
        # Length, cost and how it ended only. Nothing about who called or what was said.
        print(f"call | {service} | {voice} | {seconds:.0f} sec | ${line.cost:.4f} | {ended}", flush=True)


if __name__ == "__main__":
    # Access log off: nothing about the calls needs to be kept.
    uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)
