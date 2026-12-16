"""Reports for the admin: a summary in chat, a CSV file and a PDF (Sprint 6)."""
from __future__ import annotations

import io

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.errors import ServiceError
from bot.handlers.common import current_user, esc, safe_edit
from bot.services import reports
from bot.utils import format_naira


def format_report(rep: dict) -> str:
    g, t = rep["group"], rep["totals"]
    lines = [
        f"<b>{esc(g['name'])}</b>: report ({rep['generated_on']})", "",
        f"Collected from members: {format_naira(t['collected_kobo'])}",
        f"Paid out to collectors: {format_naira(t['paid_out_kobo'])}",
        f"Still held: {format_naira(t['held_kobo'])}",
        f"Rounds closed: {t['rounds_closed']} of {t['rounds_total']}", "",
    ]
    for r in rep["rounds"]:
        if r["status"] == "upcoming":
            lines.append(f"Round {r['round_no']} · {r['due_date']} · {esc(r['collector'])} · upcoming")
            continue
        payout = (f" · paid out {format_naira(r['payout_kobo'])}" if r["payout_status"] == "received"
                  else f" · payout {r['payout_status']}" if r["payout_status"] != "none" else "")
        lines.append(f"Round {r['round_no']} · {r['due_date']} · {esc(r['collector'])} · "
                     f"{r['paid_count']}/{r['member_count']} paid · {r['status']}{payout}")
    missed = [m for m in rep["member_summary"] if m["missed_rounds"]]
    lines.append("")
    if missed:
        lines.append("Missed a round: " + ", ".join(
            f"{esc(m['member'])} (round {', '.join(map(str, m['missed_rounds']))})" for m in missed))
    else:
        lines.append("Nobody has missed a round. ✅")
    return "\n".join(lines)


async def report_menu_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    group_id = int(query.data.split(":")[1])
    try:
        reports.build_report(context.bot_data["db"], user["id"], group_id)  # permission and state check
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Summary in chat", callback_data=f"rpt:{group_id}:chat")],
        [InlineKeyboardButton("📊 CSV (spreadsheet)", callback_data=f"rpt:{group_id}:csv"),
         InlineKeyboardButton("📄 PDF", callback_data=f"rpt:{group_id}:pdf")],
        [InlineKeyboardButton("⬅️ Back to group", callback_data=f"grp:{group_id}")],
    ])
    await query.answer()
    await safe_edit(query, "Which report would you like?", reply_markup=keyboard)


async def report_callback(update, context):
    query, user = update.callback_query, current_user(update, context)
    _, gid, kind = query.data.split(":")
    group_id = int(gid)
    try:
        rep = reports.build_report(context.bot_data["db"], user["id"], group_id)
    except ServiceError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    if kind == "chat":
        back = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"rp:{group_id}")]])
        await query.answer()
        await safe_edit(query, format_report(rep), parse_mode="HTML", reply_markup=back)
        return
    if kind == "csv":
        data, extension = reports.to_csv(rep), "csv"
    else:
        data, extension = reports.to_pdf(rep), "pdf"
    filename = reports.report_filename(rep["group"]["name"], extension, rep["generated_on"])
    await context.bot.send_document(
        chat_id=query.from_user.id, document=io.BytesIO(data), filename=filename,
        caption=f"{rep['group']['name']}: report as of {rep['generated_on']}",
    )
    await query.answer("Report sent.")
