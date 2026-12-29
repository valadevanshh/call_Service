"""Puts the companies' keys from the env file into call_services, locked. Prints only the last 4 characters.

    python3 -m service.save_keys
"""
import asyncio
import os

from . import store
from .keys import lock, unlock
from .settings import APP_ENV


async def main() -> None:
    e = os.environ
    rows = [
        ("voice", "openai", "OpenAI", e["VOICE_OPENAI_API_KEY"], {}, []),    # the running service fills in the voices
        ("voice", "google", "Google", e["GEMINI_API_KEY"], {}, []),
        ("phone", "plivo", "Plivo", f"{e['PLIVO_AUTH_ID']}:{e['PLIVO_AUTH_TOKEN']}", {"from_number": e["PLIVO_FROM_NUMBER"]}, []),
    ]
    pool = await store.connect()
    for kind, provider, label, secret, settings, catalog in rows:
        owner = f"{kind}:{provider}"
        data = lock(secret, owner)
        assert unlock(data, owner) == secret
        await pool.execute("""INSERT INTO call_services (kind, provider, label, secret, secret_last4, settings, catalog) VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (kind, provider) DO UPDATE SET label = $3, secret = $4, secret_last4 = $5, settings = $6, status = 'unchecked', updated_at = now()""",
            kind, provider, label, data, secret[-4:], settings, catalog)
        print(APP_ENV, label, "saved, ending", secret[-4:])
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
