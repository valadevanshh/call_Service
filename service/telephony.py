"""Which phone company rings people. Plivo stays the default; Exotel is chosen with TELEPHONY_PROVIDER."""
import os

from . import exotel, settings

import phone

_installed = False


def provider() -> str:
    return settings.telephony_provider()


def install() -> None:
    """Point hang-up at Exotel and put its routes on the same port Plivo already uses. Safe to call twice."""
    global _installed
    if _installed:
        return
    _installed = True
    if provider() == "exotel":
        phone.hang_up_hook = exotel.hang_up
        exotel.attach_routes(phone.app)


def config_problem() -> str | None:
    missing = settings.missing_telephony()
    if missing:
        return f"{provider()} needs {', '.join(missing)}"
    return None


async def dial(call) -> None:
    if provider() == "exotel":
        return await exotel.dial(call)
    return await phone.dial(call)


async def hang_up(call) -> None:
    if provider() == "exotel":
        return await exotel.hang_up(call)
    return await phone.hang_up_phone(call)


async def health() -> tuple[bool, dict, str, dict | None]:
    """ok, amounts in dollars for the low-balance alert, a note, and the balance stored on call_services."""
    if provider() == "exotel":
        got = await exotel.health()
        amount, currency = got.get("amount"), got.get("currency") or "INR"
        amounts = {}
        stored = None
        if amount is not None:
            stored = {"amount": round(amount, 2), "currency": currency, "source": "Exotel"}
            dollars = amount if currency == "USD" else amount * 100 / 9000
            amounts["Exotel"] = dollars
        note = got["note"] or ("" if got["ok"] else f"Exotel answered {got['status']}")
        return got["ok"], amounts, note, stored
    async with phone.plivo() as web:
        reply = await web.get("")
    credit = float(reply.json().get("cash_credits", 0)) if reply.status_code == 200 else 0.0
    ok = reply.status_code == 200 and credit > 0.5
    stored = {"amount": round(credit, 2), "currency": "USD", "source": "Plivo"} if reply.status_code == 200 else None
    note = "" if ok else f"Plivo answered {reply.status_code}, balance {credit:.2f}"
    amounts = {"Plivo": credit} if reply.status_code == 200 else {}
    return ok, amounts, note, stored


def apply_keys(kind: str, provider_name: str, secret: str, stored: dict) -> None:
    """Copy one unlocked call_services row into the environment the dialler reads."""
    if kind != "phone":
        return
    if provider_name == "plivo":
        os.environ["PLIVO_AUTH_ID"], os.environ["PLIVO_AUTH_TOKEN"] = secret.split(":", 1)
        if stored.get("from_number"):
            phone.FROM = stored["from_number"]
    elif provider_name == "exotel":
        os.environ["EXOTEL_API_KEY"], os.environ["EXOTEL_API_TOKEN"] = secret.split(":", 1)
        for key, env_name in (("account_sid", "EXOTEL_ACCOUNT_SID"), ("subdomain", "EXOTEL_SUBDOMAIN"),
                              ("from_number", "EXOTEL_FROM_NUMBER"), ("app_id", "EXOTEL_APP_ID")):
            if stored.get(key):
                os.environ[env_name] = stored[key]
