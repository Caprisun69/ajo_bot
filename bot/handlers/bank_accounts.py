"""Collect members' payout bank details and privately notify the group administrator."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler, filters

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_send
from bot.utils import now_iso

BANK, ACCOUNT_NAME, ACCOUNT_NUMBER = range(3)
KEY = "payout_account_group_id"


async def start_account_form(update, context):
    query = update.callback_query
    user = current_user(update, context)
    group_id = int(query.data.split(":")[1])
    with context.bot_data["db"].connect() as conn:
        row = conn.execute(
            """SELECT g.id, g.name, g.admin_user_id, g.status, u.telegram_id AS admin_telegram_id
               FROM savings_groups g JOIN users u ON u.id=g.admin_user_id
               JOIN members m ON m.group_id=g.id AND m.user_id=? AND m.status='active'
               WHERE g.id=?""", (user["id"], group_id)
        ).fetchone()
    if row is None or row["status"] == "completed":
        await query.answer("Only active members can submit payout details for an unfinished group.", show_alert=True)
        return ConversationHandler.END
    context.user_data[KEY] = {"group_id": group_id, "group_name": row["name"],
                              "admin_user_id": row["admin_user_id"],
                              "admin_telegram_id": row["admin_telegram_id"]}
    await query.answer()
    await query.message.reply_text("Enter the bank name for your payout account. Send /cancel to stop.")
    return BANK


async def got_bank(update, context):
    value = update.message.text.strip()
    if not 2 <= len(value) <= 80:
        await update.message.reply_text("Please enter a valid bank name (2–80 characters).")
        return BANK
    context.user_data["payout_bank"] = value
    await update.message.reply_text("Enter the account holder's name as registered with the bank.")
    return ACCOUNT_NAME


async def got_account_name(update, context):
    value = update.message.text.strip()
    if not 2 <= len(value) <= 100:
        await update.message.reply_text("Please enter a valid account name (2–100 characters).")
        return ACCOUNT_NAME
    context.user_data["payout_account_name"] = value
    await update.message.reply_text("Enter the account number (digits only, usually 10 digits in Nigeria).")
    return ACCOUNT_NUMBER


async def got_account_number(update, context):
    number = "".join(ch for ch in update.message.text.strip() if ch.isdigit())
    if not 8 <= len(number) <= 20:
        await update.message.reply_text("Please enter a valid account number containing 8–20 digits.")
        return ACCOUNT_NUMBER
    user = current_user(update, context)
    draft = context.user_data.get(KEY)
    if not draft:
        await update.message.reply_text("This form expired. Open the group and tap My payout account again.")
        return ConversationHandler.END
    bank, name = context.user_data["payout_bank"], context.user_data["payout_account_name"]
    db = context.bot_data["db"]
    # Re-check membership at save time so a stale form cannot save details after removal.
    with db.transaction() as conn:
        member = conn.execute(
            "SELECT 1 FROM members WHERE group_id=? AND user_id=? AND status='active'",
            (draft["group_id"], user["id"]),
        ).fetchone()
        if not member:
            await update.message.reply_text("You are no longer an active member of this group.")
            context.user_data.pop(KEY, None)
            return ConversationHandler.END
        conn.execute(
            """INSERT INTO member_payout_accounts
               (group_id,user_id,bank_name,account_name,account_number,updated_at)
               VALUES (?,?,?,?,?,?) ON CONFLICT(group_id,user_id) DO UPDATE SET
               bank_name=excluded.bank_name, account_name=excluded.account_name,
               account_number=excluded.account_number, updated_at=excluded.updated_at""",
            (draft["group_id"], user["id"], bank, name, number, now_iso()),
        )
    admin_text = (
        f"🏦 <b>Payout account details submitted</b>\n\n"
        f"Group: {esc(draft['group_name'])}\nMember: {esc(user['name'])}\n"
        f"Bank: {esc(bank)}\nAccount name: {esc(name)}\nAccount number: <code>{esc(number)}</code>\n\n"
        "The member can update these details by submitting the form again. Please handle this information privately."
    )
    sent = await safe_send(context, draft["admin_telegram_id"], admin_text, parse_mode="HTML")
    context.user_data.pop(KEY, None)
    context.user_data.pop("payout_bank", None)
    context.user_data.pop("payout_account_name", None)
    await update.message.reply_text(
        "✅ Your payout account details have been saved." +
        (" The group admin has been notified privately." if sent else
         " The details are saved, but the admin could not be messaged. Ask them to open the bot and try again.")
    )
    return ConversationHandler.END


async def cancel(update, context):
    for key in (KEY, "payout_bank", "payout_account_name"):
        context.user_data.pop(key, None)
    await update.message.reply_text("Cancelled. No changes were made.")
    return ConversationHandler.END


def account_conversation():
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(start_account_form, pattern=r"^ba:\d+$")],
        states={
            BANK: [MessageHandler(private_text, got_bank)],
            ACCOUNT_NAME: [MessageHandler(private_text, got_account_name)],
            ACCOUNT_NUMBER: [MessageHandler(private_text, got_account_number)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        conversation_timeout=600,
    )
