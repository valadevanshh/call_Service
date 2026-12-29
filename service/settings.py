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
