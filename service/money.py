"""What OpenAI and Google still have, by our own count: neither tells us its balance. We take what was there and subtract what we use.

    python3 -m service.money openai 600      after a top-up: what the company's own page shows now, in rupees. deploy/balance.sh does it for dev and prod

It is an estimate: dev and prod each count only their own use, and a crash loses the last minutes. A company without a figure is not watched.
"""
import asyncio
import sys

NAMES = {"openai": "OpenAI", "google": "Google"}
spent: dict[str, float] = {}      # dollars by company, not yet taken off in the database


def used(provider: str, dollars: float) -> None:
    spent[provider] = spent.get(provider, 0.0) + dollars


async def left(pool, store) -> dict[str, float]:
    """Takes off what was used since the last time. Dollars by company, only those with a figure."""
    out = {}
    for provider in NAMES:
        dollars = spent.pop(provider, 0.0)
        try:
            amount = await store.spend(pool, provider, dollars)
        except BaseException:
            used(provider, dollars)     # the next time then
            raise
        if amount is not None:
            out[provider] = amount
    return out


async def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in NAMES:
        raise SystemExit(f"python3 -m service.money {'|'.join(NAMES)} RUPEES")
    from . import settings, store
    pool = await store.connect()
    rupees = float(sys.argv[2].replace(",", ""))
    if not await store.set_balance(pool, sys.argv[1], rupees * 100 / store.PAISE_PER_DOLLAR):
        raise SystemExit(f"{settings.APP_ENV} has no key of {NAMES[sys.argv[1]]}")
    print(f"{settings.APP_ENV}: {NAMES[sys.argv[1]]} has Rs {rupees:,.0f} from now on")
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
