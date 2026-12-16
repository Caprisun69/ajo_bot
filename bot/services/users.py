from __future__ import annotations

from bot.db import Database
from bot.utils import now_iso


def get_or_create_user(db: Database, telegram_id: int, name: str, username: str | None = None) -> dict:
    """Register a Telegram user the first time we see them (FR1); keep their name fresh."""
    name = (name or "").strip() or "Unknown"
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO users (telegram_id, name, username, created_at) VALUES (?, ?, ?, ?)",
                (telegram_id, name, username, now_iso()),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        elif row["name"] != name or row["username"] != username:
            conn.execute("UPDATE users SET name = ?, username = ? WHERE id = ?", (name, username, row["id"]))
            row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        return dict(row)


def get_user(db: Database, user_id: int) -> dict | None:
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
