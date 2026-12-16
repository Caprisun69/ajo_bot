"""/start (with invite-link joining) and /help."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_send
from bot.services import groups, users

HELP_TEXT = (
    "Welcome to the Group Savings Bot!\n\n"
    "I help savings groups (ajo, esusu, adashi) keep clear, honest records.\n\n"
    "/newgroup - create a savings group\n"
    "/mygroups - see your groups\n"
    "/pay - send your payment receipt to the group admin\n"
    "/help - show this message\n\n"
    "To join a group, open the invite link your group admin sent you."
)


async def start(update, context):
    user = current_user(update, context)
    payload = context.args[0] if context.args else ""
    if payload.startswith("join_"):
        await _request_join(update, context, user, payload[len("join_"):])
        return
    await update.message.reply_text(HELP_TEXT)


async def help_command(update, context):
    current_user(update, context)
    await update.message.reply_text(HELP_TEXT)


async def _request_join(update, context, user: dict, code: str) -> None:
    db = context.bot_data["db"]
    try:
        result = groups.request_to_join(db, user["id"], code)
    except ServiceError as exc:
        await update.message.reply_text(str(exc))
        return

    group, member = result["group"], result["member"]
    await update.message.reply_text(
        f"Your request to join {group['name']} has been sent to the group admin. "
        "I will message you when it is answered."
    )
    admin = users.get_user(db, group["admin_user_id"])
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"jr:{member['id']}:y"),
        InlineKeyboardButton("❌ Reject", callback_data=f"jr:{member['id']}:n"),
    ]])
    await safe_send(
        context, admin["telegram_id"],
        f"<b>{esc(user['name'])}</b> wants to join <b>{esc(group['name'])}</b>.",
        parse_mode="HTML", reply_markup=keyboard,
    )
