"""Small helpers: money (stored as whole kobo), dates, timestamps."""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from bot.errors import ServiceError

MAX_NAIRA = 100_000_000  # sanity limit: 100 million naira


def now_iso() -> str:
    """Current UTC time as an ISO string (used for every record's timestamp)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def tz_offset_hours() -> float:
    """Hours ahead of UTC where the groups live. Nigeria is UTC+1 all year (no daylight saving).
    Change it with TZ_OFFSET_HOURS in .env if you run the bot for another country."""
    return float(os.getenv("TZ_OFFSET_HOURS", "1"))


def local_now(now_utc: datetime | None = None) -> datetime:
    """The current local date and time (as a plain datetime). `now_utc` is only replaced in tests."""
    now_utc = now_utc or datetime.now(timezone.utc)
    return (now_utc + timedelta(hours=tz_offset_hours())).replace(tzinfo=None)


def local_today(now_utc: datetime | None = None) -> date:
    return local_now(now_utc).date()


def parse_naira(text: str) -> int:
    """Turn user input like '5000', '5,000', '₦5000' or 'N2500.50' into kobo.

    Money is stored as an integer number of kobo so we never use floats.
    """
    cleaned = (text or "").strip().replace(",", "").replace(" ", "")
    cleaned = re.sub(r"^(?:₦|ngn|n)", "", cleaned, flags=re.IGNORECASE)
    error = ServiceError("Please send a valid amount in naira, for example 5000.")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        raise error from None
    if not amount.is_finite() or amount <= 0 or amount > MAX_NAIRA:
        raise error
    if amount != amount.quantize(Decimal("0.01")):
        raise ServiceError("Please use at most two decimal places, for example 2500.50.")
    return int(amount * 100)


def format_naira(kobo: int) -> str:
    naira, rest = divmod(kobo, 100)
    return f"₦{naira:,}" + (f".{rest:02d}" if rest else "")


def parse_date(text: str) -> date:
    """Accept 2026-11-01, 01/11/2026 or 01-11-2026."""
    value = (text or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ServiceError("Please send the date like 2026-11-01 or 01/11/2026.")
