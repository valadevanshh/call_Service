"""Exotel phone calls: v1 Calls Connect, status callbacks, and the AgentStream / Voicebot WebSocket.

Audio on the stream is 8 kHz 16-bit signed PCM. The rest of the service still speaks Plivo's
8 kHz mu-law, so this module converts both ways and leaves Call.play / Call.from_phone alone.

When EXOTEL_APP_ID is set, the call is sent to that App Bazaar flow. Point its Voicebot
(or AgentStream) applet at:

    wss://<PUBLIC_URL host>/exotel/stream?sample-rate=8000

Without EXOTEL_APP_ID the Connect Voice AI form of the same API is used: StreamUrl is that
address, with the call token on the query string.
"""
from __future__ import annotations

import array
import asyncio
import base64
import json
import os
import re
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import Request, Response, WebSocket, WebSocketDisconnect

from .listening import encode
from .settings import exotel_host

import phone

RATE = phone.RATE
FRAME = 320                  # 20 ms of 16-bit PCM at 8 kHz
CHUNK = 1600                 # 100 ms: what Exotel asks us to send
STATUS_CAUSE = {
    "completed": "Normal Hangup",
    "busy": "busy",
    "no-answer": "no answer",
    "failed": "failed",
    "canceled": "cancel",
    "cancelled": "cancel",
}
lines: dict[int, "ExotelLine"] = {}     # id(call): the open stream, so hang-up can close it
_routes_on = False


def env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def digits(number: str | None) -> str:
    return re.sub(r"\D", "", number or "")


def e164(number: str) -> str:
    """Exotel wants the person we ring in international form."""
    raw, only = (number or "").strip(), digits(number)
    if raw.startswith("+"):
        return "+" + only
    if only.startswith("91") and len(only) == 12:
        return "+" + only
    if len(only) == 10:
        return "+91" + only
    return "+" + only if only else raw


def pcm_to_mulaw(pcm: bytes) -> bytes:
    samples = array.array("h", pcm[:len(pcm) // 2 * 2])
    return bytes(encode(s) for s in samples)


def mulaw_to_pcm(mulaw: bytes) -> bytes:
    return phone.to_pcm(mulaw)


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    if src == dst or not pcm:
        return pcm
    import numpy as np
    sound = np.frombuffer(pcm[:len(pcm) // 2 * 2], np.int16).astype(np.float32)
    if len(sound) < 2:
        return pcm
    n = max(1, int(round(len(sound) * dst / src)))
    at = np.linspace(0, len(sound) - 1, n)
    return np.interp(at, np.arange(len(sound)), sound).astype(np.int16).tobytes()


def media_event(stream_sid: str, pcm: bytes) -> dict:
    return {"event": "media", "stream_sid": stream_sid, "media": {"payload": base64.b64encode(pcm).decode()}}


def clear_event(stream_sid: str) -> dict:
    return {"event": "clear", "stream_sid": stream_sid}


def stop_event(stream_sid: str) -> dict:
    return {"event": "stop", "stream_sid": stream_sid}


def connect_form(call, *, public_url: str) -> list[tuple[str, str]]:
    """The fields of POST .../Calls/connect.json. Stream Voice AI unless an App Bazaar flow is named."""
    sid, app_id = env("EXOTEL_ACCOUNT_SID"), env("EXOTEL_APP_ID")
    to = e164(call.person["number"])
    limit = 15 * 60 if call.person.get("transfer_to") else int(call.max_seconds) + 30
    fields = [
        ("From", to),
        ("CallerId", env("EXOTEL_FROM_NUMBER")),
        ("TimeLimit", str(min(limit, 14400))),
        ("TimeOut", str(phone.RING_SECONDS)),
        ("CustomField", call.token[:128]),
        ("StatusCallback", f"{public_url}/exotel/status/{call.token}"),
    ]
    if app_id:
        # StatusCallbackEvents is refused on a flow Url (Exotel returns 400).
        fields.append(("Url", f"http://my.exotel.com/{sid}/exoml/start_voice/{app_id}"))
        fields.append(("CallType", "trans"))
    else:
        stream = public_url.replace("https://", "wss://").replace("http://", "ws://")
        fields += [
            ("StreamUrl", f"{stream}/exotel/stream?sample-rate=8000&token={call.token}"),
            ("StreamType", "bidirectional"),
            ("StatusCallbackEvents[]", "answered"),
            ("StatusCallbackEvents[]", "terminal"),
            ("StatusCallbackEvents[]", "ringing"),
        ]
    return fields


def encode_form(fields: list[tuple[str, str]]) -> bytes:
    """AsyncClient cannot POST a list of pairs: that body is a sync stream and httpx refuses it."""
    return urlencode(fields).encode()


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def client() -> httpx.AsyncClient:
    host, sid = exotel_host(), env("EXOTEL_ACCOUNT_SID")
    # Same Basic Auth as dial: API key as username, API token as password.
    return httpx.AsyncClient(base_url=f"https://{host}/v1/Accounts/{sid}/",
                             auth=httpx.BasicAuth(env("EXOTEL_API_KEY"), env("EXOTEL_API_TOKEN")), timeout=20)


def leg_sids(body) -> list[str]:
    """ActiveLegs.json is {"Legs":[{"Sid":...}]} ; some accounts wrap each item as {"Leg":{...}}."""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return []
    if not isinstance(body, dict):
        return []
    found = body.get("Legs") or body.get("legs") or []
    if isinstance(found, dict):
        found = found.get("Leg") or found.get("leg") or [found]
    out = []
    for leg in found if isinstance(found, list) else [found]:
        item = (leg.get("Leg") or leg.get("leg") or leg) if isinstance(leg, dict) else {}
        sid = item.get("Sid") or item.get("sid")
        if sid:
            out.append(sid)
    return out


def call_sid_of(body: dict) -> str | None:
    call = body.get("Call") or body.get("call") or body
    return call.get("Sid") or call.get("sid")


def _as_amount(value) -> float | None:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_balance(body: dict) -> tuple[float | None, str]:
    """Read Exotel Balance.json. Live accounts send Balance.Amount; the docs show Account.BalanceData.Balance."""
    currency = "INR"
    if not isinstance(body, dict):
        return None, currency
    account = body.get("Account") or body.get("account") or {}
    data = account.get("BalanceData") or account.get("balanceData") or body.get("BalanceData") or {}
    if isinstance(data, dict):
        currency = data.get("Currency") or data.get("currency") or currency
        raw = data.get("Balance")
        if isinstance(raw, dict):
            amount = _as_amount(raw.get("Amount", raw.get("amount")))
            currency = raw.get("Currency") or raw.get("currency") or currency
            if amount is not None:
                return amount, currency
        elif (amount := _as_amount(raw)) is not None:
            return amount, currency
        if (amount := _as_amount(data.get("Amount", data.get("amount")))) is not None:
            return amount, currency
    bal = body.get("Balance") if "Balance" in body else body.get("balance")
    if isinstance(bal, dict):
        currency = bal.get("Currency") or bal.get("currency") or currency
        amount = _as_amount(bal.get("Amount", bal.get("amount", bal.get("Balance"))))
        return amount, currency
    return _as_amount(bal), currency


async def health() -> dict:
    """Whether Exotel will take a call. Trial keys often cannot read Balance: then any 200 from the account is enough."""
    try:
        async with client() as web:
            reply = await web.get("Balance.json")
            if reply.status_code == 200:
                amount, currency = parse_balance(reply.json())
                return {"ok": True, "status": 200, "amount": amount, "currency": currency, "note": ""}
            if reply.status_code in (403, 404):
                probe = await web.get("Calls.json", params={"PageSize": 1})
                ok = probe.status_code == 200
                return {"ok": ok, "status": probe.status_code, "amount": None, "currency": "INR",
                        "note": "" if ok else f"Exotel answered {probe.status_code}"}
            return {"ok": False, "status": reply.status_code, "amount": None, "currency": "INR",
                    "note": f"Exotel answered {reply.status_code}"}
    except Exception as exc:
        return {"ok": False, "status": 0, "amount": None, "currency": "INR",
                "note": f"{type(exc).__name__}: {exc}"[:200]}


async def dial(call) -> None:
    call.can_transfer = lambda: False     # Exotel transfer is a different flow; the team is asked to call back
    call.start_brain()
    async with client() as web:
        reply = await web.post("Calls/connect.json", content=encode_form(connect_form(call, public_url=phone.public_url)), headers=FORM)
    call.log("dialled", http=reply.status_code, reply=reply.text[:300])
    if reply.status_code >= 300:
        call.result["hangup_cause"] = f"not dialled: {reply.text[:200]}"
        await call.finish()
        return
    try:
        body = reply.json()
    except ValueError:
        body = {}
    call.uuid = call_sid_of(body) or call.uuid
    call.state = "ringing"


async def hang_up(call) -> None:
    """End the Voicebot stream first: that is how Connect Voice AI / AgentStream hangs up.
    Legs hang-up is a fallback. Trial keys often get 401 on ActiveLegs (Legs API not enabled)."""
    line = lines.get(id(call))
    stopped = False
    if line:
        await line.finish()
        stopped = True
    if not call.uuid or call.state == "done":
        if stopped:
            call.log("hang_up_sent", http=200, via="stream")
        return
    try:
        async with client() as web:
            sids = [call.leg_sid] if getattr(call, "leg_sid", None) else []
            listed = None
            if not sids:
                listed = await web.get(f"Calls/{call.uuid}/ActiveLegs.json")
                if listed.status_code == 200:
                    try:
                        sids = leg_sids(listed.json())
                    except ValueError:
                        sids = leg_sids(listed.text)
            hung, detail = (listed.status_code if listed is not None else 0), (listed.text[:200] if listed is not None else "")
            for sid in sids:
                # Docs: PUT /v1/Accounts/{sid}/Calls/{CallSid}/Legs/{LegSid}  Action=hangup
                reply = await web.put(f"Calls/{call.uuid}/Legs/{sid}", content=encode_form([("Action", "hangup")]), headers=FORM)
                hung, detail = reply.status_code, reply.text[:200]
                if reply.status_code < 300:
                    break
                reply = await web.put(f"Calls/{call.uuid}/Legs/{sid}.json", content=encode_form([("Action", "hangup")]), headers=FORM)
                hung, detail = reply.status_code, reply.text[:200]
                if reply.status_code < 300:
                    break
            # A 401 on Legs is common on trial keys: the stream stop above is what ends a Voicebot call.
            call.log("hang_up_sent", http=hung or (200 if stopped else 0),
                     via="legs" if hung and hung < 300 else ("stream" if stopped else "none"),
                     detail="" if hung and hung < 300 else detail)
    except Exception as exc:
        call.log("hang_up_failed", error=f"{type(exc).__name__}: {exc}"[:200])


def find_call(*, token: str | None = None, sid: str | None = None, numbers: tuple[str, ...] = ()) -> Any:
    if token and token in phone.calls:
        return phone.calls[token]
    wanted = [digits(n)[-10:] for n in numbers if digits(n)]
    for call in phone.calls.values():
        if sid and call.uuid and call.uuid == sid:
            return call
        mine = digits(call.person.get("number"))[-10:]
        if mine and mine in wanted and call.state != "done":
            return call
    return None


async def read_callback(request: Request) -> dict:
    kind = (request.headers.get("content-type") or "").lower()
    if "json" in kind:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    form = await request.form()
    return {k: form.get(k) for k in form}


def apply_status(call, payload: dict) -> None:
    status = str(payload.get("Status") or payload.get("status") or "").lower()
    event = str(payload.get("EventType") or payload.get("eventType") or "").lower()
    if sid := payload.get("CallSid") or payload.get("CallSid".lower()) or payload.get("call_sid"):
        call.uuid = sid
    if event == "ringing" or status == "ringing":
        call.state = "ringing"
        call.start_brain()
        call.log("ringing")
        return
    if event == "answered" or status in ("in-progress", "answered"):
        call.start_brain()
        call.log("answered")
        return
    cause = STATUS_CAUSE.get(status, status or payload.get("HangupCause") or "")
    seconds = payload.get("ConversationDuration") or payload.get("Duration") or payload.get("duration")
    price = payload.get("Price") or payload.get("price")
    call.result.update(hangup_cause=cause or call.result.get("hangup_cause"),
                       seconds=seconds if seconds is not None else call.result.get("seconds"),
                       phone_cost=price if price is not None else call.result.get("phone_cost"))
    call.log("hung_up", status=status, cause=cause, seconds=seconds)
    call.over.set()
    asyncio.create_task(call.finish())


class ExotelLine:
    """Looks like the Plivo WebSocket Call.talk() already uses: mu-law playAudio in, media/stop out."""

    def __init__(self, ws: WebSocket, *, stream_sid: str, sample_rate: int = RATE) -> None:
        self.ws, self.stream_sid, self.sample_rate = ws, stream_sid, sample_rate or RATE
        self.pending = bytearray()
        self.closed = False

    async def receive_text(self) -> str:
        while True:
            raw = await self.ws.receive_text()
            event = json.loads(raw)
            kind = event.get("event")
            if kind == "media":
                pcm = base64.b64decode((event.get("media") or {}).get("payload") or "")
                pcm = resample(pcm, self.sample_rate, RATE)
                mulaw = pcm_to_mulaw(pcm)
                return json.dumps({"event": "media", "media": {"payload": base64.b64encode(mulaw).decode()}})
            if kind == "stop":
                return json.dumps({"event": "stop"})
            if kind == "dtmf":
                digit = (event.get("dtmf") or {}).get("digit")
                return json.dumps({"event": "dtmf", "digit": digit})
            # connected, start, mark: already handled, or playback acks we do not need

    async def send_json(self, data: dict) -> None:
        if self.closed:
            return
        if data.get("event") == "playAudio":
            mulaw = base64.b64decode((data.get("media") or {}).get("payload") or "")
            pcm = resample(mulaw_to_pcm(mulaw), RATE, self.sample_rate)
            self.pending += pcm
            frame = FRAME * max(1, self.sample_rate // RATE)
            chunk = CHUNK * max(1, self.sample_rate // RATE)
            while len(self.pending) >= chunk:
                piece = bytes(self.pending[:chunk])
                del self.pending[:chunk]
                await self.ws.send_json(media_event(self.stream_sid, piece))
            if len(self.pending) >= frame:
                n = len(self.pending) // frame * frame
                piece = bytes(self.pending[:n])
                del self.pending[:n]
                await self.ws.send_json(media_event(self.stream_sid, piece))
            return
        await self.ws.send_json(data)

    async def clear(self) -> None:
        self.pending.clear()
        if not self.closed:
            try:
                await self.ws.send_json(clear_event(self.stream_sid))
            except (RuntimeError, WebSocketDisconnect):
                self.closed = True

    async def finish(self) -> None:
        if self.closed:
            return
        try:
            if self.pending:
                await self.ws.send_json(media_event(self.stream_sid, bytes(self.pending)))
                self.pending.clear()
            await self.ws.send_json(clear_event(self.stream_sid))
            await self.ws.send_json(stop_event(self.stream_sid))
            if hasattr(self.ws, "close"):
                await self.ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
        self.closed = True


async def _first_events(ws: WebSocket) -> tuple[dict, dict]:
    connected = start = None
    while start is None:
        event = json.loads(await ws.receive_text())
        if event.get("event") == "connected":
            connected = event
        elif event.get("event") == "start":
            start = event
        elif event.get("event") == "stop":
            raise WebSocketDisconnect()
    return connected or {"event": "connected"}, start


def attach_routes(app) -> None:
    global _routes_on
    if _routes_on:
        return
    _routes_on = True

    async def take_status(request: Request, token: str | None) -> Response:
        payload = await read_callback(request)
        call = find_call(token=token or payload.get("CustomField") or payload.get("customField"),
                         sid=payload.get("CallSid") or payload.get("call_sid"),
                         numbers=(payload.get("From") or "", payload.get("To") or "", payload.get("from") or "", payload.get("to") or ""))
        if call:
            apply_status(call, payload)
        return Response(status_code=200)

    @app.post("/exotel/status")
    async def status(request: Request) -> Response:
        return await take_status(request, None)

    @app.post("/exotel/status/{token}")
    async def status_one(request: Request, token: str) -> Response:
        return await take_status(request, token)

    async def take_stream(ws: WebSocket, token: str | None) -> None:
        await ws.accept()
        try:
            _, start = await _first_events(ws)
        except (WebSocketDisconnect, json.JSONDecodeError, RuntimeError):
            try:
                await ws.close(code=1008)
            except (RuntimeError, WebSocketDisconnect):
                pass
            return
        info = start.get("start") or {}
        query = ws.query_params
        call = find_call(token=token or query.get("token") or (info.get("custom_parameters") or {}).get("token"),
                         sid=info.get("call_sid"),
                         numbers=(info.get("from") or "", info.get("to") or ""))
        if not call or call.phone or call.over.is_set():
            await ws.close(code=1008)
            return
        rate = int((info.get("media_format") or {}).get("sample_rate") or query.get("sample-rate") or RATE)
        line = ExotelLine(ws, stream_sid=start.get("stream_sid") or info.get("stream_sid") or "", sample_rate=rate)
        lines[id(call)] = line
        if info.get("call_sid"):
            call.uuid = info["call_sid"]
        if info.get("leg_sid"):
            call.leg_sid = info["leg_sid"]
        call.log("line_open")
        try:
            await call.talk(line)
        finally:
            lines.pop(id(call), None)
            call.log("line_closed", ended_by=call.result["ended_by"])
            try:
                await ws.close()
            except (RuntimeError, WebSocketDisconnect):
                pass

    @app.websocket("/exotel/stream")
    async def stream(ws: WebSocket) -> None:
        await take_stream(ws, None)

    @app.websocket("/exotel/stream/{token}")
    async def stream_one(ws: WebSocket, token: str) -> None:
        await take_stream(ws, token)
