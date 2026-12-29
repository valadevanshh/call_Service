import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import websockets
import test_service  # noqa: F401  its settings must come first
from service import listening, main
from service.listening import Copy, Line, Listening

import phone

HINDI = 'नमस्ते डॉक्टर, आप "कब" आ रहे हैं? '


class FakeCall:
    def __init__(self):
        self.recorder, self.over = phone.Recorder(), asyncio.Event()
        self.recorder.start -= 5
        self.transcript = [{"who": "keya", "text": "Hello. "}]
        for who in ("them", "keya"):
            self.recorder.tracks[who].extend(bytes(phone.RATE * 2 * 30))


def job(n=1, **meta):
    return {"id": n, "meta": {"callId": f"call-{n}", **meta}}


def ahead(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class FakeLine:
    """Always connected; keeps what it is given."""
    open, number = True, 1

    def __init__(self):
        self.got = []

    def want(self):
        pass

    def send(self, _group, data):
        self.got.append((time.time(), data))

    def texts(self):
        return [d for _, d in self.got if isinstance(d, dict)]


def test_both_voices_become_one_phone_sound():
    recorder = phone.Recorder()
    recorder.tracks["them"].extend(phone.array.array("h", [1000] * 1600).tobytes())
    recorder.tracks["keya"].extend(phone.array.array("h", [-3000] * 800 + [32000] * 800).tobytes())
    sound = listening.mix(recorder.piece(0, 1600))
    assert len(sound) == 1600 == listening.STEP
    back = phone.array.array("h", phone.to_pcm(sound))
    assert abs(back[0] + 2000) < 100 and back[-1] > 31000                       # too loud is held at the top, not wrapped round
    assert listening.mix(bytes(8)) == b"\xff\xff"
    assert all(phone.MULAW[listening.encode(v)] == v for v in phone.MULAW)       # exactly the inverse of the phone's table


def test_so_far_is_split_and_complete():
    lines = [{"who": "keya", "text": HINDI * 150}, {"who": "them", "text": " "}, *({"who": "them", "text": HINDI} for _ in range(60)), {"who": "keya", "text": "क" * 2000}]
    parts = listening.so_far(lines)
    assert [p["part"] for p in parts] == list(range(1, len(parts) + 1)) and all(p["of"] == len(parts) > 5 for p in parts)
    assert all(len(json.dumps(p, ensure_ascii=False, separators=(",", ":")).encode()) <= 1900 for p in parts)
    assert "".join(l["text"] for p in parts for l in p["lines"]) == "".join(l["text"] for l in lines if l["text"].strip())
    assert listening.so_far([]) == [{"kind": "so_far", "part": 1, "of": 1, "lines": []}]


def test_nothing_is_sent_when_nobody_listens_and_it_stops_in_time():
    async def run():
        line, call = FakeLine(), FakeCall()
        copy = Copy(line, job(), call)
        task = asyncio.create_task(copy.run())
        await asyncio.sleep(0.5)
        assert line.got == []
        copy.asked(ahead(1.5), "a")
        ends = copy.until
        await asyncio.sleep(3)
        call.over.set()
        await asyncio.wait_for(task, 2)
        assert 5 <= sum(isinstance(d, bytes) for _, d in line.got) <= 9 and line.got[-1][0] <= ends + 0.2
        assert [t["kind"] for t in line.texts()] == ["so_far"]                   # nobody is left to hear the end
    asyncio.run(run())


def test_words_new_listener_and_end():
    async def run():
        line, call = FakeLine(), FakeCall()
        call.transcript.clear()                                                  # someone may listen before the first word
        copy = Copy(line, job(), call)
        copy.asked(ahead(60), "a")
        task = asyncio.create_task(copy.run())
        await asyncio.sleep(1.2)
        call.transcript.append({"who": "keya", "text": "Hello. "})
        await asyncio.sleep(1.1)
        call.transcript.append({"who": "them", "text": "Yes"})
        call.transcript[0]["text"] += "Is it "
        call.transcript[0]["text"] += "you?"
        await asyncio.sleep(1.1)
        copy.asked(ahead(60), "b")
        await asyncio.sleep(1.2)
        call.transcript[1]["text"] += " bye"
        call.over.set()
        await asyncio.wait_for(task, 3)
        texts = line.texts()
        assert [t["kind"] for t in texts] == ["so_far", "text", "text", "text", "so_far", "text", "end"]
        assert [(t["who"], t["text"]) for t in texts if t["kind"] == "text"] == [("keya", "Hello. "), ("keya", "Is it you?"), ("them", "Yes"), ("them", " bye")]
        assert texts[4]["lines"] == [{"who": "keya", "text": "Hello. Is it you?"}, {"who": "them", "text": "Yes"}]
        assert line.got[-1][1] == {"kind": "end"}
    asyncio.run(run())


def test_a_call_nobody_answered_still_says_it_is_over():
    async def run():
        line, call = FakeLine(), FakeCall()
        call.recorder, call.transcript = None, []
        copy = Copy(line, job(), call)
        copy.asked(ahead(60), "a")
        copy.ended = True
        await asyncio.wait_for(copy.run(), 1)
        assert [t["kind"] for t in line.texts()] == ["so_far", "end"]
    asyncio.run(run())


def test_who_listened_to_the_last_call_does_not_open_the_next():
    async def run():
        copy = Copy(FakeLine(), job(listenJoin="old"), FakeCall())
        copy.asked(ahead(60), "old")
        assert copy.until == 0
        copy.asked("rubbish", "new")
        assert copy.until == 0
        copy.asked(ahead(60).replace("+00:00", "Z"), "new")
        assert copy.until > time.time() + 50
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["refuses", "hangs", "stops reading"])
def test_a_broken_web_pubsub_never_holds_a_call_up(kind, monkeypatch, capsys):
    monkeypatch.setattr(listening, "CHECK", 0.1)
    monkeypatch.setattr(listening, "TOO_OLD", 0.5)

    async def everybody(_pool, ids):
        return [{"id": i, "until": ahead(60), "joined": "a"} for i in ids]
    monkeypatch.setattr(listening.store, "listeners", everybody)

    async def run():
        held = []

        async def silent(_reader, writer):
            held.append(writer)
            await asyncio.sleep(60)

        async def deaf(web):
            web.transport.pause_reading()
            await asyncio.sleep(60)
        server = (await websockets.serve(deaf, "127.0.0.1", 0) if kind == "stops reading"
                  else await asyncio.start_server(silent, "127.0.0.1", 0))
        port = server.sockets[0].getsockname()[1]
        if kind == "refuses":
            server.close()
        live, stopping = Listening(f"http://127.0.0.1:{port}", "very-secret"), asyncio.Event()
        watching = asyncio.create_task(live.run(None, stopping))
        calls = [FakeCall() for _ in range(5)]
        for n, call in enumerate(calls):
            live.follow(job(n), call)
        longest, until = 0.0, time.monotonic() + 3
        while time.monotonic() < until:                                          # what the calls would feel
            before = time.monotonic()
            await asyncio.sleep(0.01)
            longest = max(longest, time.monotonic() - before)
            assert live.line.waiting.qsize() <= 500
        assert longest < 0.3
        for n in range(5):
            live.over(job(n))
        stopping.set()
        await asyncio.wait_for(watching, 5)
        assert not live.copies
    asyncio.run(run())
    out = capsys.readouterr().out
    assert "very-secret" not in out and "Bearer" not in out and out.count("\n") <= 1
    assert out or kind != "refuses"


def test_a_full_queue_is_dropped_and_calls_start_afresh():
    async def run():
        line = Line("https://x.invalid", "k")
        line.send("g", b"1")
        assert line.waiting.empty()                                              # no connection: dropped at once
        line.open, number = True, line.number
        for _ in range(501):
            line.send("g", b"1")
        assert line.waiting.empty() and line.number == number + 1
    asyncio.run(run())


def test_the_connection_opens_only_for_a_listener_and_closes_again(monkeypatch):
    monkeypatch.setattr(listening, "IDLE", 1)
    joined, left = [], []

    async def serve(web):
        joined.append(web.request.headers["Authorization"])
        async for _ in web:
            pass
        left.append(1)

    async def run():
        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            line = Line(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", "k")
            task = asyncio.create_task(line.run())
            await asyncio.sleep(0.3)
            assert not joined
            line.want()
            await asyncio.sleep(0.3)
            assert line.open and len(joined) == 1
            await asyncio.sleep(3)
            assert not line.open and left == [1] and len(joined) == 1
            line.want()
            await asyncio.sleep(0.3)
            assert line.open and len(joined) == 2
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_without_an_address_listening_is_off(capsys):
    async def run():
        for text in (None, "", "secret rubbish"):
            live = Listening(text, "k" if text else None)
            live.follow(job(), FakeCall())
            live.over(job())
            await asyncio.wait_for(live.run(None, asyncio.Event()), 1)
            assert live.line is None and not live.copies
    asyncio.run(run())
    assert "rubbish" not in capsys.readouterr().out


def test_a_silent_database_ends_listening_only():
    async def broken(*_):
        raise OSError("gone")

    async def run():
        live = Listening("https://x.invalid", "k")
        live.copies[1] = copy = Copy(live.line, job(), FakeCall())
        copy.asked(ahead(60), "a")
        before, main.store.listeners, kept = copy.until, broken, main.store.listeners
        try:
            await live.look(None)
        finally:
            main.store.listeners = kept
        assert copy.until == before                                              # ends by itself at its time
    asyncio.run(run())
