"""Builds the Telegram application and registers every handler."""
from __future__ import annotations

import logging
import os

from telegram import BotCommand, Update
from telegram.error import TelegramError
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, filters

from bot.config import Config
from bot.db import Database
from bot.handlers import contributions as contribution_handlers
from bot.handlers import corrections as correction_handlers
from bot.handlers import cycles as cycle_handlers
from bot.handlers import groups as group_handlers
from bot.handlers import bank_accounts as bank_account_handlers
from bot.handlers import payment_details as payment_detail_handlers
from bot.handlers import payouts as payout_handlers
from bot.handlers import receipts as receipt_handlers
from bot.handlers import reminders as reminder_handlers
from bot.handlers import reports as report_handlers
from bot.handlers import rotation as rotation_handlers
from bot.handlers import start as start_handlers
from bot.handlers import statements as statement_handlers

log = logging.getLogger(__name__)


async def _post_init(application) -> None:
    await application.bot.set_my_commands([
        BotCommand("newgroup", "Create a savings group"),
        BotCommand("mygroups", "See your groups"),
        BotCommand("pay", "Tell your admin you have paid"),
        BotCommand("help", "How to use the bot"),
    ])


def debug_errors_enabled() -> bool:
    return os.getenv("DEBUG_ERRORS", "").strip().lower() in ("1", "true", "yes", "on")


def error_message(error: BaseException | None) -> str:
    """What the user is told when something fails. With DEBUG_ERRORS=1 (for the developer only) it
    also names the error, so a problem can be diagnosed from the chat."""
    text = "Sorry, something went wrong. Please try again."
    if debug_errors_enabled() and error is not None:
        text += f"\n\n[debug] {type(error).__name__}: {str(error)[:300]}"
    return text


async def _on_error(update, context) -> None:
    log.error("Unhandled error while processing an update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(error_message(context.error))
        except TelegramError:
            pass


def build_application(config: Config):
    app = ApplicationBuilder().token(config.token).post_init(_post_init).build()
    app.bot_data["db"] = Database(config.db_path)

    private = filters.ChatType.PRIVATE
        # Register payout account conversation before group creation.
    # This prevents the group-creation handler from consuming account form messages.
    app.add_handler(bank_account_handlers.account_conversation())
    app.add_handler(group_handlers.newgroup_conversation())
    app.add_handler(payment_detail_handlers.payment_details_conversation())
    app.add_handler(receipt_handlers.receipt_conversation())
    app.add_handler(correction_handlers.correction_conversation())
    app.add_handler(cycle_handlers.cycle_conversation())
    app.add_handler(payout_handlers.payout_receipt_conversation())
    app.add_handler(CommandHandler("start", start_handlers.start, filters=private))
    app.add_handler(CommandHandler("help", start_handlers.help_command, filters=private))
    app.add_handler(CommandHandler("mygroups", group_handlers.mygroups, filters=private))
    app.add_handler(CommandHandler("pay", contribution_handlers.pay_command, filters=private))
    app.add_handler(CallbackQueryHandler(group_handlers.group_detail, pattern=r"^grp:\d+$"))
    app.add_handler(CallbackQueryHandler(group_handlers.join_decision, pattern=r"^jr:\d+:[yn]$"))
    app.add_handler(CallbackQueryHandler(group_handlers.remove_member_callback, pattern=r"^rm:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.draw_order_callback, pattern=r"^ordr:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.order_manual_start, pattern=r"^ordm:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.order_pick, pattern=r"^ordp:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.order_undo, pattern=r"^ordu:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.order_cancel, pattern=r"^ordx:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.start_preview_callback, pattern=r"^strt:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.start_confirm_callback, pattern=r"^strc:\d+$"))
    app.add_handler(CallbackQueryHandler(rotation_handlers.schedule_callback, pattern=r"^sch:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.pay_callback, pattern=r"^pay:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.receipt_view_callback, pattern=r"^rc:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.review_back_callback, pattern=r"^cv:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.payment_reject_callback, pattern=r"^cr:\d+:[a-z]+$"))
    app.add_handler(CallbackQueryHandler(statement_handlers.statement_callback, pattern=r"^st:\d+$"))
    app.add_handler(CallbackQueryHandler(report_handlers.report_menu_callback, pattern=r"^rp:\d+$"))
    app.add_handler(CallbackQueryHandler(report_handlers.report_callback, pattern=r"^rpt:\d+:(chat|csv|pdf)$"))
    app.add_handler(CallbackQueryHandler(correction_handlers.correction_list_callback, pattern=r"^cx:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.payment_decision, pattern=r"^cd:\d+:[yn]$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.round_status_callback, pattern=r"^rs:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.record_list_callback, pattern=r"^recp:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.record_ask_callback, pattern=r"^rec:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(contribution_handlers.record_confirm_callback, pattern=r"^recy:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_preview_callback, pattern=r"^po:\d+$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_record_callback, pattern=r"^poc:\d+$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_response_callback, pattern=r"^pr:\d+:[yn]$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_receipt_view_callback, pattern=r"^pv:\d+$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_override_ask_callback, pattern=r"^pob:\d+$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_override_confirm_callback, pattern=r"^pobc:\d+$"))
    app.add_handler(CallbackQueryHandler(payout_handlers.payout_void_callback, pattern=r"^pov:\d+$"))
    app.add_handler(CallbackQueryHandler(payment_detail_handlers.how_to_pay_callback, pattern=r"^hp:\d+$"))
    app.add_handler(CallbackQueryHandler(reminder_handlers.defaulters_callback, pattern=r"^df:\d+$"))
    app.add_handler(CallbackQueryHandler(reminder_handlers.remind_callback, pattern=r"^rmd:\d+$"))
    app.add_error_handler(_on_error)
    if app.job_queue is None:
        log.warning("Reminders are OFF: install the job-queue extra (pip install -r requirements.txt).")
    else:
        app.job_queue.run_repeating(
            reminder_handlers.reminder_job, interval=reminder_handlers.CHECK_EVERY_SECONDS, first=30, name="reminders"
        )
    return app
