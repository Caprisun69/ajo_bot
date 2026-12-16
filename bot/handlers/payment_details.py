"""How members pay: the admin sets the details, members see them with a button."""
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
from bot.services import contributions, groups
from bot.utils import format_naira

DETAILS = 0  # the single step of the "set payment details" conversation
DRAFT_KEY = "payment_details_group"


# --------------------------------------------------- member: How to pay
async def how_to_pay_callback(update, context):
    """Shows the admin's payment details with the amount and due date, next to 'I have paid'."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        # Also checks that the person is a member, the group is running, and they have not paid yet.
        p = contributions.payment_preview(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    group, details = p["group"], p["group"].get("payment_details")
    lines = [
        f"<b>{esc(group['name'])}</b>: how to pay",
        f"Round {p['round']['round_no']} of {p['round_count']}, due {p['round']['due_date']}",
        f"Amount: <b>{format_naira(p['amount_kobo'])}</b>",
        "",
    ]
    if details:
        lines += [esc(details), "", "After you have paid, tap I have paid so the admin can confirm."]
    else:
        lines.append("The admin has not added payment details yet. Please ask them how to pay, "
                     "then tap I have paid.")
        if group["admin_user_id"] == user["id"]:
            lines.append("\nTip: use the Payment details button in the group to add them.")
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("💸 I have paid", callback_data=f"pay:{group_id}")],
        [InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")],
    ])
    await query.answer()
    await safe_edit(query, "\n".join(lines), parse_mode="HTML", reply_markup=keyboard)


# ------------------------------------------- admin: set the payment details
async def details_start(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        detail = groups.get_group_detail(context.bot_data["db"], group_id, user["id"])
        if not detail["is_admin"]:
            raise ServiceError("Only the group admin can do that.")
        if detail["group"]["status"] == "completed":
            raise ServiceError("This group has finished, so its payment details can no longer be changed.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    context.user_data[DRAFT_KEY] = group_id
    current = detail["group"].get("payment_details")
    await query.answer()
    await query.message.reply_text(
        "Send the payment details members should see, for example:\n\n"
        "GTBank, 0123456789, Ada Okafor\n\n"
        f"Keep it under {groups.PAYMENT_DETAILS_MAX} characters. Send clear to remove the details, "
        "or /cancel to stop.\n\n"
        + (f"Current details:\n{current}" if current else "No details are saved yet.")
    )
    return DETAILS


async def details_received(update, context):
    user, group_id = current_user(update, context), context.user_data.get(DRAFT_KEY)
    if group_id is None:
        await update.message.reply_text("That form has expired. Open the group and tap Payment details again.")
        return ConversationHandler.END
    try:
        group = groups.set_payment_details(context.bot_data["db"], user["id"], group_id, update.message.text)
    except ServiceError as exc:
        await update.message.reply_text(str(exc))
        return DETAILS if "characters" in str(exc) or "Please send" in str(exc) else ConversationHandler.END
    context.user_data.pop(DRAFT_KEY, None)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")]])
    message = ("Saved. Active members have been sent the updated payment details and can also view them using How to pay."
               if group["payment_details"] else "Payment details removed.")
    await update.message.reply_text(message, reply_markup=keyboard)
    if group.get("payment_details"):
        db = context.bot_data["db"]
        with db.connect() as conn:
            members = conn.execute(
                "SELECT u.telegram_id FROM members m JOIN users u ON u.id=m.user_id "
                "WHERE m.group_id=? AND m.status='active' AND m.user_id != ?",
                (group_id, user["id"]),
            ).fetchall()
        notice = (f"💳 <b>Payment details for {esc(group['name'])} were updated</b>\n\n"
                  f"{esc(group['payment_details'])}\n\n"
                  "Please use these details for future contributions and verify the account name before paying.")
        for member in members:
            await safe_send(context, member["telegram_id"], notice, parse_mode="HTML")
    return ConversationHandler.END


async def details_cancel(update, context):
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text("Cancelled. Nothing was changed.")
    return ConversationHandler.END


def payment_details_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(details_start, pattern=r"^pd:\d+$")],
        states={DETAILS: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
                                         details_received)]},
        fallbacks=[CommandHandler("cancel", details_cancel)],
        conversation_timeout=900,
    )
