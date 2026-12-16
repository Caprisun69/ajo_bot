"""Helpers shared by the Telegram handlers."""
from __future__ import annotations

import logging
from html import escape

from telegram.error import BadRequest, TelegramError

from bot.services import users

log = logging.getLogger(__name__)


def esc(value) -> str:
    """Escape user-supplied text (names) before putting it into an HTML message."""
    return escape(str(value))


def current_user(update, context) -> dict:
    """Return our record for whoever sent this update, registering them if new (FR1)."""
    tg = update.effective_user
    return users.get_or_create_user(context.bot_data["db"], tg.id, tg.full_name, tg.username)


def invite_link(context, code: str) -> str:
    return f"https://t.me/{context.bot.username}?start=join_{code}"


async def safe_send(context, chat_id: int, text: str, **kwargs) -> bool:
    """Send a message to someone else. They may have blocked the bot, so never crash."""
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return True
    except TelegramError as exc:
        log.warning("Could not message %s: %s", chat_id, exc)
        return False


async def safe_edit(query, text: str, **kwargs) -> None:
    """Edit a button message. Messages that carry a receipt are edited through their caption.
    Telegram's 'message is not modified' error is ignored."""
    message = getattr(query, "message", None)
    has_media = bool(getattr(message, "photo", None) or getattr(message, "document", None))
    try:
        if has_media:
            await query.edit_message_caption(caption=text, **kwargs)
        else:
            await query.edit_message_text(text, **kwargs)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def safe_send_receipt(context, chat_id: int, receipt: dict, caption: str, **kwargs) -> bool:
    """Show a stored receipt (photo or file) to someone, with a caption and buttons."""
    try:
        if receipt["kind"] == "photo":
            await context.bot.send_photo(chat_id=chat_id, photo=receipt["file_id"], caption=caption, **kwargs)
        else:
            await context.bot.send_document(chat_id=chat_id, document=receipt["file_id"], caption=caption, **kwargs)
        return True
    except TelegramError as exc:
        log.warning("Could not send a receipt to %s: %s", chat_id, exc)
        return False
