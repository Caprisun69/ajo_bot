"""The admin undoes a payment that was confirmed by mistake, giving a reason (Sprint 6)."""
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
from bot.handlers.common import current_user, esc, safe_edit, safe_send
from bot.services import contributions
from bot.utils import format_naira

REASON = 0
DRAFT_KEY = "correction_payment"


def _back(group_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])


async def correction_list_callback(update, context):
    """Which confirmed payment does the admin want to undo?"""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        listing = contributions.correctable_payments(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    if listing["blocked_by_payout"]:
        await query.answer("A payout has already been recorded for this round. Void it first.", show_alert=True)
        return
    if not listing["payments"]:
        await query.answer("There are no confirmed payments to correct in this round.", show_alert=True)
        return
    rows = [[InlineKeyboardButton(f"↩️ {p['name']}", callback_data=f"cxs:{p['contribution_id']}")]
            for p in listing["payments"]]
    rows.append([InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")])
    await query.answer()
    await safe_edit(
        query, f"Round {listing['round']['round_no']}: whose confirmed payment should be undone?\n\n"
               "Use this only to fix a mistake. You will be asked for a reason, and it is recorded.",
        reply_markup=InlineKeyboardMarkup(rows))


async def correction_start(update, context):
    query, user = update.callback_query, current_user(update, context)
    contribution_id = int(query.data.split(":")[1])
    try:
        review = contributions.get_receipt_for_review(context.bot_data["db"], user["id"], contribution_id)
        if review["contribution"]["status"] != "confirmed":
            raise ServiceError("Only a confirmed payment can be corrected.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    context.user_data[DRAFT_KEY] = contribution_id
    await query.answer()
    await query.message.reply_text(
        f"Why are you undoing {review['member_name']}'s confirmed payment for round {review['round_no']}?\n\n"
        f"Send a short reason ({contributions.REASON_MIN} to {contributions.REASON_MAX} characters). "
        "They will see it. Send /cancel to stop."
    )
    return REASON


async def correction_received(update, context):
    user, db = current_user(update, context), context.bot_data["db"]
    contribution_id = context.user_data.get(DRAFT_KEY)
    if contribution_id is None:
        await update.message.reply_text("That form has expired. Open the group and try again.")
        return ConversationHandler.END
    try:
        result = contributions.correct_contribution(db, user["id"], contribution_id, update.message.text)
    except ServiceError as exc:
        if "reason of" in str(exc):  # only the reason was wrong: ask again
            await update.message.reply_text(str(exc))
            return REASON
        context.user_data.pop(DRAFT_KEY, None)
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    context.user_data.pop(DRAFT_KEY, None)
    n, group = result["round"]["round_no"], result["group"]
    await update.message.reply_text(
        f"Done. {result['user']['name']}'s payment for round {n} is marked as not paid, and they have been told.",
        reply_markup=_back(group["id"]),
    )
    await safe_send(
        context, result["user"]["telegram_id"],
        f"✏️ The admin corrected your payment record for round {n} of <b>{esc(group['name'])}</b>: "
        f"it is now marked as not paid.\nReason: {esc(result['reason_text'])}\n\n"
        f"If you have paid, send your receipt again with /pay. Amount: {format_naira(result['contribution']['amount_kobo'])}.",
        parse_mode="HTML",
    )
    return ConversationHandler.END


async def correction_cancel(update, context):
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text("Cancelled. Nothing was changed.")
    return ConversationHandler.END


def correction_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(correction_start, pattern=r"^cxs:\d+$")],
        states={REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, correction_received)]},
        fallbacks=[CommandHandler("cancel", correction_cancel)],
        conversation_timeout=900,
    )
