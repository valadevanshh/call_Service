"""Health and readiness check for standalone call-service (PostgreSQL, local disk recordings, backend WebSocket)."""
import asyncio
import os

import asyncpg

from . import files, settings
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


async def main() -> None:
    missing = [k for k in NEEDED if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"Missing env vars: {', '.join(missing)}")
    for label, coro in [("database", check_db()), ("recordings", check_recordings()), ("live listening", check_listening())]:
        try:
            print(f"OK   {label}: {await coro}")
        except Exception as exc:
            print(f"FAIL {label}: {type(exc).__name__}: {exc}")
            raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
