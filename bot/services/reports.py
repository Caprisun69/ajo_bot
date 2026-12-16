"""Reports for the admin (FR12): a summary in chat, a CSV ledger and a PDF."""
from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal

from bot.db import Database
from bot.errors import ServiceError
from bot.pdf import SimplePdf, ascii_text
from bot.services import groups
from bot.utils import local_today

METHODS = {"receipt": "receipt checked by admin", "admin": "recorded by admin", "manual": "confirmed by admin"}


def build_report(db: Database, admin_user_id: int, group_id: int, today: date | None = None) -> dict:
    """All the numbers for one group. Admin only; the group must have started."""
    today = today or local_today()
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        if group["status"] == "forming":
            raise ServiceError("This group has not started yet, so there is nothing to report.")
        members = groups.fetch_members(conn, group_id, "active")
        members.sort(key=lambda m: (m["payout_position"] is None, m["payout_position"] or 0, m["member_id"]))
        rounds = groups.fetch_rounds(conn, group_id)
        contributions = conn.execute(
            "SELECT c.*, r.round_no FROM contributions c JOIN rounds r ON r.id = c.round_id "
            "WHERE r.group_id = ? ORDER BY c.id", (group_id,),
        ).fetchall()
        payouts = conn.execute(
            "SELECT p.*, r.round_no FROM payouts p JOIN rounds r ON r.id = p.round_id "
            "WHERE r.group_id = ? AND p.status != 'voided'", (group_id,),
        ).fetchall()
        payout_by_round = {p["round_no"]: p for p in payouts}

        def live(round_no: int, member_id: int):
            mine = [c for c in contributions if c["round_no"] == round_no and c["member_id"] == member_id]
            for status in ("confirmed", "reported"):
                found = [c for c in mine if c["status"] == status]
                if found:
                    return found[-1]
            return mine[-1] if mine else None

        per_round, ledger = [], []
        for r in rounds:
            confirmed = 0
            if r["status"] != "upcoming":
                for m in members:
                    c = live(r["round_no"], m["member_id"])
                    state = c["status"] if c else ("missed" if r["status"] == "closed" else "unpaid")
                    if c and c["status"] == "rejected" and r["status"] == "closed":
                        state = "missed"
                    confirmed += state == "confirmed"
                    ledger.append({
                        "round_no": r["round_no"], "due_date": r["due_date"], "member": m["name"], "state": state,
                        "amount_kobo": c["amount_kobo"] if state == "confirmed" else 0,
                        "method": c["source"] if state == "confirmed" else "",
                        "date": (c["decided_at"] or c["reported_at"] or "")[:10] if state == "confirmed" else "",
                    })
            payout = payout_by_round.get(r["round_no"])
            per_round.append({
                "round_no": r["round_no"], "due_date": r["due_date"], "status": r["status"], "collector": r["name"],
                "paid_count": confirmed, "member_count": len(members),
                "collected_kobo": confirmed * group["contribution_kobo"],
                "expected_kobo": len(members) * group["contribution_kobo"],
                "payout_kobo": payout["amount_kobo"] if payout else None,
                "payout_status": payout["status"] if payout else "none",
            })

        summary = []
        for m in members:
            mine = [x for x in ledger if x["member"] == m["name"]]
            collected = next((p["payout_kobo"] for p in per_round if p["collector"] == m["name"] and p["payout_status"] == "received"), None)
            summary.append({
                "member": m["name"], "position": m["payout_position"],
                "paid_kobo": sum(x["amount_kobo"] for x in mine),
                "missed_rounds": [x["round_no"] for x in mine if x["state"] == "missed"],
                "collects_in": next((p["round_no"] for p in per_round if p["collector"] == m["name"]), None),
                "collected_kobo": collected,
            })
        collected_total = sum(x["amount_kobo"] for x in ledger)
        paid_out = sum(p["amount_kobo"] for p in payouts if p["status"] == "received")
        return {
            "group": dict(group), "generated_on": today.isoformat(), "members": len(members),
            "rounds": per_round, "ledger": ledger, "member_summary": summary,
            "totals": {
                "collected_kobo": collected_total, "paid_out_kobo": paid_out,
                "held_kobo": collected_total - paid_out,
                "rounds_closed": sum(1 for r in per_round if r["status"] == "closed"), "rounds_total": len(per_round),
            },
        }


# ------------------------------------------------------------------ CSV
def _naira(kobo: int) -> str:
    return f"{Decimal(kobo) / 100:.2f}"


def to_csv(report: dict) -> bytes:
    """One row per member per round. UTF-8 with a byte-order mark so Excel shows names correctly."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["Round", "Due date", "Member", "Status", "Amount (NGN)", "Method", "Date"])
    for x in report["ledger"]:
        writer.writerow([x["round_no"], x["due_date"], x["member"], x["state"],
                         _naira(x["amount_kobo"]) if x["amount_kobo"] else "", x["method"], x["date"]])
    return out.getvalue().encode("utf-8-sig")


# ------------------------------------------------------------------ PDF
def _ngn(kobo: int | None) -> str:
    if kobo is None:
        return "-"
    naira, rest = divmod(kobo, 100)
    return f"NGN {naira:,}" + (f".{rest:02d}" if rest else "")


def to_pdf(report: dict) -> bytes:
    g, t = report["group"], report["totals"]
    pdf = SimplePdf(f"Group savings report: {g['name']}", f"{g['name']} | generated {report['generated_on']}")
    pdf.heading("Group Savings Report", 17)
    pdf.paragraph(g["name"], 13, bold=True)
    pdf.paragraph(f"Generated on {report['generated_on']}. Cycle {g['cycle_no']}.", 9)
    pdf.gap(6)
    pdf.paragraph(f"Contribution: {_ngn(g['contribution_kobo'])} {g['frequency']}. Members: {report['members']}. "
                  f"Status: {g['status']}. Rounds closed: {t['rounds_closed']} of {t['rounds_total']}.")
    pdf.paragraph(f"Collected from members: {_ngn(t['collected_kobo'])}. Paid out to collectors: {_ngn(t['paid_out_kobo'])}. "
                  f"Still held: {_ngn(t['held_kobo'])}.")

    pdf.heading("Rounds", 12)
    pdf.table(["Rd", "Due date", "Collector", "Paid", "Collected", "Payout", "Status"],
              [[str(r["round_no"]), r["due_date"], r["collector"], f"{r['paid_count']}/{r['member_count']}",
                _ngn(r["collected_kobo"]), _ngn(r["payout_kobo"]),
                r["status"] if r["payout_status"] in ("none", "received") else f"{r['status']} ({r['payout_status']})"]
               for r in report["rounds"]], "llllrrl")

    pdf.heading("Members", 12)
    pdf.table(["Member", "Collects", "Paid in", "Collected", "Missed rounds"],
              [[m["member"], f"round {m['collects_in']}" if m["collects_in"] else "-", _ngn(m["paid_kobo"]),
                _ngn(m["collected_kobo"]), ", ".join(map(str, m["missed_rounds"])) or "none"]
               for m in report["member_summary"]], "llrrl")

    pdf.heading("Payments", 12)
    if report["ledger"]:
        pdf.table(["Rd", "Member", "Status", "Amount", "Method", "Date"],
                  [[str(x["round_no"]), x["member"], x["state"], _ngn(x["amount_kobo"]) if x["amount_kobo"] else "-",
                    METHODS.get(x["method"], "-"), x["date"] or "-"] for x in report["ledger"]], "lllrll")
    else:
        pdf.paragraph("No payments yet.")
    return pdf.render()


def report_filename(group_name: str, extension: str, today: str) -> str:
    safe = "".join(ch if ch.isalnum() else "-" for ch in ascii_text(group_name)).strip("-").lower() or "group"
    return f"report-{safe[:40]}-{today}.{extension}"
