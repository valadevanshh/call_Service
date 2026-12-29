"""A live transfer: Plivo moves the call only when our side closes the line."""
import time

import httpx
import pytest
import test_service  # noqa: F401  its settings must come first
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import phone


class Plivo:
    """Answers like Plivo, and remembers what it was asked."""

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def post(self, path, json):
        self.asked.append(("post", path, json))
        if isinstance(self.answer, Exception):
            raise self.answer
        return httpx.Response(self.answer, json={})

    async def delete(self, path):
        self.asked.append(("delete", path, None))
        return httpx.Response(204)


@pytest.fixture
def ready(monkeypatch, tmp_path):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    monkeypatch.setattr(phone, "public_url", "https://keya.test")
    call = phone.Call({"id": "1", "name": "Heet", "short": "Heet", "number": "919800000001", "transfer_to": ["919800000002", "919800000003"]}, "t")
    call.hello, call.uuid = b"\xff" * 160, "u1"
    monkeypatch.setitem(phone.calls, call.token, call)
    return call


def talk_until_moved(call, monkeypatch, answer):
    company = Plivo(answer)
    monkeypatch.setattr(phone, "plivo", lambda: company)

    def start_brain():
        call.hang_up.her_voice_end = time.monotonic() + 1.05     # she says that she is connecting them
        call.moves = {phone.asyncio.create_task(call.transfer())}
    monkeypatch.setattr(call, "start_brain", start_brain)
    with TestClient(phone.app) as web, web.websocket_connect(f"/p/{call.token}/ws") as line:
        with pytest.raises(WebSocketDisconnect):
            while True:
                line.receive_json()
    return company


@pytest.mark.parametrize("answer", [202, 404, httpx.ConnectTimeout("slow")])
def test_our_line_closes_for_a_transfer_and_the_call_goes_on(ready, monkeypatch, answer):
    company = talk_until_moved(ready, monkeypatch, answer)
    assert [kind for kind, *_ in company.asked] == ["post"]         # moved, never hung up
    assert company.asked[0][2]["aleg_url"] == f"https://keya.test/p/{ready.token}/transfer"
    assert ready.state == "transferring" and ready.away.is_set() and not ready.over.is_set() and ready.result["ended_by"] is None


def test_the_team_is_rung_even_when_plivo_does_not_move_the_call(ready):
    line = phone.our_line(ready.token)
    assert line.index("</Stream>") < line.index("<Wait") < line.index(f"<Redirect method=\"POST\">https://keya.test/p/{ready.token}/transfer<")


def test_every_team_phone_is_tried_then_keya_comes_back(ready, monkeypatch):
    monkeypatch.setattr(ready, "start_brain", lambda: None)
    ready.moving, ready.recorder = True, phone.Recorder()
    ready.leave.set()
    web = TestClient(phone.app)
    assert "<Number>919800000002</Number>" in web.post(f"/p/{ready.token}/transfer").text
    assert "<Number>919800000003</Number>" in web.post(f"/p/{ready.token}/back").text
    back = web.post(f"/p/{ready.token}/back").text
    assert "<Stream" in back and ready.came_back and not ready.moving and not ready.leave.is_set()      # and she stays this time
    assert not ready.can_transfer()


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(phone.time, "monotonic", lambda: now[0])
    return now


def with_the_team(call, clock, seconds, events=("answer", "connected")):
    """A team phone picks up, hears a 10 second briefing and is joined for this long."""
    call.moving, call.recorder, call.briefing = True, phone.Recorder(), b"\x00" * 10 * phone.RATE
    web = TestClient(phone.app)
    ring = web.post(f"/p/{call.token}/transfer").text
    assert "confirmSound=" in ring and "confirmKey" not in ring
    for event in events:
        web.post(f"/p/{call.token}/team", data={"DialAction": event})
        if event == "answer":
            web.post(f"/p/{call.token}/brief")
    clock[0] += 10 + seconds
    return web


@pytest.mark.parametrize("events", [("answer", "connected"), ("answer",)])
def test_once_the_team_talked_the_call_ends_as_transferred(ready, clock, events):
    web = with_the_team(ready, clock, 21, events)
    assert "<Hangup/>" in web.post(f"/p/{ready.token}/back").text
    assert ready.connected and ready.result["ended_by"] == "transferred"


@pytest.mark.parametrize("seconds", [19, -5])     # a voicemail, or gone before the briefing ended
def test_a_very_short_transfer_goes_to_the_next_phone_then_back_to_keya(ready, clock, monkeypatch, seconds):
    monkeypatch.setattr(ready, "start_brain", lambda: None)
    web = with_the_team(ready, clock, seconds)
    assert "<Number>919800000003</Number>" in web.post(f"/p/{ready.token}/back").text
    assert "<Stream" in web.post(f"/p/{ready.token}/back").text
    assert ready.came_back and not ready.connected and ready.result["ended_by"] is None


@pytest.mark.parametrize("seconds,connected,ended_by", [(21, True, "transferred"), (8, False, "them")])
def test_the_caller_hangs_up_while_with_the_team(ready, clock, monkeypatch, seconds, connected, ended_by):
    async def nothing():
        pass
    monkeypatch.setattr(ready, "finish", nothing)
    web = with_the_team(ready, clock, seconds)
    web.post(f"/p/{ready.token}/hangup", data={"Duration": "60"})
    clock[0] += 60      # a late report from Plivo changes nothing
    assert "<Hangup/>" in web.post(f"/p/{ready.token}/back").text
    assert ready.connected is connected and ready.result["ended_by"] == ended_by


def test_nobody_is_rung_without_a_transfer(ready):
    assert "<Hangup/>" in TestClient(phone.app).post(f"/p/{ready.token}/transfer").text


@pytest.mark.parametrize("why,says", [("hotel booking", "It is about hotel booking."), ("", "They asked for someone from the team.")])
def test_the_team_hears_who_it_is_line_by_line(ready, monkeypatch, why, says):
    said = []

    async def speak(line):
        said.append(line)
        return b"\x00" * 800
    monkeypatch.setattr(phone, "speak_slowly", speak)
    ready.event_name = "Onco Update"

    async def ask():
        async def nothing():
            pass
        monkeypatch.setattr(ready, "transfer", nothing)

        class Model:
            async def send(self, _):
                pass
        await ready.from_helper({"type": "response.output_item.done", "item": {"type": "function_call", "name": "need_person", "call_id": "c",
                                                                               "arguments": phone.json.dumps({"why": why})}}, Model())
        await phone.asyncio.gather(*ready.moves)
    phone.asyncio.run(ask())
    assert said == ["Hello, this is Keya. Heet is on the line.", "From Onco Update.", f"{says} Connecting you now."]
    pause = int(phone.BRIEFING_PAUSE * phone.RATE)
    assert len(ready.briefing) == 3 * 800 + 3 * pause and ready.briefing.startswith(b"\xff" * pause + b"\x00")
    assert "<Play>" in TestClient(phone.app).post(f"/p/{ready.token}/brief").text


def test_the_team_is_rung_at_once_even_when_her_voice_is_not_ready(ready, monkeypatch):
    """Plivo rings the team only after this answer. A doctor hung up while we waited for her voice."""
    async def no_waiting(_seconds):
        raise AssertionError("the caller hears nothing meanwhile")
    ready.briefing_lines = ["Heet is on the line.", "Connecting you now."]
    monkeypatch.setattr(phone, "asyncio", type("NoSleep", (), {"sleep": staticmethod(no_waiting)}))
    web = TestClient(phone.app)
    assert "<Speak>Heet is on the line. Connecting you now.</Speak>" in web.post(f"/p/{ready.token}/brief").text
    ready.briefing = b"\x00" * 800      # ready by the time the next number is rung
    assert "<Play>" in web.post(f"/p/{ready.token}/brief").text


def test_plivo_reads_it_when_her_voice_fails(ready, monkeypatch):
    async def fails(_):
        raise RuntimeError("no voice")
    monkeypatch.setattr(phone, "speak_slowly", fails)
    ready.briefing_lines = ["Heet & Co is on the line.", "Connecting you now."]
    phone.asyncio.run(ready.make_briefing())
    assert ready.briefing == b""
    assert "<Speak>Heet &amp; Co is on the line. Connecting you now.</Speak>" in TestClient(phone.app).post(f"/p/{ready.token}/brief").text
