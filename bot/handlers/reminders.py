"""Reminders, overdue flags and the defaulter list (Sprint 5)."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_edit, safe_send
from bot.services import reminders
from bot.utils import format_naira

log = logging.getLogger(__name__)
CHECK_EVERY_SECONDS = 15 * 60


def _days(n: int) -> str:
    return f"{n} day" if n == 1 else f"{n} days"


def _back(group_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])


# ------------------------------------------------------------ the messages
def reminder_message(item: dict):
    """Text and buttons for one reminder chosen by the service."""
    group, n, due = esc(item["group_name"]), item["round_no"], item["due_date"]
    gid = item["group_id"]
    if item["type"] == "admin":
        names = ", ".join(esc(name) for name in item["names"])
        text = (f"⚠️ {len(item['names'])} member(s) are overdue for round {n} of <b>{group}</b> "
                f"(due {due}): {names}.")
        return text, InlineKeyboardMarkup([[InlineKeyboardButton("⚠️ Defaulters", callback_data=f"df:{gid}")]])

    amount, kind = format_naira(item["amount_kobo"]), item["kind"]
    if kind == "before":
        text = f"⏰ Reminder: your payment of {amount} for round {n} of <b>{group}</b> is due tomorrow ({due})."
    elif kind == "due":
        text = f"⏰ Today is the due date for round {n} of <b>{group}</b>: {amount}."
    elif kind == "manual":
        when = f"it was due on {due} ({_days(item['days_overdue'])} ago)" if item["days_overdue"] else f"it is due on {due}"
        text = f"🔔 The admin reminds you to pay {amount} for round {n} of <b>{group}</b>; {when}."
    else:  # overdue1, overdue3
        text = (f"⚠️ Your payment of {amount} for round {n} of <b>{group}</b> was due on {due} "
                f"({_days(item['days_overdue'])} ago). Please pay as soon as you can.")
    text += "\nTap How to pay to see where to send it, and I have paid once you have paid."
    return text, InlineKeyboardMarkup([[
        InlineKeyboardButton("💳 How to pay", callback_data=f"hp:{gid}"),
        InlineKeyboardButton("💸 I have paid", callback_data=f"pay:{gid}"),
    ]])


async def _deliver(context, items: list[dict]) -> None:
    for item in items:
        text, keyboard = reminder_message(item)
        await safe_send(context, item["telegram_id"], text, parse_mode="HTML", reply_markup=keyboard)


# ------------------------------------------------------ the scheduled job
async def send_reminders(context, db, now_utc=None) -> int:
    """Send whatever is due right now. Returns how many messages were chosen."""
    items = reminders.claim_due_reminders(db, now_utc)
    await _deliver(context, items)
    return len(items)


async def reminder_job(context) -> None:
    """Runs every few minutes (see app.py). A failure here must never stop the bot."""
    try:
        await send_reminders(context, context.application.bot_data["db"])
    except Exception:  # noqa: BLE001
        log.exception("The reminder job failed")


# ------------------------------------------------------- defaulters view
def format_defaulters(d: dict) -> str:
    lines = [f"<b>{esc(d['group']['name'])}</b>: defaulters", ""]
    current = d["round"]
    if current is not None:
        lines.append(f"Overdue now (round {current['round_no']}, due {current['due_date']}):")
        if d["overdue"]:
            lines += [f"• {esc(m['name'])}: {_days(m['days_overdue'])} overdue" for m in d["overdue"]]
        else:
            lines.append("Nobody is overdue right now. ✅")
    else:
        lines.append("All rounds are finished.")
    lines += ["", "Missed in earlier rounds:"]
    if d["missed"]:
        for m in d["missed"]:
            rounds = ", ".join(str(r) for r in m["rounds"])
            lines.append(f"• {esc(m['name'])}: round {rounds}")
    else:
        lines.append("Nobody. ✅")
    return "\n".join(lines)


async def defaulters_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        d = reminders.defaulters(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    rows = []
    if d["round"] is not None:
        rows.append([InlineKeyboardButton("🔔 Remind members who have not paid", callback_data=f"rmd:{group_id}")])
    rows.append([InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")])
    await query.answer()
    await safe_edit(query, format_defaulters(d), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def remind_callback(update, context):
    """Admin nudges everyone who has not paid. Each person is nudged at most once a day."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        result = reminders.claim_manual_reminders(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await _deliver(context, result["reminders"])
    sent = len(result["reminders"])
    if sent:
        extra = f" ({result['already_reminded']} were already reminded today.)" if result["already_reminded"] else ""
        await query.answer(f"Reminder sent to {sent} member(s).{extra}", show_alert=True)
    elif result["unpaid_count"]:
        await query.answer("Everyone who has not paid was already reminded today.", show_alert=True)
    else:
        await query.answer("Everyone else has paid or is waiting for your confirmation.", show_alert=True)
