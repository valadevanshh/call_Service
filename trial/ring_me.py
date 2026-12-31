"""One test call to one of our own phones, with the code on this computer. Nothing has to be released first.

    python3 trial/ring_me.py 6699                 # the last digits of one of ANY_TIME_NUMBERS in .env.dev
    python3 trial/ring_me.py 6699 --check         # everything but the public address and the call
    python3 trial/ring_me.py 6699 --agent "Keya Warm"

The agent and the last test campaign are read from dev. Nothing is written there but what the call used up of the voice company's balance: no
campaign, no callback, no line in the list of calls. So the service on dev cannot take the call, and nobody is rung later. The recording stays
in trial/calls. While it runs, a temporary public address leads to port 8091 here, which answers Plivo only. It is closed at the end.
"""
import argparse
import asyncio
import os
import re
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "trial")]
os.environ["ENV_FILE"] = ".env.dev"
os.environ["RECORDINGS_CONNECTION_STRING"] = os.environ["WEB_PUBSUB_CONNECTION_STRING"] = ""      # set and empty: .env.dev does not fill them

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from service import main, money, settings, store  # noqa: E402

import phone  # noqa: E402

TEST_CAMPAIGN = "New voice - own phone only"


def own_phone(ending: str) -> str:
    found = [n for n in settings.ANY_TIME if n.endswith(ending)]
    if len(ending) < 4 or len(found) != 1:
        raise SystemExit("Give the last four digits of one of our own test phones (ANY_TIME_NUMBERS)")
    return found[0]


async def the_job(pool, number: str, label: str) -> dict:
    row = await pool.fetchrow("SELECT approved_config FROM call_campaigns WHERE name = $1 AND approved_config IS NOT NULL ORDER BY created_at DESC LIMIT 1", TEST_CAMPAIGN)
    agent = await pool.fetchrow("SELECT voice, provider, model, personality, style FROM call_agents WHERE label = $1 AND is_active", label)
    if not row or not agent:
        raise SystemExit("The test campaign or the agent is not on dev")
    config = row["approved_config"]
    config["agent"] |= dict(agent)
    config["transfer"] = []             # nobody of the team is rung by a test
    return {"id": uuid4(), "campaign_id": uuid4(), "project_id": uuid4(), "campaign_name": "Test from this computer", "phone": number, "attempts": 1, "config": config,
            "meta": {"callId": str(uuid4()), "toName": "Heet Soni", "phones": [number], "activePhone": number, "details": {}, "answers": {}, "nextWhy": "first"}}


def write_nothing() -> None:
    async def nothing(*_a, **_k):
        return None

    async def not_saved(_pool, _job, call):
        print("\nresult:", call["result"], "| seconds:", call["seconds"], "| dollars:", round(call["dollars"], 4), "| callback asked for:", call["callback"], flush=True)
        return "not written to dev"
    store.todo = store.ended = nothing
    store.save, store.put_back = not_saved, not_saved


async def public_address() -> tuple[asyncio.subprocess.Process, str]:
    tunnel = await asyncio.create_subprocess_exec("cloudflared", "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:8091",
                                                  stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    async with asyncio.timeout(30):
        while line := (await tunnel.stderr.readline()).decode():
            if found := re.search(r"https://[\w-]+\.trycloudflare\.com", line):
                asyncio.create_task(drain(tunnel.stderr))
                return tunnel, found[0]
    raise SystemExit("cloudflared gave no address")


async def known(address: str) -> bool:
    """Asked at Cloudflare, not here: a name this computer looked up too early stays unknown to it for a while."""
    async with httpx.AsyncClient(timeout=10) as web:
        try:
            reply = await web.get("https://cloudflare-dns.com/dns-query", params={"name": address.removeprefix("https://"), "type": "A"}, headers={"accept": "application/dns-json"})
            return reply.json().get("Status") == 0
        except httpx.HTTPError:
            return False


async def drain(stream) -> None:
    while await stream.readline():
        pass


async def run(ending: str, label: str, check: bool) -> None:
    number, tunnel = own_phone(ending), None
    pool = await store.connect()
    job = await the_job(pool, number, label)
    await main.load_keys(pool)
    write_nothing()
    agent = job["config"]["agent"]
    print("phone ends", number[-4:], "|", label, agent["provider"], agent["voice"], agent["style"], flush=True)
    main.beat["stopping"] = True        # no calling loop runs here, so the health check must not wait for one
    server = uvicorn.Server(uvicorn.Config(phone.app, host="127.0.0.1", port=8091, access_log=False, log_level="warning"))
    server.install_signal_handlers = lambda: None
    web = asyncio.create_task(server._serve() if hasattr(server, "_serve") else server.serve())
    try:
        await asyncio.sleep(1)
        phone.public_url = "http://127.0.0.1:8091"
        if web.done() or not await main.reaches_us():
            raise SystemExit("Port 8091 is taken by something else")
        problem = await main.gemini.problem(agent["model"]) if agent["provider"] == "google" else await phone.brain_problem()
        print("voice company:", problem or "ready", flush=True)
        if problem or check:
            return
        tunnel, phone.public_url = await public_address()
        print("waiting for the public address. This can take some minutes", flush=True)
        for _ in range(60):
            if await known(phone.public_url) and await main.reaches_us():
                break
            await asyncio.sleep(5)
        else:
            raise SystemExit("The public address does not lead here. Nobody was rung")
        await main.one_call(pool, job)
        for path in sorted(phone.CALLS.glob(f"campaign-{str(job['campaign_id'])[:8]}/**/transcript.txt")):
            print(path.parent, "\n" + path.read_text(encoding="utf-8"), flush=True)
    finally:
        if tunnel and tunnel.returncode is None:
            tunnel.terminate()
            await tunnel.wait()
        server.should_exit = True
        await asyncio.gather(web, return_exceptions=True)
        await money.left(pool, store)
        await pool.close()


if __name__ == "__main__":
    ask = argparse.ArgumentParser()
    ask.add_argument("ending")
    ask.add_argument("--agent", default="Keya Quick")
    ask.add_argument("--check", action="store_true")
    given = ask.parse_args()
    asyncio.run(run(given.ending, given.agent, given.check))
