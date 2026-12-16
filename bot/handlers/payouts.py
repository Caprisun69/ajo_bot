"""Payouts: the admin records them, the collector confirms, the round moves on (Sprint 4)."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    filters,
)

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_edit, safe_send, safe_send_receipt
from bot.handlers.groups import show_group
from bot.handlers.receipts import extract_receipt
from bot.services import payouts
from bot.utils import format_naira

RECEIPT = 0  # the single step of "attach a payout receipt"
DRAFT_KEY = "payout_receipt_group"


def _back(group_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])


def advance_text(advance: dict, group_name: str) -> str:
    """What everyone is told when a round closes."""
    name = esc(group_name)
    if advance["completed"]:
        return f"🎉 <b>{name}</b> has completed all {advance['round_count']} rounds. Thank you, everyone!"
    nxt = advance["next_round"]
    return (
        f"Round {advance['closed_round_no']} of <b>{name}</b> is closed.\n\n"
        f"Round {nxt['round_no']} of {advance['round_count']} is now open: due {nxt['due_date']}, "
        f"collector {esc(nxt['collector'])}.\nUse /pay when you have paid."
    )


async def _announce_advance(context, advance: dict, group_name: str, skip_user_ids=(),
                            admin_user_id: int | None = None, admin_prefix: str = "") -> None:
    base = advance_text(advance, group_name)
    for member in advance["members"]:
        if member["user_id"] in skip_user_ids:
            continue
        text = f"{admin_prefix}\n\n{base}" if admin_prefix and member["user_id"] == admin_user_id else base
        await safe_send(context, member["telegram_id"], text, parse_mode="HTML")


# ------------------------------------------------------ admin: record
async def payout_preview_callback(update, context):
    """Step 1: show exactly what will be recorded and ask the admin to confirm."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        p = payouts.payout_preview(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    lines = [
        f"Record the payout for round {p['round']['round_no']} of {p['round_count']}?",
        "",
        f"Collector: <b>{esc(p['recipient']['name'])}</b>",
        f"Payments confirmed: {p['confirmed_count']} of {p['total']}",
        f"Amount to hand over: <b>{format_naira(p['confirmed_kobo'])}</b>",
    ]
    if p["short_kobo"] > 0:
        lines.append(f"⚠️ That is {format_naira(p['short_kobo'])} less than a full pool of "
                     f"{format_naira(p['expected_kobo'])}, because {p['total'] - p['confirmed_count']} payment(s) are missing.")
    lines += ["", "Only record this after you have really handed the money over."]
    if p["collector_is_admin"]:
        lines.append("You are the collector, so this is confirmed straight away and the round closes.")
    else:
        lines.append(f"{esc(p['recipient']['name'])} will be asked to confirm they received it. "
                     "The round closes only after they confirm.")
    if p["collector_is_admin"]:
        rows = [[InlineKeyboardButton("✅ Record payout", callback_data=f"poc:{group_id}"),
                 InlineKeyboardButton("Cancel", callback_data=f"grp:{group_id}")]]
    else:
        lines.append("You can attach a screenshot of your transfer, so they can check it before confirming.")
        rows = [[InlineKeyboardButton("📎 Attach receipt and record", callback_data=f"poa:{group_id}")],
                [InlineKeyboardButton("Record without a receipt", callback_data=f"poc:{group_id}")],
                [InlineKeyboardButton("Cancel", callback_data=f"grp:{group_id}")]]
    await query.answer()
    await safe_edit(query, "\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def _notify_collector(context, result: dict) -> None:
    """Tell the collector about the payout, with the receipt if there is one, and ask them to answer."""
    amount = format_naira(result["payout"]["amount_kobo"])
    n, group = result["round"]["round_no"], esc(result["group"]["name"])
    lines = [f"💰 The admin says they sent you {amount} for round {n} of <b>{group}</b>."]
    lines.append("The payout receipt is attached." if result["receipt"]
                 else "No receipt was attached (for example, the money was handed over in cash).")
    lines.append("Please check that the money reached you, then answer below.")
    if result["duplicate_of"]:
        lines += ["", f"⚠️ This same receipt image was already used for the round {result['duplicate_of']['round_no']} payout."]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, I received it", callback_data=f"pr:{result['payout']['id']}:y"),
        InlineKeyboardButton("❌ No", callback_data=f"pr:{result['payout']['id']}:n"),
    ]])
    text, telegram_id = "\n".join(lines), result["recipient"]["telegram_id"]
    if result["receipt"]:
        await safe_send_receipt(context, telegram_id, result["receipt"], text, parse_mode="HTML", reply_markup=keyboard)
    else:
        await safe_send(context, telegram_id, text, parse_mode="HTML", reply_markup=keyboard)


async def payout_record_callback(update, context):
    """Record the payout without a receipt, then ask the collector (or move on if the admin collects)."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        result = payouts.record_payout(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Payout recorded.")
    if result["advance"] is not None:  # the admin was the collector
        await _announce_advance(context, result["advance"], result["group"]["name"], skip_user_ids={user["id"]})
    else:
        await _notify_collector(context, result)
    await show_group(query, context, user, group_id)


# ------------------------------------------- admin: record with a receipt
async def payout_receipt_start(update, context):
    """The admin chose to attach a receipt. The next photo or file they send is that receipt."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        p = payouts.payout_preview(context.bot_data["db"], user["id"], group_id)
        if p["collector_is_admin"]:
            raise ServiceError("You are the collector this round, so no receipt is needed. Tap Record payout.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    context.user_data[DRAFT_KEY] = group_id
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data=f"pox:{group_id}")]])
    await query.answer()
    await safe_edit(
        query,
        f"📎 Send the receipt of your payout to <b>{esc(p['recipient']['name'])}</b> now: a screenshot of the "
        f"transfer, as a photo, an image file or a PDF. They will see it before they confirm.\n\n"
        "Nothing is recorded until you send it. Send /cancel to stop.",
        parse_mode="HTML", reply_markup=keyboard,
    )
    return RECEIPT


async def payout_receipt_received(update, context):
    user, db = current_user(update, context), context.bot_data["db"]
    group_id = context.user_data.get(DRAFT_KEY)
    if group_id is None:
        await update.message.reply_text("That form has expired. Open the group and tap Record payout again.")
        return ConversationHandler.END
    receipt = extract_receipt(update.message)
    if receipt is None:
        await update.message.reply_text("I need a photo, an image file or a PDF of the receipt. "
                                        "Please send it again, or /cancel.")
        return RECEIPT
    try:
        result = payouts.record_payout(db, user["id"], group_id, receipt=receipt)
    except ServiceError as exc:
        context.user_data.pop(DRAFT_KEY, None)
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text(
        f"✅ Payout recorded. {result['recipient']['name']} was sent your receipt and asked to confirm.",
        reply_markup=_back(group_id),
    )
    await _notify_collector(context, result)
    return ConversationHandler.END


async def payout_receipt_wrong_type(update, context):
    await update.message.reply_text("Please send the receipt as a photo, an image file or a PDF, or /cancel.")
    return RECEIPT


async def payout_receipt_cancel(update, context):
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text("Cancelled. No payout was recorded.")
    return ConversationHandler.END


async def payout_receipt_cancel_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    context.user_data.pop(DRAFT_KEY, None)
    try:
        await show_group(query, context, user, int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    await query.answer("Cancelled. No payout was recorded.")
    return ConversationHandler.END


def payout_receipt_conversation() -> ConversationHandler:
    private = filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(payout_receipt_start, pattern=r"^poa:\d+$")],
        states={RECEIPT: [
            CallbackQueryHandler(payout_receipt_cancel_callback, pattern=r"^pox:\d+$"),
            MessageHandler((filters.PHOTO | filters.Document.ALL) & private, payout_receipt_received),
            MessageHandler(filters.ALL & ~filters.COMMAND & private, payout_receipt_wrong_type),
        ]},
        fallbacks=[CommandHandler("cancel", payout_receipt_cancel)],
        conversation_timeout=600,
    )


async def payout_receipt_view_callback(update, context):
    """The admin or the collector opens the payout receipt again."""
    query, user = update.callback_query, current_user(update, context)
    try:
        d = payouts.get_payout_receipt(context.bot_data["db"], user["id"], int(query.data.split(":")[1]))
        if d["receipt"] is None:
            raise ServiceError("No receipt was attached to this payout.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    caption = (f"🧾 Payout receipt: {format_naira(d['payout']['amount_kobo'])} for round {d['round_no']} of "
               f"<b>{esc(d['group']['name'])}</b>, to {esc(d['recipient']['name'])}.")
    if d["duplicate_of"]:
        caption += f"\n⚠️ This same image was already used for the round {d['duplicate_of']['round_no']} payout."
    await safe_send_receipt(context, query.from_user.id, d["receipt"], caption, parse_mode="HTML")


# ------------------------------------------------------ collector: answer
async def payout_response_callback(update, context):
    """The collector taps Yes or No."""
    query, user = update.callback_query, current_user(update, context)
    _, payout_id, choice = query.data.split(":")
    received = choice == "y"
    try:
        result = payouts.respond_to_payout(context.bot_data["db"], user["id"], int(payout_id), received)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)  # a pop-up, so nobody can overwrite the message
        return
    await query.answer()
    amount = format_naira(result["payout"]["amount_kobo"])
    n, group = result["round"]["round_no"], esc(result["group"]["name"])
    name, group_id = esc(user["name"]), result["group"]["id"]
    if received:
        await safe_edit(query, f"✅ Thank you. Your receipt of {amount} for round {n} of {group} is recorded.",
                        parse_mode="HTML", reply_markup=_back(group_id))
        await _announce_advance(
            context, result["advance"], result["group"]["name"], skip_user_ids={user["id"]},
            admin_user_id=result["admin"]["id"],
            admin_prefix=f"✅ <b>{name}</b> confirmed receiving {amount} for round {n}.",
        )
        return
    await safe_edit(query, "Noted. I have told the admin that you did not receive it.", reply_markup=_back(group_id))
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Mark as received", callback_data=f"pob:{payout_id}"),
        InlineKeyboardButton("↩️ Void record", callback_data=f"pov:{payout_id}"),
    ]])
    await safe_send(
        context, result["admin"]["telegram_id"],
        f"⚠️ <b>{name}</b> says they did not receive the payout of {amount} for round {n} of <b>{group}</b>. "
        "Please check with them. You can void the record and record it again, or mark it as received "
        "if they confirm.",
        parse_mode="HTML", reply_markup=keyboard,
    )


# --------------------------------------------- admin: override or void
async def payout_override_ask_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    payout_id = int(query.data.split(":")[1])
    try:
        d = payouts.payout_details(context.bot_data["db"], user["id"], payout_id)
        if d["payout"]["status"] not in ("recorded", "disputed"):
            raise ServiceError("This payout cannot be changed any more.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, mark as received", callback_data=f"pobc:{payout_id}"),
        InlineKeyboardButton("Cancel", callback_data=f"grp:{d['group']['id']}"),
    ]])
    await query.answer()
    await safe_edit(
        query,
        f"Mark the payout of {format_naira(d['payout']['amount_kobo'])} to <b>{esc(d['recipient']['name'])}</b> "
        f"as received?\n\nOnly do this if they confirmed to you in person. It closes round "
        f"{d['round']['round_no']} and cannot be undone.",
        parse_mode="HTML", reply_markup=keyboard,
    )


async def payout_override_confirm_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    try:
        result = payouts.confirm_on_behalf(context.bot_data["db"], user["id"], int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Marked as received.")
    amount = format_naira(result["payout"]["amount_kobo"])
    await safe_send(
        context, result["recipient"]["telegram_id"],
        f"The admin marked your payout of {amount} for round {result['round']['round_no']} of "
        f"<b>{esc(result['group']['name'])}</b> as received.",
        parse_mode="HTML",
    )
    await _announce_advance(context, result["advance"], result["group"]["name"], skip_user_ids={user["id"]})
    await show_group(query, context, user, result["group"]["id"])


async def payout_void_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    try:
        result = payouts.void_payout(context.bot_data["db"], user["id"], int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Payout record voided.")
    await safe_send(
        context, result["recipient"]["telegram_id"],
        f"The admin cancelled the payout record for round {result['round']['round_no']} of "
        f"<b>{esc(result['group']['name'])}</b>. It may be recorded again.",
        parse_mode="HTML",
    )
    await show_group(query, context, user, result["group"]["id"])
