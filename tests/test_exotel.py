"""Exotel beside Plivo: provider choice, the Connect request, stream audio, and config checks."""
import asyncio
import base64
import json
import os
from types import SimpleNamespace

import httpx
import pytest
import test_service  # noqa: F401  its settings must come first
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service import check, exotel, save_keys, settings, telephony

import phone


def a_call(**more):
    call = SimpleNamespace(person={"number": "919800000001", "transfer_to": []}, token="tok_abc", max_seconds=360,
                           uuid=None, state="dialling", result={}, phone=None, over=asyncio.Event())
    call.log = lambda *a, **k: None
    call.start_brain = lambda: None
    async def finish():
        call.state = "done"
    call.finish = finish
    for k, v in more.items():
        setattr(call, k, v)
    return call


@pytest.fixture
def exotel_env(monkeypatch):
    monkeypatch.setenv("TELEPHONY_PROVIDER", "exotel")
    monkeypatch.setenv("EXOTEL_ACCOUNT_SID", "devkraft8")
    monkeypatch.setenv("EXOTEL_SUBDOMAIN", "api.exotel.com")
    monkeypatch.setenv("EXOTEL_API_KEY", "key-1")
    monkeypatch.setenv("EXOTEL_API_TOKEN", "token-1")
    monkeypatch.setenv("EXOTEL_FROM_NUMBER", "02246181185")
    monkeypatch.delenv("EXOTEL_APP_ID", raising=False)
    monkeypatch.setattr(phone, "public_url", "https://calls.test")


def test_provider_defaults_to_plivo_and_rejects_unknown(monkeypatch):
    monkeypatch.delenv("TELEPHONY_PROVIDER", raising=False)
    assert settings.telephony_provider() == "plivo" and telephony.provider() == "plivo"
    monkeypatch.setenv("TELEPHONY_PROVIDER", "Exotel")
    assert settings.telephony_provider() == "exotel"
    monkeypatch.setenv("TELEPHONY_PROVIDER", "twilio")
    with pytest.raises(SystemExit, match="plivo or exotel"):
        settings.telephony_provider()


def test_config_needs_only_the_selected_company(monkeypatch, exotel_env):
    monkeypatch.delenv("PLIVO_AUTH_ID", raising=False)
    monkeypatch.delenv("PLIVO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("PLIVO_FROM_NUMBER", raising=False)
    assert settings.missing_telephony() == []
    assert telephony.config_problem() is None
    monkeypatch.delenv("EXOTEL_API_TOKEN")
    assert "EXOTEL_API_TOKEN" in settings.missing_telephony()
    monkeypatch.setenv("TELEPHONY_PROVIDER", "plivo")
    monkeypatch.setenv("PLIVO_AUTH_ID", "id")
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", "tok")
    monkeypatch.setenv("PLIVO_FROM_NUMBER", "9122")
    assert settings.missing_telephony() == []


def test_connect_request_uses_stream_url_when_no_app_id(exotel_env):
    fields = dict(exotel.connect_form(a_call(), public_url="https://calls.test"))
    events = [v for k, v in exotel.connect_form(a_call(), public_url="https://calls.test") if k == "StatusCallbackEvents[]"]
    assert fields["From"] == "+919800000001" and fields["CallerId"] == "02246181185"
    assert fields["StreamType"] == "bidirectional"
    assert fields["StreamUrl"] == "wss://calls.test/exotel/stream?sample-rate=8000&token=tok_abc"
    assert fields["StatusCallback"] == "https://calls.test/exotel/status/tok_abc"
    assert fields["CustomField"] == "tok_abc" and "Url" not in fields
    assert events == ["answered", "terminal", "ringing"]


def test_connect_request_uses_app_bazaar_flow_when_app_id_is_set(exotel_env, monkeypatch):
    monkeypatch.setenv("EXOTEL_APP_ID", "12345")
    pairs = exotel.connect_form(a_call(), public_url="https://calls.test")
    fields = dict(pairs)
    assert fields["Url"] == "http://my.exotel.com/devkraft8/exoml/start_voice/12345"
    assert fields["CallType"] == "trans" and "StreamUrl" not in fields
    assert not any(k == "StatusCallbackEvents[]" for k, _ in pairs)


def test_e164_and_host():
    assert exotel.e164("919800000001") == "+919800000001"
    assert exotel.e164("+91 98000 00001") == "+919800000001"
    assert exotel.e164("9800000001") == "+919800000001"


def test_pcm_mulaw_roundtrip_keeps_length_and_silence():
    pcm = (b"\x00\x00" * 160) + (b"\x10\x27" * 160)
    mulaw = exotel.pcm_to_mulaw(pcm)
    back = exotel.mulaw_to_pcm(mulaw)
    assert len(mulaw) == 320 and len(back) == len(pcm)
    assert exotel.pcm_to_mulaw(b"\x00\x00" * 8) == b"\xff" * 8


def test_media_and_clear_frames_are_json_strings():
    pcm = b"\x01\x00" * 160
    media = exotel.media_event("MZ1", pcm)
    assert media["event"] == "media" and media["stream_sid"] == "MZ1"
    assert base64.b64decode(media["media"]["payload"]) == pcm
    assert exotel.clear_event("MZ1") == {"event": "clear", "stream_sid": "MZ1"}
    assert exotel.stop_event("MZ1")["event"] == "stop"


def test_line_turns_exotel_pcm_into_plivo_mulaw_and_back():
    pcm = b"\x00\x10" * 160
    sent = []

    class Socket:
        def __init__(self):
            self.inbox = [
                json.dumps({"event": "connected"}),
                json.dumps({"event": "media", "media": {"payload": base64.b64encode(pcm).decode()}}),
                json.dumps({"event": "dtmf", "dtmf": {"digit": "5", "duration": "80"}}),
                json.dumps({"event": "stop", "stop": {"reason": "canceled or call ended"}}),
            ]

        async def receive_text(self):
            return self.inbox.pop(0)

        async def send_json(self, data):
            sent.append(data)

        async def close(self):
            sent.append({"event": "closed"})

    line = exotel.ExotelLine(Socket(), stream_sid="MZ9")

    async def run():
        media = json.loads(await line.receive_text())
        assert media["event"] == "media"
        assert exotel.mulaw_to_pcm(base64.b64decode(media["media"]["payload"])) == exotel.mulaw_to_pcm(exotel.pcm_to_mulaw(pcm))
        dtmf = json.loads(await line.receive_text())
        assert dtmf == {"event": "dtmf", "digit": "5"}
        assert json.loads(await line.receive_text()) == {"event": "stop"}
        spoken = exotel.pcm_to_mulaw(pcm)
        await line.send_json({"event": "playAudio", "media": {"contentType": "audio/x-mulaw", "sampleRate": 8000,
                                                              "payload": base64.b64encode(spoken).decode()}})
        await line.clear()
        await line.finish()
        return spoken

    mulaw = asyncio.run(run())
    kinds = [m["event"] for m in sent]
    assert "media" in kinds and "clear" in kinds and "stop" in kinds and kinds[-1] == "closed"
    played = b"".join(base64.b64decode(m["media"]["payload"]) for m in sent if m["event"] == "media")
    assert played == exotel.mulaw_to_pcm(mulaw)


def test_list_form_data_is_rejected_by_async_client():
    """The live failure: httpx.AsyncClient cannot POST data=[('From', ...)]."""
    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
        async with httpx.AsyncClient(transport=transport) as web:
            with pytest.raises(RuntimeError, match="sync request"):
                await web.post("https://api.exotel.com/v1/Accounts/x/Calls/connect.json",
                               data=[("From", "+919800000001"), ("CallerId", "02246181185")])
            reply = await web.post("https://api.exotel.com/v1/Accounts/x/Calls/connect.json",
                                   content=exotel.encode_form([("From", "+919800000001")]), headers=exotel.FORM)
            assert reply.status_code == 200
    asyncio.run(run())


def test_dial_posts_connect_json(monkeypatch, exotel_env):
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"Call": {"Sid": "CA123", "Status": "in-progress"}})

    def make_client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 base_url="https://api.exotel.com/v1/Accounts/devkraft8/",
                                 auth=("key-1", "token-1"))

    monkeypatch.setattr(exotel, "client", make_client)
    call = a_call()
    asyncio.run(exotel.dial(call))
    assert call.uuid == "CA123" and call.state == "ringing"
    assert asked[0].url.path.endswith("/Calls/connect.json")
    body = asked[0].content.decode()
    assert "StreamType=bidirectional" in body and "From=%2B919800000001" in body
    assert asked[0].headers["content-type"].startswith("application/x-www-form-urlencoded")


def test_hang_up_puts_through_async_httpx_client(monkeypatch, exotel_env):
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, str(request.url), request.content))
        if request.url.path.endswith("/ActiveLegs.json"):
            return httpx.Response(200, json={"Legs": [{"Sid": "LEG1"}]})
        return httpx.Response(200, json={"Legs": {"Sid": "LEG1", "LastAction": "hangup"}})

    def make_client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 base_url="https://api.exotel.com/v1/Accounts/devkraft8/",
                                 auth=httpx.BasicAuth("key-1", "token-1"))

    monkeypatch.setattr(exotel, "client", make_client)
    call = a_call(uuid="CA999", state="talking")
    asyncio.run(exotel.hang_up(call))
    assert asked[0][0] == "GET" and asked[0][1].endswith("/Calls/CA999/ActiveLegs.json")
    assert asked[1][0] == "PUT" and "/Calls/CA999/Legs/LEG1" in asked[1][1] and b"Action=hangup" in asked[1][2]


def test_hang_up_legs_401_still_stops_the_stream(monkeypatch, exotel_env):
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        assert request.headers.get("authorization", "").startswith("Basic ")
        return httpx.Response(401, json={"RestException": {"Status": 401, "Message": "Authentication failed", "Code": 1010}})

    def make_client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 base_url="https://api.exotel.com/v1/Accounts/devkraft8/",
                                 auth=httpx.BasicAuth("key-1", "token-1"))

    class Line:
        def __init__(self):
            self.stopped = False

        async def finish(self):
            self.stopped = True

    monkeypatch.setattr(exotel, "client", make_client)
    call = a_call(uuid="CA401", state="talking")
    line = Line()
    exotel.lines[id(call)] = line
    try:
        asyncio.run(exotel.hang_up(call))
    finally:
        exotel.lines.pop(id(call), None)
    assert line.stopped and asked and asked[0].url.path.endswith("/ActiveLegs.json")


def test_status_callback_maps_busy_and_no_answer(monkeypatch, tmp_path):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    app = FastAPI()
    exotel._routes_on = False
    exotel.attach_routes(app)
    call = a_call(token="tok_status")
    phone.calls[call.token] = call
    try:
        client = TestClient(app)
        reply = client.post("/exotel/status/tok_status", data={"CallSid": "CA9", "Status": "busy", "EventType": "terminal"})
        assert reply.status_code == 200
        assert call.uuid == "CA9" and call.result["hangup_cause"] == "busy" and call.state == "done"
    finally:
        phone.calls.pop(call.token, None)
        exotel._routes_on = False


def test_save_keys_skips_empty_plivo_and_keeps_exotel():
    rows = save_keys.rows_from_env({
        "GEMINI_API_KEY": "g-key",
        "EXOTEL_API_KEY": "ek",
        "EXOTEL_API_TOKEN": "et",
        "EXOTEL_ACCOUNT_SID": "devkraft8",
        "EXOTEL_FROM_NUMBER": "02246181185",
        "EXOTEL_SUBDOMAIN": "api.exotel.com",
        "PLIVO_AUTH_ID": "",
        "PLIVO_AUTH_TOKEN": "",
        "VOICE_OPENAI_API_KEY": "",
    })
    kinds = {(k, p) for k, p, *_ in rows}
    assert ("voice", "google") in kinds and ("phone", "exotel") in kinds
    assert ("phone", "plivo") not in kinds and ("voice", "openai") not in kinds
    secret = next(secret for k, p, _, secret, *_ in rows if p == "exotel")
    assert secret == "ek:et"


def test_check_phone_needs_a_voice_key_and_the_selected_company(monkeypatch, exotel_env):
    monkeypatch.delenv("VOICE_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="VOICE_OPENAI_API_KEY or GEMINI_API_KEY"):
        asyncio.run(check.check_phone())
    monkeypatch.setenv("GEMINI_API_KEY", "g")

    async def ok():
        return {"ok": True, "status": 200, "amount": 12.5, "currency": "INR", "note": ""}

    monkeypatch.setattr(exotel, "health", ok)
    text = asyncio.run(check.check_phone())
    assert text.startswith("exotel ready") and "12.5 INR" in text


def test_stream_websocket_matches_the_call_and_speaks_plivo_events(monkeypatch, tmp_path):
    monkeypatch.setattr(phone, "CALLS", tmp_path)
    app = FastAPI()
    exotel._routes_on = False
    exotel.attach_routes(app)
    seen = []
    call = a_call(token="tok_ws")

    async def talk(line):
        media = json.loads(await line.receive_text())
        seen.append(media["event"])
        await line.send_json({"event": "playAudio", "media": {
            "payload": base64.b64encode(exotel.pcm_to_mulaw(b"\x00\x10" * 160)).decode()}})
        stop = json.loads(await line.receive_text())
        seen.append(stop["event"])
        call.result["ended_by"] = "them"
        call.over.set()

    call.talk = talk
    phone.calls[call.token] = call
    pcm = b"\x00\x10" * 160
    try:
        client = TestClient(app)
        with client.websocket_connect("/exotel/stream?token=tok_ws") as ws:
            ws.send_json({"event": "connected"})
            ws.send_json({"event": "start", "stream_sid": "MZ1", "start": {
                "stream_sid": "MZ1", "call_sid": "CA-ws", "custom_parameters": {"token": "tok_ws"},
                "media_format": {"sample_rate": "8000"}}})
            ws.send_json({"event": "media", "stream_sid": "MZ1", "media": {"payload": base64.b64encode(pcm).decode()}})
            reply = ws.receive_json()
            assert reply["event"] == "media" and reply["stream_sid"] == "MZ1"
            assert len(base64.b64decode(reply["media"]["payload"])) == 320
            ws.send_json({"event": "stop", "stream_sid": "MZ1", "stop": {"call_sid": "CA-ws", "reason": "canceled or call ended"}})
        assert seen == ["media", "stop"] and call.uuid == "CA-ws"
    finally:
        phone.calls.pop(call.token, None)
        exotel._routes_on = False


@pytest.mark.parametrize("body, amount, currency", [
    ({"Balance": {"Amount": 500}}, 500.0, "INR"),
    ({"Balance": {"Amount": "500.25"}}, 500.25, "INR"),
    ({"Account": {"BalanceData": {"Balance": "1543.75", "Currency": "INR"}}}, 1543.75, "INR"),
    ({"Account": {"BalanceData": {"Balance": {"Amount": "88"}, "Currency": "INR"}}}, 88.0, "INR"),
])
def test_balance_parser_reads_amount_from_live_and_documented_payloads(body, amount, currency):
    assert exotel.parse_balance(body) == (amount, currency)


def test_health_uses_balance_amount_instead_of_zero(monkeypatch, exotel_env):
    class Fake:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, path, params=None):
            assert path == "Balance.json"
            return httpx.Response(200, json={"Balance": {"Amount": 500}})

    monkeypatch.setattr(exotel, "client", lambda: Fake())
    got = asyncio.run(exotel.health())
    assert got["ok"] is True and got["amount"] == 500.0 and got["currency"] == "INR"

    monkeypatch.setattr(telephony, "provider", lambda: "exotel")
    ok, amounts, _note, stored = asyncio.run(telephony.health())
    assert ok and stored["amount"] == 500.0 and stored["currency"] == "INR"
    assert amounts["Exotel"] == pytest.approx(500 * 100 / 9000)


def test_gemini_only_main_module_imports_without_openai(monkeypatch):
    monkeypatch.delenv("VOICE_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "g-only")
    from service import gemini, main
    assert main.KEY_NAMES["voice", "google"] == "GEMINI_API_KEY"
    assert callable(gemini.problem)
