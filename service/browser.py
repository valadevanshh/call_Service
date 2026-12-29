"""A test talk: a person speaks with Keya from the browser, before any phone rings.

The browser sends sound straight to the voice model (WebRTC). It never sees a key: it leaves its offer in the database,
this service exchanges it for an answer and stays attached to end the talk in time and to learn what it cost.
"""
import asyncio
import json
import os

import httpx
import websockets

from . import money, store
from .talk import build_prompt, hello_text, policy, short_name

import phone

LONGEST = 180        # seconds
API = "https://api.openai.com/v1/live/sessions"


def session(job, template: str) -> dict:
    config, style = job["meta"]["config"], job["meta"]["config"]["agent"].get("style") or {}
    name = job["meta"].get("toName") or "Doctor"
    text = build_prompt(template, config=config, person={"name": name, "short": short_name(name), "details": {}}, answers={}, test=True)
    return {"model": config["agent"]["model"], "speech_eagerness": style.get("reply_timing", "low"),
            "audio": {"output": {"voice": config["agent"]["voice"]}},
            "instructions": f"{phone.right_now()}\n\n{text}{policy(style)}\n\nThis is a test in a browser and there are no tools. When it is over, only say goodbye."}


async def run(pool, job, template: str) -> None:
    key = os.environ["VOICE_OPENAI_API_KEY"]
    head = {"Authorization": f"Bearer {key}"}
    seconds, error = 0, None
    try:
        async with httpx.AsyncClient(timeout=12) as web:
            reply = await web.post(API, headers=head, json={"session": session(job, template),
                                                           "transport": {"type": "webrtc", "sdp": job["meta"]["offer"]}})
        if reply.status_code != 201:
            raise RuntimeError(f"voice answered {reply.status_code}: {reply.text[:200]}".replace(key, "***"))
        made = reply.json()
        seconds = 15     # billed as soon as it exists, whatever happens next
        await store.answer_test(pool, job["id"], made["transport"]["sdp"])
        seconds = await attend(made["session"]["id"], head, hello_text(job["meta"].get("toName") or "Doctor", job["meta"]["config"]["agent"].get("style") or {})) or seconds
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}".replace(key, "***")[:300]
        print("test talk:", error, flush=True)
    money.used("openai", seconds * phone.GPT_PRICE_PER_SECOND)
    for wait in (0, 2, 10, 30):
        await asyncio.sleep(wait)
        try:
            await asyncio.wait_for(store.end_test(pool, job, seconds=round(seconds), dollars=seconds * phone.GPT_PRICE_PER_SECOND, error=error), 30)
            return print("test talk ended:", round(seconds), "seconds", flush=True)
        except Exception as exc:
            print("test talk not saved yet:", type(exc).__name__, flush=True)


async def attend(session_id: str, head: dict, hello: str) -> float:
    """Starts the conversation, ends it after LONGEST, returns the billed seconds."""
    async with websockets.connect(f"wss://api.openai.com/v1/live/sessions/{session_id}/attach", additional_headers=head, max_size=None, open_timeout=15) as line:
        await line.send(json.dumps({"type": "session.instructions.append", "delegation_id": None, "content":
                                    f"The call has just connected and nothing has been said yet. Say only this first: '{hello}' Then wait for their answer, and go on with your OPENING."}))

        async def closed() -> float:
            async for raw in line:
                event = json.loads(raw)
                if event["type"] == "session.closed":
                    return float((event.get("usage") or {}).get("seconds") or 0)
            return 0.0
        waiting = asyncio.create_task(closed())
        try:
            done, _ = await asyncio.wait([waiting], timeout=LONGEST)
            if not done:
                await line.send(json.dumps({"type": "session.close"}))
            return await asyncio.wait_for(waiting, 10)
        except TimeoutError:
            return float(LONGEST)
        finally:
            waiting.cancel()


async def watch(pool, template: str, stopping: asyncio.Event) -> None:
    """Looks every second: someone is sitting in front of the screen."""
    talks: set = set()
    while not stopping.is_set():
        try:
            async with asyncio.timeout(20):
                job = await store.claim_test(pool)
            if job:
                talks.add(task := asyncio.create_task(run(pool, job, template)))
                task.add_done_callback(talks.discard)
                continue
        except Exception as exc:
            print("test talks:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), 1)
        except TimeoutError:
            pass
    if talks:
        await asyncio.wait(talks, timeout=LONGEST + 60)
