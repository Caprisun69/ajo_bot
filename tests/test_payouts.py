import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from bot.db import MIGRATIONS, Database
from bot.errors import ServiceError
from bot.services import contributions, groups, payouts, rotation, users
from tests.helpers import fake_receipt

TODAY = date(2026, 10, 8)
START = TODAY + timedelta(days=2)
AMOUNT = 500_000


class PayoutTestCase(unittest.TestCase):
    """Started group. Order: Bola, Chidi, Dami, Admin. Round 1 (collector Bola) is open."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.admin = users.get_or_create_user(self.db, 100, "Admin A")
        self.bola = users.get_or_create_user(self.db, 101, "Bola")
        self.chidi = users.get_or_create_user(self.db, 102, "Chidi")
        self.dami = users.get_or_create_user(self.db, 103, "Dami")
        self.outsider = users.get_or_create_user(self.db, 104, "Outsider")
        self.group = groups.create_group(self.db, self.admin["id"], "Market Ajo", AMOUNT, "weekly", 10, START, today=TODAY)
        self.gid = self.group["id"]
        self.members = {}
        for user in (self.bola, self.chidi, self.dami):
            member = groups.request_to_join(self.db, user["id"], self.group["invite_code"])["member"]
            groups.decide_join(self.db, self.admin["id"], member["id"], True)
            self.members[user["id"]] = member["id"]
        admin_member = groups.list_members(self.db, self.gid)[0]["member_id"]
        self.members[self.admin["id"]] = admin_member
        rotation.set_order(self.db, self.admin["id"], self.gid,
                           [self.members[u["id"]] for u in (self.bola, self.chidi, self.dami, self.admin)])
        rotation.start_group(self.db, self.admin["id"], self.gid, today=TODAY)

    # helpers --------------------------------------------------------------
    def pay(self, user):
        """User reports and (unless admin) the admin confirms."""
        result = contributions.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())
        if not result["auto_confirmed"]:
            contributions.decide_contribution(self.db, self.admin["id"], result["contribution"]["id"], True)

    def pay_all(self, skip=()):
        for user in (self.admin, self.bola, self.chidi, self.dami):
            if user["id"] not in [s["id"] for s in skip]:
                self.pay(user)

    def record(self):
        return payouts.record_payout(self.db, self.admin["id"], self.gid)

    def full_round(self, collector):
        """Everyone pays, admin records, collector confirms."""
        self.pay_all()
        result = self.record()
        if result["advance"] is None:
            result = payouts.respond_to_payout(self.db, collector["id"], result["payout"]["id"], True)
        return result

    def group_row(self):
        with self.db.transaction() as conn:
            return dict(conn.execute("SELECT * FROM savings_groups WHERE id = ?", (self.gid,)).fetchone())

    def round_statuses(self):
        with self.db.transaction() as conn:
            return [r["status"] for r in conn.execute("SELECT status FROM rounds WHERE group_id = ? ORDER BY round_no", (self.gid,))]

    def audit_actions(self):
        with self.db.transaction() as conn:
            return [r["action"] for r in conn.execute("SELECT action FROM audit_log ORDER BY id")]


class RecordTests(PayoutTestCase):
    def test_full_pool_is_recorded_and_waits_for_the_collector(self):
        self.pay_all()
        result = self.record()
        self.assertEqual(result["payout"]["status"], "recorded")
        self.assertEqual(result["payout"]["amount_kobo"], 4 * AMOUNT)
        self.assertEqual(result["short_kobo"], 0)
        self.assertEqual(result["recipient"]["name"], "Bola")
        self.assertEqual(result["recipient"]["telegram_id"], 101)
        self.assertIsNone(result["advance"])
        self.assertEqual(self.round_statuses(), ["open", "upcoming", "upcoming", "upcoming"])  # not closed yet
        self.assertIn("payout_recorded", self.audit_actions())

    def test_shortfall_pays_out_what_was_confirmed(self):
        self.pay_all(skip=[self.dami])
        preview = payouts.payout_preview(self.db, self.admin["id"], self.gid)
        self.assertEqual((preview["confirmed_count"], preview["total"]), (3, 4))
        self.assertEqual((preview["confirmed_kobo"], preview["expected_kobo"], preview["short_kobo"]),
                         (3 * AMOUNT, 4 * AMOUNT, AMOUNT))
        result = self.record()
        self.assertEqual((result["payout"]["amount_kobo"], result["payout"]["expected_kobo"]), (3 * AMOUNT, 4 * AMOUNT))
        self.assertEqual(result["short_kobo"], AMOUNT)

    def test_preview_changes_nothing(self):
        self.pay_all()
        payouts.payout_preview(self.db, self.admin["id"], self.gid)
        self.assertIsNone(payouts.current_payout(self.db, self.admin["id"], self.gid))

    def test_refusals(self):
        with self.assertRaisesRegex(ServiceError, "No payments have been confirmed"):
            self.record()
        contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=fake_receipt())
        self.pay(self.chidi)
        with self.assertRaisesRegex(ServiceError, "still waiting for your confirmation"):
            self.record()
        for person in (self.bola, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                payouts.record_payout(self.db, person["id"], self.gid)
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, START, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "not started"):
            payouts.record_payout(self.db, self.admin["id"], forming["id"])

    def test_cannot_record_twice(self):
        self.pay_all()
        self.record()
        with self.assertRaisesRegex(ServiceError, "already recorded"):
            self.record()

    def test_database_itself_allows_one_live_payout_per_round(self):
        self.pay_all()
        first = self.record()["payout"]
        with self.db.transaction() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO payouts (round_id, recipient_member_id, amount_kobo, expected_kobo, status, recorded_at, recorded_by_user_id) "
                    "VALUES (?, ?, 1, 1, 'recorded', 'x', ?)", (first["round_id"], first["recipient_member_id"], self.admin["id"]))


class RespondTests(PayoutTestCase):
    def test_collector_confirms_and_the_next_round_opens(self):
        self.pay_all()
        payout_id = self.record()["payout"]["id"]
        result = payouts.respond_to_payout(self.db, self.bola["id"], payout_id, True)

        self.assertEqual(result["payout"]["status"], "received")
        advance = result["advance"]
        self.assertFalse(advance["completed"])
        self.assertEqual(advance["closed_round_no"], 1)
        self.assertEqual(advance["next_round"]["round_no"], 2)
        self.assertEqual(advance["next_round"]["collector"], "Chidi")
        self.assertEqual(advance["next_round"]["due_date"], (START + timedelta(weeks=1)).isoformat())
        self.assertEqual(len(advance["members"]), 4)
        self.assertEqual(self.round_statuses(), ["closed", "open", "upcoming", "upcoming"])
        for action in ("payout_received", "round_closed", "round_opened"):
            self.assertIn(action, self.audit_actions())

    def test_round_two_works_and_round_one_is_sealed(self):
        self.pay_all(skip=[self.dami])
        payout_id = self.record()["payout"]["id"]
        payouts.respond_to_payout(self.db, self.bola["id"], payout_id, True)
        view = contributions.round_status(self.db, self.admin["id"], self.gid)
        self.assertEqual(view["round"]["round_no"], 2)
        self.assertEqual(view["confirmed_count"], 0)
        self.assertEqual(view["collector"], "Chidi")
        result = contributions.report_contribution(self.db, self.dami["id"], self.gid, receipt=fake_receipt())
        self.assertEqual(result["round"]["round_no"], 2)
        with self.db.transaction() as conn:  # an old report in the closed round can no longer be decided
            conn.execute("INSERT INTO contributions (round_id, member_id, amount_kobo, status, reported_at) "
                         "SELECT id, ?, 1, 'reported', 'x' FROM rounds WHERE group_id = ? AND round_no = 1",
                         (self.members[self.dami["id"]], self.gid))
            old = conn.execute("SELECT id FROM contributions WHERE amount_kobo = 1").fetchone()["id"]
        with self.assertRaisesRegex(ServiceError, "already closed"):
            contributions.decide_contribution(self.db, self.admin["id"], old, True)

    def test_collector_says_no_and_nothing_moves(self):
        self.pay_all()
        payout_id = self.record()["payout"]["id"]
        result = payouts.respond_to_payout(self.db, self.bola["id"], payout_id, False)
        self.assertEqual(result["payout"]["status"], "disputed")
        self.assertIsNone(result["advance"])
        self.assertEqual(result["admin"]["telegram_id"], 100)
        self.assertEqual(self.round_statuses()[0], "open")
        with self.assertRaisesRegex(ServiceError, "did not receive"):
            self.record()

    def test_only_the_collector_can_answer_and_only_once(self):
        self.pay_all()
        payout_id = self.record()["payout"]["id"]
        for person in (self.chidi, self.admin, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the member collecting"):
                payouts.respond_to_payout(self.db, person["id"], payout_id, True)
        payouts.respond_to_payout(self.db, self.bola["id"], payout_id, False)
        with self.assertRaisesRegex(ServiceError, "already been answered"):
            payouts.respond_to_payout(self.db, self.bola["id"], payout_id, True)
        with self.assertRaisesRegex(ServiceError, "could not be found"):
            payouts.respond_to_payout(self.db, self.bola["id"], 9999, True)


class AdminOverrideTests(PayoutTestCase):
    def test_admin_can_mark_received_when_the_collector_is_silent_or_disputed(self):
        for dispute_first in (False, True):
            with self.subTest(dispute_first=dispute_first):
                self.setUp()
                self.pay_all()
                payout_id = self.record()["payout"]["id"]
                if dispute_first:
                    payouts.respond_to_payout(self.db, self.bola["id"], payout_id, False)
                result = payouts.confirm_on_behalf(self.db, self.admin["id"], payout_id)
                self.assertEqual(result["payout"]["status"], "received")
                self.assertEqual(result["advance"]["next_round"]["round_no"], 2)
                self.assertIn("payout_confirmed_by_admin", self.audit_actions())

    def test_only_the_admin_can_override_and_not_after_it_is_final(self):
        self.pay_all()
        payout_id = self.record()["payout"]["id"]
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            payouts.confirm_on_behalf(self.db, self.bola["id"], payout_id)
        payouts.confirm_on_behalf(self.db, self.admin["id"], payout_id)
        with self.assertRaisesRegex(ServiceError, "cannot be changed"):
            payouts.confirm_on_behalf(self.db, self.admin["id"], payout_id)
        with self.assertRaisesRegex(ServiceError, "cannot be voided"):
            payouts.void_payout(self.db, self.admin["id"], payout_id)

    def test_void_lets_the_admin_record_again(self):
        self.pay_all()
        first = self.record()["payout"]["id"]
        payouts.respond_to_payout(self.db, self.bola["id"], first, False)
        result = payouts.void_payout(self.db, self.admin["id"], first)
        self.assertEqual(result["payout"]["status"], "voided")
        self.assertIsNone(payouts.current_payout(self.db, self.admin["id"], self.gid))
        second = self.record()["payout"]
        self.assertNotEqual(second["id"], first)
        self.assertEqual(second["status"], "recorded")

    def test_void_is_admin_only(self):
        self.pay_all()
        payout_id = self.record()["payout"]["id"]
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            payouts.void_payout(self.db, self.bola["id"], payout_id)
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            payouts.payout_details(self.db, self.bola["id"], payout_id)
        self.assertEqual(payouts.payout_details(self.db, self.admin["id"], payout_id)["recipient"]["name"], "Bola")


class FullCycleTests(PayoutTestCase):
    def test_admin_as_last_collector_confirms_instantly_and_the_group_completes(self):
        self.full_round(self.bola)
        self.full_round(self.chidi)
        self.full_round(self.dami)
        self.assertEqual(self.round_statuses(), ["closed", "closed", "closed", "open"])
        self.pay_all()
        result = self.record()  # admin collects round 4
        self.assertEqual(result["payout"]["status"], "received")
        self.assertTrue(result["advance"]["completed"])
        self.assertIsNone(result["advance"]["next_round"])
        self.assertEqual(self.round_statuses(), ["closed"] * 4)
        group = self.group_row()
        self.assertEqual(group["status"], "completed")
        self.assertIsNotNone(group["completed_at"])
        self.assertIn("group_completed", self.audit_actions())

    def test_everything_is_locked_after_completion(self):
        for collector in (self.bola, self.chidi, self.dami):
            self.full_round(collector)
        self.pay_all()
        self.record()
        with self.assertRaisesRegex(ServiceError, "finished"):
            contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=fake_receipt())
        with self.assertRaisesRegex(ServiceError, "finished"):
            payouts.record_payout(self.db, self.admin["id"], self.gid)
        with self.assertRaisesRegex(ServiceError, "already started"):
            groups.request_to_join(self.db, self.outsider["id"], self.group["invite_code"])
        self.assertIsNone(payouts.current_payout(self.db, self.admin["id"], self.gid))

    def test_schedule_shows_what_each_round_paid_out(self):
        self.pay_all(skip=[self.dami])
        payouts.respond_to_payout(self.db, self.bola["id"], self.record()["payout"]["id"], True)
        rounds = rotation.get_schedule(self.db, self.gid, self.dami["id"])["rounds"]
        self.assertEqual([r["status"] for r in rounds], ["closed", "open", "upcoming", "upcoming"])
        self.assertEqual([r["payout_kobo"] for r in rounds], [3 * AMOUNT, None, None, None])

    def test_every_payout_step_is_in_the_audit_log_in_order(self):
        self.pay_all()
        self.record()
        payouts.respond_to_payout(self.db, self.bola["id"], payouts.current_payout(self.db, self.admin["id"], self.gid)["payout_id"], True)
        actions = self.audit_actions()
        self.assertEqual([a for a in actions if a.startswith(("payout", "round"))],
                         ["payout_recorded", "payout_received", "round_closed", "round_opened"])
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM audit_log WHERE action = 'payout_recorded'").fetchone()
        details = json.loads(row["details"])
        self.assertEqual((details["amount_kobo"], details["expected_kobo"]), (4 * AMOUNT, 4 * AMOUNT))


class ViewTests(PayoutTestCase):
    def test_current_payout_is_visible_to_members_only(self):
        self.pay_all()
        self.record()
        seen = payouts.current_payout(self.db, self.dami["id"], self.gid)
        self.assertEqual((seen["status"], seen["recipient_name"], seen["round_no"]), ("recorded", "Bola", 1))
        self.assertEqual(seen["recipient_user_id"], self.bola["id"])
        with self.assertRaisesRegex(ServiceError, "not a member"):
            payouts.current_payout(self.db, self.outsider["id"], self.gid)
        with self.assertRaisesRegex(ServiceError, "not a member"):
            payouts.current_payout(self.db, self.admin["id"], 9999)


class PayoutReceiptTests(PayoutTestCase):
    RECEIPT = {"file_id": "PAY-F1", "unique_id": "PAY-U1", "kind": "photo"}

    def test_a_receipt_is_stored_and_returned(self):
        self.pay_all()
        result = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)
        self.assertEqual(result["receipt"], self.RECEIPT)
        self.assertEqual(result["payout"]["receipt_unique_id"], "PAY-U1")
        self.assertIsNone(result["duplicate_of"])
        self.assertTrue(payouts.current_payout(self.db, self.admin["id"], self.gid)["has_receipt"])
        with self.db.transaction() as conn:
            details = json.loads(conn.execute("SELECT details FROM audit_log WHERE action = 'payout_recorded'").fetchone()["details"])
        self.assertTrue(details["receipt"])
        self.assertNotIn("PAY-U1", json.dumps(details))  # the file ids are not copied into the log

    def test_a_receipt_is_optional(self):
        self.pay_all()
        result = self.record()
        self.assertIsNone(result["receipt"])
        self.assertFalse(payouts.current_payout(self.db, self.admin["id"], self.gid)["has_receipt"])

    def test_a_bad_receipt_is_refused_and_nothing_is_recorded(self):
        self.pay_all()
        for bad in ({}, {"file_id": "F"}, {"file_id": "F", "unique_id": "U", "kind": "video"}, "screenshot"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ServiceError, "screenshot"):
                    payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=bad)
        self.assertIsNone(payouts.current_payout(self.db, self.admin["id"], self.gid))

    def test_the_same_image_used_for_another_round_is_flagged(self):
        self.pay_all()
        first = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)
        payouts.respond_to_payout(self.db, self.bola["id"], first["payout"]["id"], True)
        self.pay_all()
        second = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)
        self.assertEqual((second["duplicate_of"]["round_no"], second["duplicate_of"]["status"]), (1, "received"))
        other = payouts.get_payout_receipt(self.db, self.chidi["id"], second["payout"]["id"])
        self.assertEqual(other["duplicate_of"]["round_no"], 1)

    def test_a_voided_payouts_receipt_still_counts_as_used(self):
        self.pay_all()
        first = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)
        payouts.void_payout(self.db, self.admin["id"], first["payout"]["id"])
        again = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)
        self.assertEqual(again["duplicate_of"]["status"], "voided")

    def test_only_the_admin_and_the_collector_can_open_the_receipt(self):
        self.pay_all()
        payout_id = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)["payout"]["id"]
        for person in (self.admin, self.bola):  # Bola is the collector of round 1
            seen = payouts.get_payout_receipt(self.db, person["id"], payout_id)
            self.assertEqual((seen["receipt"], seen["round_no"], seen["recipient"]["name"]), (self.RECEIPT, 1, "Bola"))
        for person in (self.chidi, self.dami, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin and the member collecting"):
                payouts.get_payout_receipt(self.db, person["id"], payout_id)
        with self.assertRaisesRegex(ServiceError, "could not be found"):
            payouts.get_payout_receipt(self.db, self.admin["id"], 9999)

    def test_a_payout_without_a_receipt_opens_as_none(self):
        self.pay_all()
        payout_id = self.record()["payout"]["id"]
        self.assertIsNone(payouts.get_payout_receipt(self.db, self.bola["id"], payout_id)["receipt"])

    def test_the_collector_can_still_answer_after_a_receipt_was_attached(self):
        self.pay_all()
        payout_id = payouts.record_payout(self.db, self.admin["id"], self.gid, receipt=self.RECEIPT)["payout"]["id"]
        result = payouts.respond_to_payout(self.db, self.bola["id"], payout_id, True)
        self.assertEqual(result["receipt"], self.RECEIPT)
        self.assertEqual(self.round_statuses()[:2], ["closed", "open"])


class UpgradeTests(unittest.TestCase):
    def test_sprint_3_database_upgrades_to_payouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            for script in MIGRATIONS[:3]:  # exactly what Sprint 3 created
                conn.executescript(script)
            conn.execute("PRAGMA user_version = 3")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.commit()
            conn.close()
            db = Database(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                self.assertEqual(conn.execute("SELECT name FROM users").fetchone()["name"], "Old User")
                conn.execute("SELECT * FROM payouts").fetchall()
                conn.execute("SELECT completed_at FROM savings_groups").fetchall()

    def test_sprint_6_database_gets_payout_receipt_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            for script in MIGRATIONS[:7]:
                conn.executescript(script)
            conn.execute("PRAGMA user_version = 7")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.execute(
                "INSERT INTO savings_groups (name, admin_user_id, contribution_kobo, frequency, max_members, "
                "start_date, invite_code, created_at) VALUES ('Old Group', 1, 1000, 'weekly', 5, '2026-12-01', 'abc12345', 'x')")
            conn.execute("INSERT INTO members (group_id, user_id, status, created_at) VALUES (1, 1, 'active', 'x')")
            conn.execute("INSERT INTO rounds (group_id, round_no, due_date, recipient_member_id, status) VALUES (1, 1, '2026-12-01', 1, 'open')")
            conn.execute("INSERT INTO payouts (round_id, recipient_member_id, amount_kobo, expected_kobo, status, recorded_at, recorded_by_user_id) "
                         "VALUES (1, 1, 1000, 1000, 'received', 'x', 1)")
            conn.commit()
            conn.close()
            db = Database(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                row = conn.execute("SELECT amount_kobo, receipt_file_id, receipt_unique_id, receipt_kind FROM payouts").fetchone()
                self.assertEqual(tuple(row), (1000, None, None, None))


if __name__ == "__main__":
    unittest.main()
