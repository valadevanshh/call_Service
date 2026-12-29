"""How the phone lines are used: as many calls as Plivo allows, and never one more."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
import test_service  # noqa: F401  its settings must come first
from service import main

import phone


def a_call(state="talking", moving=False, **result):
    return SimpleNamespace(state=state, moving=moving, result=result)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(main, "running", {})
    monkeypatch.setattr(main, "talking", {})
    monkeypatch.setitem(main.beat, "full_until", 0.0)
    monkeypatch.setitem(main.beat, "check_now", False)


def test_a_line_is_free_at_hang_up_and_a_transfer_has_two():
    main.talking.update(b=a_call(), c=a_call(moving=True), d=a_call(hangup_cause="Normal Hangup"), e=a_call(state="done"),
                        f=a_call(moving=True, hangup_cause="Normal Hangup"))
    main.running.update(dict.fromkeys("abcdef"))     # a is about to be dialled
    assert main.lines_used() == 1 + 1 + 2


def rounds(monkeypatch, *, lines=5, elsewhere=0, answers=()):
    """Runs the calling loop until it has nothing to do. Returns what it asked the database for."""
    asked, answers = [], list(answers)
    stopping = None

    async def fine(*_a, **_k):
        return True

    async def works(_pool):
        return ("openai",)

    async def none(*_a, **_k):
        return elsewhere

    async def claim(_pool, *, lines_free, hung_up, voices, own_phones):
        asked.append((lines_free, hung_up))
        if not answers:
            stopping.set()
            return None
        return answers.pop(0)

    async def one_call(_pool, job):
        main.talking[job["id"]] = a_call()
        await asyncio.sleep(60)

    async def run():
        nonlocal stopping
        stopping = asyncio.Event()
        try:
            await asyncio.wait_for(main.scheduler(None, stopping), 2)
        except TimeoutError:
            pass
    for owner, name, new in ((main, "load_keys", fine), (main, "check_companies", works), (main, "one_call", one_call), (main, "LINES", lines), (phone, "DIAL_GAP", 0),
                             (main.store, "alive", fine), (main.store, "recover", none), (main.store, "lines_elsewhere", none), (main.store, "claim", claim)):
        monkeypatch.setattr(owner, name, new)
    asyncio.run(run())
    return asked


def test_new_calls_leave_the_spare_lines_alone(monkeypatch):
    asked = rounds(monkeypatch, answers=[{"id": n} for n in range(9)])
    assert [free for free, _ in asked] == [3, 2, 1]


def test_the_lines_of_an_old_version_count_during_a_release(monkeypatch):
    assert rounds(monkeypatch, elsewhere=2)[0][0] == 1


def test_someone_who_must_wait_does_not_hold_up_the_next(monkeypatch):
    assert len(rounds(monkeypatch, answers=[False] * 50)) == 51      # within two seconds, not three seconds each


def test_after_a_refusal_nobody_is_dialled_for_a_moment(monkeypatch):
    monkeypatch.setitem(main.beat, "full_until", float("inf"))
    assert rounds(monkeypatch) == []


@pytest.mark.parametrize("cause", ['not dialled: {"error": "Concurrency Limit Breached"}', "Concurrency Limit Breached", main.NOT_US])
def test_a_full_plivo_is_nobodys_fault(monkeypatch, tmp_path, cause):
    done, dialled = [], []

    async def reaches_us():
        return cause != main.NOT_US

    async def dial(call):
        dialled.append(call)
        call.result["hangup_cause"] = cause
        await call.finish()

    async def put_back(_pool, job):
        done.append(job["id"])
        return "back"
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    monkeypatch.setattr(phone, "dial", dial)
    monkeypatch.setattr(main, "reaches_us", reaches_us)
    monkeypatch.setattr(main.store, "put_back", put_back)    # save() would need a database and fail
    config = {"fields": [], "transfer": [], "agent": {"personality": "x", "voice": "nira"}, "spoken_name": "Onco", "prompt": "p", "rules": {"longest_call_minutes": 6}}
    job = {"id": "1", "phone": "+919800000001", "campaign_id": "3", "campaign_name": "C", "config": config, "meta": {"callId": "22222222", "toName": "Dr. Meera"}}
    asyncio.run(main.one_call(None, job))
    assert done == ["1"] and main.beat["full_until"] > 0
    assert bool(dialled) is (cause != main.NOT_US)       # a version Plivo does not reach rings nobody


@pytest.mark.parametrize("answers, ours", [("me", True), ("the new version", False), (None, False)])
def test_a_version_knows_whether_plivo_reaches_it(monkeypatch, answers, ours):
    """28 December: the old version dialled during a release, and the call was cut when they picked up."""
    real = httpx.AsyncClient
    reply = httpx.Response(503) if answers is None else httpx.Response(200, json={"ok": True, "me": main.ME if answers == "me" else answers})
    monkeypatch.setattr(phone, "public_url", "https://calls.test")
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **k: real(**k, transport=httpx.MockTransport(lambda request: reply)))
    assert asyncio.run(main.reaches_us()) is ours


def test_a_new_call_to_the_same_person_is_not_forgotten_with_the_old_one():
    main.running["a"], main.talking["a"] = "new", a_call()
    main.forget("a", "old")
    assert main.lines_used() == 1
    main.forget("a", "new")
    assert not main.running and not main.talking


@pytest.mark.parametrize("free", [True, False])
def test_a_transfer_needs_a_free_line(monkeypatch, tmp_path, free):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    said = []

    async def nothing():
        pass

    async def send(text):
        said.append(text)

    async def run():
        call = phone.Call({"id": "1", "name": "Heet", "short": "Heet", "number": "919800000001", "transfer_to": ["919800000002"]}, "t")
        call.line_free, call.transfer, call.make_briefing = (lambda: free), nothing, nothing
        await call.from_helper({"type": "response.output_item.done", "item": {"type": "function_call", "name": "need_person", "arguments": "{}", "call_id": "1"}}, SimpleNamespace(send=send))
        assert bool(call.moves) == free and call.result["need_person"]
        assert ("being connected" if free else "will call them back") in said[0]
    asyncio.run(run())


@pytest.mark.parametrize("given, connects", [({"why": "travel desk", "now": False}, False), ({"why": "travel desk", "now": True}, True), ({"why": ""}, True)])
def test_who_wants_to_be_contacted_later_is_not_connected_now(given, connects):
    async def send(message):
        said.append(message)

    async def nothing():
        pass

    async def run():
        call = phone.Call({"id": "1", "name": "N", "short": "N", "number": "919800000001", "transfer_to": ["919800000002"]}, "t")
        call.make_briefing = call.transfer = nothing
        await call.from_helper({"type": "response.output_item.done", "item": {"type": "function_call", "name": "need_person", "arguments": phone.json.dumps(given), "call_id": "1"}},
                               SimpleNamespace(send=send))
        assert bool(call.moves) == connects and call.result["need_person"]      # either way the team hears of it
        assert ("being connected" in said[0]) == connects and ("will call them back" in said[0]) != connects
    said = []
    asyncio.run(run())


def ended(read=None, words=(), **result):
    return SimpleNamespace(result={"answered": True, "need_person": False, "ai_cost_usd": 0, **({"details": read} if read else {}), **result}, connected=False,
                           transcript=[{"who": "them", "text": w} for w in words], folder=phone.CALLS / "x")


def test_when_the_ai_fails_in_a_call_it_is_checked_before_the_next_one():
    for call, expected in ((ended(ended_by="brain failed"), True), (ended(words=["haan"]), True), (ended(words=["haan"], read={"result": "talked"}), False), (ended(), False)):
        main.beat["check_now"] = False
        main.outcome(call)
        assert main.beat["check_now"] is expected


def test_without_credit_nobody_else_is_rung(monkeypatch):
    """26 December: seven doctors picked up to silence, because the credit ended between two checks."""
    checks = []

    async def fine(*_a, **_k):
        return 0

    async def check(_pool):
        checks.append(1)
        return ("openai",) if len(checks) == 1 else ()

    async def claim(_pool, **_k):
        claimed.append(1)
        main.beat["check_now"] = True          # this call finds out that the credit is gone
        return {"id": len(claimed)}

    async def one_call(_pool, _job):
        pass
    claimed = []
    for owner, name, new in ((main, "load_keys", fine), (main, "check_companies", check), (main, "one_call", one_call), (phone, "DIAL_GAP", 0),
                             (main.store, "alive", fine), (main.store, "recover", fine), (main.store, "lines_elsewhere", fine), (main.store, "claim", claim)):
        monkeypatch.setattr(owner, name, new)

    async def run():
        stopping = asyncio.Event()
        asyncio.get_running_loop().call_later(0.5, stopping.set)
        await asyncio.wait_for(main.scheduler(None, stopping), 5)
    asyncio.run(run())
    assert len(claimed) == 1 and len(checks) == 2
