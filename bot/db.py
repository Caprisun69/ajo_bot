"""SQLite access and schema migrations.

Each item in MIGRATIONS is applied once, in order. SQLite's built-in
`user_version` records how many have been applied, so adding a feature later
means appending a new script here, never editing an old one.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = [
    # --- version 1: users, groups, members, audit log (Sprint 1) ---
    """
    CREATE TABLE users (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_id  INTEGER NOT NULL UNIQUE,
        name         TEXT NOT NULL,
        username     TEXT,
        created_at   TEXT NOT NULL
    );

    CREATE TABLE savings_groups (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        name              TEXT NOT NULL,
        admin_user_id     INTEGER NOT NULL REFERENCES users(id),
        contribution_kobo INTEGER NOT NULL CHECK (contribution_kobo > 0),
        frequency         TEXT NOT NULL CHECK (frequency IN ('daily', 'weekly', 'monthly')),
        max_members       INTEGER NOT NULL CHECK (max_members >= 2),
        start_date        TEXT NOT NULL,
        invite_code       TEXT NOT NULL UNIQUE,
        status            TEXT NOT NULL DEFAULT 'forming'
                          CHECK (status IN ('forming', 'active', 'completed')),
        created_at        TEXT NOT NULL
    );

    CREATE TABLE members (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id        INTEGER NOT NULL REFERENCES savings_groups(id),
        user_id         INTEGER NOT NULL REFERENCES users(id),
        status          TEXT NOT NULL
                        CHECK (status IN ('pending', 'active', 'rejected', 'removed')),
        payout_position INTEGER,
        created_at      TEXT NOT NULL,
        UNIQUE (group_id, user_id)
    );

    CREATE TABLE audit_log (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        at             TEXT NOT NULL,
        actor_user_id  INTEGER REFERENCES users(id),
        group_id       INTEGER REFERENCES savings_groups(id),
        action         TEXT NOT NULL,
        details        TEXT
    );

    CREATE INDEX idx_members_group ON members (group_id, status);
    CREATE INDEX idx_members_user  ON members (user_id);
    CREATE INDEX idx_audit_group   ON audit_log (group_id);
    """,
    # --- version 2: payout order and rounds (Sprint 2) ---
    """
    ALTER TABLE savings_groups ADD COLUMN order_method TEXT;   -- 'random' or 'manual'
    ALTER TABLE savings_groups ADD COLUMN started_at   TEXT;

    CREATE TABLE rounds (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id            INTEGER NOT NULL REFERENCES savings_groups(id),
        round_no            INTEGER NOT NULL,
        due_date            TEXT NOT NULL,
        recipient_member_id INTEGER NOT NULL REFERENCES members(id),
        status              TEXT NOT NULL DEFAULT 'upcoming'
                            CHECK (status IN ('upcoming', 'open', 'closed')),
        UNIQUE (group_id, round_no)
    );
    CREATE INDEX idx_rounds_group ON rounds (group_id, round_no);
    """,
    # --- version 3: contributions (Sprint 3) ---
    """
    CREATE TABLE contributions (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id            INTEGER NOT NULL REFERENCES rounds(id),
        member_id           INTEGER NOT NULL REFERENCES members(id),
        amount_kobo         INTEGER NOT NULL CHECK (amount_kobo > 0),
        status              TEXT NOT NULL CHECK (status IN ('reported', 'confirmed', 'rejected')),
        reported_at         TEXT NOT NULL,
        decided_at          TEXT,
        decided_by_user_id  INTEGER REFERENCES users(id)
    );
    CREATE INDEX idx_contributions_round ON contributions (round_id, member_id);
    -- A member can have only one live payment (waiting or confirmed) per round.
    -- Rejected ones do not count, so a member can report again after a rejection.
    CREATE UNIQUE INDEX uq_contribution_live ON contributions (round_id, member_id)
        WHERE status IN ('reported', 'confirmed');
    """,
    # --- version 4: payouts and finished groups (Sprint 4) ---
    """
    ALTER TABLE savings_groups ADD COLUMN completed_at TEXT;

    CREATE TABLE payouts (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id            INTEGER NOT NULL REFERENCES rounds(id),
        recipient_member_id INTEGER NOT NULL REFERENCES members(id),
        amount_kobo         INTEGER NOT NULL CHECK (amount_kobo > 0),
        expected_kobo       INTEGER NOT NULL CHECK (expected_kobo > 0),
        status              TEXT NOT NULL
                            CHECK (status IN ('recorded', 'received', 'disputed', 'voided')),
        recorded_at         TEXT NOT NULL,
        recorded_by_user_id INTEGER NOT NULL REFERENCES users(id),
        responded_at        TEXT
    );
    CREATE INDEX idx_payouts_round ON payouts (round_id);
    -- One live payout per round. A voided one does not count, so it can be recorded again.
    CREATE UNIQUE INDEX uq_payout_live ON payouts (round_id)
        WHERE status IN ('recorded', 'received', 'disputed');
    """,
    # --- version 5: remember which reminders were sent (Sprint 5) ---
    """
    CREATE TABLE reminders_sent (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL REFERENCES rounds(id),
        user_id  INTEGER NOT NULL REFERENCES users(id),
        kind     TEXT NOT NULL,
        sent_at  TEXT NOT NULL,
        UNIQUE (round_id, user_id, kind)
    );
    """,
    # --- version 6: how members pay (shown by the "How to pay" button) ---
    """
    ALTER TABLE savings_groups ADD COLUMN payment_details TEXT;
    """,
    # --- version 7: receipts, corrections and new cycles (Sprint 6) ---
    """
    ALTER TABLE contributions ADD COLUMN source            TEXT NOT NULL DEFAULT 'manual';  -- 'receipt' | 'admin' | 'manual' (older records)
    ALTER TABLE contributions ADD COLUMN receipt_file_id   TEXT;   -- Telegram's id for the uploaded receipt
    ALTER TABLE contributions ADD COLUMN receipt_unique_id TEXT;   -- used to spot the same image being sent twice
    ALTER TABLE contributions ADD COLUMN receipt_kind      TEXT;   -- 'photo' or 'document'
    ALTER TABLE contributions ADD COLUMN note              TEXT;   -- why it was rejected or corrected
    CREATE INDEX idx_contributions_receipt ON contributions (receipt_unique_id);

    ALTER TABLE savings_groups ADD COLUMN cycle_no          INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE savings_groups ADD COLUMN previous_group_id INTEGER REFERENCES savings_groups(id);
    """,
    # --- version 8: the admin can attach a receipt to a payout ---
    """
    ALTER TABLE payouts ADD COLUMN receipt_file_id   TEXT;
    ALTER TABLE payouts ADD COLUMN receipt_unique_id TEXT;
    ALTER TABLE payouts ADD COLUMN receipt_kind      TEXT;
    CREATE INDEX idx_payouts_receipt ON payouts (receipt_unique_id);
    """,

    # --- version 9: member payout account details (private, group-scoped) ---
    """
    CREATE TABLE member_payout_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL REFERENCES savings_groups(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        bank_name TEXT NOT NULL,
        account_name TEXT NOT NULL,
        account_number TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (group_id, user_id)
    );
    CREATE INDEX idx_payout_accounts_group ON member_payout_accounts(group_id);
    """,
]


class Database:
    def __init__(self, path: str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def transaction(self):
        """Commit if the block succeeds, roll everything back if it raises."""
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _migrate(self) -> None:
        conn = self.connect()
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
                conn.executescript(script)
                conn.execute(f"PRAGMA user_version = {number}")
            conn.commit()
        finally:
            conn.close()
