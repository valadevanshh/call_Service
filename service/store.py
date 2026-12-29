"""Everything the service reads and writes in Plenarywork's database. Every query on jobs names type 'call':
the table is shared with email and WhatsApp."""
import json
import math
from datetime import datetime, time, timedelta
from uuid import UUID, uuid4

import asyncpg

from .hours import INDIA, may_ring_at, next_open, next_try, wished
from .settings import APP_ENV, ONLY_THESE, REAL_CAMPAIGNS, database, may_ring
from .talk import label, merge, missing, points, to_clear_up

PAISE_PER_DOLLAR = 9000        # Rs 90
PAISE_PER_MINUTE = 600         # held back while a call runs, returned when its real cost is known
STOP_AT_PAISE = 10_000         # calls pause when the wallet would fall below Rs 100
OUR = "type = 'call' AND meta ? 'campaignId'"
FAULTS_BEFORE_PAUSE = 3
UNREAD = "the answers could not be read yet"


class Pause(Exception):
    """This campaign cannot go on; the reason is shown to the team."""


async def connect() -> asyncpg.Pool:
    async def ready(conn) -> None:
        for name in ("json", "jsonb"):
            await conn.set_type_codec(name, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    return await asyncpg.create_pool(**database(), min_size=1, max_size=4, init=ready, timeout=20, command_timeout=30)


async def tell(conn, user_ids, project_id: UUID, title: str, body: str, campaign_id: UUID) -> None:
    """The bell in Plenarywork: the same rows agenda-backend's notifications use."""
    slug = await conn.fetchval("SELECT slug FROM projects WHERE id = $1", project_id)
    href = f"/dashboard/project/communications/calling/campaigns?slug={slug}&id={campaign_id}"
    for user_id in {u for u in user_ids if u}:
        await conn.execute("INSERT INTO remarks (id, project_id, entity_type, entity_id, body, meta) VALUES ($1, $2, 'user_notification', $3, $4, $5)",
                           uuid4(), project_id, user_id, body, {"type": "call_campaign", "title": title, "readAt": None, "payload": {
                               "campaignId": str(campaign_id), "projectSlug": slug, "href": href}})


async def todo(db, job_id: UUID) -> dict:
    """The team's list for this person until now, for read_call(). What was written before 28 December 2026 has no points and stays as it is."""
    rows = await db.fetch("SELECT meta FROM remarks WHERE entity_type = 'call_task' AND entity_id = $1 AND deleted_at IS NULL AND meta ? 'items' ORDER BY created_at", job_id)
    items = [item for row in rows for item in row["meta"]["items"]]
    return {"open": [i for i in items if not i.get("doneAt")], "done": [i for i in items if i.get("doneAt")]}


async def task(conn, job, items: list[dict], *, seen: list[str] | None = None, urgent: bool = False, why: str = "", now: datetime | None = None) -> None:
    """One list for each person, brought up to date after every call. items: talk.points(). seen: the open points the call was read with. Those that are
    not in items any more are settled. What the team has ticked stays ticked, also when they did it during the call."""
    if not items and not seen:
        return
    row = await conn.fetchrow("""SELECT id, meta FROM remarks WHERE entity_type = 'call_task' AND entity_id = $1 AND deleted_at IS NULL AND meta ->> 'doneAt' IS NULL
        AND meta ? 'items' ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", job["id"])
    if not row and not items:
        return
    meta = row["meta"] if row else {}
    before, settled = meta.get("items") or [], {"doneAt": (now or datetime.now(INDIA)).isoformat(), "doneBy": "keya"}
    called = next((i for i in items if i["kind"] == "call"), None)
    same = lambda i: (i["kind"], i["text"].casefold())  # noqa: E731
    fresh, again, out = {i["id"]: i for i in items if i["id"]}, {same(i): i for i in items}, []
    for old in before:
        new = called if old["kind"] == "call" else fresh.get(old["id"]) or again.get(same(old))
        if old.get("doneAt"):
            out.append(old)
        elif new:
            out.append({**old, "kind": new["kind"], "text": new["text"]})
        else:
            out.append({**old, **settled} if old["id"] in (seen or []) else old)
    known, has = {i["id"] for i in before}, {same(i) for i in out if i["kind"] != "call"}
    calls = any(i["kind"] == "call" and not i.get("doneAt") for i in out)
    out += [{**i, "id": uuid4().hex[:8]} for i in items if (not calls if i["kind"] == "call" else i["id"] not in known and same(i) not in has)]
    left = sorted((i for i in out if not i.get("doneAt")), key=lambda i: i["kind"] != "call")
    out = left + [i for i in out if i.get("doneAt")]
    if not out:
        return
    change = {"items": out, "why": why[:600] or meta.get("why") or "", "urgent": any(i["kind"] == "call" for i in left) and bool(urgent or not called and meta.get("urgent")),
              **({} if left else settled)}
    text = " • ".join(f"{i['kind'].capitalize()} {i['text']}" for i in left or out)[:1000]
    if row:
        await conn.execute("UPDATE remarks SET body = $2, meta = meta || $3 WHERE id = $1", row["id"], text, change)
    elif left:
        await conn.execute("INSERT INTO remarks (id, project_id, entity_type, entity_id, body, meta) VALUES ($1, $2, 'call_task', $3, $4, $5)",
                           uuid4(), job["project_id"], job["id"], text, change)


async def pause(conn, campaign_id: UUID, reason: str) -> None:
    row = await conn.fetchrow("""UPDATE call_campaigns SET status = 'paused', status_note = $2, updated_at = now()
        WHERE id = $1 AND status IN ('approved', 'running') RETURNING project_id, created_by, submitted_by, name""", campaign_id, reason)
    if row:
        await conn.execute(f"UPDATE jobs SET next_attempt_at = NULL WHERE batch_id = $1 AND {OUR} AND status = 'queued'", campaign_id)
        await tell(conn, [row["created_by"], row["submitted_by"]], row["project_id"], "A calling campaign was paused", f"{row['name']}: {reason}", campaign_id)


async def claim(pool, *, lines_free: int, hung_up: list[UUID] = [], own_phones: frozenset[str] = frozenset(),
                voices: tuple[str, ...] = ("openai", "google"), now: datetime | None = None) -> dict | None | bool:
    """Takes the next person whose time has come. None: nobody. False: this one has to wait, ask again at once for the next.
    Two services asking at once never get the same person. hung_up: calls that are only being saved and need no line any more. voices: the companies whose
    voices work just now; campaigns with another one wait."""
    if lines_free < 1 or (APP_ENV == "dev" and not ONLY_THESE and not REAL_CAMPAIGNS):
        return None
    now = now or datetime.now(INDIA)
    async with pool.acquire() as conn, conn.transaction():
        job = await conn.fetchrow(f"""
            SELECT j.id, j.batch_id AS campaign_id, j.project_id, j.attempts, j.meta, c.approved_config AS config, c.name AS campaign_name
            FROM jobs j JOIN call_campaigns c ON c.id = j.batch_id JOIN projects p ON p.id = j.project_id
            WHERE j.type = 'call' AND j.meta ? 'campaignId' AND j.status = 'queued' AND j.next_attempt_at <= $1
              AND c.status IN ('approved', 'running') AND c.deleted_at IS NULL AND p.deleted_at IS NULL
              AND COALESCE(c.approved_config -> 'agent' ->> 'provider', 'openai') = ANY($4::text[])
              AND ($2::text[] IS NULL OR j.meta -> 'phones' ?| $2 OR c.id::text = ANY($5::text[]))
              AND (SELECT count(*) FROM jobs b WHERE b.batch_id = c.id AND b.type = 'call' AND b.status = 'sending' AND b.id <> ALL($3::uuid[]))
                  < (c.approved_config -> 'rules' ->> 'calls_at_once')::int
            ORDER BY (j.meta ->> 'nextWhy' = 'callback') DESC, c.priority, j.next_attempt_at, j.id
            FOR UPDATE OF j SKIP LOCKED LIMIT 1""", now, sorted(ONLY_THESE) if APP_ENV == "dev" else None, hung_up, list(voices), sorted(REAL_CAMPAIGNS))
        if not job:
            return None
        job = dict(job)
        meta, rules = job["meta"], job["config"]["rules"]
        phones = [p for p in meta["phones"] if may_ring(p, job["campaign_id"])]
        phone = meta["answeredOn"] if meta.get("answeredOn") in phones else phones[job["attempts"] % len(phones)]
        # The hours protect other people. Our own test phone may be rung at any time.
        promised = datetime.fromisoformat(meta["callbackAt"]) if meta.get("nextWhy") == "callback" and meta.get("callbackAt") else None
        if phone not in own_phones and (opens := may_ring_at(rules, now, promised)) > now:
            await conn.execute("UPDATE jobs SET next_attempt_at = $2 WHERE id = $1", job["id"], opens)
            return False
        if await conn.fetchval("SELECT 1 FROM jobs WHERE type = 'call' AND status = 'sending' AND meta ->> 'activePhone' = $1", phone):
            await conn.execute("UPDATE jobs SET next_attempt_at = $2 WHERE id = $1", job["id"], now + timedelta(minutes=3))
            return False
        hold = rules["longest_call_minutes"] * PAISE_PER_MINUTE
        # The project's row is locked, so calls starting together cannot spend the same rupees.
        balance = await conn.fetchval("SELECT call_balance_paise FROM projects WHERE id = $1 FOR UPDATE", job["project_id"])
        held = await conn.fetchval(f"SELECT COALESCE(sum((meta ->> 'heldPaise')::bigint), 0) FROM jobs WHERE project_id = $1 AND {OUR} AND status = 'sending'", job["project_id"])
        if (balance or 0) - held - hold < STOP_AT_PAISE:
            if not held:  # with calls still running, their unused money may be enough: look again later
                await pause(conn, job["campaign_id"], "The wallet is low. A super admin has to add money and approve the restart.")
            else:
                await conn.execute("UPDATE jobs SET next_attempt_at = $2 WHERE id = $1", job["id"], now + timedelta(minutes=2))
            return False
        today = now.astimezone(INDIA).date().isoformat()
        change = {"state": "on_call", "callId": str(uuid4()), "activePhone": phone, "heldPaise": hold,
                  "triesToday": (meta.get("triesToday", 0) if meta.get("triesDay") == today else 0) + 1, "triesDay": today}
        await conn.execute("UPDATE jobs SET status = 'sending', attempts = attempts + 1, next_attempt_at = NULL, meta = meta || $2 WHERE id = $1", job["id"], change)
        await conn.execute("UPDATE call_campaigns SET status = 'running', updated_at = now() WHERE id = $1 AND status = 'approved'", job["campaign_id"])
        return {**job, "phone": phone, "attempts": job["attempts"] + 1, "meta": {**meta, **change}}


async def lines_elsewhere(pool, own: list[UUID]) -> int:
    """Calls of another copy of this service. One that died stops counting after two minutes."""
    return await pool.fetchval(f"SELECT count(*) FROM jobs WHERE {OUR} AND status = 'sending' AND id <> ALL($1::uuid[]) AND updated_at > now() - interval '2 minutes'", own)


async def put_back(pool, job: dict) -> str:
    """Plivo had no free line: nobody's phone rang. Not a try, not a fault, and the person keeps their place."""
    done = await pool.fetchval("""UPDATE jobs j SET status = 'queued', attempts = attempts - 1, last_error = NULL,
        next_attempt_at = CASE WHEN c.status IN ('approved', 'running') THEN now() + interval '1 minute' END,
        meta = (j.meta - 'activePhone' - 'heldPaise' - 'endedAt' - 'callId') || jsonb_build_object('state', 'waiting', 'triesToday', (j.meta ->> 'triesToday')::int - 1)
        FROM call_campaigns c WHERE c.id = j.batch_id AND j.id = $1 AND j.type = 'call' AND j.status = 'sending' AND j.meta ->> 'callId' = $2 RETURNING true""",
        job["id"], job["meta"]["callId"])
    return "back in the list" if done else "already back"


async def ended(pool, job: dict) -> None:
    """The line is closed, the answers are still being read: until save() the screens show "Call ended"."""
    await pool.execute("""UPDATE jobs SET meta = meta || jsonb_build_object('endedAt', now()) WHERE id = $1 AND type = 'call' AND status = 'sending'
        AND meta ->> 'callId' = $2""", job["id"], job["meta"]["callId"])


async def alive(pool, job_ids: list[UUID]) -> None:
    """Once a minute. The email service treats anything 'sending' for 10 silent minutes as stuck, calls included."""
    await pool.execute(f"UPDATE jobs SET updated_at = now() WHERE id = ANY($1::uuid[]) AND {OUR} AND status = 'sending'", job_ids)


async def listeners(pool, job_ids: list[UUID]) -> list[asyncpg.Record]:
    """agenda-backend writes until when someone listens to a call, and a new random word for every new listener."""
    return await pool.fetch(f"SELECT id, meta ->> 'listenUntil' AS until, meta ->> 'listenJoin' AS joined FROM jobs WHERE id = ANY($1::uuid[]) AND {OUR}", job_ids)


async def recover(pool) -> int:
    """Calls whose service died: nobody has marked them alive for 5 minutes. Tried again in 15 minutes."""
    rows = await pool.fetch(f"""UPDATE jobs SET status = 'queued', next_attempt_at = now() + interval '15 minutes', last_error = 'the service stopped during the call',
        meta = (meta - 'activePhone' - 'heldPaise' - 'endedAt') || '{{"state": "waiting", "nextWhy": "retry"}}'::text::jsonb
        WHERE {OUR} AND status IN ('sending', 'submitted') AND updated_at < now() - interval '5 minutes' RETURNING id""")
    return len(rows)


async def log_call(conn, log_id: UUID, *, project_id: UUID, campaign_id: UUID, campaign_name: str, phone: str, answered: bool,
                   error: str | None, cost: int, meta: dict) -> bool:
    """One line in the list of calls and its cost off the wallet, once. False: this call is already there."""
    new = await conn.fetchval("""INSERT INTO comm_logs (id, recipient, subject, status, error, project_id, types, meta)
        VALUES ($1, $2, $3, $4, $5, $6, 'call', $7) ON CONFLICT (id) DO NOTHING RETURNING id""",
        log_id, phone, campaign_name, "sent" if answered else "failed", error, project_id,
        {"campaignId": str(campaign_id), "provider": "keya", "phone": phone, "costPaise": cost, **meta})
    if new and cost:
        await conn.execute("UPDATE projects SET call_balance_paise = call_balance_paise - $2 WHERE id = $1", project_id, cost)
        await conn.execute("UPDATE call_campaigns SET spent_paise = spent_paise + $2 WHERE id = $1", campaign_id, cost)
    return bool(new)


async def on_call(pool, job_id: str, call_id: str) -> bool:
    return bool(await pool.fetchval(f"SELECT 1 FROM jobs WHERE id = $1 AND {OUR} AND status IN ('sending', 'submitted') AND meta ->> 'callId' = $2", UUID(job_id), call_id))


async def save_interrupted(pool, left: dict, *, seconds: int, recording: str | None, transcript: str) -> bool:
    """A call whose service died, from its safety copy. recover() has already put the person back in the list."""
    async with pool.acquire() as conn, conn.transaction():
        job = await conn.fetchrow("""SELECT j.id, j.project_id, j.batch_id, j.meta ->> 'toName' AS name, c.name AS campaign, c.approved_config -> 'agent' AS agent
            FROM jobs j JOIN call_campaigns c ON c.id = j.batch_id WHERE j.id = $1 AND j.type = 'call'""", UUID(left["jobId"]))
        if not job:
            return False
        agent = job["agent"] or {}
        return await log_call(conn, UUID(left["callId"]), project_id=job["project_id"], campaign_id=job["batch_id"], campaign_name=job["campaign"],
                              phone=left["phone"], answered=True, error="the service stopped during the call", cost=math.ceil(left["dollars"] * PAISE_PER_DOLLAR), meta={
                                  "jobId": str(job["id"]), "toName": job["name"], "result": "our_fault", "summary": None, "answers": None, "checks": None,
                                  "seconds": seconds, "endedBy": "service stopped", "model": agent.get("model"), "voice": agent.get("voice"),
                                  "recordingKey": recording, "transcriptKey": transcript})


async def save(pool, job: dict, call: dict, *, now: datetime | None = None) -> str:
    """The call, its cost and what happens next with this person, all or nothing. Saving twice changes nothing."""
    now = now or datetime.now(INDIA)
    result, read = call["result"], call.get("read") or {}
    cost = math.ceil(call["dollars"] * PAISE_PER_DOLLAR)
    log_id = UUID(job["meta"]["callId"])  # its own for every dial, so saving it again is noticed
    async with pool.acquire() as conn, conn.transaction():
        meta = await conn.fetchval("SELECT meta FROM jobs WHERE id = $1 FOR UPDATE", job["id"])
        if not await log_call(conn, log_id, project_id=job["project_id"], campaign_id=job["campaign_id"], campaign_name=job["campaign_name"],
                              phone=job["phone"], answered=call["answered"], error=call.get("error"), cost=cost, meta={
                "jobId": str(job["id"]), "toName": meta["toName"],
                "result": result, "summary": read.get("summary"), "answers": read.get("answers"), "checks": read.get("to_check"),
                "seconds": call["seconds"], "endedBy": call["ended_by"], "model": job["config"]["agent"]["model"],
                "voice": job["config"]["agent"]["voice"], "recordingKey": call.get("recording"), "transcriptKey": call.get("transcript"), "transfer": call.get("transfer"),
                **({"unread": {"needPerson": result == "wants_person", "transferred": bool(call.get("transferred")),
                               "callback": call["callback"].isoformat() if call.get("callback") else None}} if call.get("unread") else {})}):
            return "already saved"
        return await settle(conn, job, meta, call, now)


FIRST = {"team": "First send them what they wait for", "person": "First check if it has come"}      # before the team's call


async def settle(conn, job, meta: dict, call: dict, now: datetime) -> str:
    """What happens next with this person. For a call whose answers could not be read: nothing yet, save_read() comes back here with them."""
    rules, fields = job["config"]["rules"], job["config"]["fields"]
    result, read = call["result"], call.get("read") or {}
    answers = merge(meta.get("answers") or {}, read.get("answers") or {})
    change: dict = {"answers": answers}
    if read:
        change.update(summary=read["summary"], checks=read["to_check"])
    if call["answered"] and result not in ("machine", "no_talk"):
        change["answeredOn"] = job["phone"]
    tries, status, state, at, why = job["attempts"], "queued", "waiting", None, "retry"
    done = not missing(fields, answers)
    # Asked for a time, but the call was cut before she had saved it: the reading still finds it.
    later = call.get("callback") or wished(read.get("call_at"), now)
    if result == "our_fault":
        faults = meta.get("faults", 0) + 1
        change["faults"] = faults
        tries -= 1   # not the person's try
        if faults >= FAULTS_BEFORE_PAUSE:
            await pause(conn, job["campaign_id"], f"Calls are not working: {call.get('error') or 'unknown'}"[:300])
        at = next_open(rules, now + timedelta(minutes=15))
    elif call.get("transferred") or result == "wants_person":
        status, state = "failed", "with_team"
    elif result == "refused":
        status, state = "failed", "refused"
    elif result == "wrong_person":
        status, state = "failed", "wrong_number"
    elif call["answered"] and read and (result == "declined" or done and result != "call_back"):   # a clear no is an answer. A time saved earlier in the call does not count any more
        status, state = "sent", "finished"
    elif later:
        at, why, state = later, "callback", "more"
    elif call.get("unread"):
        status, state, change["reading"] = "failed", "with_team", True
    elif done and call["answered"]:
        status, state = "sent", "finished"
    elif result in ("talked", "call_back") and read.get("waits_for") in FIRST:    # asking again before that only annoys them
        status, state = "failed", "waits"
    elif result in ("talked", "call_back"):
        partial = meta.get("partials", 0) + 1
        change["partials"] = partial
        if rules["after_hang_up"] == "again" and partial < 2 and tries < rules["stop_after_tries"]:
            at, state = next_open(rules, datetime.combine(now.astimezone(INDIA).date() + timedelta(days=1), time.min, INDIA)), "more"
        else:
            status, state = "failed", "with_team"
    else:  # nobody picked up, busy, voicemail
        at = next_try(rules, now, tries, meta.get("triesToday", 1), busy=result == "busy")
        if at is None:
            status, state = "failed", "gave_up"
    change.update(state=state, nextWhy=why, callbackAt=at.isoformat() if why == "callback" else None)
    allowed = await conn.fetchval("SELECT status FROM call_campaigns WHERE id = $1", job["campaign_id"]) in ("approved", "running")
    await conn.execute("""UPDATE jobs SET status = $2, attempts = $3, next_attempt_at = $4, sent_at = CASE WHEN $2 = 'sent' THEN now() END, last_error = $5,
        meta = (meta - 'activePhone' - 'heldPaise' - 'endedAt' - 'reading') || $6 WHERE id = $1""", job["id"], status, tries, at if status == "queued" and allowed else None, call.get("error"), change)

    name, left = meta["toName"], [label(f) for f in missing(fields, answers)] if state in ("with_team", "waits") else []
    clear_up = to_clear_up(read, answers)
    # Not while Keya rings them again herself, not after they have talked to the team, and never when they do not want to be called.
    ring = state in ("with_team", "waits", "finished") and call.get("transferred") is not True and not change.get("reading") and bool(
        result == "wants_person" or left or clear_up)
    items = points(read, call=ring, clear_up=clear_up, ask=left, note=FIRST[read["waits_for"]] if state == "waits" else f"The transfer on {now.astimezone(INDIA):%-d %b} did not connect" if call.get("transfer") == "not_connected" else "")
    if state == "gave_up" and rules["after_giving_up"] == "team":
        items.append({"id": "", "kind": "call", "text": f"or message them another way: nobody picked up in {tries} tries"})
    await task(conn, job, items, seen=read.get("seen"), urgent=state == "with_team" and result == "wants_person", why=read.get("summary") or call.get("why") or "", now=now)
    if state in ("with_team", "waits") and call.get("transferred") is not True and not change.get("reading") or read.get("to_do"):
        row = await conn.fetchrow("SELECT created_by, submitted_by FROM call_campaigns WHERE id = $1", job["campaign_id"])
        await tell(conn, [row["created_by"], row["submitted_by"]], job["project_id"], f"{name} needs your team", read.get("summary") or name, job["campaign_id"])
    await conn.execute(f"""UPDATE call_campaigns c SET status = 'finished', updated_at = now() WHERE id = $1 AND status = 'running'
        AND NOT EXISTS (SELECT 1 FROM jobs WHERE batch_id = c.id AND {OUR} AND (status IN ('queued', 'scheduled', 'sending', 'submitted') OR meta ? 'reading'))""", job["campaign_id"])
    return "answers not read yet" if change.get("reading") else state


async def unread(pool) -> list[asyncpg.Record]:
    """Calls where they spoke but the answers could not be read. again: when Keya rings them by herself. too_old: after a day a person has to listen to it."""
    return await pool.fetch("""SELECT l.id, l.meta ->> 'jobId' AS job_id, l.meta ->> 'toName' AS name, l.meta ->> 'transcriptKey' AS transcript, l.meta -> 'unread' ->> 'callback' AS again,
          l.created_at AS talked_at, l.created_at < now() - interval '1 day' AS too_old, COALESCE(c.approved_config -> 'fields', c.fields) AS fields,
          COALESCE(c.approved_config ->> 'spoken_name', c.spoken_name) AS spoken_name
        FROM comm_logs l JOIN call_campaigns c ON c.id::text = l.meta ->> 'campaignId'
        WHERE l.types = 'call' AND l.meta ? 'unread' AND l.created_at > now() - interval '7 days' ORDER BY l.created_at LIMIT 20""")


async def save_read(pool, log_id: UUID, read: dict | None, dollars: float = 0, *, now: datetime | None = None) -> str:
    """The answers of a call that could not be read at first, and what happens next with this person. read None: given up, the team listens to it."""
    now, cost = now or datetime.now(INDIA), math.ceil(dollars * PAISE_PER_DOLLAR)
    async with pool.acquire() as conn, conn.transaction():
        # The person first, then the call: the same order as save(), so the two never wait for each other.
        job = await conn.fetchrow("""SELECT j.id, j.project_id, j.batch_id AS campaign_id, j.status, j.attempts, j.meta,
              COALESCE(c.approved_config -> 'fields', c.fields) AS fields, COALESCE(c.approved_config -> 'rules', c.rules) AS rules
            FROM comm_logs l JOIN jobs j ON j.id::text = l.meta ->> 'jobId' AND j.type = 'call' JOIN call_campaigns c ON c.id = j.batch_id
            WHERE l.id = $1 FOR UPDATE OF j""", log_id)
        call = await conn.fetchval("SELECT meta FROM comm_logs WHERE id = $1 AND meta ? 'unread' FOR UPDATE", log_id)
        if not call or not job:
            return "already read"
        waits, meta = call["unread"], job["meta"]
        result = read["result"] if read else "wants_person"
        if waits["needPerson"] and result in ("talked", "call_back", "declined"):
            result = "wants_person"
        await conn.execute("UPDATE comm_logs SET error = $2, meta = (meta - 'unread') || $3 WHERE id = $1", log_id,
                           None if read else "the conversation could not be summarised", {"result": result, "costPaise": (call.get("costPaise") or 0) + cost, **(
                               {"summary": read["summary"], "answers": read["answers"], "checks": read["to_check"]} if read else {})})
        if cost:
            await conn.execute("UPDATE projects SET call_balance_paise = call_balance_paise - $2 WHERE id = $1", job["project_id"], cost)
            await conn.execute("UPDATE call_campaigns SET spent_paise = spent_paise + $2 WHERE id = $1", job["campaign_id"], cost)
        latest = meta.get("callId") == str(log_id)
        if latest and meta.get("reading"):
            return await settle(conn, {**dict(job), "phone": call["phone"], "config": {"fields": job["fields"], "rules": job["rules"]}}, meta, {
                "answered": True, "result": result, "read": read, "transferred": waits["transferred"], "transfer": call.get("transfer"),
                "why": "Keya talked to them, but the answers could not be read. Please listen to the recording."}, now)
        if read:   # a call back is already planned, a person has it, or there was another call since: only the answers are new
            old, new = meta.get("answers") or {}, read["answers"]
            await conn.execute("UPDATE jobs SET meta = meta || $2 WHERE id = $1", job["id"], {"answers": merge(old, new) if latest else merge(new, old), **(
                {"summary": read["summary"], "checks": read["to_check"]} if latest else {})})
            ring = latest and waits["needPerson"] and not waits["transferred"]
            await task(conn, job, points(read, call=ring, clear_up=to_clear_up(read, merge(old, new)), ask=[label(f) for f in missing(job["fields"], merge(old, new))]), seen=read.get("seen") if latest else None,
                       urgent=ring, why=read["summary"], now=now)
        return "answers added"


async def catalogs(pool) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT provider, catalog FROM call_services WHERE kind = 'voice' AND status <> 'off'")


async def change_catalog(pool, provider: str, change) -> None:
    """change(the list now, the (model, voice) pairs agents have) gives the new list."""
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT id, catalog FROM call_services WHERE kind = 'voice' AND provider = $1 FOR UPDATE", provider)
        if not row:
            return
        used = {(r["model"], r["voice"]) for r in await conn.fetch("SELECT model, voice FROM call_agents WHERE provider = $1", provider)}
        if (new := change(row["catalog"], used)) != row["catalog"]:
            await conn.execute("UPDATE call_services SET catalog = $2, updated_at = now() WHERE id = $1", row["id"], new)


async def services(pool) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT kind, provider, secret, settings, status FROM call_services WHERE secret IS NOT NULL AND status <> 'off'")


async def spend(pool, provider: str, dollars: float) -> float | None:
    """Off our own count of what the company has left. Returns the rest, None when nobody has said what was there."""
    return await pool.fetchval("""UPDATE call_services SET balance = jsonb_set(balance, '{amount}', to_jsonb(round((balance ->> 'amount')::numeric - $2::float8::numeric, 4)))
        WHERE kind = 'voice' AND provider = $1 AND balance ? 'amount' RETURNING (balance ->> 'amount')::float8""", provider, dollars)


async def set_balance(pool, provider: str, dollars: float) -> bool:
    return bool(await pool.fetchval("UPDATE call_services SET balance = $2, updated_at = now() WHERE kind = 'voice' AND provider = $1 RETURNING true",
                                    provider, {"amount": round(dollars, 4), "currency": "USD", "source": "our estimate"}))


async def health(pool, kind: str, provider: str, *, ok: bool, note: str = "", balance: dict | None = None) -> None:
    await pool.execute("""UPDATE call_services SET status = $3, status_note = $4, balance = COALESCE($5, balance), checked_at = now(), updated_at = now()
        WHERE kind = $1 AND provider = $2""", kind, provider, "ready" if ok else "failing", note[:300] or None, balance)


# ---- examples of how an agent sounds ----


async def agent_without_sample(pool) -> asyncpg.Record | None:
    return await pool.fetchrow("""SELECT id, provider, model, voice, personality, style, updated_at FROM call_agents
        WHERE sample IS NULL AND sample_error IS NULL AND is_active AND provider IN ('openai', 'google') ORDER BY updated_at LIMIT 1""")


async def save_sample(pool, agent, sound: bytes | None, error: str | None = None) -> bool:
    """Not when the agent was changed in the meantime: then the next round makes a new one."""
    return await pool.fetchval("UPDATE call_agents SET sample = $3, sample_error = $4 WHERE id = $1 AND updated_at = $2 RETURNING true",
                               agent["id"], agent["updated_at"], sound, error) or False


# ---- test talks: someone tries a campaign from the browser. A row in jobs, marked "test", never a person to ring ----
TEST = "type = 'call' AND meta ? 'test'"


async def claim_test(pool) -> asyncpg.Record | None:
    """Only a fresh one: the browser of an older one has given up."""
    return await pool.fetchrow(f"""UPDATE jobs SET status = 'sending', updated_at = now() WHERE id = (
        SELECT id FROM jobs WHERE {TEST} AND status = 'queued' AND created_at > now() - interval '15 seconds'
        ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id, project_id, meta""")


async def answer_test(pool, job_id: UUID, answer: str) -> None:
    await pool.execute("UPDATE jobs SET meta = meta || jsonb_build_object('answer', $2::text) WHERE id = $1", job_id, answer)


async def end_test(pool, job, *, seconds: int, dollars: float, error: str | None = None) -> None:
    """Its cost comes off the project's wallet once, like a call. The connection details are not kept."""
    cost = math.ceil(dollars * PAISE_PER_DOLLAR)
    async with pool.acquire() as conn, conn.transaction():
        ended = await conn.fetchval(f"""UPDATE jobs SET status = $2, sent_at = CASE WHEN $2 = 'sent' THEN now() END, last_error = $3,
            meta = (meta - 'offer' - 'answer' - 'config') || $4 WHERE id = $1 AND {TEST} AND status = 'sending' RETURNING true""",
            job["id"], "failed" if error else "sent", error, {"seconds": seconds, "costPaise": cost})
        if ended and cost:
            await conn.execute("UPDATE projects SET call_balance_paise = call_balance_paise - $2 WHERE id = $1", job["project_id"], cost)
            await conn.execute("UPDATE call_campaigns SET spent_paise = spent_paise + $2 WHERE id = $1", UUID(job["meta"]["test"]), cost)
