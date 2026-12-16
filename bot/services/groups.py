"""Group rules: create a group, join with approval, manage members.

Everything here is plain Python + SQLite, with no Telegram code, so it can be
tested on its own. Problems the user can fix raise ServiceError.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
from datetime import date

from bot.db import Database
from bot.errors import ServiceError
from bot.services.audit import log_action
from bot.utils import local_today, now_iso

FREQUENCIES = ("daily", "weekly", "monthly")
MIN_MEMBERS = 2
MAX_MEMBERS = 50
NAME_MIN, NAME_MAX = 2, 50


# ---------------------------------------------------------------- helpers
def active_count(conn, group_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM members WHERE group_id = ? AND status = 'active'", (group_id,)
    ).fetchone()[0]


def fetch_members(conn, group_id: int, status: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT m.id AS member_id, m.status, m.payout_position,
               u.id AS user_id, u.telegram_id, u.name, u.username
        FROM members m JOIN users u ON u.id = m.user_id
        WHERE m.group_id = ? AND m.status = ?
        ORDER BY m.id
        """,
        (group_id, status),
    ).fetchall()
    return [dict(r) for r in rows]


def _load_member(conn, member_id: int):
    row = conn.execute(
        """
        SELECT m.id, m.group_id, m.user_id, m.status,
               g.admin_user_id, g.status AS group_status, g.max_members, g.name AS group_name
        FROM members m JOIN savings_groups g ON g.id = m.group_id
        WHERE m.id = ?
        """,
        (member_id,),
    ).fetchone()
    if row is None:
        raise ServiceError("That request could not be found.")
    return row


def _require_admin(member_row, admin_user_id: int) -> None:
    if member_row["admin_user_id"] != admin_user_id:
        raise ServiceError("Only the group admin can do that.")


def _snapshot(conn, member_id: int, order_cleared: bool = False) -> dict:
    """Member + group + user details after a change (used to notify people)."""
    member = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (member["group_id"],)).fetchone()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (member["user_id"],)).fetchone()
    return {"member": dict(member), "group": dict(group), "user": dict(user),
            "order_cleared": order_cleared}


def get_group_as_admin(conn, group_id: int, user_id: int):
    """Load a group, insisting that `user_id` is its admin. Same message for 'no such group'."""
    group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
    if group is None or group["admin_user_id"] != user_id:
        raise ServiceError("Only the group admin can do that.")
    return group


def clear_order(conn, group_id: int, actor_user_id: int) -> bool:
    """Forget the payout order. Needed whenever the member list changes, because an
    order made for a different set of people would no longer be valid."""
    group = conn.execute("SELECT order_method FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
    if group["order_method"] is None:
        return False
    conn.execute("UPDATE members SET payout_position = NULL WHERE group_id = ?", (group_id,))
    conn.execute("UPDATE savings_groups SET order_method = NULL WHERE id = ?", (group_id,))
    log_action(conn, actor_user_id, "order_reset", group_id, {"reason": "membership changed"})
    return True


def fetch_rounds(conn, group_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT r.id AS round_id, r.round_no, r.due_date, r.status,
               m.id AS member_id, u.id AS user_id, u.name, u.telegram_id,
               (SELECT p.amount_kobo FROM payouts p
                WHERE p.round_id = r.id AND p.status = 'received') AS payout_kobo
        FROM rounds r
        JOIN members m ON m.id = r.recipient_member_id
        JOIN users u ON u.id = m.user_id
        WHERE r.group_id = ?
        ORDER BY r.round_no
        """,
        (group_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ----------------------------------------------------------------- create
def create_group(
    db: Database,
    admin_user_id: int,
    name: str,
    contribution_kobo: int,
    frequency: str,
    max_members: int,
    start_date: date,
    today: date | None = None,
    payment_details: str | None = None,
) -> dict:
    """FR2: the admin creates a group. The admin is also the first member."""
    name = (name or "").strip()
    if not NAME_MIN <= len(name) <= NAME_MAX:
        raise ServiceError(f"The group name must be {NAME_MIN} to {NAME_MAX} characters long.")
    if not isinstance(contribution_kobo, int) or contribution_kobo <= 0:
        raise ServiceError("The contribution amount must be more than zero.")
    if frequency not in FREQUENCIES:
        raise ServiceError("Please choose daily, weekly or monthly.")
    if not isinstance(max_members, int) or not MIN_MEMBERS <= max_members <= MAX_MEMBERS:
        raise ServiceError(f"A group can have {MIN_MEMBERS} to {MAX_MEMBERS} members.")
    if start_date < (today or local_today()):
        raise ServiceError("The start date cannot be in the past.")

    now = now_iso()
    with db.transaction() as conn:
        group_id = None
        for _ in range(5):  # retry in the very unlikely event of an invite-code clash
            code = secrets.token_hex(4)
            try:
                cur = conn.execute(
                    """
                    INSERT INTO savings_groups
                        (name, admin_user_id, contribution_kobo, frequency, max_members,
                         start_date, invite_code, created_at, payment_details)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, admin_user_id, contribution_kobo, frequency, max_members,
                     start_date.isoformat(), code, now, (payment_details or "").strip() or None),
                )
                group_id = cur.lastrowid
                break
            except sqlite3.IntegrityError as exc:
                if "invite_code" not in str(exc):
                    raise
        if group_id is None:
            raise ServiceError("Sorry, the group could not be created. Please try again.")
        conn.execute(
            "INSERT INTO members (group_id, user_id, status, created_at) VALUES (?, ?, 'active', ?)",
            (group_id, admin_user_id, now),
        )
        log_action(conn, admin_user_id, "group_created", group_id, {"name": name})
        return dict(conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone())


# ------------------------------------------------------------------- join
def request_to_join(db: Database, user_id: int, invite_code: str) -> dict:
    """FR3: a member asks to join through an invite link; the admin must approve."""
    with db.transaction() as conn:
        group = conn.execute(
            "SELECT * FROM savings_groups WHERE invite_code = ?", (invite_code,)
        ).fetchone()
        if group is None:
            raise ServiceError("That invite link is not valid.")
        if group["status"] != "forming":
            raise ServiceError("This group has already started and is not taking new members.")

        existing = conn.execute(
            "SELECT * FROM members WHERE group_id = ? AND user_id = ?", (group["id"], user_id)
        ).fetchone()
        if existing is not None and existing["status"] == "active":
            raise ServiceError("You are already a member of this group.")
        if existing is not None and existing["status"] == "pending":
            raise ServiceError("Your request is already waiting for the admin's approval.")
        if active_count(conn, group["id"]) >= group["max_members"]:
            raise ServiceError("Sorry, this group is already full.")

        if existing is None:
            cur = conn.execute(
                "INSERT INTO members (group_id, user_id, status, created_at) VALUES (?, ?, 'pending', ?)",
                (group["id"], user_id, now_iso()),
            )
            member_id = cur.lastrowid
        else:  # previously rejected or removed: allow a fresh request
            member_id = existing["id"]
            conn.execute("UPDATE members SET status = 'pending' WHERE id = ?", (member_id,))
        log_action(conn, user_id, "join_requested", group["id"])
        return _snapshot(conn, member_id)


def decide_join(db: Database, admin_user_id: int, member_id: int, approve: bool) -> dict:
    """FR3: only the group admin approves or rejects a pending request."""
    with db.transaction() as conn:
        member = _load_member(conn, member_id)
        _require_admin(member, admin_user_id)
        if member["status"] != "pending":
            raise ServiceError("That request has already been handled.")
        if approve:
            if member["group_status"] != "forming":
                raise ServiceError("This group has already started.")
            if active_count(conn, member["group_id"]) >= member["max_members"]:
                raise ServiceError("The group is already full.")
        new_status = "active" if approve else "rejected"
        conn.execute("UPDATE members SET status = ? WHERE id = ?", (new_status, member_id))
        log_action(
            conn, admin_user_id,
            "member_approved" if approve else "member_rejected",
            member["group_id"], {"member_id": member_id},
        )
        cleared = clear_order(conn, member["group_id"], admin_user_id) if approve else False
        return _snapshot(conn, member_id, cleared)


def remove_member(db: Database, admin_user_id: int, member_id: int) -> dict:
    """FR4: the admin removes a member, but only before the group has started."""
    with db.transaction() as conn:
        member = _load_member(conn, member_id)
        _require_admin(member, admin_user_id)
        if member["user_id"] == member["admin_user_id"]:
            raise ServiceError("The admin cannot be removed from the group.")
        if member["group_status"] != "forming":
            raise ServiceError("Members cannot be removed after the group has started.")
        if member["status"] != "active":
            raise ServiceError("That person is not an active member.")
        conn.execute("UPDATE members SET status = 'removed', payout_position = NULL WHERE id = ?", (member_id,))
        log_action(conn, admin_user_id, "member_removed", member["group_id"], {"member_id": member_id})
        cleared = clear_order(conn, member["group_id"], admin_user_id)
        return _snapshot(conn, member_id, cleared)


# ------------------------------------------------------------- new cycle
def start_new_cycle(db: Database, admin_user_id: int, group_id: int, start_date: date,
                    today: date | None = None) -> dict:
    """After a group has completed, create the next cycle with the same settings and the same
    members. It starts in the forming stage, so the admin can still remove people, draw the
    order and start it. Each completed group can have only one next cycle."""
    if start_date < (today or local_today()):
        raise ServiceError("The start date cannot be in the past.")
    with db.transaction() as conn:
        old = get_group_as_admin(conn, group_id, admin_user_id)
        if old["status"] != "completed":
            raise ServiceError("You can start the next cycle only after this one has completed.")
        if conn.execute("SELECT 1 FROM savings_groups WHERE previous_group_id = ?", (group_id,)).fetchone():
            raise ServiceError("The next cycle has already been started.")
        members = fetch_members(conn, group_id, "active")
        members.sort(key=lambda m: (m["user_id"] != admin_user_id, m["member_id"]))  # the admin first
        cycle_no = old["cycle_no"] + 1
        suffix = f" (cycle {cycle_no})"
        base = re.sub(r"\s*\(cycle \d+\)$", "", old["name"])
        name = base[: NAME_MAX - len(suffix)].rstrip() + suffix
        while True:
            code = secrets.token_hex(4)
            if conn.execute("SELECT 1 FROM savings_groups WHERE invite_code = ?", (code,)).fetchone() is None:
                break
        now = now_iso()
        new_id = conn.execute(
            """
            INSERT INTO savings_groups
                (name, admin_user_id, contribution_kobo, frequency, max_members, start_date, invite_code,
                 created_at, payment_details, cycle_no, previous_group_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, admin_user_id, old["contribution_kobo"], old["frequency"], old["max_members"],
             start_date.isoformat(), code, now, old["payment_details"], cycle_no, group_id),
        ).lastrowid
        for m in members:
            conn.execute("INSERT INTO members (group_id, user_id, status, created_at) VALUES (?, ?, 'active', ?)",
                         (new_id, m["user_id"], now))
        log_action(conn, admin_user_id, "cycle_started", new_id,
                   {"from_group": group_id, "cycle_no": cycle_no, "members": len(members)})
        return {
            "group": dict(conn.execute("SELECT * FROM savings_groups WHERE id = ?", (new_id,)).fetchone()),
            "previous": dict(old),
            "members": members,
        }


# ------------------------------------------------------- payment details
PAYMENT_DETAILS_MAX = 300
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def set_payment_details(db: Database, admin_user_id: int, group_id: int, text: str) -> dict:
    """The admin tells members how to pay (for example bank, account number, account name).
    Send 'clear' to remove them. The text itself is not written to the audit log."""
    cleaned = _CONTROL_CHARACTERS.sub("", text or "").strip()
    clearing = cleaned.lower() in ("clear", "remove", "none")
    if not cleaned:
        raise ServiceError("Please send the payment details as text, or send 'clear' to remove them.")
    if not clearing and len(cleaned) > PAYMENT_DETAILS_MAX:
        raise ServiceError(f"Please keep the payment details under {PAYMENT_DETAILS_MAX} characters "
                           f"(yours has {len(cleaned)}).")
    with db.transaction() as conn:
        group = get_group_as_admin(conn, group_id, admin_user_id)
        if group["status"] == "completed":
            raise ServiceError("This group has finished, so its payment details can no longer be changed.")
        conn.execute("UPDATE savings_groups SET payment_details = ? WHERE id = ?",
                     (None if clearing else cleaned, group_id))
        log_action(conn, admin_user_id, "payment_details_cleared" if clearing else "payment_details_updated",
                   group_id, None if clearing else {"length": len(cleaned)})
        return dict(conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone())


# ------------------------------------------------------------------ views
def list_members(db: Database, group_id: int, status: str = "active") -> list[dict]:
    with db.transaction() as conn:
        return fetch_members(conn, group_id, status)


def list_user_groups(db: Database, user_id: int) -> list[dict]:
    """Groups the user belongs to (active) or has asked to join (pending)."""
    with db.transaction() as conn:
        rows = conn.execute(
            """
            SELECT g.*, m.status AS my_status,
                   (SELECT COUNT(*) FROM members x
                    WHERE x.group_id = g.id AND x.status = 'active') AS active_members
            FROM savings_groups g JOIN members m ON m.group_id = g.id
            WHERE m.user_id = ? AND m.status IN ('active', 'pending')
            ORDER BY g.id
            """,
            (user_id,),
        ).fetchall()
        return [dict(r) | {"is_admin": r["admin_user_id"] == user_id} for r in rows]


def get_group_detail(db: Database, group_id: int, user_id: int) -> dict:
    """Group details for an active member. Others get the same 'not a member' message,
    so nobody can probe which groups exist (NFR3)."""
    with db.transaction() as conn:
        group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
        membership = conn.execute(
            "SELECT status FROM members WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        ).fetchone()
        if group is None or membership is None or membership["status"] != "active":
            raise ServiceError("You are not a member of this group.")
        is_admin = group["admin_user_id"] == user_id
        members = fetch_members(conn, group_id, "active")
        order_set = bool(members) and all(m["payout_position"] is not None for m in members)
        if order_set:
            members.sort(key=lambda m: m["payout_position"])
        rounds = fetch_rounds(conn, group_id)
        next_cycle = conn.execute("SELECT id FROM savings_groups WHERE previous_group_id = ?", (group_id,)).fetchone()
        return {
            "next_cycle_id": next_cycle["id"] if next_cycle else None,
            "group": dict(group),
            "members": members,
            "pending": fetch_members(conn, group_id, "pending") if is_admin else [],
            "is_admin": is_admin,
            "viewer_user_id": user_id,
            "order_set": order_set,
            "round_count": len(rounds),
            "current_round": next((r for r in rounds if r["status"] == "open"), None),
        }
