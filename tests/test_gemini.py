"""Calls spoken by Gemini: its sound, its tools, and the list of voices."""
import asyncio
import base64
import json
import time
from datetime import datetime, timedelta

import httpx
import numpy as np
import pytest
import test_service  # noqa: F401  its settings must come first
from service import gemini, voices

import phone

DAY = (datetime.now(phone.INDIA) + timedelta(days=2)).strftime("%Y-%m-%dT15:00")


class Model:
    def __init__(self, *messages):
        self.messages, self.sent = messages, []

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def __aiter__(self):
        for message in self.messages:
            yield json.dumps(message)


@pytest.fixture
def call(monkeypatch, tmp_path):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    call = gemini.GeminiCall({"id": "1" * 8, "campaign_id": "2" * 8, "campaign_name": "C", "phone": "+919800000001",
                              "meta": {"toName": "Dr. Rao", "callId": "3" * 8},
                              "config": {"spoken_name": "E", "transfer": [], "rules": {"longest_call_minutes": 5},
                                         "agent": {"provider": "google", "model": "gemini-live-1", "voice": "hi-in-assistant-9", "style": {}}}}, "words")
    call.recorder = phone.Recorder()
    return call


def says(words="", seconds=0.0, **more):
    sound = (np.sin(np.arange(int(24_000 * seconds)) / 10) * 9000).astype(np.int16).tobytes()
    return {"serverContent": {**({"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(sound).decode()}}]}} if seconds else {}),
                              **({"outputTranscription": {"text": words}} if words else {}), **more}}


def test_its_sound_becomes_phone_sound_whatever_the_pieces():
    time_ = np.arange(24_000) / 24_000
    low, high = (np.sin(2 * np.pi * f * time_) * 10_000 for f in (1000, 6000))
    whole = gemini.ToPhone()(low.astype(np.int16).tobytes())
    pieces, sound = gemini.ToPhone(), low.astype(np.int16).tobytes()
    assert b"".join(pieces(sound[i:i + 1002]) for i in range(0, len(sound), 1002)) == whole and abs(len(whole) - 8000) <= 1
    loud = lambda mulaw: np.abs(np.frombuffer(phone.to_pcm(mulaw), np.int16)[200:]).max()
    assert loud(whole) > 9000 and loud(gemini.ToPhone()(high.astype(np.int16).tobytes())) < 300     # 6 kHz does not exist on a phone


def test_a_time_to_call_back_is_saved(call):
    model = Model({"toolCall": {"functionCalls": [{"id": "a", "name": "set_callback", "args": {"when": DAY}}]}})
    asyncio.run(call.from_model(model))
    assert call.result["callback"].startswith(DAY) and call.last_message[1] == "toolCall"     # for the log, should it fall silent
    reply = model.sent[0]["toolResponse"]["functionResponses"][0]
    assert reply["id"] == "a" and reply["response"]["result"].startswith("Saved") and reply["scheduling"] == "WHEN_IDLE"


@pytest.mark.parametrize("aloud", ["\u2b50call(when: \"%s\")*", "(set_callback: %s)", "set_callback(when=%s)"])
def test_a_tool_said_aloud_is_carried_out_and_not_heard(call, aloud):
    model = Model(says("Theek hai. ", 1.0), says((aloud % DAY)[:8]), says((aloud % DAY)[8:], 2.0), says(turnComplete=True), says("Kal baat karte hain.", 1.0))
    asyncio.run(call.from_model(model))
    assert call.result["callback"].startswith(DAY) and "Saved" in model.sent[0]["realtimeInput"]["text"]
    assert call.written().endswith("Theek hai. Kal baat karte hain.")
    assert len(call.waiting) < 1.1 * phone.RATE                     # only what she said afterwards


def test_ordinary_words_are_not_taken_for_a_tool(call):
    words, model = "Main aapko kal call (paanch baje) karungi, theek hai? I will call you.", Model()
    model.messages = [says(words, 1.0), says(turnComplete=True)]
    asyncio.run(call.from_model(model))
    assert call.written().endswith(words) and call.waiting and not model.sent


def test_when_interrupted_the_rest_is_never_heard(call):
    model = Model(says("Ek lambi baat", 5.0), {"serverContent": {"interrupted": True}})
    asyncio.run(call.from_model(model))
    assert len(call.waiting) <= gemini.FADE * phone.RATE


def test_when_she_is_stopped_there_is_no_knock(call):
    """28 December: the sound was cut in the middle of a wave, and the rest of that wave came before her next sentence."""
    model = Model(says("Ek lambi baat", 2.0), {"serverContent": {"interrupted": True}}, says(turnComplete=True))
    asyncio.run(call.from_model(model))
    end = np.abs(np.frombuffer(phone.to_pcm(bytes(call.waiting)), np.int16).astype(int))
    assert end[:80].max() > 6000 and end[-8:].max() < 300        # she fades out
    call.waiting.clear()
    quiet = {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(bytes(4800)).decode()}}]}}}
    asyncio.run(call.from_model(Model(says("Ek lambi baat", 2.0), {"serverContent": {"interrupted": True}}, quiet)))
    after = np.frombuffer(phone.to_pcm(bytes(call.waiting[int(gemini.FADE * phone.RATE):])), np.int16)
    assert len(after) and np.abs(after.astype(int)).max() < 50   # and what follows begins from silence


def test_a_lively_agent_varies_more(call):
    assert gemini.temperature({"expression": "lively"}) > gemini.temperature({"expression": "natural"}) > gemini.temperature({}) == 1.0
    assert max(gemini.TEMPERATURE.values()) <= 1.5 and call.temperature == 1.0
    model = Model()

    async def started():
        return json.dumps({"setupComplete": {}})
    model.recv = started
    asyncio.run(gemini.start(model, name="m", voice="hi-in-csagent-10", instructions="x", temperature=1.3))
    assert model.sent[0]["setup"]["generationConfig"]["temperature"] == 1.3


def test_her_voice_is_given_to_the_line_at_the_speed_of_speech(call):
    class Line:
        got = 0

        async def send_json(self, message):
            self.got += len(base64.b64decode(message["media"]["payload"]))

    async def run():
        call.phone, call.may_speak = Line(), True
        call.waiting += gemini.ToPhone()(base64.b64decode(says("", 5.0)["serverContent"]["modelTurn"]["parts"][0]["inlineData"]["data"]))
        speaking = asyncio.create_task(call.speak())
        await asyncio.sleep(1)
        speaking.cancel()
        return Line.got or call.phone.got
    assert 0.9 < asyncio.run(run()) / phone.RATE < 1.6


def test_only_female_hindi_and_indian_english_voices_are_offered():
    found = [{"id": "hi-in-b-10", "display_name": "B 10", "language_code": "hi-IN", "gender": "female", "persona": "Agent / Calm Guide (Nurse)", "accent": "Awadhi Hindi"},
             {"id": "hi-in-b-2", "display_name": "B 2", "language_code": "hi-IN", "gender": "female"},
             {"id": "en-in-a-1", "display_name": "A 1", "language_code": "en-IN", "gender": "female"},
             {"id": "hi-in-m-1", "display_name": "M", "language_code": "hi-IN", "gender": "male"},
             {"id": "fr-fr-a-1", "display_name": "F", "language_code": "fr-FR", "gender": "female"}]
    got = voices.google_voices(found)
    assert [v["id"] for v in got] == ["hi-in-b-2", "hi-in-b-10", "en-in-a-1"] and got[1]["about"] == "Nurse, Awadhi Hindi"


def test_a_voice_that_is_gone_stays_only_where_an_agent_has_it():
    old = [{"model": "m", "label": "M", "voices": [{"id": "a", "label": "A", "sample": True}, {"id": "b", "label": "B"}, {"id": "c", "label": "C"}]}]
    new = [{"model": "m", "label": "M", "voices": [{"id": "a", "label": "A"}]}]
    assert voices.merge(old, new, {("m", "b")}) == [
        {"model": "m", "label": "M", "voices": [{"id": "a", "label": "A", "sample": True}, {"id": "b", "label": "B", "gone": True}]}]


def test_every_page_of_the_list_is_read(monkeypatch):
    pages = {None: {"voices": [{"id": "en-in-a-1", "language_code": "en-IN", "gender": "female"}], "next_page_token": "2"},
             "2": {"voices": [{"id": "hi-in-a-1", "language_code": "hi-IN", "gender": "female"}]}}
    real = httpx.AsyncClient
    monkeypatch.setattr(voices.httpx, "AsyncClient", lambda **k: real(**k, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=pages[request.url.params.get("pageToken")]))))
    assert [v["id"] for v in asyncio.run(voices.google("key"))] == ["hi-in-a-1", "en-in-a-1"]


def test_nothing_is_spoken_when_it_cannot_be_stored(monkeypatch):
    class Box:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def exists(self):
            return False

    async def catalogs(_pool):
        return [{"provider": "google", "catalog": [{"model": "m", "voices": [{"id": "a", "language": "Hindi"}]}]}]

    async def say(*_):
        raise AssertionError("spoken")
    monkeypatch.setattr(voices.files, "storage", Box)
    monkeypatch.setattr(voices.store, "catalogs", catalogs)
    monkeypatch.setattr(voices, "say", say)
    monkeypatch.setenv("GENERATE_VOICE_SAMPLES", "true")
    with pytest.raises(RuntimeError, match="container"):
        asyncio.run(voices.make_samples(None, asyncio.Event()))


def test_it_stops_asking_when_no_voice_can_be_made(monkeypatch):
    asked = []

    class Box:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def exists(self):
            return True

    async def catalogs(_pool):
        return [{"provider": "google", "catalog": [{"model": "m", "voices": [{"id": str(i), "language": "Hindi"} for i in range(60)]}]}]

    async def say(_provider, _model, voice, _words):
        asked.append(voice)
        raise RuntimeError("spending cap")
    monkeypatch.setattr(voices.files, "storage", Box)
    monkeypatch.setattr(voices.store, "catalogs", catalogs)
    monkeypatch.setattr(voices, "say", say)
    monkeypatch.setenv("GENERATE_VOICE_SAMPLES", "1")
    assert asyncio.run(voices.make_samples(None, asyncio.Event())) == 0 and len(asked) == 20


@pytest.mark.parametrize("flag", [None, "", "false", "0", "no"])
def test_make_samples_is_skipped_unless_generate_voice_samples_is_on(monkeypatch, flag):
    asked = []

    async def catalogs(_pool):
        asked.append("catalogs")
        return [{"provider": "google", "catalog": [{"model": "m", "voices": [{"id": "a", "language": "Hindi"}]}]}]

    async def say(*_):
        asked.append("say")
        raise AssertionError("spoken")

    monkeypatch.setattr(voices.store, "catalogs", catalogs)
    monkeypatch.setattr(voices, "say", say)
    if flag is None:
        monkeypatch.delenv("GENERATE_VOICE_SAMPLES", raising=False)
    else:
        monkeypatch.setenv("GENERATE_VOICE_SAMPLES", flag)
    assert asyncio.run(voices.make_samples(None, asyncio.Event())) == 0
    assert asked == []


def test_in_two_hours_is_worked_out_here_on_india_time(monkeypatch):
    """On 26 December 2026 Gemini turned "do ghante baad" into 1:14 pm at 4:44 pm: it had counted from UTC."""
    import server
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 26, 16, 44, 19, tzinfo=tz)
    monkeypatch.setattr(server, "datetime", Clock)
    at, said = server.callback_result("2026-12-26T13:14", 120)      # its own clock time does not count
    assert at.isoformat() == "2026-12-26T18:45:00+05:30" and said.startswith("Saved: Saturday, 26 December, 06:45 PM")
    assert server.callback_result(None, 1)[0] > Clock.now(server.INDIA)
    assert server.callback_result("2026-12-26T19:00")[0].hour == 19
    late, said = server.callback_result("2026-12-26T13:14")
    assert late is None and "it is now 04:44 PM in India" in said and "in_minutes" in said
    assert server.callback_result(None, 300)[0].hour == 21          # 9:45 pm is fine when they ask for it
    late, said = server.callback_result(None, 400)                  # 11:25 pm is not
    assert late is None and "between 8 am and 11 pm" in said
    for nothing in ((None, None), ("", None), ("soon", 0), (None, "x")):
        assert server.callback_result(*nothing)[0] is None


# ---- sounding like a person: what the first call on production showed ----

def test_gemini_asks_for_them_as_people_do_and_gets_no_line_to_read_out():
    from pathlib import Path

    from service import talk
    template = (Path(talk.__file__).parent / "prompt.txt").read_text(encoding="utf-8")

    def told(name, provider, promised=False, **details):
        config = {"fields": [], "spoken_name": "Onco Update", "prompt": "About it.", "agent": {"provider": provider, "personality": "Quick.", "style": {}}}
        return talk.build_prompt(template, config=config, person={"name": name, "short": talk.short_name(name), "details": details}, answers={}, test=False, promised=promised)
    hers = told("Heet Soni", "google")
    assert hers.startswith("YOUR VOICE") and 'ask only "Hello, Heet ji?"' in hers and 'say "Heet ji"' in hers and "Heet Soni ji" not in hers
    assert "[[" not in hers and "bas bata doon" not in hers and "do minute baat ho sakti" not in hers and "the call is recorded, in passing" in hers
    assert "they had asked for a call at this time" in told("Heet Soni", "google", promised=True)
    assert 'as "sir", say' in told("Heet Soni", "google", **{"Address as": "sir"})
    assert '"Hello, Dr. Meera Joshi?"' in told("Dr. Meera Joshi", "google")                # with a title the whole name is natural, and tells who is meant
    other = told("Heet Soni", "openai")
    assert "Never decide to stay silent" in hers and "ALWAYS ANSWER" not in other
    assert "YOUR VOICE" not in other and '"Hello, Heet Soni ji?"' in other and "bas bata doon" in other       # GPT-Live stays as it was


VOICE, QUIET = np.full(160, 5000, np.int16).tobytes(), bytes(320)      # 0.02 seconds


@pytest.mark.parametrize("they, she, after, says", [(0.3, None, (0.9, 1.6), "something short"), (0.0, None, (2.3, 3.0), "silent"), (0.04, None, (2.3, 3.0), "silent"),
                                                    (0.3, 0.5, None, ""), (1.3, None, None, "")])
def test_after_the_hello_she_goes_on_once(call, monkeypatch, they, she, after, says):
    """Gemini took a lone "hello" for nothing to answer: 5.5 seconds of silence. Told to go on, it answered the "hello" as well: everything twice."""
    told, passed = [], []

    async def run():
        async def tell(_model, words):
            told.append((time.monotonic() - asked, words))

        async def picked_up(_self):
            pass
        monkeypatch.setattr(call, "tell", tell)
        monkeypatch.setattr(phone.Call, "ask_for_them", picked_up)
        call.model, call.spoke, voice = object(), True, call.hang_up
        voice.her_voice_end = asked = time.monotonic()
        waiting = asyncio.create_task(call.ask_for_them())
        for i in range(160):
            now = time.monotonic() - asked
            passed.append(any(base64.b64decode(json.loads(call.sound(b"", VOICE if 0.2 < i * 0.02 <= 0.2 + they else QUIET))["realtimeInput"]["audio"]["data"])))
            if she and now > she and voice.her_voice_end == asked:
                voice.her_voice_end = time.monotonic() + 1
            await asyncio.sleep(max(0, asked + (i + 1) * 0.02 - time.monotonic()))
            if waiting.done():
                break
        assert waiting.done() and not call.opening
    asyncio.run(run())
    if after is None:
        assert not told and any(passed) is (they > gemini.SHORT_ANSWER)      # a long answer is heard by Gemini, which answers by itself
    else:
        assert after[0] < told[0][0] < after[1] and says in told[0][1] and "step 2" in told[0][1] and len(told) == 1 and not any(passed)
        assert ("short answer" in call.written()) is (they > gemini.A_WORD)


@pytest.mark.parametrize("answers, new", [(False, True), (True, False)])
def test_when_gemini_stops_answering_it_is_told_and_then_replaced(call, monkeypatch, answers, new):
    """28 December: 34 seconds of silence without any error, while they said hello six times."""
    monkeypatch.setattr(gemini, "NO_REPLY", 0.3)
    monkeypatch.setattr(gemini, "STILL_SILENT", 0.4)
    told = []

    async def tell(_model, words):
        told.append(words)
        if answers:
            call.hang_up.her_voice_end = time.monotonic() + 5

    async def run():
        monkeypatch.setattr(call, "tell", tell)
        call.opening, call.they_spoke, call.hang_up.caller_voice_at = False, 0.0, time.monotonic()
        watch = asyncio.create_task(call.no_reply(None))
        await asyncio.sleep(0.5)
        assert not told                                     # they said nothing: she may be silent
        call.they_spoke, call.hang_up.caller_voice_at = 0.5, time.monotonic()
        await asyncio.wait([watch], timeout=1.5)
        assert watch.done() is new and len(told) == 1
        watch.cancel()
    asyncio.run(run())


def test_a_new_connection_goes_on_with_the_conversation(call, monkeypatch):
    started, sessions, hung_up = [], [], []

    class Silent:
        def __init__(self):
            self.sent = []
            sessions.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def send(self, message):
            self.sent.append(message)

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(60)

    async def start(_model, **given):
        started.append(given["instructions"])

    async def no_reply(_model):
        await asyncio.sleep(0.05)

    async def hang_up(_call):
        hung_up.append(1)
    monkeypatch.setattr(gemini, "connect", lambda key: Silent())
    monkeypatch.setattr(gemini, "api_key", lambda name: "k")
    monkeypatch.setattr(gemini, "start", start)
    monkeypatch.setattr(phone, "hang_up_phone", hang_up)
    call.no_reply = no_reply
    call.transcript.append({"who": "them", "ms": 0, "end": 0, "text": "Dekhna padega", "parts": []})

    async def run():
        call.on_line.set()
        call.early += b"\xff" * 100
        await asyncio.wait_for(call.run_brain(), 5)
    asyncio.run(run())
    assert len(sessions) == 1 + gemini.NEW_BRAINS and hung_up == [1] and call.result["ended_by"] == "brain failed"     # not for ever
    assert "Dekhna padega" not in started[0] and "They: Dekhna padega" in started[1]
    assert "Hello" in sessions[0].sent[0] and "Do not greet them" in sessions[1].sent[0]


def test_a_sentence_begins_without_a_hole(call):
    """Its first piece was played at once and the second came late: a hole and a knock inside the word."""
    played = []

    class Line:
        async def send_json(self, message):
            played.append(time.monotonic())

    async def run():
        call.phone, call.may_speak = Line(), True
        speaking = asyncio.create_task(call.speak())
        piece = phone.to_mulaw(VOICE) * 5 if hasattr(phone, "to_mulaw") else gemini.ToPhone()(np.full(2400, 5000, np.int16).tobytes())
        began = time.monotonic()
        call.waiting += piece
        await asyncio.sleep(0.15)
        assert not played                                   # one piece of a tenth of a second is not enough
        call.waiting += piece * 3
        await asyncio.sleep(0.1)
        assert played and played[0] - began < 0.3
        await asyncio.sleep(0.6)
        played.clear()
        call.waiting += piece                               # a short "ji" does not wait for more
        await asyncio.sleep(0.45)
        assert played
        speaking.cancel()
    asyncio.run(run())


@pytest.mark.parametrize("words, heard, ends", [("Theek hai, namaste.", 2, True), ("Okay, bye!", 3, True), ("Namaste, main Keya. Do minute hain?", 2, False),
                                                ("Hello ji, namaste.", 1, False)])
def test_the_line_closes_soon_after_her_goodbye(call, monkeypatch, words, heard, ends):
    """She said "namaste" and the line stayed open for 18 seconds, until they said bye."""
    monkeypatch.setattr(gemini, "AFTER_GOODBYE", 0.05)
    monkeypatch.setattr(call, "can_end", lambda: True)
    for i in range(heard):
        call.transcript += [{"who": "keya", "ms": i, "end": i, "text": "x", "parts": []}, {"who": "them", "ms": i, "end": i, "text": "haan", "parts": []}]

    async def run():
        await call.from_model(Model(says(words), says(turnComplete=True)))
        await asyncio.sleep(0.2)
    asyncio.run(run())
    assert (call.hang_up.action == "end_call") is ends


@pytest.mark.parametrize("style, they, she_ends, heard", [
    ("stop", (1.0, 1.4), 4.0, None),            # "haan" in the middle: she goes on, and it is no answer to what she asks later
    ("stop", (1.0, 2.2), 4.0, (1.4, 1.7)),      # "ruko ruko bhai": half a second later she hears it, from its beginning
    ("finish", (1.0, 1.7), 4.0, None),
    ("finish", (1.0, 2.5), 4.0, (1.8, 2.1)),
    ("stop", (1.0, 1.5), 4.0, None),            # "okay"
    ("stop", (1.0, 1.1), 1.9, None),            # a sound long before she finished is no answer
    ("stop", (1.6, 1.9), 2.0, (1.9, 2.1)),      # a "haan" into her last word is the answer
    ("stop", (3.0, 3.3), 2.0, (2.9, 3.1)),      # when she is quiet a short "hello" is heard at once
])
def test_only_someone_who_really_talks_stops_her(call, monkeypatch, style, they, she_ends, heard):
    """The second call of 28 December: she broke off at every "haan"."""
    from types import SimpleNamespace
    clock = [0.0]
    monkeypatch.setattr(gemini, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    call.opening, call.talks_over, call.hang_up.her_voice_end = False, gemini.TALKS_OVER[style], she_ends
    voice, quiet = np.full(160, 5000, np.int16).tobytes(), bytes(320)
    first, loud, sent = None, 0, 0
    for i in range(250):
        clock[0] = i * 0.02
        out = base64.b64decode(json.loads(call.sound(b"", voice if they[0] <= clock[0] < they[1] else quiet))["realtimeInput"]["audio"]["data"])
        sent += len(out)
        loud += np.count_nonzero(np.frombuffer(out, np.int16)) / phone.RATE
        if first is None and any(out):
            first = clock[0]
    assert sent >= 250 * 320                                # the sound never stops, or Gemini would not notice the end of a sentence
    if heard is None:
        assert first is None
    else:
        assert heard[0] <= first <= heard[1] and abs(loud - (they[1] - they[0])) < 0.05
