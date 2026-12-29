"""The voices an agent can have. Written into call_services by this service only, so the app never offers one that cannot make calls.

Google tells us its voices; they are read again every day. OpenAI does not, so its few are listed here.
Keya speaks of herself as a woman, so only female voices are offered.
"""
import asyncio
import base64
import io
import json
import os
import re
import time
import wave
import zlib
from pathlib import Path

import httpx
import numpy as np
import websockets

from . import files, gemini, money, settings, store, talk
from .sample import mp3

import phone

GOOGLE_URL = "https://generativelanguage.googleapis.com/v1beta/voices"
LANGUAGES = {"hi-IN": "Hindi", "en-IN": "Indian English", "bn-IN": "Bengali", "gu-IN": "Gujarati", "kn-IN": "Kannada", "ml-IN": "Malayalam",
             "mr-IN": "Marathi", "pa-IN": "Punjabi", "ta-IN": "Tamil", "te-IN": "Telugu"}
# Neither company says clearly which Indian languages its model speaks. Both were tried with recorded callers on 26 December 2026.
SPEAKS = list(talk.LANGUAGES)
OPENAI = [{"model": "gpt-live-1.2", "label": "GPT-Live 1.2", "languages": SPEAKS, "voices": [
    {"id": "nira", "label": "Nira", "language": "Hindi", "about": "Natural voice"},
    {"id": "aabha", "label": "Aabha", "language": "Indian English", "about": "Natural voice"}]}]
GEMINI = [("gemini-live-1", "Gemini Live 1")]
SAYS = {"Bengali": "নমস্কার, আমি কেয়া বলছি, কে আই প্র্যাকটিস ইভেন্টস থেকে। আপনার সঙ্গে দুই মিনিট কথা বলা যাবে?",
        "Gujarati": "નમસ્તે, હું કેયા બોલું છું, કે આઈ પ્રેક્ટિસ ઇવેન્ટ્સ તરફથી. શું તમારી સાથે બે મિનિટ વાત થઈ શકે?",
        "Kannada": "ನಮಸ್ಕಾರ, ನಾನು ಕೇಯಾ, ಕೆ ಐ ಪ್ರಾಕ್ಟೀಸ್ ಇವೆಂಟ್ಸ್ ಕಡೆಯಿಂದ ಮಾತಾಡ್ತಿದ್ದೀನಿ. ಎರಡು ನಿಮಿಷ ಮಾತಾಡಬಹುದಾ?",
        "Malayalam": "നമസ്കാരം, ഞാൻ കേയ, കെ ഐ പ്രാക്ടീസ് ഇവന്റ്സിൽ നിന്നാണ് വിളിക്കുന്നത്. രണ്ട് മിനിറ്റ് സംസാരിക്കാമോ?",
        "Marathi": "नमस्कार, मी केया बोलतेय, के आय प्रॅक्टिस इव्हेंट्स कडून. तुमच्याशी दोन मिनिटं बोलता येईल का?",
        "Punjabi": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਮੈਂ ਕੇਯਾ ਬੋਲ ਰਹੀ ਹਾਂ, ਕੇ ਆਈ ਪ੍ਰੈਕਟਿਸ ਇਵੈਂਟਸ ਵੱਲੋਂ। ਕੀ ਤੁਹਾਡੇ ਨਾਲ ਦੋ ਮਿੰਟ ਗੱਲ ਹੋ ਸਕਦੀ ਹੈ?",
        "Tamil": "வணக்கம், நான் கேயா, கே ஐ பிராக்டிஸ் ஈவென்ட்ஸ்ல இருந்து பேசுறேன். ரெண்டு நிமிஷம் பேசலாமா?",
        "Telugu": "నమస్కారం, నేను కేయా, కె ఐ ప్రాక్టీస్ ఈవెంట్స్ నుంచి మాట్లాడుతున్నాను. రెండు నిమిషాలు మాట్లాడవచ్చా?",
        "Hindi": "Namaste, main Keya bol rahi hoon, K. I. Practice Events ki taraf se. Kya aap se do minute baat ho sakti hai?",
        "Indian English": "Hello, this is Keya from K. I. Practice Events. Do you have two minutes to talk?"}
DAY = 24 * 3600
AT_ONCE = 5
PICKED_UP = ("You are Keya, a young woman who phones people all day for work. You have just been picked up. Talk as you do on your own phone: light, a little "
             "quick, relaxed, a small smile, words running into each other. Never like an announcement, an advert or someone reading.")
hellos: dict[str, bytes] = {}


async def google(key: str) -> list[dict]:
    found, page = [], None
    async with httpx.AsyncClient(timeout=30, headers={"x-goog-api-key": key}) as web:
        for _ in range(20):
            reply = await web.get(GOOGLE_URL, params={"pageSize": 1000, **({"pageToken": page} if page else {})})
            reply.raise_for_status()
            found += reply.json().get("voices", [])
            if not (page := reply.json().get("next_page_token")):
                break
    return google_voices(found)


def google_voices(found: list[dict]) -> list[dict]:
    voices = [{"id": v["id"], "label": v.get("display_name") or v["id"], "language": LANGUAGES[v["language_code"]],
               "about": ", ".join(filter(None, [(re.findall(r"\(([^()]+)\)", v.get("persona") or "") or [""])[-1], v.get("accent")]))}
              for v in found if v.get("language_code") in LANGUAGES and v.get("gender") == "female"]
    order = list(LANGUAGES.values())
    return sorted(voices, key=lambda v: (order.index(v["language"]), v["label"].rstrip("0123456789"), len(v["label"]), v["label"]))


def merge(old: list[dict], new: list[dict], used: set[tuple[str, str]]) -> list[dict]:
    """The new list, with what we know about each voice. A voice that is gone stays visible while an agent still has it."""
    out = []
    for model in new:
        before = {v["id"]: v for m in old if m["model"] == model["model"] for v in m["voices"]}
        now = [{**v, **({"sample": True} if before.get(v["id"], {}).get("sample") else {})} for v in model["voices"]]
        gone = [{**v, "gone": True} for i, v in before.items() if i not in {v["id"] for v in now} and (model["model"], i) in used]
        out.append({**model, "voices": now + gone})
    return out


async def refresh(pool) -> None:
    lists = {"openai": OPENAI}
    if key := os.environ.get("GEMINI_API_KEY"):
        try:
            if voices := await google(key):
                lists["google"] = [{"model": model, "label": label, "languages": SPEAKS, "voices": voices} for model, label in GEMINI]
        except Exception as exc:   # the list of yesterday is still good
            print("voices of Google not read:", type(exc).__name__, flush=True)
    for provider, new in lists.items():
        await store.change_catalog(pool, provider, lambda old, used, new=new: merge(old, new, used))


async def say(provider: str, model: str, voice: str, words: str, manner: str = gemini.MANNER) -> bytes:
    """24 kHz sound. Twice, because now and then a voice says something else."""
    problem = None
    for _ in range(2):
        try:
            sound, heard = await (gemini.say(words, name=model, voice=voice, manner=manner) if provider == "google"
                                  else openai_says(words, name=model, voice=voice, manner=manner))
            if 0.5 < len(heard.strip() or words) / len(words) < 1.6 and 1 < len(sound) / 48_000 < 15:
                return sound
            problem = RuntimeError("it said something else")
        except Exception as exc:
            problem = exc
    raise problem


async def openai_says(words: str, *, name: str, voice: str, manner: str = gemini.MANNER) -> tuple[bytes, str]:
    out, heard, quiet = b"", "", 0.0
    began = time.monotonic()
    async with asyncio.timeout(40), websockets.connect(
            phone.GPT_URL, additional_headers={"Authorization": f"Bearer {phone.api_key('VOICE_OPENAI_API_KEY')}"}, max_size=None) as model:
        await model.send(json.dumps({"type": "session.start", "session": {
            "model": name, "instructions": f"{manner} When told to begin, say exactly this and "
                                           f"nothing else, then stay silent: \"{words}\"",
            "audio": {"format": {"type": "audio/pcm", "rate": 24_000}, "output": {"voice": voice}}}}))
        await model.recv()
        await model.send(json.dumps({"type": "session.instructions.append", "delegation_id": None, "content": "Begin now."}))

        async def feed() -> None:
            while True:
                await model.send(json.dumps({"type": "session.input_audio.append", "audio": base64.b64encode(bytes(960)).decode()}))
                await asyncio.sleep(0.02)
        feeding = asyncio.create_task(feed())
        try:
            async for raw in model:
                event = json.loads(raw)
                if event["type"] == "session.output_transcript.delta":
                    heard += event["delta"]
                elif event["type"] == "session.output_audio.delta":
                    part = base64.b64decode(event["delta"])
                    if max(map(abs, phone.array.array("h", part)), default=0) > 600:
                        out, quiet = out + part, 0.0
                    elif out:
                        out, quiet = out + part, quiet + len(part) / 48_000
                        if quiet > 1.2:
                            break
        finally:
            feeding.cancel()
            money.used("openai", (time.monotonic() - began) * phone.GPT_PRICE_PER_SECOND)
        await model.send(json.dumps({"type": "session.close"}))
    return out, heard


def sample_name(provider: str, model: str, voice: str) -> str:
    return f"voices/{provider}/{model}/{voice}.mp3"


async def make_samples(pool, stopping: asyncio.Event) -> int:
    """One sentence of every voice, once. They stay in the storage, so nothing is paid twice."""
    if not settings.generate_voice_samples():
        return 0
    if not (box := files.storage()):
        return 0
    todo = [(s["provider"], m["model"], v) for s in await store.catalogs(pool) for m in s["catalog"] for v in m["voices"]
            if not v.get("sample") and not v.get("gone")]
    done: dict[str, set] = {}
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(provider: str, model: str, voice: dict) -> None:
        async with gate:
            if stopping.is_set():
                return
            try:
                sound = await say(provider, model, voice["id"], SAYS[voice["language"]])
                await files.put(box, sample_name(provider, model, voice["id"]), await asyncio.to_thread(mp3, sound), overwrite=True)
                done.setdefault(provider, set()).add((model, voice["id"]))
            except Exception as exc:
                print("no sample of", provider, voice["id"], f"{type(exc).__name__}: {exc}"[:120], flush=True)
    async with box:
        if todo and not await box.exists():     # or everything would be spoken, and paid, for nothing
            raise RuntimeError("the storage has no such container")
        for start in range(0, len(todo), 20):     # noted in between, so that they can be heard early
            before = sum(map(len, done.values()))
            await asyncio.gather(*(one(*item) for item in todo[start:start + 20]))
            for provider, made in done.items():
                await store.change_catalog(pool, provider, lambda old, _used, made=made: [
                    {**m, "voices": [{**v, "sample": True} if (m["model"], v["id"]) in made else v for v in m["voices"]]} for m in old])
            if stopping.is_set() or sum(map(len, done.values())) == before:     # none worked: a spending cap, most likely
                break
    return sum(map(len, done.values()))


def trimmed(pcm: bytes) -> bytes:
    """Without the silence around the words: her next line would come too late."""
    sound = np.frombuffer(pcm[:len(pcm) // 2 * 2], np.int16)
    loud = np.flatnonzero(np.abs(sound.astype(int)) > 500)
    return sound[max(0, loud[0] - 1200):loud[-1] + 2400].tobytes() if len(loud) else pcm


def hello_name(provider: str, model: str, voice: str, words: str) -> str:
    return f"voices/{provider}/{model}/{voice}.hello.{zlib.crc32(words.encode()):08x}.wav"     # other words, another recording


async def hello(provider: str, model: str, voice: str, words: str) -> bytes | None:
    """The first words they hear, in the agent's own voice, as phone sound. Made once per voice and wording."""
    if len(hellos) > 1000:       # there is one for every person
        hellos.clear()
    name = hello_name(provider, model, voice, words)
    if name in hellos:
        return hellos[name]
    try:
        async with asyncio.timeout(45):
            sound = await files.read(name)
            if sound:
                with wave.open(io.BytesIO(sound)) as file:
                    pcm = file.readframes(10 ** 9)
            else:
                pcm = await say(provider, model, voice, words, PICKED_UP)
                out = io.BytesIO()
                with wave.open(out, "wb") as file:
                    file.setnchannels(1), file.setsampwidth(2), file.setframerate(24_000)
                    file.writeframes(pcm)
                await files.write(name, out.getvalue())
        hellos[name] = gemini.ToPhone()(trimmed(pcm))
        return hellos[name]
    except Exception as exc:
        print("no hello in the voice", voice, type(exc).__name__, flush=True)
        return None


async def watch(pool, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        wait = DAY
        try:
            await refresh(pool)
            if made := await make_samples(pool, stopping):
                print("voice samples made:", made, flush=True)
        except Exception as exc:
            wait = 600
            print("voices:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), wait)
        except TimeoutError:
            pass
