import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_service import ROOT

from service import main, money

PROD = {"APP_ENV": "prod", "PGDATABASE": "calling", "PGHOST": "none.invalid", "PGUSER": "x", "PGPASSWORD": "x", "PUBLIC_URL": "https://none.invalid",
        "ONLY_CALL_THESE_NUMBERS": "", "ANY_TIME_NUMBERS": "", "ALSO_CALL_CAMPAIGNS": "", "ENV_FILE": "none"}


def start(module: str, **change) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "trial")]), **PROD, **change}
    done = subprocess.run([sys.executable, "-m", module], env=env, cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode
    return done.stderr + done.stdout


@pytest.mark.parametrize("module,change,words", [
    ("service.main", {"ONLY_CALL_THESE_NUMBERS": "919800000001"}, "must be empty in prod"),
    ("service.check", {}, "Missing env vars"),
])
def test_wrong_settings_never_start(module, change, words):
    assert words in start(module, **change)


def test_prod_starts_on_hold():
    env = {**os.environ, **PROD, "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "trial")])}
    out = subprocess.run([sys.executable, "-c", "from service import main; print(main.beat['open'])"], env=env, cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "False", out.stderr


def test_the_switch_follows_the_storage_and_survives_its_failure(monkeypatch):
    answers, seen = [True, OSError("storage is down"), False], []

    async def run():
        stopping = asyncio.Event()

        async def calls_open():
            seen.append(main.beat["open"])
            if not answers:
                stopping.set()
                return False
            if isinstance(answer := answers.pop(0), Exception):
                raise answer
            return answer
        monkeypatch.setattr(main.files, "calls_open", calls_open)
        await asyncio.wait_for(main.watch_switch(stopping), 5)
    monkeypatch.setattr(main, "SWITCH_EVERY", 0.01)
    monkeypatch.setitem(main.beat, "open", False)
    monkeypatch.setitem(main.beat, "check_now", False)
    asyncio.run(run())
    assert seen == [False, True, True, False]
    assert main.beat["check_now"]       # opened: the companies are checked at once, not up to a minute later


@pytest.mark.parametrize("is_open", [True, False])
def test_on_hold_nobody_is_taken_from_the_list(monkeypatch, is_open):
    asked, checked = [], []

    async def run():
        stopping = asyncio.Event()

        async def fine(*_args, **_kw):
            return 0

        async def works(*_args):
            checked.append(1)
            return ("openai",)

        async def claim(*_args, **_kw):
            asked.append(1)
        for owner, name, new in ((main, "load_keys", fine), (main, "check_companies", works), (main.store, "recover", fine),
                                 (main.store, "lines_elsewhere", fine), (main.store, "claim", claim)):
            monkeypatch.setattr(owner, name, new)
        asyncio.get_running_loop().call_later(0.3, stopping.set)
        await asyncio.wait_for(main.scheduler(None, stopping), 5)
    monkeypatch.setitem(main.beat, "open", is_open)
    monkeypatch.setitem(main.beat, "full_until", 0.0)
    asyncio.run(run())
    assert bool(asked) is is_open and bool(checked) is is_open      # on hold no paid test session either


def test_no_storage_means_on_hold(monkeypatch):
    monkeypatch.setenv("CALLS_ENABLED", "false")
    assert asyncio.run(main.files.calls_open()) is False


@pytest.mark.parametrize("dollars,ours,problem,words", [
    (21.15, {}, None, []), (5.60, {}, None, []), (5.50, {}, None, ["ALERT low balance: Plivo has Rs 495 left"]),
    (21.15, {"openai": 600 / 90, "google": 600 / 90}, None, []),
    (21.15, {"openai": 600 / 90, "google": 499 / 90}, None, ["ALERT low balance: Google has about Rs 499 left"]),
    (21.15, {}, "credit_balance_exhausted", ["ALERT voice refused: openai: credit_balance_exhausted"])])
def test_low_money_is_written_where_the_alert_looks(monkeypatch, capsys, dollars, ours, problem, words):
    class Plivo:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, _):
            return SimpleNamespace(status_code=200, json=lambda: {"cash_credits": str(dollars)})

    async def nothing(*_args, **_kw):
        pass

    async def brain():
        return problem

    async def spend(_pool, provider, used):
        return ours[provider] - used if provider in ours else None
    monkeypatch.setattr(main.phone, "plivo", Plivo)
    monkeypatch.setattr(main.phone, "brain_problem", brain)
    monkeypatch.setattr(main.store, "health", nothing)
    monkeypatch.setattr(main.store, "spend", spend)
    monkeypatch.setattr(money, "spent", {})
    monkeypatch.setenv("TELEPHONY_PROVIDER", "plivo")
    monkeypatch.setenv("VOICE_OPENAI_API_KEY", "x")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("EXOTEL_API_KEY", raising=False)
    assert asyncio.run(main.check_companies(None)) == (() if problem else ("openai",))
    said = [line for line in capsys.readouterr().out.splitlines() if line.startswith("ALERT")]
    assert len(said) == len(words) and all(line.startswith(w) for line, w in zip(said, words))


def test_what_could_not_be_taken_off_is_taken_off_later(monkeypatch):
    monkeypatch.setattr(money, "spent", {})
    money.used("openai", 0.5)
    money.used("openai", 0.25)
    down, seen = [True], []

    async def spend(_pool, provider, dollars):
        if down.pop() if down else False:
            raise OSError("the database is away")
        seen.append((provider, dollars))
        return 1.0
    store = SimpleNamespace(spend=spend)
    with pytest.raises(OSError):
        asyncio.run(money.left(None, store))
    assert asyncio.run(money.left(None, store)) == {"openai": 1.0, "google": 1.0}
    assert seen == [("openai", 0.75), ("google", 0.0)] and not money.spent

