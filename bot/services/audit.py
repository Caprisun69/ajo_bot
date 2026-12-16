from __future__ import annotations

import json

from bot.utils import now_iso


def log_action(conn, actor_user_id, action, group_id=None, details=None) -> None:
    """Record who did what and when (requirement FR15). Runs inside the caller's transaction."""
    conn.execute(
        "INSERT INTO audit_log (at, actor_user_id, group_id, action, details) "
        "VALUES (?, ?, ?, ?, ?)",
        (now_iso(), actor_user_id, group_id, action, json.dumps(details) if details else None),
    )
