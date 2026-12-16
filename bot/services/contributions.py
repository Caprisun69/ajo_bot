"""Contributions: members say they have paid, the admin confirms (Sprint 3).

Money itself moves outside the bot. This module only keeps an honest record:
a member reports a payment, and the admin confirms or rejects it. Everyone in
the group can see who has paid in the current round.
"""
from __future__ import annotations

from datetime import date

from bot.db import Database
from bot.errors import ServiceError
from bot.services import groups
from bot.services.audit import log_action
from bot.utils import local_today, now_iso

NOT_A_MEMBER = "You are not a member of this group."

# Ready-made reasons the admin can pick when rejecting a receipt.
REJECT_REASONS = {
    "amt": "The amount on the receipt does not match.",
    "img": "The receipt image is unclear or incomplete.",
    "nop": "The admin could not find this payment in their account.",
    "dup": "This receipt has already been used.",
}
REASON_MIN, REASON_MAX = 3, 200


def clean_receipt(receipt) -> dict:
    """The details of an uploaded receipt, checked. Telegram supplies the ids."""
    ok = isinstance(receipt, dict) and receipt.get("kind") in ("photo", "document")
    ok = ok and all(isinstance(receipt.get(k), str) and 0 < len(receipt[k]) <= 300 for k in ("file_id", "unique_id"))
    if not ok:
        raise ServiceError("Please send a screenshot of your payment receipt.")
    return {"file_id": receipt["file_id"], "unique_id": receipt["unique_id"], "kind": receipt["kind"]}


def _find_duplicate(conn, group_id: int, unique_id: str, exclude_id: int | None = None):
    """An earlier payment in this group that used the same receipt image, if any."""
    row = conn.execute(
        """
        SELECT c.id, c.status, r.round_no, u.name
        FROM contributions c
        JOIN rounds r ON r.id = c.round_id
        JOIN members m ON m.id = c.member_id
        JOIN users u ON u.id = m.user_id
        WHERE r.group_id = ? AND c.receipt_unique_id = ? AND c.id != ?
        ORDER BY c.id LIMIT 1
        """,
        (group_id, unique_id, exclude_id or 0),
    ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- helpers
def _load_running_group(conn, group_id: int, user_id: int):
    """The group, its open round, and the user's active membership.
    Raises a friendly error if the user is an outsider or the group is not running."""
    group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
    member = conn.execute(
        "SELECT * FROM members WHERE group_id = ? AND user_id = ? AND status = 'active'", (group_id, user_id)
    ).fetchone()
    if group is None or member is None:
        raise ServiceError(NOT_A_MEMBER)
    rnd = open_round(conn, group)
    return group, rnd, member


def open_round(conn, group):
    if group["status"] == "forming":
        raise ServiceError("This group has not started yet.")
    if group["status"] == "completed":
        raise ServiceError("This group has finished all its rounds.")
    rnd = conn.execute(
        "SELECT * FROM rounds WHERE group_id = ? AND status = 'open' ORDER BY round_no LIMIT 1", (group["id"],)
    ).fetchone()
    if rnd is None:
        raise ServiceError("There is no open round right now.")
    return rnd


def _live(conn, round_id: int, member_id: int):
    return conn.execute(
        "SELECT * FROM contributions WHERE round_id = ? AND member_id = ? AND status IN ('reported', 'confirmed')",
        (round_id, member_id),
    ).fetchone()


def _check_not_already_paid(conn, rnd, member_id: int) -> None:
    live = _live(conn, rnd["id"], member_id)
    if live is not None:
        state = "confirmed" if live["status"] == "confirmed" else "waiting for the admin to confirm"
        raise ServiceError(f"Your payment for round {rnd['round_no']} is already {state}.")


def _user(conn, user_id: int) -> dict:
    return dict(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def _result(conn, contribution_id: int, group, rnd, member_user_id: int, **extra) -> dict:
    return {
        "contribution": dict(conn.execute("SELECT * FROM contributions WHERE id = ?", (contribution_id,)).fetchone()),
        "group": dict(group),
        "round": dict(rnd),
        "round_count": conn.execute("SELECT COUNT(*) FROM rounds WHERE group_id = ?", (group["id"],)).fetchone()[0],
        "user": _user(conn, member_user_id),
        "admin": _user(conn, group["admin_user_id"]),
        **extra,
    }


# --------------------------------------------------------------- reporting
def payment_preview(db: Database, user_id: int, group_id: int) -> dict:
    """What the member is about to report (shown before they confirm). Writes nothing."""
    with db.transaction() as conn:
        group, rnd, member = _load_running_group(conn, group_id, user_id)
        _check_not_already_paid(conn, rnd, member["id"])
        return {
            "group": dict(group), "round": dict(rnd), "amount_kobo": group["contribution_kobo"],
            "round_count": conn.execute("SELECT COUNT(*) FROM rounds WHERE group_id = ?", (group_id,)).fetchone()[0],
        }


def report_contribution(db: Database, user_id: int, group_id: int, receipt: dict | None = None) -> dict:
    """FR6: a member says they have paid this round's contribution and attaches their receipt.

    The amount is always the group's fixed contribution. A member must attach a receipt
    screenshot; the admin looks at it and confirms or rejects. The admin's own payment is
    confirmed straight away, because there is nobody else to check it.
    """
    with db.transaction() as conn:
        group, rnd, member = _load_running_group(conn, group_id, user_id)
        _check_not_already_paid(conn, rnd, member["id"])
        is_admin = group["admin_user_id"] == user_id
        if not is_admin or receipt is not None:
            receipt = clean_receipt(receipt)
        duplicate = _find_duplicate(conn, group_id, receipt["unique_id"]) if receipt else None
        now = now_iso()
        cur = conn.execute(
            "INSERT INTO contributions (round_id, member_id, amount_kobo, status, reported_at, decided_at, "
            "decided_by_user_id, source, receipt_file_id, receipt_unique_id, receipt_kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rnd["id"], member["id"], group["contribution_kobo"],
             "confirmed" if is_admin else "reported", now,
             now if is_admin else None, user_id if is_admin else None,
             "admin" if is_admin else "receipt",
             receipt["file_id"] if receipt else None, receipt["unique_id"] if receipt else None,
             receipt["kind"] if receipt else None),
        )
        log_action(conn, user_id, "contribution_recorded" if is_admin else "contribution_reported",
                   group_id, {"round_no": rnd["round_no"], "contribution_id": cur.lastrowid,
                              "duplicate_receipt": duplicate is not None})
        return _result(conn, cur.lastrowid, group, rnd, user_id,
                       auto_confirmed=is_admin, receipt=receipt, duplicate_of=duplicate)


def decide_contribution(db: Database, admin_user_id: int, contribution_id: int, confirm: bool,
                        reason: str | None = None) -> dict:
    """FR6: only the group admin confirms or rejects a reported payment.
    When rejecting, `reason` is one of REJECT_REASONS' keys (or plain text) and is shown to the member."""
    with db.transaction() as conn:
        row = conn.execute(
            """
            SELECT c.id, c.status, c.round_id, r.group_id, r.status AS round_status, m.user_id AS member_user_id
            FROM contributions c
            JOIN rounds r ON r.id = c.round_id
            JOIN members m ON m.id = c.member_id
            WHERE c.id = ?
            """,
            (contribution_id,),
        ).fetchone()
        if row is None:
            raise ServiceError("That payment could not be found.")
        group = groups.get_group_as_admin(conn, row["group_id"], admin_user_id)
        if row["status"] != "reported":
            raise ServiceError("That payment has already been handled.")
        if row["round_status"] != "open":
            raise ServiceError("That round is already closed.")
        note = None if confirm else REJECT_REASONS.get(reason, (reason or "").strip()[:REASON_MAX] or None)
        conn.execute(
            "UPDATE contributions SET status = ?, decided_at = ?, decided_by_user_id = ?, note = ? WHERE id = ?",
            ("confirmed" if confirm else "rejected", now_iso(), admin_user_id, note, contribution_id),
        )
        rnd = conn.execute("SELECT * FROM rounds WHERE id = ?", (row["round_id"],)).fetchone()
        log_action(conn, admin_user_id, "contribution_confirmed" if confirm else "contribution_rejected",
                   group["id"], {"round_no": rnd["round_no"], "contribution_id": contribution_id,
                                 **({"reason": note} if note else {})})
        return _result(conn, contribution_id, group, rnd, row["member_user_id"], reason_text=note)


def record_for_member(db: Database, admin_user_id: int, group_id: int, member_id: int) -> dict:
    """FR7: the admin records a payment on a member's behalf (for example cash handed over).
    If the member had already reported, that report is simply confirmed."""
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        rnd = open_round(conn, group)
        member = conn.execute(
            "SELECT * FROM members WHERE id = ? AND group_id = ? AND status = 'active'", (member_id, group_id)
        ).fetchone()
        if member is None:
            raise ServiceError("That person is not an active member of this group.")
        live = _live(conn, rnd["id"], member_id)
        now = now_iso()
        if live is not None and live["status"] == "confirmed":
            raise ServiceError(f"That payment for round {rnd['round_no']} is already confirmed.")
        if live is not None:
            contribution_id = live["id"]
            conn.execute("UPDATE contributions SET status = 'confirmed', decided_at = ?, decided_by_user_id = ? WHERE id = ?",
                         (now, admin_user_id, contribution_id))
        else:
            contribution_id = conn.execute(
                "INSERT INTO contributions (round_id, member_id, amount_kobo, status, reported_at, decided_at, "
                "decided_by_user_id, source) VALUES (?, ?, ?, 'confirmed', ?, ?, ?, 'admin')",
                (rnd["id"], member_id, group["contribution_kobo"], now, now, admin_user_id),
            ).lastrowid
        log_action(conn, admin_user_id, "contribution_recorded_by_admin", group_id,
                   {"round_no": rnd["round_no"], "member_id": member_id, "contribution_id": contribution_id})
        return _result(conn, contribution_id, group, rnd, member["user_id"])


# ------------------------------------------------------------------ views
def _rows_for_round(conn, group_id: int, rnd, viewer_user_id: int, viewer_is_admin: bool,
                    today: date | None = None) -> list[dict]:
    members = groups.fetch_members(conn, group_id, "active")
    members.sort(key=lambda m: (m["payout_position"] is None, m["payout_position"] or 0, m["member_id"]))
    today = today or local_today()
    due = date.fromisoformat(rnd["due_date"])
    rows = []
    for m in members:
        live = _live(conn, rnd["id"], m["member_id"])
        if live is not None:
            state, contribution_id = live["status"], live["id"]
        else:
            last = conn.execute(
                "SELECT * FROM contributions WHERE round_id = ? AND member_id = ? ORDER BY id DESC LIMIT 1",
                (rnd["id"], m["member_id"]),
            ).fetchone()
            state = "rejected" if last is not None else "unpaid"
            contribution_id = last["id"] if last is not None else None
        # A rejected payment, and an overdue flag, are shown only to the member and the admin.
        can_see_private = viewer_is_admin or m["user_id"] == viewer_user_id
        if state == "rejected" and not can_see_private:
            state = "unpaid"
        days_overdue = (today - due).days if (due is not None and today > due) else 0
        overdue = can_see_private and live is None and days_overdue > 0
        rows.append({"member_id": m["member_id"], "user_id": m["user_id"], "name": m["name"],
                     "state": state, "contribution_id": contribution_id,
                     "source": live["source"] if live is not None else None,
                     "overdue": overdue, "days_overdue": days_overdue if overdue else 0})
    return rows


def round_status(db: Database, user_id: int, group_id: int, today: date | None = None) -> dict:
    """Who has paid in the current round. Visible to every active member (transparency).
    Overdue flags are shown only to the admin and to the member concerned."""
    with db.transaction() as conn:
        group, rnd, _ = _load_running_group(conn, group_id, user_id)
        is_admin = group["admin_user_id"] == user_id
        rows = _rows_for_round(conn, group_id, rnd, user_id, is_admin, today)
        collector = conn.execute(
            "SELECT u.name FROM members m JOIN users u ON u.id = m.user_id WHERE m.id = ?",
            (rnd["recipient_member_id"],),
        ).fetchone()
        confirmed = sum(1 for r in rows if r["state"] == "confirmed")
        return {
            "group": dict(group), "round": dict(rnd), "collector": collector["name"], "rows": rows,
            "round_count": conn.execute("SELECT COUNT(*) FROM rounds WHERE group_id = ?", (group_id,)).fetchone()[0],
            "confirmed_count": confirmed, "total": len(rows),
            "confirmed_kobo": confirmed * group["contribution_kobo"],
            "expected_kobo": len(rows) * group["contribution_kobo"],
        }


def pending_contributions(db: Database, admin_user_id: int, group_id: int) -> list[dict]:
    """Reported payments waiting for the admin's decision."""
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        rnd = open_round(conn, group)
        rows = conn.execute(
            """
            SELECT c.id AS contribution_id, c.amount_kobo, c.reported_at, c.receipt_file_id IS NOT NULL AS has_receipt,
                   m.id AS member_id, u.name, u.telegram_id
            FROM contributions c
            JOIN members m ON m.id = c.member_id
            JOIN users u ON u.id = m.user_id
            WHERE c.round_id = ? AND c.status = 'reported'
            ORDER BY c.id
            """,
            (rnd["id"],),
        ).fetchall()
        return [dict(r) for r in rows]


def unpaid_members(db: Database, admin_user_id: int, group_id: int) -> list[dict]:
    """Members whose payment for the current round is not yet confirmed (waiting ones included,
    since the admin may already have the money in hand)."""
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        rnd = open_round(conn, group)
        rows = _rows_for_round(conn, group_id, rnd, admin_user_id, True)
        return [r for r in rows if r["state"] != "confirmed"]


# ------------------------------------------------------- reviewing receipts
def get_receipt_for_review(db: Database, admin_user_id: int, contribution_id: int) -> dict:
    """Everything the admin needs to look at one payment: who, how much, the receipt, and
    whether the same image was used before. Admin only."""
    with db.transaction() as conn:
        row = conn.execute(
            """
            SELECT c.*, r.group_id, r.round_no, m.user_id AS member_user_id, u.name AS member_name
            FROM contributions c
            JOIN rounds r ON r.id = c.round_id
            JOIN members m ON m.id = c.member_id
            JOIN users u ON u.id = m.user_id
            WHERE c.id = ?
            """,
            (contribution_id,),
        ).fetchone()
        if row is None:
            raise ServiceError("That payment could not be found.")
        group = groups.get_group_as_admin(conn, row["group_id"], admin_user_id)
        receipt = ({"file_id": row["receipt_file_id"], "unique_id": row["receipt_unique_id"], "kind": row["receipt_kind"]}
                   if row["receipt_file_id"] else None)
        duplicate = (_find_duplicate(conn, group["id"], row["receipt_unique_id"], contribution_id)
                     if row["receipt_unique_id"] else None)
        return {"contribution": dict(row), "group": dict(group), "round_no": row["round_no"],
                "member_name": row["member_name"], "member_user_id": row["member_user_id"],
                "receipt": receipt, "duplicate_of": duplicate}


# ------------------------------------------------------------ corrections
def correctable_payments(db: Database, admin_user_id: int, group_id: int) -> dict:
    """Confirmed payments in the open round that the admin could still undo (FR14)."""
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        rnd = open_round(conn, group)
        blocked = conn.execute(
            "SELECT 1 FROM payouts WHERE round_id = ? AND status IN ('recorded', 'received', 'disputed')", (rnd["id"],)
        ).fetchone() is not None
        rows = conn.execute(
            """
            SELECT c.id AS contribution_id, c.source, c.amount_kobo, u.name
            FROM contributions c JOIN members m ON m.id = c.member_id JOIN users u ON u.id = m.user_id
            WHERE c.round_id = ? AND c.status = 'confirmed' ORDER BY c.id
            """,
            (rnd["id"],),
        ).fetchall()
        return {"round": dict(rnd), "payments": [] if blocked else [dict(r) for r in rows], "blocked_by_payout": blocked}


def correct_contribution(db: Database, admin_user_id: int, contribution_id: int, reason: str) -> dict:
    """FR14: undo a confirmed payment that was confirmed by mistake. A reason is required and is
    recorded in the audit log. The member can then report again. Only the open round can be
    corrected, and not once a payout has been recorded for it."""
    reason = (reason or "").strip()
    if not REASON_MIN <= len(reason) <= REASON_MAX:
        raise ServiceError(f"Please give a reason of {REASON_MIN} to {REASON_MAX} characters.")
    with db.transaction() as conn:
        row = conn.execute(
            """
            SELECT c.id, c.status, c.round_id, r.group_id, r.status AS round_status, m.user_id AS member_user_id
            FROM contributions c JOIN rounds r ON r.id = c.round_id JOIN members m ON m.id = c.member_id
            WHERE c.id = ?
            """,
            (contribution_id,),
        ).fetchone()
        if row is None:
            raise ServiceError("That payment could not be found.")
        group = groups.get_group_as_admin(conn, row["group_id"], admin_user_id)
        if row["status"] != "confirmed":
            raise ServiceError("Only a confirmed payment can be corrected.")
        if row["round_status"] != "open":
            raise ServiceError("That round is already closed, so its payments can no longer be corrected.")
        if conn.execute("SELECT 1 FROM payouts WHERE round_id = ? AND status IN ('recorded', 'received', 'disputed')",
                        (row["round_id"],)).fetchone():
            raise ServiceError("A payout has already been recorded for this round. Void it first.")
        conn.execute(
            "UPDATE contributions SET status = 'rejected', note = ?, decided_at = ?, decided_by_user_id = ? WHERE id = ?",
            (reason, now_iso(), admin_user_id, contribution_id),
        )
        rnd = conn.execute("SELECT * FROM rounds WHERE id = ?", (row["round_id"],)).fetchone()
        log_action(conn, admin_user_id, "contribution_corrected", group["id"],
                   {"round_no": rnd["round_no"], "contribution_id": contribution_id, "reason": reason})
        return _result(conn, contribution_id, group, rnd, row["member_user_id"], reason_text=reason)
