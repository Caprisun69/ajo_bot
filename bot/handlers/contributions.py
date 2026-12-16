"""Payments: /pay, admin confirmation, recording for a member, round status (Sprint 3)."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_edit, safe_send, safe_send_receipt
from bot.handlers.groups import show_group
from bot.handlers.receipts import review_caption, review_keyboard
from bot.services import contributions, groups
from bot.utils import format_naira

MARKS = {"confirmed": "✅", "reported": "⏳", "rejected": "❌", "unpaid": "⬜"}
NOTES = {"reported": " (waiting for the admin)", "rejected": " (not confirmed)"}


def _back(group_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])


# ------------------------------------------------------------ member: pay
def _payment_prompt(db, user_id: int, group_id: int):
    """Text and buttons asking the member to confirm they have paid. Raises ServiceError if they cannot."""
    p = contributions.payment_preview(db, user_id, group_id)
    text = (
        f"<b>{esc(p['group']['name'])}</b>\n"
        f"Round {p['round']['round_no']} of {p['round_count']} is due {p['round']['due_date']}.\n"
        f"Amount: {format_naira(p['amount_kobo'])}\n\n"
        "Pay first, then send a screenshot of your payment receipt. The admin will check it against "
        "their account and confirm."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📸 Send receipt", callback_data=f"payc:{group_id}"),
        InlineKeyboardButton("Cancel", callback_data=f"grp:{group_id}"),
    ]])
    return text, keyboard


def _why_no_running_group(groups_of_user: list[dict]) -> str:
    """Say what is actually going on instead of a vague 'no running groups'."""
    active = [g for g in groups_of_user if g["my_status"] == "active"]
    forming = [g["name"] for g in active if g["status"] == "forming"]
    waiting = [g["name"] for g in groups_of_user if g["my_status"] == "pending"]
    if forming:
        return (f"Your group {', '.join(forming)} has not started yet. The admin must start it first "
                "(Start group). After that you can use /pay. Check /mygroups to see its status.")
    if waiting:
        return f"Your request to join {', '.join(waiting)} is still waiting for the admin's approval."
    if active:
        return "Your groups have finished all their rounds, so there is nothing left to pay."
    return ("You are not in any group yet. Create one with /newgroup, or open the invite link "
            "from your group admin.")


async def pay_command(update, context):
    user, db = current_user(update, context), context.bot_data["db"]
    mine = groups.list_user_groups(db, user["id"])
    running = [g for g in mine if g["my_status"] == "active" and g["status"] == "active"]
    if not running:
        await update.message.reply_text(_why_no_running_group(mine))
        return
    if len(running) == 1:
        try:
            text, keyboard = _payment_prompt(db, user["id"], running[0]["id"])
        except ServiceError as exc:
            await update.message.reply_text(str(exc))
            return
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
        return
    buttons = [[InlineKeyboardButton(g["name"], callback_data=f"pay:{g['id']}")] for g in running]
    await update.message.reply_text("Which group did you pay?", reply_markup=InlineKeyboardMarkup(buttons))


async def pay_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    try:
        text, keyboard = _payment_prompt(context.bot_data["db"], user["id"], int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    await safe_edit(query, text, parse_mode="HTML", reply_markup=keyboard)


# --------------------------------------------------------- admin: decide
REASON_LABELS = {"amt": "Wrong amount", "img": "Unclear image", "nop": "Not in my account", "dup": "Receipt already used"}


async def payment_decision(update, context):
    """Admin taps Confirm or Reject under a receipt. Rejecting asks for a reason first."""
    query, user = update.callback_query, current_user(update, context)
    _, cid, choice = query.data.split(":")
    confirm = choice == "y"
    db = context.bot_data["db"]
    if not confirm:
        try:
            review = contributions.get_receipt_for_review(db, user["id"], int(cid))
            if review["contribution"]["status"] != "reported":
                raise ServiceError("That payment has already been handled.")
        except ServiceError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        rows = [[InlineKeyboardButton(label, callback_data=f"cr:{cid}:{code}")] for code, label in REASON_LABELS.items()]
        rows.append([InlineKeyboardButton("↩️ Back", callback_data=f"cv:{cid}")])
        await query.answer()
        await safe_edit(query, "Why are you rejecting this payment? The member will see your reason.",
                        reply_markup=InlineKeyboardMarkup(rows))
        return
    try:
        result = contributions.decide_contribution(db, user["id"], int(cid), True)
    except ServiceError as exc:
        # A pop-up, so a stranger can never overwrite the admin's message.
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    n = result["round"]["round_no"]
    name, group = esc(result["user"]["name"]), esc(result["group"]["name"])
    await safe_edit(query, f"You confirmed {name}'s payment for round {n} of {group}.",
                    parse_mode="HTML", reply_markup=_back(result["group"]["id"]))
    amount = format_naira(result["contribution"]["amount_kobo"])
    await safe_send(context, result["user"]["telegram_id"],
                    f"✅ Your payment of {amount} for round {n} of <b>{group}</b> was confirmed.", parse_mode="HTML")


async def payment_reject_callback(update, context):
    """Admin picked a reason for rejecting a receipt."""
    query, user = update.callback_query, current_user(update, context)
    _, cid, code = query.data.split(":")
    if code not in contributions.REJECT_REASONS:
        await query.answer("Please choose one of the reasons.", show_alert=True)
        return
    try:
        result = contributions.decide_contribution(context.bot_data["db"], user["id"], int(cid), False, reason=code)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    n = result["round"]["round_no"]
    name, group = esc(result["user"]["name"]), esc(result["group"]["name"])
    await safe_edit(query, f"You rejected {name}'s payment for round {n} of {group}.\nReason: {esc(result['reason_text'])}",
                    parse_mode="HTML", reply_markup=_back(result["group"]["id"]))
    await safe_send(
        context, result["user"]["telegram_id"],
        f"❌ The admin could not confirm your payment for round {n} of <b>{group}</b>.\n"
        f"Reason: {esc(result['reason_text'])}\n\nIf you have paid, send a clear receipt again with /pay.",
        parse_mode="HTML",
    )


async def receipt_view_callback(update, context):
    """Admin opens a waiting payment: the receipt arrives with Confirm and Reject buttons."""
    query, user = update.callback_query, current_user(update, context)
    try:
        review = contributions.get_receipt_for_review(context.bot_data["db"], user["id"], int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    caption, keyboard = review_caption(review), review_keyboard(review)
    if review["receipt"] is not None:
        await safe_send_receipt(context, query.from_user.id, review["receipt"], caption,
                                parse_mode="HTML", reply_markup=keyboard)
    else:
        await safe_send(context, query.from_user.id, caption, parse_mode="HTML", reply_markup=keyboard)


async def review_back_callback(update, context):
    """From the reasons menu back to the receipt's own Confirm and Reject buttons."""
    query, user = update.callback_query, current_user(update, context)
    try:
        review = contributions.get_receipt_for_review(context.bot_data["db"], user["id"], int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    await safe_edit(query, review_caption(review), parse_mode="HTML", reply_markup=review_keyboard(review))


# ------------------------------------------------------- round status
def format_round_status(view: dict) -> str:
    g, r = view["group"], view["round"]
    lines = [
        f"<b>{esc(g['name'])}</b>",
        f"Round {r['round_no']} of {view['round_count']}, due {r['due_date']}",
        f"Collector: {esc(view['collector'])}",
        f"Confirmed: {view['confirmed_count']} of {view['total']} "
        f"({format_naira(view['confirmed_kobo'])} of {format_naira(view['expected_kobo'])})",
        "",
    ]
    for row in view["rows"]:
        mark, note = MARKS[row["state"]], NOTES.get(row["state"], "")
        if row["state"] == "confirmed":
            note = {"receipt": " 🧾", "admin": " (recorded by the admin)"}.get(row.get("source"), "")
        if row.get("overdue"):
            mark = "⚠️"
            note = " (not confirmed, overdue)" if row["state"] == "rejected" else " (overdue)"
        lines.append(f"{mark} {esc(row['name'])}{note}")
    return "\n".join(lines)


async def round_status_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        view = contributions.round_status(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    await safe_edit(query, format_round_status(view), parse_mode="HTML", reply_markup=_back(group_id))


# --------------------------------------------- admin: record for a member
async def record_list_callback(update, context):
    """Admin picks a member to record a payment for (for example cash handed over)."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        unpaid = contributions.unpaid_members(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    if not unpaid:
        await query.answer("Everyone's payment is already confirmed.", show_alert=True)
        return
    rows = [[InlineKeyboardButton(f"{MARKS[u['state']]} {u['name']}", callback_data=f"rec:{group_id}:{u['member_id']}")]
            for u in unpaid]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"grp:{group_id}")])
    await query.answer()
    await safe_edit(
        query, "Record a payment for whom?\n\nUse this when a member paid you directly, for example in cash.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def record_ask_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    _, gid, mid = query.data.split(":")
    group_id, member_id = int(gid), int(mid)
    db = context.bot_data["db"]
    try:
        view = contributions.round_status(db, user["id"], group_id)
        if user["id"] != view["group"]["admin_user_id"]:
            raise ServiceError("Only the group admin can do that.")
        row = next((r for r in view["rows"] if r["member_id"] == member_id and r["state"] != "confirmed"), None)
        if row is None:
            raise ServiceError("That payment is already confirmed, or that person is not in the group.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    amount = format_naira(view["group"]["contribution_kobo"])
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, record it", callback_data=f"recy:{group_id}:{member_id}"),
        InlineKeyboardButton("Cancel", callback_data=f"recp:{group_id}"),
    ]])
    await query.answer()
    await safe_edit(
        query,
        f"Record {amount} from <b>{esc(row['name'])}</b> for round {view['round']['round_no']} "
        "as paid and confirmed?",
        parse_mode="HTML", reply_markup=keyboard,
    )


async def record_confirm_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    _, gid, mid = query.data.split(":")
    group_id = int(gid)
    try:
        result = contributions.record_for_member(context.bot_data["db"], user["id"], group_id, int(mid))
        await show_group(query, context, user, group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Recorded.")
    amount = format_naira(result["contribution"]["amount_kobo"])
    await safe_send(
        context, result["user"]["telegram_id"],
        f"✅ The admin recorded your payment of {amount} for round {result['round']['round_no']} "
        f"of <b>{esc(result['group']['name'])}</b>.",
        parse_mode="HTML",
    )
