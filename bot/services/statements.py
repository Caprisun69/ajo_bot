"""Balances and history for one member (FR11)."""
from __future__ import annotations

from datetime import date

from bot.db import Database
from bot.errors import ServiceError
from bot.services import groups
from bot.utils import local_today

NOT_A_MEMBER = "You are not a member of this group."


def member_statement(db: Database, user_id: int, group_id: int, today: date | None = None) -> dict:
    """What a member has paid, what is still due, and what they have collected.
    Only the member themselves can ask for their own statement."""
    today = today or local_today()
    with db.transaction() as conn:
        group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
        member = conn.execute(
            "SELECT id FROM members WHERE group_id = ? AND user_id = ? AND status = 'active'", (group_id, user_id)
        ).fetchone()
        if group is None or member is None:
            raise ServiceError(NOT_A_MEMBER)
        if group["status"] == "forming":
            raise ServiceError("This group has not started yet, so there is nothing to show.")

        rows, paid_total, received_total, missed = [], 0, 0, []
        for r in groups.fetch_rounds(conn, group_id):
            live = conn.execute(
                "SELECT * FROM contributions WHERE round_id = ? AND member_id = ? AND status IN ('reported', 'confirmed')",
                (r["round_id"], member["id"]),
            ).fetchone()
            last = None if live else conn.execute(
                "SELECT * FROM contributions WHERE round_id = ? AND member_id = ? ORDER BY id DESC LIMIT 1",
                (r["round_id"], member["id"]),
            ).fetchone()
            due = date.fromisoformat(r["due_date"])
            if r["status"] == "upcoming":
                state = "upcoming"
            elif live is not None:
                state = live["status"]
            elif r["status"] == "closed":
                state, _ = "missed", missed.append(r["round_no"])
            else:
                state = "rejected" if last is not None else "unpaid"
            paid = live["amount_kobo"] if live is not None and live["status"] == "confirmed" else 0
            is_collector = r["member_id"] == member["id"]
            received = r["payout_kobo"] if is_collector else None
            paid_total += paid
            received_total += received or 0
            overdue = r["status"] == "open" and state in ("unpaid", "rejected") and today > due
            rows.append({
                "round_no": r["round_no"], "due_date": r["due_date"], "round_status": r["status"], "state": state,
                "source": live["source"] if live is not None else None, "paid_kobo": paid,
                "decided_on": (live["decided_at"] or "")[:10] if live is not None else None,
                "note": last["note"] if last is not None else None,
                "is_collector": is_collector, "received_kobo": received,
                "overdue": overdue, "days_overdue": (today - due).days if overdue else 0,
            })

        started = [x for x in rows if x["round_status"] in ("closed", "open")]
        upcoming = [x for x in rows if x["round_status"] == "upcoming"]
        due_so_far = group["contribution_kobo"] * len(started)
        collecting = next((x for x in rows if x["is_collector"]), None)
        return {
            "group": dict(group), "rows": rows,
            "paid_kobo": paid_total,
            "due_so_far_kobo": due_so_far,
            "owed_now_kobo": max(0, due_so_far - paid_total),
            "future_kobo": group["contribution_kobo"] * len(upcoming),
            "received_kobo": received_total,
            "missed_rounds": missed,
            "collecting": collecting,
        }
