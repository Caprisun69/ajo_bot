"""Payouts and moving on (Sprint 4).

When the admin has handed the pool to the member whose turn it is, they record it.
The collector then confirms they received it. Only then does the round close and the
next one open. After the last round the group is completed.
"""
from __future__ import annotations

from bot.db import Database
from bot.errors import ServiceError
from bot.services import contributions, groups
from bot.services.audit import log_action
from bot.utils import now_iso

NOT_A_MEMBER = "You are not a member of this group."


# ---------------------------------------------------------------- helpers
def _live_payout(conn, round_id: int):
    return conn.execute(
        "SELECT * FROM payouts WHERE round_id = ? AND status IN ('recorded', 'received', 'disputed')", (round_id,)
    ).fetchone()


def _figures(conn, group, rnd) -> dict:
    def total(status: str):
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_kobo), 0) AS total FROM contributions "
            "WHERE round_id = ? AND status = ?", (rnd["id"], status),
        ).fetchone()
        return row["n"], row["total"]

    confirmed_count, confirmed_kobo = total("confirmed")
    waiting_count, _ = total("reported")
    members = groups.active_count(conn, group["id"])
    return {
        "confirmed_count": confirmed_count, "confirmed_kobo": confirmed_kobo,
        "waiting_count": waiting_count, "total": members,
        "expected_kobo": members * group["contribution_kobo"],
    }


def _recipient(conn, member_id: int) -> dict:
    return dict(conn.execute(
        "SELECT m.id AS member_id, u.id AS user_id, u.name, u.telegram_id "
        "FROM members m JOIN users u ON u.id = m.user_id WHERE m.id = ?", (member_id,),
    ).fetchone())


def _user(conn, user_id: int) -> dict:
    return dict(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def _close_and_advance(conn, group, rnd, actor_user_id: int) -> dict:
    """Close the round, open the next one, or finish the group after the last round."""
    conn.execute("UPDATE rounds SET status = 'closed' WHERE id = ?", (rnd["id"],))
    log_action(conn, actor_user_id, "round_closed", group["id"], {"round_no": rnd["round_no"]})
    round_count = conn.execute("SELECT COUNT(*) FROM rounds WHERE group_id = ?", (group["id"],)).fetchone()[0]
    members = groups.fetch_members(conn, group["id"], "active")
    base = {"closed_round_no": rnd["round_no"], "round_count": round_count, "members": members}
    nxt = conn.execute(
        "SELECT * FROM rounds WHERE group_id = ? AND round_no = ?", (group["id"], rnd["round_no"] + 1)
    ).fetchone()
    if nxt is None:
        conn.execute("UPDATE savings_groups SET status = 'completed', completed_at = ? WHERE id = ?",
                     (now_iso(), group["id"]))
        log_action(conn, actor_user_id, "group_completed", group["id"])
        return {**base, "completed": True, "next_round": None}
    conn.execute("UPDATE rounds SET status = 'open' WHERE id = ?", (nxt["id"],))
    log_action(conn, actor_user_id, "round_opened", group["id"], {"round_no": nxt["round_no"]})
    collector = _recipient(conn, nxt["recipient_member_id"])
    return {**base, "completed": False,
            "next_round": {"round_no": nxt["round_no"], "due_date": nxt["due_date"], "collector": collector["name"]}}


def _receipt_of(payout) -> dict | None:
    if not payout["receipt_file_id"]:
        return None
    return {"file_id": payout["receipt_file_id"], "unique_id": payout["receipt_unique_id"], "kind": payout["receipt_kind"]}


def _find_duplicate(conn, group_id: int, unique_id: str, exclude_id: int):
    """An earlier payout in this group that used the same receipt image."""
    row = conn.execute(
        "SELECT p.id, p.status, r.round_no FROM payouts p JOIN rounds r ON r.id = p.round_id "
        "WHERE r.group_id = ? AND p.receipt_unique_id = ? AND p.id != ? ORDER BY p.id LIMIT 1",
        (group_id, unique_id, exclude_id),
    ).fetchone()
    return dict(row) if row else None


def _result(conn, payout_id: int, advance: dict | None = None) -> dict:
    payout = conn.execute("SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone()
    rnd = conn.execute("SELECT * FROM rounds WHERE id = ?", (payout["round_id"],)).fetchone()
    group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (rnd["group_id"],)).fetchone()
    return {
        "receipt": _receipt_of(payout),
        "duplicate_of": (_find_duplicate(conn, group["id"], payout["receipt_unique_id"], payout_id)
                         if payout["receipt_unique_id"] else None),
        "payout": dict(payout), "round": dict(rnd), "group": dict(group),
        "recipient": _recipient(conn, payout["recipient_member_id"]),
        "admin": _user(conn, group["admin_user_id"]),
        "short_kobo": payout["expected_kobo"] - payout["amount_kobo"],
        "advance": advance,
    }


def _load_payout(conn, payout_id: int):
    row = conn.execute(
        "SELECT p.*, r.group_id, m.user_id AS recipient_user_id "
        "FROM payouts p JOIN rounds r ON r.id = p.round_id JOIN members m ON m.id = p.recipient_member_id "
        "WHERE p.id = ?", (payout_id,),
    ).fetchone()
    if row is None:
        raise ServiceError("That payout could not be found.")
    return row


# ----------------------------------------------------------------- record
def _check_can_record(conn, admin_user_id: int, group_id: int):
    group = groups.get_group_as_admin(conn, group_id, admin_user_id)
    rnd = contributions.open_round(conn, group)
    live = _live_payout(conn, rnd["id"])
    if live is not None:
        if live["status"] == "disputed":
            raise ServiceError("The collector says they did not receive the payout. "
                               "Void that record first, or mark it as received.")
        raise ServiceError(f"The payout for round {rnd['round_no']} is already recorded.")
    figures = _figures(conn, group, rnd)
    if figures["waiting_count"]:
        raise ServiceError(f"{figures['waiting_count']} payment(s) are still waiting for your confirmation. "
                           "Confirm or reject them first.")
    if figures["confirmed_kobo"] <= 0:
        raise ServiceError("No payments have been confirmed for this round yet.")
    return group, rnd, figures, _recipient(conn, rnd["recipient_member_id"])


def payout_preview(db: Database, admin_user_id: int, group_id: int) -> dict:
    """What recording the payout would do (shown for confirmation). Writes nothing."""
    with db.transaction() as conn:
        group, rnd, figures, recipient = _check_can_record(conn, admin_user_id, group_id)
        return {
            "group": dict(group), "round": dict(rnd), "recipient": recipient, **figures,
            "round_count": conn.execute("SELECT COUNT(*) FROM rounds WHERE group_id = ?", (group_id,)).fetchone()[0],
            "short_kobo": figures["expected_kobo"] - figures["confirmed_kobo"],
            "collector_is_admin": recipient["user_id"] == admin_user_id,
        }


def record_payout(db: Database, admin_user_id: int, group_id: int, receipt: dict | None = None) -> dict:
    """FR10: the admin says they have handed the collected money to this round's collector.

    The amount is what was actually confirmed, which can be less than a full pool if someone
    has not paid. The admin can attach a receipt (a screenshot of the transfer), which the
    collector sees when they confirm. If the admin is the collector, receipt is confirmed
    straight away.
    """
    receipt = contributions.clean_receipt(receipt) if receipt is not None else None
    with db.transaction() as conn:
        group, rnd, figures, recipient = _check_can_record(conn, admin_user_id, group_id)
        auto = recipient["user_id"] == admin_user_id
        now = now_iso()
        payout_id = conn.execute(
            "INSERT INTO payouts (round_id, recipient_member_id, amount_kobo, expected_kobo, status, "
            "recorded_at, recorded_by_user_id, responded_at, receipt_file_id, receipt_unique_id, receipt_kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rnd["id"], recipient["member_id"], figures["confirmed_kobo"], figures["expected_kobo"],
             "received" if auto else "recorded", now, admin_user_id, now if auto else None,
             receipt["file_id"] if receipt else None, receipt["unique_id"] if receipt else None,
             receipt["kind"] if receipt else None),
        ).lastrowid
        log_action(conn, admin_user_id, "payout_recorded", group_id,
                   {"round_no": rnd["round_no"], "payout_id": payout_id,
                    "amount_kobo": figures["confirmed_kobo"], "expected_kobo": figures["expected_kobo"],
                    "receipt": receipt is not None})
        advance = None
        if auto:
            log_action(conn, admin_user_id, "payout_received", group_id,
                       {"payout_id": payout_id, "confirmed_by": "admin as collector"})
            advance = _close_and_advance(conn, group, rnd, admin_user_id)
        return _result(conn, payout_id, advance)


# --------------------------------------------------------------- respond
def respond_to_payout(db: Database, user_id: int, payout_id: int, received: bool) -> dict:
    """The collector says whether they received the money. Confirming closes the round."""
    with db.transaction() as conn:
        row = _load_payout(conn, payout_id)
        if row["recipient_user_id"] != user_id:
            raise ServiceError("Only the member collecting this round can answer this.")
        if row["status"] != "recorded":
            raise ServiceError("This payout has already been answered.")
        group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (row["group_id"],)).fetchone()
        rnd = conn.execute("SELECT * FROM rounds WHERE id = ?", (row["round_id"],)).fetchone()
        conn.execute("UPDATE payouts SET status = ?, responded_at = ? WHERE id = ?",
                     ("received" if received else "disputed", now_iso(), payout_id))
        log_action(conn, user_id, "payout_received" if received else "payout_disputed", group["id"],
                   {"payout_id": payout_id, "round_no": rnd["round_no"]})
        advance = _close_and_advance(conn, group, rnd, user_id) if received else None
        return _result(conn, payout_id, advance)


def confirm_on_behalf(db: Database, admin_user_id: int, payout_id: int) -> dict:
    """The admin marks a payout as received when the collector confirmed it in person
    (or cannot answer in the bot). Logged as an admin action."""
    with db.transaction() as conn:
        row = _load_payout(conn, payout_id)
        group = groups.get_group_as_admin(conn, row["group_id"], admin_user_id)
        if row["status"] not in ("recorded", "disputed"):
            raise ServiceError("This payout cannot be changed any more.")
        rnd = conn.execute("SELECT * FROM rounds WHERE id = ?", (row["round_id"],)).fetchone()
        conn.execute("UPDATE payouts SET status = 'received', responded_at = ? WHERE id = ?", (now_iso(), payout_id))
        log_action(conn, admin_user_id, "payout_confirmed_by_admin", group["id"],
                   {"payout_id": payout_id, "round_no": rnd["round_no"], "was": row["status"]})
        return _result(conn, payout_id, _close_and_advance(conn, group, rnd, admin_user_id))


def void_payout(db: Database, admin_user_id: int, payout_id: int) -> dict:
    """Cancel a payout record that is waiting or disputed, so it can be recorded again."""
    with db.transaction() as conn:
        row = _load_payout(conn, payout_id)
        group = groups.get_group_as_admin(conn, row["group_id"], admin_user_id)
        if row["status"] not in ("recorded", "disputed"):
            raise ServiceError("This payout cannot be voided any more.")
        conn.execute("UPDATE payouts SET status = 'voided', responded_at = ? WHERE id = ?", (now_iso(), payout_id))
        log_action(conn, admin_user_id, "payout_voided", group["id"], {"payout_id": payout_id, "was": row["status"]})
        return _result(conn, payout_id)


# ------------------------------------------------------------------ views
def payout_details(db: Database, admin_user_id: int, payout_id: int) -> dict:
    """A payout and its group, for the admin (used before asking them to confirm an override)."""
    with db.transaction() as conn:
        row = _load_payout(conn, payout_id)
        groups.get_group_as_admin(conn, row["group_id"], admin_user_id)
        return _result(conn, payout_id)


def current_payout(db: Database, user_id: int, group_id: int) -> dict | None:
    """The live payout of the open round, if any. Visible to active members only."""
    with db.transaction() as conn:
        group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
        member = conn.execute(
            "SELECT id FROM members WHERE group_id = ? AND user_id = ? AND status = 'active'", (group_id, user_id)
        ).fetchone()
        if group is None or member is None:
            raise ServiceError(NOT_A_MEMBER)
        rnd = conn.execute(
            "SELECT * FROM rounds WHERE group_id = ? AND status = 'open' ORDER BY round_no LIMIT 1", (group_id,)
        ).fetchone()
        live = _live_payout(conn, rnd["id"]) if rnd is not None else None
        if live is None:
            return None
        recipient = _recipient(conn, live["recipient_member_id"])
        return {
            "payout_id": live["id"], "status": live["status"], "amount_kobo": live["amount_kobo"],
            "expected_kobo": live["expected_kobo"], "round_no": rnd["round_no"],
            "has_receipt": bool(live["receipt_file_id"]),
            "recipient_user_id": recipient["user_id"], "recipient_name": recipient["name"],
        }


def get_payout_receipt(db: Database, user_id: int, payout_id: int) -> dict:
    """The receipt the admin attached to a payout. Only the admin and the collector can open it,
    because a bank receipt can show account details the rest of the group should not see."""
    with db.transaction() as conn:
        row = _load_payout(conn, payout_id)
        group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (row["group_id"],)).fetchone()
        if user_id not in (group["admin_user_id"], row["recipient_user_id"]):
            raise ServiceError("Only the group admin and the member collecting can open this receipt.")
        result = _result(conn, payout_id)
        result["round_no"] = result["round"]["round_no"]
        return result
