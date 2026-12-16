"""Payout order and starting a group: the admin's buttons and the schedule view (Sprint 2)."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_edit, safe_send
from bot.handlers.groups import ORDER_LABELS, show_group
from bot.services import groups, rotation
from bot.utils import format_naira

DRAFT_KEY = "order_draft"  # the admin's half-finished manual order, kept in memory only


def _numbered(people: list[dict]) -> str:
    return "\n".join(f"{i}. {esc(p['name'])}" for i, p in enumerate(people, start=1))


async def _announce_order(context, db, group_id: int, admin_user_id: int, order: list[dict], intro: str) -> None:
    """Tell every member except the admin (who just did it) what the new order is."""
    group = groups.get_group_detail(db, group_id, admin_user_id)["group"]
    text = f"{intro}\n\nPayout order for <b>{esc(group['name'])}</b>:\n{_numbered(order)}"
    for member in order:
        if member["user_id"] != admin_user_id:
            await safe_send(context, member["telegram_id"], text, parse_mode="HTML")


# ------------------------------------------------------------ random draw
async def draw_order_callback(update, context):
    query, db = update.callback_query, context.bot_data["db"]
    user, group_id = current_user(update, context), int(query.data.split(":")[1])
    try:
        order = rotation.draw_order(db, user["id"], group_id)
        await show_group(query, context, user, group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Order drawn.")
    await _announce_order(context, db, group_id, user["id"], order, "🎲 The admin drew the payout order at random.")


# ----------------------------------------------------------- manual order
def _draft(context, group_id: int):
    draft = context.user_data.get(DRAFT_KEY)
    return draft if draft and draft["group_id"] == group_id else None


async def _show_order_prompt(query, context, user: dict, group_id: int, draft: dict) -> None:
    db = context.bot_data["db"]
    candidates = rotation.order_candidates(db, user["id"], group_id)
    by_id = {m["member_id"]: m for m in candidates}
    picked = [by_id[i] for i in draft["picked"]]
    remaining = [m for m in candidates if m["member_id"] not in draft["picked"]]
    name = groups.get_group_detail(db, group_id, user["id"])["group"]["name"]

    lines = [f"Set the payout order for <b>{esc(name)}</b>.", ""]
    if picked:
        lines += ["Chosen so far:", _numbered(picked), ""]
    lines.append("Who collects first?" if not picked else f"Who collects number {len(picked) + 1}?")
    rows = [[InlineKeyboardButton(m["name"], callback_data=f"ordp:{group_id}:{m['member_id']}")] for m in remaining]
    controls = [InlineKeyboardButton("Cancel", callback_data=f"ordx:{group_id}")]
    if picked:
        controls.insert(0, InlineKeyboardButton("↩️ Undo", callback_data=f"ordu:{group_id}"))
    rows.append(controls)
    await safe_edit(query, "\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def order_manual_start(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        rotation.order_candidates(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    draft = context.user_data[DRAFT_KEY] = {"group_id": group_id, "picked": []}
    await query.answer()
    await _show_order_prompt(query, context, user, group_id, draft)


async def order_pick(update, context):
    query, db = update.callback_query, context.bot_data["db"]
    user = current_user(update, context)
    _, gid, mid = query.data.split(":")
    group_id, member_id = int(gid), int(mid)
    draft = _draft(context, group_id)
    if draft is None:
        await query.answer("That form has expired. Please start again.", show_alert=True)
        return
    try:
        valid_ids = {m["member_id"] for m in rotation.order_candidates(db, user["id"], group_id)}
        if member_id not in valid_ids or member_id in draft["picked"]:
            await query.answer("Please choose someone from the list.", show_alert=True)
            return
        draft["picked"].append(member_id)
        if len(draft["picked"]) < len(valid_ids):
            await query.answer()
            await _show_order_prompt(query, context, user, group_id, draft)
            return
        order = rotation.set_order(db, user["id"], group_id, draft["picked"])
        context.user_data.pop(DRAFT_KEY, None)
        await show_group(query, context, user, group_id)
    except ServiceError as exc:
        context.user_data.pop(DRAFT_KEY, None)
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Order saved.")
    await _announce_order(context, db, group_id, user["id"], order, "✍️ The admin set the payout order.")


async def order_undo(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    draft = _draft(context, group_id)
    if draft is None:
        await query.answer("That form has expired. Please start again.", show_alert=True)
        return
    if draft["picked"]:
        draft["picked"].pop()
    try:
        await _show_order_prompt(query, context, user, group_id, draft)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()


async def order_cancel(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    context.user_data.pop(DRAFT_KEY, None)
    try:
        await show_group(query, context, user, group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Cancelled.")


# ------------------------------------------------------------ start group
async def start_preview_callback(update, context):
    """Step 1: show the admin exactly what starting will do and ask for confirmation."""
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        preview = rotation.preview_start(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    g, count = preview["group"], len(preview["members"])
    planned = f" (you planned {g['max_members']})" if count < g["max_members"] else ""
    text = (
        f"Ready to start <b>{esc(g['name'])}</b>?\n\n"
        f"Members: {count}{planned}\n"
        f"Contribution: {format_naira(g['contribution_kobo'])} {g['frequency']}\n"
        f"Each round pays out: {format_naira(preview['pool_kobo'])}\n"
        f"Rounds: {count}, from {preview['dates'][0]} to {preview['dates'][-1]}\n\n"
        "Once started, members cannot be added or removed and the order is fixed. "
        "Join requests still waiting will be closed."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Start now", callback_data=f"strc:{group_id}"),
        InlineKeyboardButton("Cancel", callback_data=f"grp:{group_id}"),
    ]])
    await query.answer()
    await safe_edit(query, text, parse_mode="HTML", reply_markup=keyboard)


async def start_confirm_callback(update, context):
    """Step 2: really start, then tell everyone."""
    query, db = update.callback_query, context.bot_data["db"]
    user, group_id = current_user(update, context), int(query.data.split(":")[1])
    try:
        result = rotation.start_group(db, user["id"], group_id)
        await show_schedule(query, context, user, group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer("Group started!")

    group, rounds = result["group"], {r["member_id"]: r for r in result["rounds"]}
    for member in result["members"]:
        if member["user_id"] == user["id"]:
            continue
        mine = rounds[member["member_id"]]
        await safe_send(
            context, member["telegram_id"],
            f"🎉 <b>{esc(group['name'])}</b> has started!\n\n"
            f"Everyone pays {format_naira(group['contribution_kobo'])} {group['frequency']}. "
            f"The first payment is due {result['rounds'][0]['due_date']}.\n"
            f"You collect in round {mine['round_no']} (due {mine['due_date']}).\n\n"
            "Open /mygroups to see the full schedule, and use /pay when you have paid.",
            parse_mode="HTML",
        )
    for request in result["closed_requests"]:
        await safe_send(
            context, request["telegram_id"],
            f"Your request to join {group['name']} was closed because the group has started.",
        )


# --------------------------------------------------------------- schedule
def format_schedule(schedule: dict) -> str:
    g = schedule["group"]
    lines = [f"<b>{esc(g['name'])}</b>", ""]
    if schedule["rounds"]:
        lines.append(f"Each member pays {format_naira(g['contribution_kobo'])} {g['frequency']}.")
        lines.append("")
        marks = {"open": " ← current", "closed": " ✅", "upcoming": ""}
        for r in schedule["rounds"]:
            paid = f" {format_naira(r['payout_kobo'])}" if r["status"] == "closed" and r.get("payout_kobo") else ""
            lines.append(f"{r['round_no']}. {r['due_date']}: {esc(r['name'])}{marks[r['status']]}{paid}")
    elif schedule["order"]:
        lines.append(f"Payout order ({ORDER_LABELS[g['order_method']]}):")
        lines.append(_numbered(schedule["order"]))
    else:
        lines.append("The payout order has not been set yet.")
    return "\n".join(lines)


async def show_schedule(query, context, user: dict, group_id: int) -> None:
    schedule = rotation.get_schedule(context.bot_data["db"], group_id, user["id"])
    back = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"grp:{group_id}")]])
    await safe_edit(query, format_schedule(schedule), parse_mode="HTML", reply_markup=back)


async def schedule_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    try:
        await show_schedule(query, context, user, int(query.data.split(":")[1]))
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    await query.answer()
