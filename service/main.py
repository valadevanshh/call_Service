"""The calling service: rings the people of approved campaigns and writes back what they said.

    PUBLIC_URL=https://... python3 -m service.main

One loop looks every 3 seconds for someone whose time has come. Port 8091 answers Plivo only.
"""
import asyncio
import os
import re
import signal
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import uvicorn
from fastapi import HTTPException

from . import browser, files, gemini, money, sample, settings, store, talk, telephony, voices
from .keys import unlock
from .listening import live
from .talk import CampaignCall, build_prompt, short_name

import phone  # the call itself, proven in the trial


# All phone lines of the Plivo account that this service may use. If something else uses the same account, both together must stay within it.
LINES = int(os.environ.get("PHONE_LINES") or (15 if settings.APP_ENV == "dev" else 50))
SPARE = 2            # lines no new call may take, so a transfer finds one. With many calls the next line is free seconds later
READ_EVERY = 120     # seconds between two tries to read the answers of calls where that failed
LOW_BALANCE = 500    # rupees at Plivo, OpenAI or Google. Below that an email goes out: deploy/alerts.sh looks for "ALERT low balance" in the log
REFUSED_WAIT = 15    # seconds without new calls after Plivo said that all lines are taken
KEY_NAMES = {("voice", "openai"): "VOICE_OPENAI_API_KEY", ("voice", "google"): "GEMINI_API_KEY"}
PROMPT = (Path(__file__).parent / "prompt.txt").read_text(encoding="utf-8")
UNREACHED = {"busy": ("busy", "rejected", "declined"), "no_answer": ("no answer", "no-answer", "unanswered", "not reachable", "ring timeout", "cancel", "unavailable", "switched")}
NOT_US = "our address leads to another version of the service"
NO_LINE = ("concurrency limit", "too many requests", NOT_US)    # nobody's phone rang
ME = uuid4().hex     # this running copy of the service
running: dict = {}      # job id: its task, until everything about the call is saved
talking: dict = {}      # job id: its call
HOST = os.environ.get("CALL_SERVICE_HOST", "0.0.0.0")
PORT = int(os.environ.get("CALL_SERVICE_PORT", "8091"))
SWITCH_EVERY = 5     # seconds between two looks whether prod may ring people
beat = {"at": 0.0, "stopping": False, "full_until": 0.0, "check_now": False, "open": settings.APP_ENV != "prod"}


def install_stop_signals(stopping: asyncio.Event) -> None:
    """Ask the calling loop to stop on Ctrl+C or SIGTERM. Windows has no asyncio signal handlers."""
    loop = asyncio.get_running_loop()

    def stop(*_args) -> None:
        loop.call_soon_threadsafe(stopping.set)

    for name in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(name, stopping.set)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(name, stop)
            except (ValueError, OSError):
                pass


@phone.app.get("/healthz")
async def healthz() -> dict:
    """Azure restarts the service when this fails: when the loop that rings people has stood still."""
    if not beat["stopping"] and asyncio.get_running_loop().time() - beat["at"] > 180:
        raise HTTPException(503, "the calling loop stands still")
    return {"ok": True, "me": ME, "calls": len(running), "lines": lines_used(), "open": beat["open"]}


async def reaches_us() -> bool:
    """During a release two versions run, and Plivo reaches only one. A call of the other is cut the moment they pick up (28 December 2026)."""
    try:
        async with httpx.AsyncClient(timeout=10) as web:
            return (await web.get(f"{phone.public_url}/healthz")).json().get("me") == ME
    except Exception as exc:
        print("our own address does not answer:", type(exc).__name__, flush=True)
        return False


def hung_up(call: CampaignCall) -> bool:
    """Plivo has said that the line is closed. The summary and the recording still take a while, but no line."""
    return call.state == "done" or "hangup_cause" in call.result


def lines_used() -> int:
    """Ringing counts, and a call that is with the team, or on its way there, has two."""
    calls = [talking.get(job_id) for job_id in running]
    return sum(1 if call is None else 0 if hung_up(call) else 1 + call.moving for call in calls)


async def load_keys(pool) -> None:
    """The keys come from the database and stay in memory only."""
    for row in await store.services(pool):
        text = unlock(row["secret"], f"{row['kind']}:{row['provider']}")
        if row["kind"] == "phone":
            telephony.apply_keys(row["kind"], row["provider"], text, row["settings"] or {})
        elif (row["kind"], row["provider"]) in KEY_NAMES:
            os.environ[KEY_NAMES[row["kind"], row["provider"]]] = text


async def check_companies(pool) -> tuple[str, ...]:
    """So nobody's phone rings for nothing. The companies whose voices can call now; none if the phone company does not work."""
    line, amounts, note, balance = await telephony.health()
    await store.health(pool, "phone", telephony.provider(), ok=line, note=note, balance=balance)
    checks = {"openai": phone.brain_problem, "google": gemini.problem}
    checks = {name: check for name, check in checks.items() if os.environ.get(KEY_NAMES["voice", name])}
    began = asyncio.get_running_loop().time()
    problems = dict(zip(checks, await asyncio.gather(*(check() for check in checks.values()))))
    if "openai" in problems and not problems["openai"]:
        money.used("openai", (asyncio.get_running_loop().time() - began) * phone.GPT_PRICE_PER_SECOND)    # at most: the check itself opens a session
    amounts |= {money.NAMES[name]: dollars for name, dollars in (await money.left(pool, store)).items()}
    for name, dollars in amounts.items():
        if (rupees := dollars * store.PAISE_PER_DOLLAR / 100) < LOW_BALANCE:
            print(f"ALERT low balance: {name} has {'' if name == 'Plivo' else 'about '}Rs {rupees:.0f} left", flush=True)
    for name, problem in problems.items():
        await store.health(pool, "voice", name, ok=not problem, note=problem or "")
        if problem:     # neither tells us its balance: this is the first we hear of credit that has run out
            print(f"ALERT voice refused: {name}: {problem[:200]}", flush=True)
    return tuple(name for name, problem in problems.items() if line and not problem)


def plain_error(fault: str | None) -> str | None:
    """The sentence in what OpenAI or Google sent, for the list of calls."""
    found = re.search(r"""'message': (?:"([^"]+)"|'([^']+)')""", fault or "")
    return (found[1] or found[2]) if found else fault


def outcome(call: CampaignCall) -> dict:
    r = call.result
    read, cause = r.get("details"), str(r.get("hangup_cause") or "").lower()
    said = any(line["who"] == "them" for line in call.transcript)
    error = None
    if any(words in cause for words in NO_LINE):
        result, error = "no_line", r["hangup_cause"]
    elif r.get("ended_by") == "brain failed" or cause.startswith("not dialled"):
        result, error = "our_fault", plain_error(r.get("fault")) or (r.get("hangup_cause") if cause != "normal hangup" else None) or "the voice stopped"
        beat["check_now"] = True
    elif not r["answered"]:
        result = next((k for k, words in UNREACHED.items() if any(w in cause for w in words)), "no_answer")
        error = r.get("hangup_cause")
    elif read:
        result = read["result"]
    else:
        # They spoke, but the answers could not be read. read_again() does it from the stored transcript. Until then nobody rings them.
        result = "talked" if said else "no_talk"
        error = store.UNREAD if said else None
        beat["check_now"] = beat["check_now"] or said
    if r["need_person"] and result in ("talked", "call_back", "declined"):
        result = "wants_person"
    folder = str(call.folder.relative_to(phone.CALLS)) if r["answered"] else None
    return {"answered": bool(r["answered"]), "result": result, "read": read, "error": error, "unread": error == store.UNREAD, "ended_by": r.get("ended_by"),
            "transferred": call.connected, "transfer": "connected" if call.connected else "not_connected" if getattr(call, "moves", None) else None, "callback": datetime.fromisoformat(r["callback"]) if r.get("callback") else None,
            "seconds": int(r.get("seconds") or 0), "dollars": r["ai_cost_usd"] + float(r.get("phone_cost") or 0),
            "recording": folder and f"{folder}/recording.wav", "transcript": folder and f"{folder}/transcript.txt"}


# When the network drops without a word, a database call would wait forever: give up and try again on a new connection.
# Safe to repeat: save() notices a call it already has, and recover() returns a claimed person nobody is calling.
DATABASE_SECONDS = 60


async def list_until_now(pool, job_id) -> dict | None:
    """Without it the call goes on all the same. Then nothing on the team's list is taken as settled."""
    try:
        return await asyncio.wait_for(store.todo(pool, job_id), 5)
    except Exception as exc:
        print("to-do list not read:", job_id, f"{type(exc).__name__}: {exc}"[:200], flush=True)
        return None


async def say_it_ended(pool, job: dict, call) -> None:
    """As soon as the line closes. Only for the screens: when it fails, the call is saved all the same."""
    await call.over.wait()
    if call.recorder:   # a call nobody answered is saved at once anyway
        try:
            await asyncio.wait_for(store.ended(pool, job), 10)
        except Exception as exc:
            print("end of the call not shown:", job["id"], f"{type(exc).__name__}: {exc}"[:200], flush=True)


async def one_call(pool, job: dict) -> None:
    call = copy = ended = None
    kept = False
    try:
        meta, job["todo"] = job["meta"], await list_until_now(pool, job["id"])
        person = {"name": meta["toName"], "short": short_name(meta["toName"]), "number": job["phone"], "details": meta.get("details") or {}}
        agent = job["config"]["agent"]
        provider = agent.get("provider") or "openai"
        call = (gemini.GeminiCall if provider == "google" else CampaignCall)(job, build_prompt(PROMPT, config=job["config"], person=person, answers=meta.get("answers") or {}, test=settings.is_test(job["campaign_id"]),
                                                                                         promised=meta.get("nextWhy") == "callback"))
        phone.calls[call.token] = talking[job["id"]] = call
        call.line_free = lambda: lines_used() < LINES
        live.follow(job, call)
        ended = asyncio.create_task(say_it_ended(pool, job, call))
        name = str(call.folder.relative_to(phone.CALLS))
        copy = files.SafetyCopy(job, call, name)
        # Gemini says it live, in one voice with the rest. It is ready by the time they have said their own "hello?".
        call.hello = b"" if provider == "google" else await voices.hello(provider, call.model_name, call.voice, call.hello_text) or b""
        if await reaches_us():      # the last thing before their phone rings
            await telephony.dial(call)
        else:
            call.result["hangup_cause"] = NOT_US
            await call.finish()
        async with asyncio.timeout(20 * 60):
            while call.state != "done":
                await asyncio.sleep(0.5)
        saved = outcome(call)
    except Exception as exc:
        print("call failed:", job["id"], f"{type(exc).__name__}: {exc}"[:300], flush=True)
        if call:
            await telephony.hang_up(call)
            call.result.setdefault("hangup_cause", "ended by us")
        saved = {"answered": False, "result": "our_fault", "error": f"{type(exc).__name__}: {exc}"[:200], "ended_by": None, "seconds": 0,
                 "dollars": (call.voice_seconds * phone.GPT_PRICE_PER_SECOND + call.helper_cost) if call else 0}
        if copy and call.recorder:   # files.recover() makes both from the safety copy
            saved.update(recording=f"{name}/recording.wav", transcript=f"{name}/transcript.txt")
    live.over(job)
    if call:
        money.used(provider, call.voice_seconds * phone.GPT_PRICE_PER_SECOND + call.helper_cost)
    if saved["result"] == "no_line":
        beat["full_until"] = asyncio.get_running_loop().time() + REFUSED_WAIT
        print("not rung, back in the list:", saved["error"], flush=True)
    for wait in (0, 2, 10, 30, 60):  # a short database break must not lose a call
        await asyncio.sleep(wait)
        try:
            saving = store.put_back(pool, job) if saved["result"] == "no_line" else store.save(pool, job, saved)
            print("saved:", job["meta"]["toName"], saved["result"], "->", await asyncio.wait_for(saving, DATABASE_SECONDS), flush=True)
            kept = True
            break
        except Exception as exc:
            print("not saved yet:", job["id"], f"{type(exc).__name__}: {exc}"[:200], flush=True)
    if ended:
        ended.cancel()
    if call:
        phone.calls.pop(call.token, None)
        # After the answers: a slow upload must not hold them back.
        stored = call.state == "done" and bool(saved.get("recording")) and await files.store_call(call.folder, name)
        if copy:
            await copy.close(drop=stored and kept)


async def read_unread(pool) -> int:
    """Reads the answers of calls where that failed, from their transcripts. One pass; what fails again stays for the next."""
    done = 0
    for call in await store.unread(pool):
        try:
            if call["too_old"]:
                await store.save_read(pool, call["id"], None)
                continue
            words = await files.read(call["transcript"])
            if not words:
                continue
            read, dollars = await talk.read_call(talk.from_text(words.decode("utf-8", "replace")), call, call["again"], await store.todo(pool, UUID(call["job_id"])), call["talked_at"])
            print("answers read later:", call["name"], "->", await store.save_read(pool, call["id"], read, dollars), flush=True)
            done += 1
        except httpx.HTTPError as exc:   # the text model does not work for anybody just now
            print("answers not read yet:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
            break
        except Exception as exc:         # one broken transcript must not hold back the others
            print("answers not read yet:", call["name"], f"{type(exc).__name__}: {exc}"[:200], flush=True)
    return done


async def read_again(pool, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            await read_unread(pool)
        except Exception as exc:
            print("unread calls:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), READ_EVERY)
        except TimeoutError:
            pass


def forget(job_id, task) -> None:
    """Unless the same person is already on a new call, while the last recording was still on its way to the storage."""
    if running.get(job_id) is task:
        running.pop(job_id)
        talking.pop(job_id, None)


async def keep_alive(pool) -> None:
    """While the last calls end, nobody may think that they are dead and ring these people again."""
    while True:
        try:
            await asyncio.wait_for(store.alive(pool, list(running)), DATABASE_SECONDS)
        except Exception as exc:
            print("not marked alive:", type(exc).__name__, flush=True)
        await asyncio.sleep(30)


async def watch_switch(stopping: asyncio.Event) -> None:
    """Prod starts on hold, and deploy/calls.sh opens it. Not a setting: changing one makes a new version, which cuts running calls.
    When the storage does not answer, the last answer counts."""
    while not stopping.is_set():
        try:
            now = await asyncio.wait_for(files.calls_open(), 20)
            if now != beat["open"]:
                print("calls are open" if now else "calls are on hold: nobody new is rung", flush=True)
                beat["check_now"] = beat["check_now"] or now    # nobody is rung before the companies were checked: do that at once
            beat["open"] = now
        except Exception as exc:
            print("switch not read:", f"{type(exc).__name__}: {exc}"[:200], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), SWITCH_EVERY)
        except TimeoutError:
            pass


async def scheduler(pool, stopping: asyncio.Event) -> None:
    checked = alive = 0.0
    working: tuple[str, ...] = ()
    loop = asyncio.get_running_loop()
    while not stopping.is_set():
        beat["at"] = loop.time()
        try:
            job, free = None, LINES - SPARE - lines_used() if loop.time() >= beat["full_until"] else 0
            async with asyncio.timeout(DATABASE_SECONDS):
                if loop.time() - alive > 60:
                    if running:
                        await store.alive(pool, list(running))
                    if n := await store.recover(pool):
                        print("recovered", n, flush=True)
                    alive = loop.time()  # only now: a failed try is repeated at once
                # Credit can run out in the middle of a campaign: then the next doctor would pick up to silence. So look often while calls run,
                # and at once when the voice or the summary of a call failed, before anyone else is rung.
                if beat["check_now"] or loop.time() - checked > (60 if running or not working else 300) or not checked:
                    working, beat["check_now"] = (), False
                    await load_keys(pool)
                    # On hold nobody is rung, so nobody needs a voice: the check opens a paid session at OpenAI.
                    working, checked = await check_companies(pool) if beat["open"] else (), loop.time()
                if working and free > 0 and beat["open"]:
                    # During a release the old version is still talking: its lines count too.
                    free -= await store.lines_elsewhere(pool, list(running))
                    over = [job_id for job_id, call in talking.items() if hung_up(call)]
                    job = await store.claim(pool, lines_free=free, hung_up=over, voices=working, own_phones=frozenset(settings.ANY_TIME))
            if job:
                running[job["id"]] = asyncio.create_task(one_call(pool, job))
                running[job["id"]].add_done_callback(lambda task, i=job["id"]: forget(i, task))
                await asyncio.sleep(phone.DIAL_GAP)
                continue
            if job is False:
                continue
        except Exception as exc:
            print("loop:", f"{type(exc).__name__}: {exc}"[:300], flush=True)
        try:
            await asyncio.wait_for(stopping.wait(), 0.5 if working and free < 1 and beat["open"] else 3)   # all lines busy: take the next free one quickly
        except TimeoutError:
            pass


async def main() -> None:
    telephony.install()
    if problem := telephony.config_problem():
        raise SystemExit(problem)
    phone.public_url = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if not phone.public_url.startswith("https://"):
        raise SystemExit("PUBLIC_URL must be the https address the phone company can reach")
    beat["at"] = asyncio.get_running_loop().time()
    pool = await store.connect()
    stopping = asyncio.Event()
    install_stop_signals(stopping)
    servers = [uvicorn.Server(uvicorn.Config(phone.app, host=HOST, port=PORT, access_log=False, log_level="warning"))]
    if settings.APP_ENV == "dev" and os.environ.get("ENABLE_TRIAL_UI", "").lower() in ("1", "true"):  # the live listening page of the trial, on this computer only
        servers.append(uvicorn.Server(uvicorn.Config(phone.control, host="127.0.0.1", port=8092, access_log=False, log_level="warning")))
    for s in servers:
        s.install_signal_handlers = lambda: None
    web = [asyncio.create_task(s._serve() if hasattr(s, "_serve") else s.serve()) for s in servers]
    print(f"ready: {settings.APP_ENV}, may ring {f'{len(settings.ONLY_THESE)} phones and {len(settings.REAL_CAMPAIGNS)} campaigns' if settings.APP_ENV == 'dev' else 'everyone approved'}", flush=True)
    await load_keys(pool)
    others = [asyncio.create_task(browser.watch(pool, PROMPT, stopping)), asyncio.create_task(sample.make_missing(pool, store, stopping)),
              asyncio.create_task(live.run(pool, stopping)), asyncio.create_task(files.watch(pool, stopping)), asyncio.create_task(read_again(pool, stopping)),
              asyncio.create_task(voices.watch(pool, stopping))]
    if settings.APP_ENV == "prod":
        others.append(asyncio.create_task(watch_switch(stopping)))
    await scheduler(pool, stopping)
    beat["stopping"] = True
    print("stopping: no new calls, waiting for", len(running), flush=True)
    if running:
        marking = asyncio.create_task(keep_alive(pool))
        await asyncio.wait(list(running.values()), timeout=9 * 60)
        marking.cancel()
    await asyncio.wait(others, timeout=browser.LONGEST + 90)
    try:
        await asyncio.wait_for(money.left(pool, store), 20)     # what the last calls cost
    except Exception as exc:
        print("money used not noted:", type(exc).__name__, flush=True)
    for s in servers:
        s.should_exit = True
    await asyncio.gather(*web, return_exceptions=True)
    await leave(pool)


async def leave(pool, wait: float = 10) -> None:
    """Everything is saved by now. A connection that died with the network answers neither a goodbye nor being cancelled."""
    closing = asyncio.create_task(pool.close())
    await asyncio.wait([closing], timeout=wait)
    if not closing.done():
        print("left a dead database connection behind", flush=True)
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(main())

