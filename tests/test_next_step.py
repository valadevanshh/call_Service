"""What happens with a person after a call: who is rung again, when, and who never. No database, no calls."""
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

sys.path[:0] = [str(Path(__file__).parents[1]), str(Path(__file__).parents[1] / "trial")]
import test_service  # noqa: E402, F401  its settings must come first
from service import store  # noqa: E402
from service.hours import INDIA, wished  # noqa: E402

NOW = datetime(2026, 12, 26, 18, 5, tzinfo=INDIA)      # a Saturday
RULES = {"days": ["mon", "tue", "wed", "thu", "fri", "sat"], "hours": ["10:00-13:00", "16:00-19:00"], "after_hang_up": "again", "after_giving_up": "team",
         "tries_per_day": 2, "hours_between_tries": 3, "stop_after_tries": 3}
FIELDS = [{"key": "hotel", "label": "Hotel", "type": "text", "required": True}]
YES = {"hotel": {"value": "Both nights", "status": "confirmed", "note": ""}}


class Conn:
    def __init__(self, campaign):
        self.campaign, self.saved = campaign, None

    async def fetchval(self, *_):
        return self.campaign

    async def fetchrow(self, *_):
        return {"created_by": None, "submitted_by": None}

    async def execute(self, sql, *args):
        if "UPDATE jobs SET status" in sql:
            self.saved = {"status": args[1], "at": args[3], **args[5]}


def after(monkeypatch, result, *, answers=None, campaign="running", meta=None, answered=True, callback=None, **read):
    lists = []

    async def task(_conn, _job, items, **_):
        lists.extend(items)

    async def tell(*_):
        pass

    monkeypatch.setattr(store, "task", task)
    monkeypatch.setattr(store, "tell", tell)
    conn = Conn(campaign)
    told = {"result": result, "summary": "s", "answers": answers or {}, "call": [], "to_do": [], "to_check": [], "call_at": None, "waits_for": "nothing", **read} if answered else {}
    job = {"id": uuid4(), "campaign_id": uuid4(), "project_id": uuid4(), "attempts": 1, "phone": "+910000000001", "config": {"rules": RULES, "fields": FIELDS}}
    state = asyncio.run(store.settle(conn, job, {"toName": "Dr. A", **(meta or {})}, {"answered": answered, "result": result, "read": told, "callback": callback}, NOW))
    return state, conn.saved, [i["text"] for i in lists if i["kind"] == "call"]


def test_a_day_they_named_is_kept_although_the_call_was_cut(monkeypatch):
    state, saved, calls = after(monkeypatch, "call_back", call_at="2026-12-28T11:00")
    assert (state, saved["status"], saved["callbackAt"]) == ("more", "queued", "2026-12-28T11:00:00+05:30") and saved["at"] and not calls


def test_on_hold_nobody_is_rung_not_even_at_a_time_they_chose(monkeypatch):
    for campaign in ("paused", "waiting_approval"):
        state, saved, _ = after(monkeypatch, "call_back", call_at="2026-12-28T11:00", campaign=campaign)
        assert state == "more" and saved["callbackAt"] and saved["at"] is None


def test_a_time_saved_early_in_the_call_does_not_count_once_all_is_answered_or_refused(monkeypatch):
    soon = datetime(2026, 12, 28, 11, tzinfo=INDIA)
    assert after(monkeypatch, "talked", answers=YES, callback=soon)[0] == "finished"
    assert after(monkeypatch, "declined", callback=soon)[0] == "finished"
    assert after(monkeypatch, "refused", callback=soon)[0] == "refused"
    assert after(monkeypatch, "call_back", answers=YES, callback=soon)[0] == "more"      # they really want this call


@pytest.mark.parametrize("who, words", [("team", "First send them what they wait for"), ("person", "First check if it has come")])
def test_who_waits_for_something_is_not_rung_before_that(monkeypatch, who, words):
    state, saved, calls = after(monkeypatch, "talked", waits_for=who)
    assert (state, saved["status"], saved["at"]) == ("waits", "failed", None) and calls == [f"to ask for: Hotel. {words}"]


def test_open_questions_without_a_reason_to_wait(monkeypatch):
    assert after(monkeypatch, "talked")[0] == "more"      # the campaign's own choice: once more by herself
    state, _, calls = after(monkeypatch, "talked", meta={"partials": 1})
    assert state == "with_team" and calls == ["to ask for: Hotel"]
    assert after(monkeypatch, "wants_person", call_at="2026-12-28T11:00")[0] == "with_team"


def test_busy_is_tried_sooner_than_no_answer(monkeypatch):
    morning = lambda r: after(monkeypatch, r, answered=False)[1]["at"]  # noqa: E731
    monkeypatch.setattr(sys.modules[__name__], "NOW", datetime(2026, 12, 26, 10, tzinfo=INDIA))
    assert (morning("busy").hour, morning("no_answer").hour) == (11, 16)


def test_a_wish_that_cannot_be_used_is_no_time():
    assert wished(None, NOW) is wished("Monday", NOW) is wished("2026-12-25T11:00", NOW) is wished("2027-06-01T11:00", NOW) is None
    assert wished("2026-12-28T06:30", NOW).hour == 11


def test_only_our_own_test_phones_may_ring_at_night(monkeypatch):
    from service import settings
    monkeypatch.setenv("ANY_TIME_NUMBERS", "91 98000 00001, none")
    assert settings.numbers("ANY_TIME_NUMBERS") & settings.ONLY_THESE == {"+919800000001"}
    monkeypatch.delenv("ANY_TIME_NUMBERS")
    assert not settings.numbers("ANY_TIME_NUMBERS")      # nobody named: the hours count for everyone
