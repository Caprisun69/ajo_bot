"""Reminders, overdue flags and the defaulter list (Sprint 5).

Reminders are decided here and sent by the Telegram layer. Each reminder is recorded
in `reminders_sent` at the moment it is chosen, so a restart can never send the same
reminder twice (a message that fails to deliver is not retried, which is the safe choice).

Rules for members who have not paid the open round (neither reported nor confirmed):
  before   the day before the due date
  due      on the due date
  overdue1 one day after (and on any later day, if the bot was off)
  overdue3 three days after (and later)
Reminders are only sent between 08:00 and 20:00 local time. The admin gets a list of the
overdue members once at +1 day and again at +3 days.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from bot.db import Database
from bot.errors import ServiceError
from bot.services import contributions, groups
from bot.utils import local_now, local_today, now_iso

MEMBER_RULES = (("before", -1), ("due", 0), ("overdue1", 1), ("overdue3", 3))
ADMIN_RULES = (("admin_overdue1", 1), ("admin_overdue3", 3))
WINDOW_START_HOUR, WINDOW_END_HOUR = 8, 20


# ---------------------------------------------------------------- helpers
def _open_rounds(conn):
    return conn.execute(
        """
        SELECT r.*, g.name AS group_name, g.admin_user_id, g.contribution_kobo
        FROM rounds r JOIN savings_groups g ON g.id = r.group_id
        WHERE g.status = 'active' AND r.status = 'open'
        ORDER BY r.id
        """
    ).fetchall()


def _unpaid_members(conn, round_id: int, group_id: int):
    """Active members with no waiting or confirmed payment in this round."""
    return conn.execute(
        """
        SELECT m.id AS member_id, u.id AS user_id, u.name, u.telegram_id
        FROM members m JOIN users u ON u.id = m.user_id
        WHERE m.group_id = ? AND m.status = 'active'
          AND NOT EXISTS (SELECT 1 FROM contributions c
                          WHERE c.round_id = ? AND c.member_id = m.id AND c.status IN ('reported', 'confirmed'))
        ORDER BY m.id
        """,
        (group_id, round_id),
    ).fetchall()


def _claim(conn, round_id: int, user_id: int, kind: str, now: str) -> bool:
    """Record a reminder as sent. False if it had already been sent."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO reminders_sent (round_id, user_id, kind, sent_at) VALUES (?, ?, ?, ?)",
        (round_id, user_id, kind, now),
    )
    return cur.rowcount == 1


def _claim_latest(conn, round_id: int, user_id: int, rules, due: date, today: date, now: str) -> str | None:
    """Claim every reminder that is due today, but report only the latest one, so someone is
    never sent three messages at once after the bot was off."""
    eligible = []
    for kind, offset in rules:
        target = due + timedelta(days=offset)
        if (today == target) if offset <= 0 else (today >= target):
            eligible.append(kind)
    fresh = [kind for kind in eligible if _claim(conn, round_id, user_id, kind, now)]
    return fresh[-1] if fresh else None


def _round_count(conn, group_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM rounds WHERE group_id = ?", (group_id,)).fetchone()[0]


def _base(conn, rnd) -> dict:
    return {"group_id": rnd["group_id"], "group_name": rnd["group_name"], "round_no": rnd["round_no"],
            "round_count": _round_count(conn, rnd["group_id"]), "due_date": rnd["due_date"],
            "amount_kobo": rnd["contribution_kobo"]}


# ------------------------------------------------------------ automatic
def claim_due_reminders(db: Database, now_utc: datetime | None = None) -> list[dict]:
    """Reminders that should go out right now. Call this regularly; it is safe to call often."""
    local = local_now(now_utc)
    if not WINDOW_START_HOUR <= local.hour < WINDOW_END_HOUR:
        return []
    today, now, out = local.date(), now_iso(), []
    with db.transaction() as conn:
        for rnd in _open_rounds(conn):
            due = date.fromisoformat(rnd["due_date"])
            unpaid = _unpaid_members(conn, rnd["id"], rnd["group_id"])
            base = _base(conn, rnd)
            for m in unpaid:
                kind = _claim_latest(conn, rnd["id"], m["user_id"], MEMBER_RULES, due, today, now)
                if kind:
                    out.append({**base, "type": "member", "kind": kind, "user_id": m["user_id"],
                                "telegram_id": m["telegram_id"], "days_to_due": (due - today).days,
                                "days_overdue": max(0, (today - due).days)})
            if unpaid and today > due:
                kind = _claim_latest(conn, rnd["id"], rnd["admin_user_id"], ADMIN_RULES, due, today, now)
                if kind:
                    admin = conn.execute("SELECT * FROM users WHERE id = ?", (rnd["admin_user_id"],)).fetchone()
                    out.append({**base, "type": "admin", "kind": kind, "user_id": admin["id"],
                                "telegram_id": admin["telegram_id"], "names": [m["name"] for m in unpaid],
                                "days_overdue": (today - due).days})
    return out


# --------------------------------------------------------------- manual
def claim_manual_reminders(db: Database, admin_user_id: int, group_id: int,
                           now_utc: datetime | None = None) -> dict:
    """The admin chases everyone who has not paid yet. Each member can be nudged once per
    day per round, so the button cannot be used to spam people."""
    today, now = local_today(now_utc), now_iso()
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        rnd = contributions.open_round(conn, group)
        rnd = conn.execute(
            "SELECT r.*, g.name AS group_name, g.admin_user_id, g.contribution_kobo "
            "FROM rounds r JOIN savings_groups g ON g.id = r.group_id WHERE r.id = ?", (rnd["id"],)
        ).fetchone()
        due = date.fromisoformat(rnd["due_date"])
        base = _base(conn, rnd)
        targets = [m for m in _unpaid_members(conn, rnd["id"], group_id) if m["user_id"] != admin_user_id]
        sent, already = [], 0
        for m in targets:
            if _claim(conn, rnd["id"], m["user_id"], f"manual-{today.isoformat()}", now):
                sent.append({**base, "type": "member", "kind": "manual", "user_id": m["user_id"],
                             "telegram_id": m["telegram_id"], "days_to_due": (due - today).days,
                             "days_overdue": max(0, (today - due).days)})
            else:
                already += 1
        return {"reminders": sent, "already_reminded": already, "unpaid_count": len(targets)}


# ----------------------------------------------------------- defaulters
def defaulters(db: Database, admin_user_id: int, group_id: int, now_utc: datetime | None = None) -> dict:
    """Who is overdue now, and who missed a round that has already closed. Admin only."""
    today = local_today(now_utc)
    with db.transaction() as conn:
        group = groups.get_group_as_admin(conn, group_id, admin_user_id)
        if group["status"] == "forming":
            raise ServiceError("This group has not started yet.")
        rounds = groups.fetch_rounds(conn, group_id)
        current = next((r for r in rounds if r["status"] == "open"), None)

        overdue = []
        if current is not None:
            due = date.fromisoformat(current["due_date"])
            if today > due:
                overdue = [{"member_id": m["member_id"], "user_id": m["user_id"], "name": m["name"],
                            "days_overdue": (today - due).days}
                           for m in _unpaid_members(conn, current["round_id"], group_id)]

        members = groups.fetch_members(conn, group_id, "active")
        missed: dict[int, dict] = {}
        for r in rounds:
            if r["status"] != "closed":
                continue
            paid = {row["member_id"] for row in conn.execute(
                "SELECT member_id FROM contributions WHERE round_id = ? AND status = 'confirmed'", (r["round_id"],))}
            for m in members:
                if m["member_id"] not in paid:
                    missed.setdefault(m["member_id"], {"name": m["name"], "rounds": []})["rounds"].append(r["round_no"])
        return {"group": dict(group), "round": current, "overdue": overdue, "missed": list(missed.values())}
