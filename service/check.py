"""Health and readiness check for standalone call-service (PostgreSQL, local disk recordings, backend WebSocket)."""
import asyncio
import os

import asyncpg

from . import files, settings, telephony
from .listening import Line

NEEDED = ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD", "CALL_KEYS_SECRET", "CALL_RECORDINGS_DIR")


async def check_db() -> str:
    conn = await asyncpg.connect(**settings.database())
    try:
        tables = await conn.fetchval("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_name IN ('jobs', 'call_campaigns', 'call_agents', 'call_services', 'comm_logs', 'projects')")
        return f"connected ({tables}/6 core tables)"
    finally:
        await conn.close()


async def check_recordings() -> str:
    root = files.root_dir()
    if not root:
        raise RuntimeError("CALL_RECORDINGS_DIR not set")
    probe = root / ".write_probe"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink(missing_ok=True)
    return f"{root} (writable, calls {'OPEN' if await files.calls_open() else 'ON HOLD'})"


async def check_listening() -> str:
    url = os.environ.get("BACKEND_INTERNAL_URL", "")
    secret = os.environ.get("CALL_INTERNAL_SECRET", "")
    if not url or not secret:
        return "disabled (BACKEND_INTERNAL_URL or CALL_INTERNAL_SECRET unset)"
    line = Line(url, secret)
    return f"configured ({line.ws_url})"


async def check_phone() -> str:
    name = telephony.provider()
    missing = settings.missing_telephony(name)
    if missing:
        raise RuntimeError(f"{name} needs {', '.join(missing)}")
    if not (os.environ.get("VOICE_OPENAI_API_KEY") or os.environ.get("GEMINI_API_KEY")):
        raise RuntimeError("VOICE_OPENAI_API_KEY or GEMINI_API_KEY is required")
    ok, amounts, note, balance = await telephony.health()
    if not ok:
        raise RuntimeError(note or f"{name} did not answer")
    left = ""
    if balance:
        left = f", balance {balance['amount']} {balance['currency']}"
    elif amounts:
        left = f", {next(iter(amounts))} credit seen"
    extra = ""
    if name == "exotel" and not (os.environ.get("EXOTEL_APP_ID") or "").strip():
        extra = "; StreamUrl mode (set EXOTEL_APP_ID to use an App Bazaar Voicebot flow at wss://<host>/exotel/stream)"
    elif name == "exotel":
        extra = f"; App Bazaar flow {os.environ['EXOTEL_APP_ID']}: point the Voicebot applet at wss://<PUBLIC_URL host>/exotel/stream?sample-rate=8000"
    return f"{name} ready{left}{extra}"


async def main() -> None:
    missing = [k for k in NEEDED if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"Missing env vars: {', '.join(missing)}")
    for label, coro in [("database", check_db()), ("recordings", check_recordings()), ("live listening", check_listening()), ("phone", check_phone())]:
        try:
            print(f"OK   {label}: {await coro}")
        except Exception as exc:
            print(f"FAIL {label}: {type(exc).__name__}: {exc}")
            raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
