"""Payout order and starting a group (Sprint 2).

Before a group starts, the admin fixes the order in which members collect the pot,
either by a random draw or by choosing it. Starting the group locks the member list
and creates one round per member, each with a due date and a collector.
"""
from __future__ import annotations

import calendar
import secrets
from datetime import date, timedelta

from bot.db import Database
from bot.errors import ServiceError
from bot.services import groups
from bot.services.audit import log_action
from bot.utils import local_today, now_iso


# -------------------------------------------------------------- dates
def add_months(start: date, months: int) -> date:
    """Add whole months, keeping the day where possible (31 Jan + 1 month = 28/29 Feb)."""
    index = start.month - 1 + months
    year, month = start.year + index // 12, index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def due_date(first_due: date, frequency: str, index: int) -> date:
    """Due date of round number `index + 1`. Always counted from the first date, so one
    short month does not shift every later date."""
    if frequency == "daily":
        return first_due + timedelta(days=index)
    if frequency == "weekly":
        return first_due + timedelta(weeks=index)
    if frequency == "monthly":
        return add_months(first_due, index)
    raise ValueError(f"Unknown frequency: {frequency}")


# ----------------------------------------------------------- checks
def _require_forming(group) -> None:
    if group["status"] != "forming":
        raise ServiceError("This group has already started, so the order cannot be changed.")


def _active_members(conn, group_id: int) -> list[dict]:
    members = groups.fetch_members(conn, group_id, "active")
    if len(members) < groups.MIN_MEMBERS:
        raise ServiceError(f"You need at least {groups.MIN_MEMBERS} members first.")
    return members


def _apply_order(conn, group, ordered_member_ids: list[int], method: str, admin_user_id: int) -> list[dict]:
    for position, member_id in enumerate(ordered_member_ids, start=1):
        conn.execute("UPDATE members SET payout_position = ? WHERE id = ?", (position, member_id))
    conn.execute("UPDATE savings_groups SET order_method = ? WHERE id = ?", (method, group["id"]))
    log_action(conn, admin_user_id, "order_drawn" if method == "random" else "order_set",
               group["id"], {"order": ordered_member_ids})
    members = groups.fetch_members(conn, group["id"], "active")
    return sorted(members, key=lambda m: m["payout_position"])


# ------------------------------------------------------------- order
def order_candidates(db: Database, admin_user_id: int, group_id: int) -> list[dict]:
    """Members the admin can put in order. Also the permission check for the manual flow."""
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        _require_forming(group)
        return _active_members(conn, group_id)


def draw_order(db: Database, admin_user_id: int, group_id: int, rng=None) -> list[dict]:
    """FR5: shuffle the members fairly. `rng` is only replaced in tests."""
    rng = rng or secrets.SystemRandom()
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        _require_forming(group)
        ids = [m["member_id"] for m in _active_members(conn, group_id)]
        rng.shuffle(ids)
        return _apply_order(conn, group, ids, "random", admin_user_id)


def set_order(db: Database, admin_user_id: int, group_id: int, ordered_member_ids: list[int]) -> list[dict]:
    """FR5: the admin chooses the order. It must list every active member exactly once."""
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        _require_forming(group)
        active_ids = [m["member_id"] for m in _active_members(conn, group_id)]
        if len(set(ordered_member_ids)) != len(ordered_member_ids) or sorted(ordered_member_ids) != sorted(active_ids):
            raise ServiceError("The order must include every member exactly once.")
        return _apply_order(conn, group, list(ordered_member_ids), "manual", admin_user_id)


# ------------------------------------------------------------- start
def _prepare_start(conn, admin_user_id: int, group_id: int, today: date):
    group = groups.get_group_as_admin(conn, group_id, admin_user_id)
    if group["status"] != "forming":
        raise ServiceError("This group has already started.")
    members = _active_members(conn, group_id)
    if group["order_method"] is None or any(m["payout_position"] is None for m in members):
        raise ServiceError("Set the payout order first: draw it randomly or choose it yourself.")
    members.sort(key=lambda m: m["payout_position"])
    first_due = max(date.fromisoformat(group["start_date"]), today)
    return group, members, first_due


def preview_start(db: Database, admin_user_id: int, group_id: int, today: date | None = None) -> dict:
    """What starting would do, without doing it (shown to the admin to confirm)."""
    with db.transaction() as conn:
        group, members, first_due = _prepare_start(conn, admin_user_id, group_id, today or local_today())
        dates = [due_date(first_due, group["frequency"], i) for i in range(len(members))]
        return {
            "group": dict(group),
            "members": members,
            "dates": dates,
            "pool_kobo": group["contribution_kobo"] * len(members),
        }


def start_group(db: Database, admin_user_id: int, group_id: int, today: date | None = None) -> dict:
    """Lock the group and create its rounds. Round 1 is open; the others are upcoming.

    If the planned start date has already passed, the first round is due today.
    Join requests that are still waiting are closed, and returned so people can be told.
    """
    with db.transaction() as conn:
        group, members, first_due = _prepare_start(conn, admin_user_id, group_id, today or local_today())
        closed_requests = groups.fetch_members(conn, group_id, "pending")
        conn.execute("UPDATE members SET status = 'rejected' WHERE group_id = ? AND status = 'pending'", (group_id,))
        for index, member in enumerate(members):
            conn.execute(
                "INSERT INTO rounds (group_id, round_no, due_date, recipient_member_id, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (group_id, index + 1, due_date(first_due, group["frequency"], index).isoformat(),
                 member["member_id"], "open" if index == 0 else "upcoming"),
            )
        conn.execute(
            "UPDATE savings_groups SET status = 'active', start_date = ?, started_at = ? WHERE id = ?",
            (first_due.isoformat(), now_iso(), group_id),
        )
        log_action(conn, admin_user_id, "group_started", group_id,
                   {"members": len(members), "first_due": first_due.isoformat()})
        return {
            "group": dict(conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()),
            "members": members,
            "rounds": groups.fetch_rounds(conn, group_id),
            "closed_requests": closed_requests,
        }


# ---------------------------------------------------------- schedule
def get_schedule(db: Database, group_id: int, user_id: int) -> dict:
    """Payout order and, once started, every round. Visible to active members only."""
    with db.transaction() as conn:
        group = conn.execute("SELECT * FROM savings_groups WHERE id = ?", (group_id,)).fetchone()
        membership = conn.execute(
            "SELECT status FROM members WHERE group_id = ? AND user_id = ?", (group_id, user_id)
        ).fetchone()
        if group is None or membership is None or membership["status"] != "active":
            raise ServiceError("You are not a member of this group.")
        members = groups.fetch_members(conn, group_id, "active")
        ordered = [m for m in members if m["payout_position"] is not None]
        ordered.sort(key=lambda m: m["payout_position"])
        return {
            "group": dict(group),
            "order": ordered if len(ordered) == len(members) else [],
            "rounds": groups.fetch_rounds(conn, group_id),
        }
