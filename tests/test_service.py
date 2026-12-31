import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "trial")]
os.environ.setdefault("ENV_FILE", str(Path(__file__).resolve().parent / "no-such.env"))
os.environ.update(APP_ENV="dev", PGDATABASE="agenda-dev", PGHOST="none.invalid", CALL_KEYS_SECRET="x" * 40, ONLY_CALL_THESE_NUMBERS="919800000001")

import pytest  # noqa: E402
from service import keys, settings, talk  # noqa: E402
from service.hours import INDIA, may_ring_at, next_open, next_try  # noqa: E402

RULES = {"hours": ["10:00-13:00", "16:00-19:00"], "days": ["mon", "tue", "wed", "thu", "fri", "sat"], "tries_per_day": 2,
         "hours_between_tries": 3, "stop_after_tries": 6}
F = [{"key": "hotel", "label": "Hotel", "type": "yes_no", "required": True}, {"key": "days", "label": "Days", "type": "many", "options": ["1", "2"], "required": True},
     {"key": "meal", "label": "Meal", "type": "one", "options": ["Veg", "Jain"], "required": False}]


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=INDIA)  # 25 December 2026 is a Friday


@pytest.mark.parametrize("now,want", [
    (at(25, 0, 30), at(25, 10)), (at(25, 11), at(25, 11)), (at(25, 13), at(25, 16)), (at(25, 19), at(26, 10)), (at(26, 20), at(28, 10)),
])
def test_calls_only_inside_the_hours(now, want):
    assert next_open(RULES, now) == want


def test_tries():
    assert next_try(RULES, at(25, 10, 30), 1, 1) == at(25, 16)        # three hours later falls in the break
    assert next_try(RULES, at(25, 17), 2, 2) == at(26, 10)            # two today: tomorrow
    assert next_try(RULES, at(25, 17), 6, 2) is None


def test_dev_rings_only_named_numbers():
    assert settings.may_ring("+919800000001") and not settings.may_ring("+919800000002")


def test_keys_open_only_for_their_owner():
    data = keys.lock("secret", "voice:openai")
    assert b"secret" not in data and keys.unlock(data, "voice:openai") == "secret"
    with pytest.raises(RuntimeError):
        keys.unlock(data, "phone:plivo")


def test_short_names():
    assert [talk.short_name(n) for n in ("Dr. Meera Joshi", "Dr.Udit S", "Mr. Kale", "Drishti Rao", "Mrs Rao", "Msgr")] == ["Dr. Meera", "Dr. Udit", "Kale", "Drishti", "Rao", "Msgr"]


def test_answers():
    new = talk.tidy(F, {"hotel": {"value": False, "status": "confirmed", "note": ""}, "days": {"value": [], "status": "confirmed", "note": ""},
                        "meal": {"value": "Veg", "status": "not_answered", "note": ""}})
    assert new["hotel"]["value"] is False and new["hotel"]["status"] == "confirmed"
    assert new["days"]["status"] == "not_answered" and new["meal"]["status"] == "unsure"
    old = {"days": {"value": ["1"], "status": "confirmed", "note": ""}, "hotel": {"value": True, "status": "confirmed", "note": ""}}
    both = talk.merge(old, new)
    assert both["days"]["value"] == ["1"] and both["hotel"]["value"] is False and talk.missing(F, both) == []


def test_prompt_is_complete_and_cannot_be_broken_into():
    config = {"fields": F, "agent": {"personality": "Calm."}, "spoken_name": "Onco Update", "prompt": "Ask {name} about it, 1 to 2 May 2027. [[questions]]"}
    person = {"name": "Dr. [[known]] X", "short": "Dr. X", "details": {"City": "Pune"}}
    text = talk.build_prompt((ROOT / "service/prompt.txt").read_text(), config=config, person=person,
                             answers={"hotel": {"value": True, "status": "confirmed"}}, test=False)
    assert "about it, 1 to 2 May 2027. [[questions]]" in text and "You are calling Dr. [[known]] X" in text
    assert "- Hotel: True" in text and "1. Days (any of: 1, 2)" in text and "never claim to be human" in text and "test call" not in text


def test_every_speaking_choice_changes_what_the_model_is_told():
    seen = set()
    for name, choices in talk.SAYS.items():
        for choice, line in choices.items():
            config = {"fields": F, "agent": {"personality": "x", "style": {name: choice}}, "spoken_name": "E", "prompt": "p"}
            text = talk.build_prompt((ROOT / "service/prompt.txt").read_text(), config=config, person={"name": "A", "short": "A", "details": {}}, answers={}, test=False)
            assert line in text and "[[" not in text
            seen.add(line)
    assert len(seen) == sum(len(c) for c in talk.SAYS.values())
    assert talk.SOUNDS["frequent"] in talk.policy({"listening_sounds": "frequent"}) and talk.CUT_IN["finish"] in talk.policy({"interruptions": "finish"})
    assert talk.policy({}) == talk.phone.POLICY


def test_a_silent_database_does_not_stop_the_calling_loop(monkeypatch):
    import asyncio
    from service import main
    tries, stopping = [], None

    async def silent_then_fine(*_args, **_kw):
        tries.append(1)
        if len(tries) == 1:
            await asyncio.sleep(3600)
        stopping.set()

    async def fine(*_args, **_kw):
        return 0

    async def run():
        nonlocal stopping
        stopping = asyncio.Event()
        await asyncio.wait_for(main.scheduler(None, stopping), 8)
    monkeypatch.setattr(main, "DATABASE_SECONDS", 0.2)
    for owner, name in ((main, "load_keys"), (main, "check_companies"), (main.store, "claim")):
        monkeypatch.setattr(owner, name, fine)
    monkeypatch.setattr(main.store, "recover", silent_then_fine)
    asyncio.run(run())
    assert len(tries) == 2


def test_only_name_and_number_are_filled_in():
    config = {"fields": F, "agent": {"personality": "x"}, "spoken_name": "Onco", "prompt": "Call {name} on { Number }. {hotel} {dates}."}
    text = talk.build_prompt((ROOT / "service/prompt.txt").read_text(), config=config, person={"name": "Dr. {number}", "short": "Rao", "number": "+91", "details": {}}, answers={}, test=False)
    assert "Call Dr. {number} on +91. {hotel} ." in text


def test_a_clear_no_ends_it_and_a_date_needs_no_year():
    schema = talk.answer_schema([{"key": "on", "label": "On", "type": "date", "required": True}])
    assert "declined" in schema["properties"]["result"]["enum"]
    assert "year" in schema["properties"]["answers"]["properties"]["on"]["properties"]["value"]["description"]


def test_she_speaks_the_ticked_languages_and_never_asks_about_it():
    def told(**style):
        config = {"fields": F, "agent": {"personality": "x", "style": style}, "spoken_name": "E", "prompt": "p"}
        return talk.build_prompt((ROOT / "service/prompt.txt").read_text(), config=config, person={"name": "A", "short": "A", "details": {}}, answers={}, test=False)
    assert "Only your opening is always in Hinglish." in told() and told() == told(language="follow")
    assert "They speak English: your whole next reply is in English, not in Hinglish." in told()
    three = told(languages=["tamil", "hindi", "english"], language="tamil")
    assert "You speak Hindi, Indian English and Tamil, and no other language. Only your opening is always in Tamil." in three
    assert "Speak only Tamil, whatever language they speak." in told(languages=["tamil"], language="hinglish")
    for text in (told(), told(languages=["tamil"])):
        assert "Never ask or talk about which language" in text and "is fine" not in text
    assert talk.begins_in({"languages": ["english", "tamil"], "language": "hinglish"}) == "english"


def test_a_promised_call_is_kept_outside_the_campaign_hours():
    rules = {"days": ["mon", "tue", "wed", "thu", "fri", "sat"], "hours": ["10:00-13:00", "16:00-19:00"]}

    def at(day, hour, minute=0):
        return datetime(2026, 12, day, hour, minute, tzinfo=INDIA)
    monday = at(28, 10)
    assert may_ring_at(rules, at(26, 19, 30), None) == monday                        # nobody promised anything
    assert may_ring_at(rules, at(26, 19, 30), at(26, 19, 30)) == at(26, 19, 30)      # they chose half past seven
    assert may_ring_at(rules, at(27, 11), at(27, 11)) == at(27, 11)                  # or Sunday
    assert may_ring_at(rules, at(26, 17), at(26, 19, 30)) == at(26, 19, 30)          # resumed early: not before their time
    assert may_ring_at(rules, at(27, 15), at(27, 11)) == monday                      # hours late: like everyone else
    assert may_ring_at(rules, at(26, 22, 59), at(26, 22, 30)) == at(26, 22, 59)      # late, but they chose it
    assert may_ring_at(rules, at(26, 23, 5), at(26, 22, 50)) == monday               # never after eleven
    assert may_ring_at(rules, at(28, 8), at(28, 8)) == at(28, 8)
    import server
    from service import hours
    assert server.CALLING_HOURS == hours.CHOSEN                                      # what she accepts is what is kept


def test_the_opening_asks_for_them_then_introduces_her_and_a_promised_call_says_so():
    from service.talk import build_prompt, hello_text
    from service.voices import hello_name, trimmed
    with open(os.path.join(os.path.dirname(talk.__file__), "prompt.txt")) as file:
        template = file.read()
    word = b"\x00\x20" * 24_000                                 # a second of sound, with two of silence behind it
    assert 1 < len(trimmed(bytes(4800) + word + bytes(96_000))) / 48_000 < 1.3 and trimmed(bytes(100)) == bytes(100)
    config = {"fields": [], "spoken_name": "Onco Update", "prompt": "About Onco Update.", "agent": {"personality": "Calm.", "style": {}}}
    person = {"name": "Dr. Meera Joshi", "short": "Dr. Joshi", "details": {}}
    new, again = (build_prompt(template, config=config, person=person, answers={}, test=False, promised=p) for p in (False, True))
    assert 'asks only "Hello, Dr. Meera Joshi?"' in new and "Onco Update ke baare mein do minute baat ho sakti hai?" in new and "bola tha na" not in new
    assert "Aapne is time call karne ko bola tha na" in again and "do minute baat" not in again
    assert "Do you have two minutes" not in new                  # English examples pulled Hindi calls into English
    assert "[[" not in new + again and "the call is recorded" in new
    assert hello_text("Dr. Meera Joshi", {}) == "Hello, Dr. Meera Joshi?" and hello_text("Ramesh Rao", {}) == "Hello, Ramesh Rao ji?"
    assert hello_text("Ramesh Rao", {"languages": ["english"], "language": "english"}) == "Hello, Ramesh Rao?"
    assert hello_name("google", "m", "v", "Hello, A?") != hello_name("google", "m", "v", "Hello, B?")


def test_someone_who_has_time_now_is_not_asked_when_to_call():
    """28 December: "abhi batao, hai time mere paas", and she asked for a time to call back again and again."""
    from service.talk import build_prompt
    for provider in ("google", "openai"):
        text = build_prompt((ROOT / "service/prompt.txt").read_text(), config={"fields": [], "agent": {"personality": "x", "provider": provider}, "spoken_name": "Onco", "prompt": "If they are not sure, ask when to call."},
                            person={"name": "A", "short": "A", "details": {}}, answers={}, test=False)
        assert "Do not ask about a callback again, also if the text about this call says to ask for one" in text and "Never a third time" in text
        assert "ask once when to call back" in text


def test_nobody_is_called_by_an_initial():
    assert [talk.short_name(n) for n in ("Dr. V P Singh", "Dr. T Raja", "Dr. T. Raja", "Dr. Mahesh R Desai", "K. L. Rao", "Dr. A")] == [
        "Dr. Singh", "Dr. Raja", "Dr. Raja", "Dr. Mahesh", "Rao", "Dr. A"]


def test_people_are_addressed_as_the_list_says_and_never_guessed():
    from service.talk import build_prompt
    config = {"fields": [], "spoken_name": "Illuminate 4.0 conference", "prompt": "Travel.", "agent": {"personality": "Calm.", "style": {}}}

    def told(details):
        return build_prompt("[[first]] | [[address]]", config=config, person={"name": "Dr. V P Singh", "short": "Dr. Singh", "details": details}, answers={}, test=False)
    assert "Namaste sir, main Keya" in told({"Address as": "sir"}) and 'call them "sir"' in told({"address as ": "sir"})
    assert "Namaste, main Keya" in told({}) and 'no "sir" or "madam"' in told({}) and 'no "sir" or "madam"' in told({"Address as": " "})


@pytest.mark.parametrize("says, after", [("hello", (0.6, 1.2)), ("", (1.2, 1.7)), ("on and on", (2.9, 3.4))])
def test_she_answers_their_hello_and_never_talks_over_it(monkeypatch, tmp_path, says, after):
    """Their "hello?", then their name as a question. The model hears only what comes after that, unless a machine talks on."""
    import phone
    monkeypatch.setattr(phone, "CALLS", tmp_path)

    async def check():
        call = phone.Call({"id": "1", "name": "A", "short": "A", "number": "91"}, "t")
        call.recorder, call.asks_first, call.listening = phone.Recorder(), True, False
        call.hello, call.hello_text, played, began = b"\x10" * 800, "Hello, A?", [], phone.time.monotonic()
        call.early += b"\xff" * 100

        async def play(_sound):
            played.append(phone.time.monotonic() - began)
        monkeypatch.setattr(call, "play", play)
        asking = asyncio.create_task(call.ask_for_them())
        while not played:
            now = phone.time.monotonic() - began
            if says == "hello" and 0.2 < now < 0.5 or says == "on and on":
                call.hang_up.caller_voice_at = phone.time.monotonic()
            await asyncio.sleep(0.01)
        asking.cancel()
        assert after[0] < played[0] < after[1] and call.listening and call.may_speak
        assert bool(call.early) == (says == "on and on") and call.transcript[0]["text"] == "Hello, A? "
    asyncio.run(check())


def test_in_dev_only_a_named_campaign_rings_real_people_and_it_is_no_test(monkeypatch):
    stranger, real, other = "+919800000002", "ae4d6a28-c038-45d2-b14e-c7bf9ec13b67", "cfe0d0c2-f7a2-447e-998b-dd169d75f260"
    monkeypatch.setattr(settings, "REAL_CAMPAIGNS", {real})
    assert settings.may_ring(stranger, real) and not settings.may_ring(stranger, other) and not settings.may_ring(stranger)
    assert settings.is_test(other) and not settings.is_test(real)
    assert stranger not in settings.ONLY_THESE                   # only our own phones ring outside the calling hours


def test_windows_stop_signals_fall_back_when_asyncio_handlers_are_missing(monkeypatch):
    """Windows raises NotImplementedError from loop.add_signal_handler."""
    import signal
    from service import main

    previous = {name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM)}

    async def run():
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()

        def missing(*_args, **_kw):
            raise NotImplementedError

        monkeypatch.setattr(loop, "add_signal_handler", missing)
        main.install_stop_signals(stopping)
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)
        await asyncio.sleep(0)
        assert stopping.is_set()

    try:
        asyncio.run(run())
    finally:
        for name, handler in previous.items():
            signal.signal(name, handler)
