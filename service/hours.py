"""When a campaign may ring someone. Pure functions, India time."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

INDIA = ZoneInfo("Asia/Kolkata")
CHOSEN = (8, 23)                  # a time people chose themselves: from 8 am up to 11 pm, same as server.CALLING_HOURS
KEPT_FOR = timedelta(hours=1)     # a promised call that could not go out in this time waits for the campaign's hours
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def next_open(rules: dict, at: datetime) -> datetime:
    """The first moment from ``at`` on that is inside the campaign's hours. ``at`` itself if it is."""
    at = at.astimezone(INDIA)
    for ahead in range(15):
        day = at.date() + timedelta(days=ahead)
        if DAYS[day.weekday()] not in rules["days"]:
            continue
        for span in sorted(rules["hours"]):
            start, end = (datetime.combine(day, time.fromisoformat(t), INDIA) for t in span.split("-"))
            if at < end:
                return max(at, start)
    raise ValueError("this campaign has no calling hours")


def may_ring_at(rules: dict, now: datetime, promised: datetime | None) -> datetime:
    """``now`` if this person may be rung now, else when. The time they chose themselves counts more than the campaign's hours,
    also after a pause: not before it, and still for an hour after it."""
    now = now.astimezone(INDIA)
    if promised and promised > now:
        return promised
    if promised and now - promised <= KEPT_FOR and CHOSEN[0] <= now.hour < CHOSEN[1]:
        return now
    return next_open(rules, now)


def wished(when: str | None, now: datetime) -> datetime | None:
    """The time they asked for, as the after-call reading understood it. None if it cannot be used."""
    try:
        at = datetime.fromisoformat(when or "").replace(tzinfo=INDIA)
    except ValueError:
        return None
    if not CHOSEN[0] <= at.hour < CHOSEN[1]:
        at = at.replace(hour=11, minute=0)
    return at if now < at < now + timedelta(days=60) else None


def next_try(rules: dict, now: datetime, tries: int, tries_today: int, *, busy: bool = False) -> datetime | None:
    """After nobody picked up. None = stop trying. Somebody who is busy has the phone in their hand: an hour is enough."""
    if tries >= rules["stop_after_tries"]:
        return None
    now = now.astimezone(INDIA)
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time.min, INDIA)
    if tries_today >= rules["tries_per_day"]:
        return next_open(rules, tomorrow)
    return next_open(rules, now + timedelta(hours=min(1, rules["hours_between_tries"]) if busy else rules["hours_between_tries"]))
