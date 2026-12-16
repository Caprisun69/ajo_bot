"""Start the next cycle of a completed group (Sprint 6)."""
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
from bot.handlers.common import current_user, esc, invite_link, safe_send
from bot.services import groups
from bot.utils import local_today, parse_date

START_DATE = 0
DRAFT_KEY = "cycle_group"


async def cycle_start(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        detail = groups.get_group_detail(context.bot_data["db"], group_id, user["id"])
        if not detail["is_admin"]:
            raise ServiceError("Only the group admin can do that.")
        if detail["group"]["status"] != "completed":
            raise ServiceError("You can start the next cycle only after this one has completed.")
        if detail["next_cycle_id"]:
            raise ServiceError("The next cycle has already been started.")
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return ConversationHandler.END
    context.user_data[DRAFT_KEY] = group_id
    await query.answer()
    await query.message.reply_text(
        f"Let's start the next cycle of {detail['group']['name']}. The same members, amount and rhythm "
        f"will be used.\n\nWhen should the first round be due? Send a date like 2026-12-01 or 01/12/2026. "
        "Send /cancel to stop."
    )
    return START_DATE


async def cycle_date_received(update, context):
    user, db = current_user(update, context), context.bot_data["db"]
    group_id = context.user_data.get(DRAFT_KEY)
    if group_id is None:
        await update.message.reply_text("That form has expired. Open the group and try again.")
        return ConversationHandler.END
    try:
        start_date = parse_date(update.message.text)
        if start_date < local_today():
            raise ServiceError("That date has already passed. Please send a future date.")
    except ServiceError as exc:
        await update.message.reply_text(str(exc))
        return START_DATE
    try:
        result = groups.start_new_cycle(db, user["id"], group_id, start_date)
    except ServiceError as exc:
        context.user_data.pop(DRAFT_KEY, None)
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    context.user_data.pop(DRAFT_KEY, None)
    new = result["group"]
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("➡️ Open the new group", callback_data=f"grp:{new['id']}")]])
    await update.message.reply_text(
        f"✅ <b>{esc(new['name'])}</b> is ready with {len(result['members'])} members. "
        "Open it to draw or set the payout order, then start it. You can still remove anyone who does "
        f"not want to continue.\n\nInvite link for newcomers:\n{invite_link(context, new['invite_code'])}",
        parse_mode="HTML", reply_markup=keyboard,
    )
    for member in result["members"]:
        if member["user_id"] != user["id"]:
            await safe_send(
                context, member["telegram_id"],
                f"🔁 The admin started the next cycle: <b>{esc(new['name'])}</b>. You are in it, starting "
                f"{new['start_date']}. The admin will set the payout order. If you do not want to continue, "
                "please tell the admin.",
                parse_mode="HTML",
            )
    return ConversationHandler.END


async def cycle_cancel(update, context):
    context.user_data.pop(DRAFT_KEY, None)
    await update.message.reply_text("Cancelled. Nothing was changed.")
    return ConversationHandler.END


def cycle_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(cycle_start, pattern=r"^nc:\d+$")],
        states={START_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, cycle_date_received)]},
        fallbacks=[CommandHandler("cancel", cycle_cancel)],
        conversation_timeout=900,
    )
