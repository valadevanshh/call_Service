"""After a call: nothing they said is lost, asked again or put on the to-do list twice. What went wrong on 26 December 2026."""
import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import test_service  # noqa: F401  its settings must come first
from service import files, main, store, talk

import phone

F = test_service.F


def said(*pieces):
    """The pieces in the order in which they arrive: (who, when it was spoken, text)."""
    call = SimpleNamespace(transcript=[], ms_before=0, log=lambda *_a, **_k: None)
    for who, ms, text in pieces:
        phone.Call.heard(call, who, text, ms)
    return call.transcript


def test_a_quick_answer_stands_behind_its_own_question():
    """"Yes" to Chennai arrived only after the next question, so the city was taken as never answered."""
    lines = phone.in_order(said(("keya", 1000, "Aap Chennai se"), ("keya", 1300, " hi aayenge na?"), ("keya", 4000, " Flight ya"), ("keya", 4300, " train?"),
                                ("them", 2000, " Yes"), ("them", 5000, " Already"), ("them", 5300, " booked")))
    assert [(line["who"], line["text"].strip()) for line in lines] == [("keya", "Aap Chennai se hi aayenge na?"), ("them", "Yes"), ("keya", "Flight ya train?"), ("them", "Already booked")]


def test_a_small_haan_does_not_cut_her_sentence_and_a_pause_does_not_make_two_lines():
    lines = phone.in_order(said(("keya", 0, "Team"), ("keya", 300, " aapko"), ("them", 400, " haan"), ("keya", 600, " bata degi."), ("keya", 9000, " Theek hai?")))
    assert [line["text"].strip() for line in lines] == ["Team aapko bata degi.", "haan", "Theek hai?"]
    lines = phone.in_order(said(("them", 0, "Main"), ("them", 4000, " Surat se"), ("keya", 9000, "Achha")))
    assert [line["text"].strip() for line in lines] == ["Main Surat se", "Achha"]


def test_a_line_corrected_during_the_call_stays_corrected():
    transcript = said(("keya", 0, "Theek hai."), ("keya", 300, " end_call()"))
    transcript[0]["text"] = "Theek hai."
    assert [line["text"] for line in phone.in_order(transcript)] == ["Theek hai."]


def test_a_stored_transcript_is_read_back():
    written = "[   1.3] Keya: Hello, Dr. Meera?\n[   2.0] Dr. Meera: Yes: speaking\n[   3.0] Keya: Achha.\n\nJi.\n[   9.0] Dr. Meera: "
    assert talk.from_text(written) == [{"who": "keya", "text": "Hello, Dr. Meera?"}, {"who": "them", "text": "Yes: speaking"}, {"who": "keya", "text": "Achha.\n\nJi."}]


def test_mostly_is_an_answer_and_what_is_not_needed_is_not_missing():
    answers = talk.tidy(F, {"hotel": {"value": True, "status": "unsure", "note": "mostly"}, "days": {"value": [], "status": "not_needed", "note": ""}, "meal": {}})
    assert answers["hotel"]["status"] == "unsure" and answers["days"]["status"] == "not_needed" and talk.missing(F, answers) == []
    assert [f["key"] for f in talk.missing(F, {**answers, "days": {"value": None, "status": "not_answered"}})] == ["days"]


def test_labels_are_short_on_the_to_do_list():
    assert [talk.label({"label": name}) for name in ("Coming to Mumbai: date and time of day", "Travelling from (city, and airport or station)", "Full name, as on the ID", "Hotel")] == [
        "Coming to Mumbai", "Travelling from", "Full name", "Hotel"]


def ended(**result):
    return SimpleNamespace(result={"answered": True, "need_person": False, "ai_cost_usd": 0, **result}, connected=False,
                           transcript=[{"who": "them", "text": "haan"}], folder=phone.CALLS / "x")


def test_a_failed_reading_is_no_answer_yet_and_a_promised_call_back_is_kept():
    out = main.outcome(ended(callback="2026-12-29T11:00:00+05:30"))
    assert out["unread"] and out["result"] == "talked" and out["error"] == store.UNREAD and out["callback"]
    assert main.outcome(ended(need_person=True))["result"] == "wants_person"
    assert not main.outcome(ended(details={"result": "talked"}))["unread"]


@pytest.mark.parametrize("fails, tried, kept", [
    (None, ["a", "c"], [("old", None), ("a", "talked"), ("c", "talked")]),              # "b" has no transcript yet
    (httpx.ConnectError("no credit"), ["a"], [("old", None)]),                          # broken for everybody: do not ask again and again
    (ValueError("odd transcript"), ["a", "c"], [("old", None)]),                        # broken for one: the others still get their turn
])
def test_answers_are_read_later_from_the_stored_transcript(monkeypatch, fails, tried, kept):
    asked, saved, TALKED = [], [], datetime(2026, 12, 26, 14, 30, tzinfo=UTC)
    assert "Saturday, 26 December 2026, 08:00 PM" in talk.right_now(TALKED)

    async def unread(_pool):
        return [{"id": i, "job_id": str(uuid4()), "name": i, "transcript": i, "again": None, "talked_at": TALKED, "too_old": i == "old", "fields": F, "spoken_name": "Onco"} for i in ("old", "a", "b", "c")]

    async def read(name):
        return None if name == "b" else f"[   1.0] Dr. X: {name}".encode()

    async def read_call(lines, _config, _again, todo, at):
        assert todo == {"open": [], "done": []} and at == TALKED      # "tomorrow" is counted from the call, not from now
        asked.append(lines[0]["text"])
        if fails:
            raise fails
        return {"result": "talked"}, 0.001

    async def save_read(_pool, log_id, read, _dollars=0):
        saved.append((log_id, read and read["result"]))
    async def todo(_pool, _person):
        return {"open": [], "done": []}
    for owner, name, new in ((store, "todo", todo), (store, "unread", unread), (files, "read", read), (talk, "read_call", read_call), (store, "save_read", save_read)):
        monkeypatch.setattr(owner, name, new)
    asyncio.run(main.read_unread(None))
    assert asked == tried and saved == kept


class Remarks:
    """The to-do rows of one person, as the database keeps them."""

    def __init__(self):
        self.rows = []

    async def fetch(self, _sql, _person):
        return self.rows

    async def fetchrow(self, _sql, _person):
        return next((r for r in reversed(self.rows) if not r["meta"].get("doneAt")), None)

    async def execute(self, sql, *values):
        if sql.startswith("INSERT"):
            self.rows.append({"id": values[0], "body": values[3], "meta": values[4]})
        else:
            row = next(r for r in self.rows if r["id"] == values[0])
            row.update(body=values[1], meta={**row["meta"], **values[2]})

    def left(self):
        return [(i["kind"], i["text"]) for r in self.rows for i in r["meta"]["items"] if not i.get("doneAt")]

    def tick(self, text):
        next(i for r in self.rows for i in r["meta"]["items"] if i["text"] == text).update(doneAt="x", doneBy="kalyani")


JOB = {"id": 1, "project_id": 2}


def after(db, *, call=None, to_do=(), ring=False, ask=None, seen=None, **more):
    """One call was read, and the team's list is brought up to date."""
    async def run():
        ids = {i["text"]: i["id"] for i in (await store.todo(db, 1))["open"]}
        read = {"to_do": [{"id": ids.get(old, ""), "kind": kind, "text": text} for kind, text, old in to_do]}
        await store.task(db, JOB, talk.points(read, call=ring, clear_up=[call] if call else None, ask=ask), seen=list(ids.values()) if seen is None else seen, **more)
    asyncio.run(run())


def test_one_phone_call_covers_everything_there_is_to_ask():
    read = {"to_do": [
        {"id": "", "kind": "send", "text": "Send them the programme."}, {"id": "", "kind": "send", "text": "The programme"}, {"id": "", "kind": "check", "text": "check-in time at the hotel"}]}
    assert [(i["kind"], i["text"]) for i in talk.points(read, call=True, clear_up=["finalise the flight timings"], ask=["Hotel", "Car"], note="The transfer on 26 Dec did not connect")] == [
        ("call", "to finalise the flight timings; ask for: Hotel, Car. The transfer on 26 Dec did not connect"), ("send", "the programme"), ("check", "check-in time at the hotel")]
    assert [i["text"] for i in talk.points({}, call=True)] == ["them back"] and [i["text"] for i in talk.points({}, call=True, ask=["Hotel"])] == ["to ask for: Hotel"]
    assert talk.points({"to_do": []}, call=False, clear_up=["ask about the hotel"]) == []
    assert len(talk.points({"to_do": [{"id": "", "kind": "check", "text": str(n)} for n in range(9)]}, call=True)) == 3


def test_a_call_is_only_for_what_is_open_and_says_it_once():
    answers = {"going": {"status": "unsure"}, "hotel": {"status": "confirmed"}, "car": {"status": "not_answered"}}
    read = {"call": [{"about": ["going"], "text": "Call to Confirm Friday or Saturday."}, {"about": ["hotel"], "text": "confirm the hotel night"}, {"about": ["car"], "text": "ask about the car"},
                     {"about": [], "text": "talk about the invoice"}, {"about": ["going", "car"], "text": "confirm Friday or Saturday"}]}
    assert talk.to_clear_up(read, answers) == ["confirm Friday or Saturday", "talk about the invoice"]
    assert talk.to_clear_up({}, {}) == []


def test_a_later_call_rewrites_the_list_of_this_person():
    db = Remarks()
    after(db, call="confirm the arrival", ring=True, ask=["Hotel"], to_do=[("check", "if the session can move", None), ("send", "the programme", None)], urgent=True, why="first")
    assert db.left() == [("call", "to confirm the arrival; ask for: Hotel"), ("check", "if the session can move"), ("send", "the programme")] and db.rows[0]["meta"]["urgent"]
    after(db, ring=True, ask=["Car"], to_do=[("check", "if the session can move to Sunday", "if the session can move")], why="second")
    assert db.left() == [("call", "to ask for: Car"), ("check", "if the session can move to Sunday")] and len(db.rows) == 1
    assert db.rows[0]["meta"]["why"] == "second" and not db.rows[0]["meta"]["urgent"]
    assert [i["text"] for i in db.rows[0]["meta"]["items"] if i.get("doneBy") == "keya"] == ["the programme"]      # settled, and the team can still find it


def test_the_same_words_without_their_id_are_not_lost():
    db = Remarks()
    after(db, to_do=[("send", "the programme", None)])
    after(db, to_do=[("send", "The programme", None)])
    assert [text.lower() for _, text in db.left()] == ["the programme"] and len(db.rows[0]["meta"]["items"]) == 1


def test_what_the_team_ticked_does_not_come_back_and_a_new_wish_does():
    db = Remarks()
    after(db, ring=True, to_do=[("send", "the programme", None)])
    seen = [i["id"] for i in db.rows[0]["meta"]["items"]]
    db.tick("the programme")        # while the next call was still running, which knew it as open
    asyncio.run(store.task(db, JOB, [{"id": seen[1], "kind": "send", "text": "the full programme"}, {"id": "", "kind": "send", "text": "the programme"},
                                     {"id": "", "kind": "send", "text": "a visa letter"}], seen=seen))
    assert db.left() == [("send", "a visa letter")]


def test_everything_settled_closes_the_list_and_the_next_call_starts_a_new_one():
    db = Remarks()
    after(db, ring=True, ask=["Hotel"])
    after(db)
    assert db.left() == [] and db.rows[0]["meta"]["doneBy"] == "keya"
    after(db, to_do=[("send", "a visa letter", None)])
    assert db.left() == [("send", "a visa letter")] and len(db.rows) == 2


def test_nothing_is_settled_by_a_call_that_did_not_know_the_list_or_was_not_picked_up():
    db = Remarks()
    after(db, call="confirm the arrival", ring=True, to_do=[("send", "the programme", None)], urgent=True)
    before = db.left()
    after(db, seen=[])
    assert db.left() == before
    after(db, to_do=[("check", "the hotel", None)], seen=[])
    assert db.left() == [*before, ("check", "the hotel")] and db.rows[0]["meta"]["urgent"]


def test_the_model_sees_the_list_and_can_only_go_on_with_open_points():
    todo = {"open": [{"id": "a1", "kind": "call", "text": "to ask for: Hotel"}, {"id": "b2", "kind": "send", "text": "the programme"}], "done": [{"id": "c3", "kind": "check", "text": "the hotel"}]}
    words = talk.list_so_far(todo)
    assert "- open: call to ask for: Hotel" in words and "- open, id b2: send the programme" in words and "- done: check the hotel" in words
    assert talk.list_so_far(None) == talk.list_so_far({"open": [], "done": []}) == ""
    assert talk.answer_schema(F, ["b2"])["properties"]["to_do"]["items"]["properties"]["id"]["enum"] == ["b2", ""]


def test_our_foundry_reads_the_call_and_never_openai_directly(monkeypatch):
    sent = []

    def answer(request):
        sent.append((str(request.url), dict(request.headers), json.loads(request.content)))
        out = {"result": "talked", "summary": "s", "call": [], "to_do": [], "to_check": [], "answers": {}}
        return httpx.Response(200, json={"status": "completed", "usage": {}, "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(out)}]}]})
    real = httpx.AsyncClient
    monkeypatch.setattr(talk.httpx, "AsyncClient", lambda **k: real(**k, transport=httpx.MockTransport(answer)))
    monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://ours.cognitiveservices.azure.com/")
    monkeypatch.setenv("FOUNDRY_KEY", "k")
    todo = {"open": [{"id": "b2", "kind": "send", "text": "the programme"}], "done": []}
    read, _ = asyncio.run(talk.read_call([{"who": "them", "text": "Yes"}], {"fields": F, "spoken_name": "Illuminate"}, None, todo))
    (url, head, body), = sent
    assert url == "https://ours.cognitiveservices.azure.com/openai/v1/responses" and head["api-key"] == "k" and "authorization" not in head
    assert body["store"] is False and "send the programme" in body["instructions"] and read["seen"] == ["b2"]
    monkeypatch.setattr(talk, "api_key", lambda name: "")
    with pytest.raises(RuntimeError, match="Foundry is not set up"):
        asyncio.run(talk.read_call([], {"fields": F, "spoken_name": "x"}))
    assert len(sent) == 1


@pytest.mark.parametrize("voice, ends", [(False, True), (True, False)])
def test_a_line_without_a_single_sound_ends_early_and_someone_on_hold_does_not(monkeypatch, voice, ends):
    monkeypatch.setattr(phone, "NOBODY_SECONDS", 0.2)
    now = time.monotonic()
    call = SimpleNamespace(result={"ended_by": None}, silence_seconds=45, hang_up=SimpleNamespace(action=None, asked_at=0.0, her_voice_end=now - 10, caller_voice_at=now if voice else 0.0))

    async def run():
        try:
            await asyncio.wait_for(phone.Call.end_anyway(call), 1.3)
        except TimeoutError:
            pass
    asyncio.run(run())
    assert (call.result["ended_by"] == "silence") is ends


def test_our_own_failure_says_what_really_happened():
    """The phone line only says "Normal Hangup" when it was our voice that stopped."""
    for fault, cause, error in (("{'code': 'insufficient_quota', 'message': \"You've used up your credit.\", 'param': None}", "Normal Hangup", "You've used up your credit."),
                                ("ConnectionError: gone", "Normal Hangup", "ConnectionError: gone"), (None, "Normal Hangup", "the voice stopped"), (None, "not dialled: no voice", "not dialled: no voice")):
        out = main.outcome(ended(ended_by="brain failed", hangup_cause=cause, fault=fault))
        assert (out["result"], out["error"]) == ("our_fault", error)
