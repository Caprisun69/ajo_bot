"""Group handlers: /newgroup conversation, /mygroups, group details, join decisions."""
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
from bot.handlers.common import current_user, esc, invite_link, safe_edit, safe_send
from bot.services import contributions, groups, payouts
from bot.utils import format_naira, local_today, parse_date, parse_naira

NAME, AMOUNT, FREQ, SIZE, START, PAYMENT, CONFIRM = range(7)
STATUS_LABELS = {"forming": "Forming (open for members)", "active": "Running", "completed": "Completed"}


# ------------------------------------------------------------ formatting
ORDER_LABELS = {"random": "random draw", "manual": "set by the admin"}


def format_group_detail(detail: dict, link: str | None = None) -> str:
    g = detail["group"]
    lines = [
        f"<b>{esc(g['name'])}</b>",
        f"Contribution: {format_naira(g['contribution_kobo'])} {g['frequency']}",
        f"Starts: {g['start_date']}",
        f"Status: {STATUS_LABELS[g['status']]}",
        f"Members: {len(detail['members'])} of {g['max_members']}",
    ]
    current = detail["current_round"]
    if current:
        lines.append(
            f"Current round: {current['round_no']} of {detail['round_count']}, "
            f"due {current['due_date']} (collector: {esc(current['name'])})"
        )
    pay = detail.get("pay_status")
    if pay:
        lines.append(f"Payments this round: {pay['confirmed_count']} of {pay['total']} confirmed")
        overdue = sum(1 for r in pay["rows"] if r.get("overdue"))
        if detail["is_admin"] and overdue:
            lines.append(f"⚠️ Overdue: {overdue}")
    payout = detail.get("payout")
    if payout and payout["status"] == "recorded":
        lines.append(f"Payout: {format_naira(payout['amount_kobo'])} handed to {esc(payout['recipient_name'])}, "
                     "waiting for them to confirm")
    elif payout and payout["status"] == "disputed":
        lines.append(f"⚠️ Payout: {esc(payout['recipient_name'])} says they did not receive "
                     f"{format_naira(payout['amount_kobo'])}")
    lines.append("")
    if detail["order_set"]:
        lines.append(f"Payout order ({ORDER_LABELS[g['order_method']]}):")
    for number, m in enumerate(detail["members"], start=1):
        tag = " (admin)" if m["user_id"] == g["admin_user_id"] else ""
        lines.append(f"{number}. {esc(m['name'])}{tag}")
    if detail["is_admin"] and g["status"] == "forming":
        if len(detail["members"]) < groups.MIN_MEMBERS:
            lines += ["", "Next step: share the invite link and approve your members."]
        elif not detail["order_set"]:
            lines += ["", "Next step: draw or set the payout order."]
        else:
            lines += ["", "Next step: start the group once everyone has joined."]
        if link:
            lines += ["", f"Invite link:\n{link}"]
    if detail["is_admin"] and detail["pending"]:
        lines += ["", f"Waiting for your approval: {len(detail['pending'])}"]
    if detail["is_admin"] and detail.get("pending_payments"):
        lines += ["", f"Payments waiting for your confirmation: {len(detail['pending_payments'])}"]
    return "\n".join(lines)


def _group_keyboard(detail: dict):
    """Buttons under the group details. Members get the info and pay buttons; admins get the controls."""
    g, rows = detail["group"], []
    forming, active = g["status"] == "forming", g["status"] == "active"
    pay = detail.get("pay_status")
    mine = next((r for r in pay["rows"] if r["user_id"] == detail["viewer_user_id"]), None) if pay else None

    payout = detail.get("payout")
    if active and payout and payout["status"] == "recorded" and payout["recipient_user_id"] == detail["viewer_user_id"]:
        rows.append([
            InlineKeyboardButton("✅ I received it", callback_data=f"pr:{payout['payout_id']}:y"),
            InlineKeyboardButton("❌ I did not", callback_data=f"pr:{payout['payout_id']}:n"),
        ])
    if (active and payout and payout["status"] in ("recorded", "disputed") and payout.get("has_receipt")
            and (detail["is_admin"] or payout["recipient_user_id"] == detail["viewer_user_id"])):
        rows.append([InlineKeyboardButton("🧾 Payout receipt", callback_data=f"pv:{payout['payout_id']}")])
    if active and mine and mine["state"] in ("unpaid", "rejected"):
        rows.append([
            InlineKeyboardButton("💳 How to pay", callback_data=f"hp:{g['id']}"),
            InlineKeyboardButton("💸 I have paid", callback_data=f"pay:{g['id']}"),
        ])
    info = []
    if detail["order_set"] or not forming:
        info.append(InlineKeyboardButton("📋 Payout order" if forming else "📅 Schedule", callback_data=f"sch:{g['id']}"))
    if active:
        info.append(InlineKeyboardButton("📊 Round status", callback_data=f"rs:{g['id']}"))
    if info:
        rows.append(info)
    if not forming:
        rows.append([InlineKeyboardButton("📒 My statement", callback_data=f"st:{g['id']}")])
    if not forming and g["status"] != "completed":
        rows.append([InlineKeyboardButton("🏦 My payout account", callback_data=f"ba:{g['id']}")])
    if not detail["is_admin"]:
        return InlineKeyboardMarkup(rows) if rows else None

    if forming:
        for p in detail["pending"]:
            rows.append([
                InlineKeyboardButton(f"✅ Approve {p['name']}", callback_data=f"jr:{p['member_id']}:y"),
                InlineKeyboardButton("❌ Reject", callback_data=f"jr:{p['member_id']}:n"),
            ])
        if len(detail["members"]) >= groups.MIN_MEMBERS:
            rows.append([
                InlineKeyboardButton("🎲 Draw order", callback_data=f"ordr:{g['id']}"),
                InlineKeyboardButton("✍️ Set order", callback_data=f"ordm:{g['id']}"),
            ])
            if detail["order_set"]:
                rows.append([InlineKeyboardButton("▶️ Start group", callback_data=f"strt:{g['id']}")])
        for m in detail["members"]:
            if m["user_id"] != g["admin_user_id"]:
                rows.append([InlineKeyboardButton(f"Remove {m['name']}", callback_data=f"rm:{m['member_id']}")])
    if active:
        for p in detail.get("pending_payments", []):
            rows.append([InlineKeyboardButton(f"🧾 Review {p['name']}", callback_data=f"rc:{p['contribution_id']}")])
        if pay and any(r["state"] != "confirmed" for r in pay["rows"]):
            rows.append([InlineKeyboardButton("➕ Record a payment", callback_data=f"recp:{g['id']}")])
        if payout and payout["status"] in ("recorded", "disputed"):
            rows.append([
                InlineKeyboardButton("✅ Mark as received", callback_data=f"pob:{payout['payout_id']}"),
                InlineKeyboardButton("↩️ Void record", callback_data=f"pov:{payout['payout_id']}"),
            ])
        elif not payout and pay and pay["confirmed_count"] > 0 and not detail.get("pending_payments"):
            rows.append([InlineKeyboardButton("💰 Record payout", callback_data=f"po:{g['id']}")])
        if not payout and pay and pay["confirmed_count"] > 0:
            rows.append([InlineKeyboardButton("✏️ Correct a payment", callback_data=f"cx:{g['id']}")])
    if g["status"] in ("active", "completed"):
        rows.append([InlineKeyboardButton("⚠️ Defaulters", callback_data=f"df:{g['id']}"),
                     InlineKeyboardButton("📄 Reports", callback_data=f"rp:{g['id']}")])
    if g["status"] == "completed":
        if detail.get("next_cycle_id"):
            rows.append([InlineKeyboardButton("➡️ Open the next cycle", callback_data=f"grp:{detail['next_cycle_id']}")])
        else:
            rows.append([InlineKeyboardButton("🔁 Start the next cycle", callback_data=f"nc:{g['id']}")])
    if g["status"] != "completed":
        label = "💳 Payment details" if g.get("payment_details") else "💳 Add payment details"
        rows.append([InlineKeyboardButton(label, callback_data=f"pd:{g['id']}")])
    return InlineKeyboardMarkup(rows) if rows else None


async def show_group(query, context, user: dict, group_id: int) -> None:
    db = context.bot_data["db"]
    detail = groups.get_group_detail(db, group_id, user["id"])
    if detail["group"]["status"] == "active" and detail["current_round"]:
        detail["pay_status"] = contributions.round_status(db, user["id"], group_id)
        detail["payout"] = payouts.current_payout(db, user["id"], group_id)
        if detail["is_admin"]:
            detail["pending_payments"] = contributions.pending_contributions(db, user["id"], group_id)
    link = invite_link(context, detail["group"]["invite_code"]) if detail["is_admin"] else None
    await safe_edit(
        query, format_group_detail(detail, link),
        parse_mode="HTML", reply_markup=_group_keyboard(detail),
    )


# ------------------------------------------------------ /mygroups + taps
async def mygroups(update, context):
    user = current_user(update, context)
    items = groups.list_user_groups(context.bot_data["db"], user["id"])
    if not items:
        await update.message.reply_text(
            "You are not in any group yet.\n\nUse /newgroup to create one, or open an "
            "invite link from your group admin."
        )
        return
    active = [g for g in items if g["my_status"] == "active"]
    pending = [g for g in items if g["my_status"] == "pending"]
    buttons = [[InlineKeyboardButton(
        f"{g['name']} ({'admin' if g['is_admin'] else 'member'})", callback_data=f"grp:{g['id']}"
    )] for g in active]
    text = "Your groups:" if active else "You have no active groups yet."
    if pending:
        text += "\n\nWaiting for approval: " + ", ".join(g["name"] for g in pending)
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)


async def group_detail(update, context):
    query = update.callback_query
    user = current_user(update, context)
    try:
        await show_group(query, context, user, int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()


async def join_decision(update, context):
    """Admin taps Approve or Reject on a join request (FR3)."""
    query = update.callback_query
    user = current_user(update, context)
    _, member_id, choice = query.data.split(":")
    approve = choice == "y"
    try:
        result = groups.decide_join(context.bot_data["db"], user["id"], int(member_id), approve)
    except ServiceError as exc:
        # Errors go to a pop-up so a stranger can never overwrite the admin's message.
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
    name, group = esc(result["user"]["name"]), esc(result["group"]["name"])
    note = ""
    if result["order_cleared"]:
        note = "\n\nThe payout order was cleared because the member list changed. Set it again before starting."
    await safe_edit(
        query, f"You {'approved' if approve else 'rejected'} {name} for {group}.{note}", parse_mode="HTML"
    )
    if approve:
        message = f"Good news! The admin approved your request to join <b>{group}</b>. Use /mygroups to see it."
        payment_details = result["group"].get("payment_details")
        if payment_details:
            message += "\n\n<b>Group payment details</b>\n" + esc(payment_details)
            message += "\n\nKeep these details for your contributions. You can also tap How to pay in the group."
    else:
        message = f"Your request to join <b>{group}</b> was not approved."
    await safe_send(context, result["user"]["telegram_id"], message, parse_mode="HTML")


async def remove_member_callback(update, context):
    """Admin removes a member before the group starts (FR4)."""
    query = update.callback_query
    user = current_user(update, context)
    member_id = int(query.data.split(":")[1])
    try:
        result = groups.remove_member(context.bot_data["db"], user["id"], member_id)
        await show_group(query, context, user, result["group"]["id"])
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer(
        "Member removed. The payout order was cleared; set it again." if result["order_cleared"]
        else "Member removed."
    )
    await safe_send(
        context, result["user"]["telegram_id"],
        f"You were removed from {result['group']['name']} by the admin.",
    )


# ------------------------------------------------- /newgroup conversation
async def newgroup_start(update, context):
    current_user(update, context)
    context.user_data.clear()
    await update.message.reply_text(
        "Let's set up a new savings group. Send /cancel at any time to stop.\n\n"
        "What is the group's name?"
    )
    return NAME


async def got_name(update, context):
    name = update.message.text.strip()
    if not groups.NAME_MIN <= len(name) <= groups.NAME_MAX:
        await update.message.reply_text(
            f"Please send a name between {groups.NAME_MIN} and {groups.NAME_MAX} characters."
        )
        return NAME
    context.user_data["ng_name"] = name
    await update.message.reply_text("How much does each member contribute per round? For example: 5000")
    return AMOUNT


async def got_amount(update, context):
    try:
        kobo = parse_naira(update.message.text)
    except ServiceError as exc:
        await update.message.reply_text(str(exc))
        return AMOUNT
    context.user_data["ng_amount"] = kobo
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Daily", callback_data="freq:daily"),
        InlineKeyboardButton("Weekly", callback_data="freq:weekly"),
        InlineKeyboardButton("Monthly", callback_data="freq:monthly"),
    ]])
    await update.message.reply_text("How often do members contribute?", reply_markup=keyboard)
    return FREQ


async def got_freq(update, context):
    query = update.callback_query
    await query.answer()
    freq = query.data.split(":")[1]
    context.user_data["ng_freq"] = freq
    await query.edit_message_text(f"Frequency: {freq}")
    await query.message.reply_text(
        f"How many members will the group have in total, including you? "
        f"({groups.MIN_MEMBERS} to {groups.MAX_MEMBERS})"
    )
    return SIZE


async def got_size(update, context):
    text = update.message.text.strip()
    if not text.isdigit() or not groups.MIN_MEMBERS <= int(text) <= groups.MAX_MEMBERS:
        await update.message.reply_text(
            f"Please send a whole number from {groups.MIN_MEMBERS} to {groups.MAX_MEMBERS}."
        )
        return SIZE
    context.user_data["ng_size"] = int(text)
    await update.message.reply_text(
        "When should the first round start?\n\n"
        "Enter a date in day/month/year format, for example 01/11/2026 (1 November 2026).\n"
        "You can also use 2026-11-01. The date must be today or in the future."
    )
    return START


async def got_start(update, context):
    try:
        start_date = parse_date(update.message.text)
    except ServiceError as exc:
        await update.message.reply_text(str(exc))
        return START
    if start_date < local_today():
        await update.message.reply_text("That date has already passed. Please send a future date.")
        return START
    context.user_data["ng_start"] = start_date
    await update.message.reply_text(
        "Add the bank/payment details members should use to contribute.\n\n"
        "Include the bank name, account name and account number. These details will be shown "
        "to approved group members.\n\n"
        "Send the details in one message, or type skip to add them later. Example:\n"
        "Bank: Example Bank\nAccount name: A. Bawa\nAccount number: 0123456789"
    )
    return PAYMENT


async def got_payment_details(update, context):
    value = update.message.text.strip()
    if value.lower() == "skip":
        context.user_data["ng_payment_details"] = None
    else:
        if len(value) > groups.PAYMENT_DETAILS_MAX:
            await update.message.reply_text(
                f"Please keep payment details under {groups.PAYMENT_DETAILS_MAX} characters, or type skip."
            )
            return PAYMENT
        if len(value) < 5:
            await update.message.reply_text("Please send usable payment details, or type skip.")
            return PAYMENT
        context.user_data["ng_payment_details"] = value
    data = context.user_data
    start_date = data["ng_start"]
    summary = (
        "Please check the details:\n\n"
        f"Name: {data['ng_name']}\n"
        f"Contribution: {format_naira(data['ng_amount'])} {data['ng_freq']}\n"
        f"Members: {data['ng_size']} (including you)\n"
        f"Starts: {start_date.strftime('%d %B %Y')}\n"
        f"Payment details: {'Added' if data.get('ng_payment_details') else 'Not added yet'}"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Create group", callback_data="ng:yes"),
        InlineKeyboardButton("Cancel", callback_data="ng:no"),
    ]])
    await update.message.reply_text(summary, reply_markup=keyboard)
    return CONFIRM


async def newgroup_confirm(update, context):
    query = update.callback_query
    await query.answer()
    data = context.user_data
    if query.data == "ng:no":
        data.clear()
        await query.edit_message_text("Cancelled. Send /newgroup to start again.")
        return ConversationHandler.END
    user = current_user(update, context)
    try:
        group = groups.create_group(
            context.bot_data["db"], user["id"], data["ng_name"], data["ng_amount"],
            data["ng_freq"], data["ng_size"], data["ng_start"],
            payment_details=data.get("ng_payment_details"),
        )
    except ServiceError as exc:
        data.clear()
        await query.edit_message_text(f"Could not create the group: {exc}")
        return ConversationHandler.END
    data.clear()
    await query.edit_message_text(
        f"Your group <b>{esc(group['name'])}</b> is ready!\n\n"
        "Share this link so members can ask to join. You approve each request.\n"
        f"{invite_link(context, group['invite_code'])}",
        parse_mode="HTML",
    )
    return ConversationHandler.END


async def newgroup_cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text("Cancelled. Send /newgroup whenever you are ready.")
    return ConversationHandler.END


def newgroup_conversation() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CommandHandler("newgroup", newgroup_start, filters=filters.ChatType.PRIVATE)],
        states={
            NAME: [MessageHandler(private_text, got_name)],
            AMOUNT: [MessageHandler(private_text, got_amount)],
            FREQ: [CallbackQueryHandler(got_freq, pattern=r"^freq:(daily|weekly|monthly)$")],
            SIZE: [MessageHandler(private_text, got_size)],
            START: [MessageHandler(private_text, got_start)],
            PAYMENT: [MessageHandler(private_text, got_payment_details)],
            CONFIRM: [CallbackQueryHandler(newgroup_confirm, pattern=r"^ng:(yes|no)$")],
        },
        fallbacks=[CommandHandler("cancel", newgroup_cancel)],
        conversation_timeout=900,  # forget half-finished forms after 15 minutes
    )
