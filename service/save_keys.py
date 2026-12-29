"""Puts the companies' keys from the env file into call_services, locked. Prints only the last 4 characters.

    python3 -m service.save_keys
"""
import asyncio
import os

from . import store
from .keys import lock, unlock
from .settings import APP_ENV


def rows_from_env(e=None) -> list[tuple]:
    """Only the companies whose keys are actually filled in. Empty Plivo keys must not stop an Exotel setup, and the other way round."""
    e = e or os.environ
    rows = []
    if (e.get("VOICE_OPENAI_API_KEY") or "").strip():
        rows.append(("voice", "openai", "OpenAI", e["VOICE_OPENAI_API_KEY"].strip(), {}, []))    # the running service fills in the voices
    if (e.get("GEMINI_API_KEY") or "").strip():
        rows.append(("voice", "google", "Google", e["GEMINI_API_KEY"].strip(), {}, []))
    if (e.get("PLIVO_AUTH_ID") or "").strip() and (e.get("PLIVO_AUTH_TOKEN") or "").strip():
        rows.append(("phone", "plivo", "Plivo", f"{e['PLIVO_AUTH_ID'].strip()}:{e['PLIVO_AUTH_TOKEN'].strip()}",
                     {"from_number": (e.get("PLIVO_FROM_NUMBER") or "").strip()}, []))
    if (e.get("EXOTEL_API_KEY") or "").strip() and (e.get("EXOTEL_API_TOKEN") or "").strip():
        rows.append(("phone", "exotel", "Exotel", f"{e['EXOTEL_API_KEY'].strip()}:{e['EXOTEL_API_TOKEN'].strip()}", {
            "from_number": (e.get("EXOTEL_FROM_NUMBER") or "").strip(),
            "account_sid": (e.get("EXOTEL_ACCOUNT_SID") or "").strip(),
            "subdomain": (e.get("EXOTEL_SUBDOMAIN") or "api.exotel.com").strip(),
            "app_id": (e.get("EXOTEL_APP_ID") or "").strip(),
        }, []))
    return rows


async def main() -> None:
    rows = rows_from_env()
    if not rows:
        raise SystemExit("No provider keys in the environment. Set a voice key and either Plivo or Exotel.")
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
