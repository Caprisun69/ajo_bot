"""A member's own statement: balances and history (Sprint 6)."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_edit
from bot.services import statements
from bot.utils import format_naira

SOURCE_NOTES = {"receipt": " (receipt checked)", "admin": " (recorded by the admin)", "manual": ""}


def _days(n: int) -> str:
    return f"{n} day" if n == 1 else f"{n} days"


def _row_text(r: dict) -> str:
    state = r["state"]
    if state == "confirmed":
        text = f"✅ paid{SOURCE_NOTES.get(r['source'], '')}"
    elif state == "reported":
        text = "⏳ waiting for the admin"
    elif state == "rejected":
        text = "❌ not confirmed" + (f": {esc(r['note'])}" if r.get("note") else "")
        if r["overdue"]:
            text += f" (overdue by {_days(r['days_overdue'])})"
    elif state == "missed":
        text = "⚠️ missed"
    elif state == "unpaid":
        text = f"⚠️ overdue by {_days(r['days_overdue'])}" if r["overdue"] else "⬜ not paid yet"
    else:
        text = "upcoming"
    if r["received_kobo"]:
        text += f" · you collected {format_naira(r['received_kobo'])}"
    elif r["is_collector"]:
        text += " · you collect"
    return f"Round {r['round_no']} · {r['due_date']}: {text}"


def format_statement(st: dict) -> str:
    g = st["group"]
    lines = [f"<b>{esc(g['name'])}</b>: your statement", "",
             f"Paid so far: {format_naira(st['paid_kobo'])} of {format_naira(st['due_so_far_kobo'])} due"]
    if st["owed_now_kobo"]:
        lines.append(f"Owed now: <b>{format_naira(st['owed_now_kobo'])}</b>")
    if st["future_kobo"]:
        lines.append(f"Still to come in later rounds: {format_naira(st['future_kobo'])}")
    if st["received_kobo"]:
        lines.append(f"Collected so far: {format_naira(st['received_kobo'])}")
    collecting = st["collecting"]
    if collecting and not collecting["received_kobo"]:
        lines.append(f"You collect in round {collecting['round_no']} (due {collecting['due_date']}).")
    lines.append("")
    lines += [_row_text(r) for r in st["rows"]]
    return "\n".join(lines)


async def statement_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        st = statements.member_statement(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    back = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])
    await safe_edit(query, format_statement(st), parse_mode="HTML", reply_markup=back)
