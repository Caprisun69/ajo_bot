"""The member uploads a receipt screenshot; the admin reviews it (Sprint 6)."""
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
from bot.handlers.common import current_user, esc, safe_edit, safe_send_receipt
from bot.services import contributions
from bot.utils import format_naira

RECEIPT = 0
DRAFT_KEY = "receipt_group"


def review_caption(review: dict) -> str:
    """What the admin reads under the receipt."""
    c = review["contribution"]
    lines = [f"🧾 <b>{esc(review['member_name'])}</b> says they paid {format_naira(c['amount_kobo'])} "
             f"for round {review['round_no']} of <b>{esc(review['group']['name'])}</b>."]
    if c["status"] == "reported":
        lines += ["", "Check the amount, date and account on the receipt against your own bank alert, "
                      "then confirm or reject it."]
    else:
        lines += ["", f"Status: {c['status']}" + (f" ({esc(c['note'])})" if c.get("note") else "")]
    if review["receipt"] is None:
        lines.append("There is no receipt on this payment.")
    duplicate = review["duplicate_of"]
    if duplicate:
        lines += ["", f"⚠️ This same image was already sent for round {duplicate['round_no']} by "
                      f"{esc(duplicate['name'])} ({duplicate['status']})."]
    return "\n".join(lines)


def review_keyboard(review: dict) -> InlineKeyboardMarkup:
    cid, gid = review["contribution"]["id"], review["group"]["id"]
    if review["contribution"]["status"] == "reported":
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm", callback_data=f"cd:{cid}:y"),
            InlineKeyboardButton("❌ Reject", callback_data=f"cd:{cid}:n"),
        ]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{gid}")]])


def extract_receipt(message) -> dict | None:
    """The photo, image file or PDF the member sent, in the form the service expects."""
    photos = getattr(message, "photo", None)
    if photos:
        biggest = photos[-1]
        return {"file_id": biggest.file_id, "unique_id": biggest.file_unique_id, "kind": "photo"}
    document = getattr(message, "document", None)
    if document is not None:
        mime = (getattr(document, "mime_type", None) or "").lower()
        if mime.startswith("image/") or mime == "application/pdf":
            return {"file_id": document.file_id, "unique_id": document.file_unique_id, "kind": "document"}
    return None


def _back(group_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])


async def receipt_start(update, context):
    """The member taps 'Send receipt'. The admin's own payment needs no receipt."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    db = context.bot_data["db"]
    try:
        preview = contributions.payment_preview(db, user["id"], group_id)
        if preview["group"]["admin_user_id"] == user["id"]:
            result = contributions.report_contribution(db, user["id"], group_id)
            await query.answer()
            await safe_edit(
                query, f"✅ Recorded and confirmed: {format_naira(result['contribution']['amount_kobo'])} "
                       f"for round {result['round']['round_no']} of {esc(result['group']['name'])}.",
                parse_mode="HTML", reply_markup=_back(group_id))
            return ConversationHandler.END
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    context.user_data[DRAFT_KEY] = group_id
    await query.answer()
    await query.message.reply_text(
        f"📸 Send a screenshot of your payment receipt now for round {preview['round']['round_no']} "
        f"({format_naira(preview['amount_kobo'])}).\n\nSend it as a photo, or as an image or PDF file. "
        "Send /cancel to stop."
    )
    return RECEIPT


async def receipt_received(update, context):
    user, db = current_user(update, context), context.bot_data["db"]
    group_id = context.user_data.get(DRAFT_KEY)
    if group_id is None:
        await update.message.reply_text("That form has expired. Open the group and tap I have paid again.")
        return ConversationHandler.END
    receipt = extract_receipt(update.message)
    if receipt is None:
        await update.message.reply_text(
            "I need a photo, an image file or a PDF of the receipt. Please send it again, or /cancel."
        )
        return RECEIPT
    try:
        result = contributions.report_contribution(db, user["id"], group_id, receipt=receipt)
    except ServiceError as exc:
        context.user_data.pop(DRAFT_KEY, None)
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text(
        "✅ Receipt received. I sent it to the admin to check. I will message you when they answer.",
        reply_markup=_back(group_id),
    )
    review = contributions.get_receipt_for_review(db, result["admin"]["id"], result["contribution"]["id"])
    await safe_send_receipt(
        context, result["admin"]["telegram_id"], receipt, review_caption(review),
        parse_mode="HTML", reply_markup=review_keyboard(review),
    )
    return ConversationHandler.END


async def receipt_wrong_type(update, context):
    await update.message.reply_text(
        "Please send the receipt as a photo, an image file or a PDF. Send /cancel to stop."
    )
    return RECEIPT


async def receipt_cancel(update, context):
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text("Cancelled. Nothing was sent to the admin.")
    return ConversationHandler.END


def receipt_conversation() -> ConversationHandler:
    private = filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(receipt_start, pattern=r"^payc:\d+$")],
        states={RECEIPT: [
            MessageHandler((filters.PHOTO | filters.Document.ALL) & private, receipt_received),
            MessageHandler(filters.ALL & ~filters.COMMAND & private, receipt_wrong_type),
        ]},
        fallbacks=[CommandHandler("cancel", receipt_cancel)],
        conversation_timeout=1800,
    )
