"""Where we run, who may be rung, and how to connect to PostgreSQL."""
import os
import re
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(os.environ.get("ENV_FILE") or ROOT / ".env", override=False)

APP_ENV = (os.environ.get("APP_ENV") or "dev").strip().lower()
if APP_ENV not in ("dev", "prod"):
    raise SystemExit(f"APP_ENV must be dev or prod, got {APP_ENV!r}")

TELEPHONY_PROVIDERS = ("plivo", "exotel")
EXOTEL_NEEDED = ("EXOTEL_ACCOUNT_SID", "EXOTEL_API_KEY", "EXOTEL_API_TOKEN", "EXOTEL_FROM_NUMBER")
PLIVO_NEEDED = ("PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_FROM_NUMBER")


def numbers(name: str) -> set[str]:
    return {"+" + re.sub(r"\D", "", n) for n in os.environ.get(name, "").split(",") if n.strip()}


ONLY_THESE = numbers("ONLY_CALL_THESE_NUMBERS")
ANY_TIME = numbers("ANY_TIME_NUMBERS") & ONLY_THESE
REAL_CAMPAIGNS = {c.strip().lower() for c in os.environ.get("ALSO_CALL_CAMPAIGNS", "").split(",") if c.strip()}
if APP_ENV == "prod" and (ONLY_THESE or REAL_CAMPAIGNS):
    raise SystemExit("ONLY_CALL_THESE_NUMBERS and ALSO_CALL_CAMPAIGNS must be empty in prod")


def may_ring(phone: str, campaign_id: object = "") -> bool:
    return APP_ENV == "prod" or phone in ONLY_THESE or str(campaign_id) in REAL_CAMPAIGNS


def is_test(campaign_id: object) -> bool:
    return APP_ENV == "dev" and str(campaign_id) not in REAL_CAMPAIGNS


def generate_voice_samples() -> bool:
    """Automatic preview samples spend Gemini/OpenAI quota. Off unless GENERATE_VOICE_SAMPLES is true or 1."""
    return (os.environ.get("GENERATE_VOICE_SAMPLES") or "").strip().lower() in ("1", "true")


def telephony_provider() -> str:
    """plivo unless TELEPHONY_PROVIDER says otherwise. Empty means Plivo, so old env files keep working."""
    name = (os.environ.get("TELEPHONY_PROVIDER") or "plivo").strip().lower()
    if name not in TELEPHONY_PROVIDERS:
        raise SystemExit(f"TELEPHONY_PROVIDER must be plivo or exotel, got {name!r}")
    return name


def missing_telephony(provider: str | None = None) -> list[str]:
    """Env names the selected phone company still needs. The other company's keys may stay empty."""
    needed = EXOTEL_NEEDED if (provider or telephony_provider()) == "exotel" else PLIVO_NEEDED
    return [name for name in needed if not (os.environ.get(name) or "").strip()]


def exotel_host() -> str:
    raw = (os.environ.get("EXOTEL_SUBDOMAIN") or "api.exotel.com").strip()
    return raw.removeprefix("https://").removeprefix("http://").strip("/")


def database() -> dict:
    host = os.environ["PGHOST"]
    port = int(os.environ.get("PGPORT") or 5432)
    ssl_mode = (os.environ.get("PGSSLMODE") or "prefer").strip().lower()
    ssl_opt: object = False if ssl_mode in ("disable", "off", "false", "0") else ssl_mode
    return {
        "host": host,
        "port": port,
        "user": os.environ["PGUSER"],
        "password": os.environ["PGPASSWORD"],
        "database": os.environ["PGDATABASE"],
        "ssl": ssl_opt,
    }
