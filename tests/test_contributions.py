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


class ContributionTestCase(unittest.TestCase):
    """A started group: admin + Bola, Chidi, Dami; round 1 is open."""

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
        self.members = {}
        for user in (self.bola, self.chidi, self.dami):
            member = groups.request_to_join(self.db, user["id"], self.group["invite_code"])["member"]
            groups.decide_join(self.db, self.admin["id"], member["id"], True)
            self.members[user["id"]] = member["id"]
        admin_member = groups.list_members(self.db, self.group["id"])[0]["member_id"]
        self.members[self.admin["id"]] = admin_member
        rotation.set_order(self.db, self.admin["id"], self.group["id"],  # Bola collects round 1, the admin last
                           [self.members[u["id"]] for u in (self.bola, self.chidi, self.dami, self.admin)])
        rotation.start_group(self.db, self.admin["id"], self.group["id"], today=TODAY)
        self.gid = self.group["id"]

    def report(self, user):
        return contributions.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())

    def audit_actions(self):
        with self.db.transaction() as conn:
            return [r["action"] for r in conn.execute("SELECT action FROM audit_log ORDER BY id")]

    def status_of(self, user_id):
        view = contributions.round_status(self.db, self.admin["id"], self.gid)
        return next(r["state"] for r in view["rows"] if r["user_id"] == user_id)


class ReportTests(ContributionTestCase):
    def test_member_reports_and_it_waits_for_the_admin(self):
        result = self.report(self.bola)
        self.assertEqual(result["contribution"]["status"], "reported")
        self.assertEqual(result["contribution"]["amount_kobo"], AMOUNT)
        self.assertEqual(result["round"]["round_no"], 1)
        self.assertEqual(result["admin"]["telegram_id"], 100)
        self.assertEqual(result["user"]["name"], "Bola")
        self.assertFalse(result["auto_confirmed"])
        self.assertEqual(self.status_of(self.bola["id"]), "reported")
        self.assertIn("contribution_reported", self.audit_actions())

    def test_admin_payment_is_confirmed_immediately(self):
        result = self.report(self.admin)
        self.assertTrue(result["auto_confirmed"])
        self.assertEqual(result["contribution"]["status"], "confirmed")
        self.assertEqual(result["contribution"]["decided_by_user_id"], self.admin["id"])
        self.assertIn("contribution_recorded", self.audit_actions())

    def test_cannot_report_twice(self):
        self.report(self.bola)
        with self.assertRaisesRegex(ServiceError, "waiting for the admin"):
            self.report(self.bola)
        contribution_id = self.report(self.chidi)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], contribution_id, True)
        with self.assertRaisesRegex(ServiceError, "already confirmed"):
            self.report(self.chidi)

    def test_database_itself_refuses_two_live_payments(self):
        self.report(self.bola)
        with self.db.transaction() as conn:
            first = conn.execute("SELECT * FROM contributions").fetchone()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO contributions (round_id, member_id, amount_kobo, status, reported_at) VALUES (?, ?, ?, 'confirmed', 'x')",
                    (first["round_id"], first["member_id"], AMOUNT),
                )

    def test_outsiders_and_members_of_unstarted_groups_cannot_report(self):
        with self.assertRaisesRegex(ServiceError, "not a member"):
            self.report(self.outsider)
        with self.assertRaisesRegex(ServiceError, "not a member"):
            contributions.report_contribution(self.db, self.bola["id"], 9999, receipt=fake_receipt())
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, START, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "not started"):
            contributions.report_contribution(self.db, self.admin["id"], forming["id"], receipt=fake_receipt())

    def test_removed_member_cannot_report_after_a_group_is_running(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE members SET status = 'removed' WHERE id = ?", (self.members[self.dami["id"]],))
        with self.assertRaisesRegex(ServiceError, "not a member"):
            self.report(self.dami)

    def test_preview_matches_without_writing(self):
        preview = contributions.payment_preview(self.db, self.bola["id"], self.gid)
        self.assertEqual((preview["amount_kobo"], preview["round"]["round_no"], preview["round_count"]), (AMOUNT, 1, 4))
        self.assertEqual(self.status_of(self.bola["id"]), "unpaid")
        self.report(self.bola)
        with self.assertRaisesRegex(ServiceError, "already"):
            contributions.payment_preview(self.db, self.bola["id"], self.gid)


class DecideTests(ContributionTestCase):
    def test_admin_confirms(self):
        cid = self.report(self.bola)["contribution"]["id"]
        result = contributions.decide_contribution(self.db, self.admin["id"], cid, True)
        self.assertEqual(result["contribution"]["status"], "confirmed")
        self.assertEqual(result["contribution"]["decided_by_user_id"], self.admin["id"])
        self.assertEqual(result["user"]["telegram_id"], 101)
        self.assertEqual(self.status_of(self.bola["id"]), "confirmed")
        self.assertIn("contribution_confirmed", self.audit_actions())

    def test_rejection_allows_a_fresh_report(self):
        cid = self.report(self.bola)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], cid, False)
        self.assertEqual(self.status_of(self.bola["id"]), "rejected")
        again = self.report(self.bola)
        self.assertEqual(again["contribution"]["status"], "reported")
        self.assertNotEqual(again["contribution"]["id"], cid)
        self.assertEqual(self.status_of(self.bola["id"]), "reported")

    def test_only_the_admin_decides(self):
        cid = self.report(self.bola)["contribution"]["id"]
        for person in (self.bola, self.chidi, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                contributions.decide_contribution(self.db, person["id"], cid, True)
        self.assertEqual(self.status_of(self.bola["id"]), "reported")

    def test_cannot_decide_twice_or_on_unknown_or_closed(self):
        cid = self.report(self.bola)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], cid, True)
        with self.assertRaisesRegex(ServiceError, "already been handled"):
            contributions.decide_contribution(self.db, self.admin["id"], cid, False)
        with self.assertRaisesRegex(ServiceError, "could not be found"):
            contributions.decide_contribution(self.db, self.admin["id"], 9999, True)
        cid2 = self.report(self.chidi)["contribution"]["id"]
        with self.db.transaction() as conn:
            conn.execute("UPDATE rounds SET status = 'closed' WHERE round_no = 1 AND group_id = ?", (self.gid,))
        with self.assertRaisesRegex(ServiceError, "already closed"):
            contributions.decide_contribution(self.db, self.admin["id"], cid2, True)


class RecordForMemberTests(ContributionTestCase):
    def test_admin_records_a_payment_for_someone_who_never_reported(self):
        result = contributions.record_for_member(self.db, self.admin["id"], self.gid, self.members[self.dami["id"]])
        self.assertEqual(result["contribution"]["status"], "confirmed")
        self.assertEqual(result["contribution"]["amount_kobo"], AMOUNT)
        self.assertEqual(result["user"]["telegram_id"], 103)
        self.assertEqual(self.status_of(self.dami["id"]), "confirmed")
        self.assertIn("contribution_recorded_by_admin", self.audit_actions())

    def test_it_confirms_an_existing_report_instead_of_duplicating(self):
        reported = self.report(self.bola)["contribution"]["id"]
        result = contributions.record_for_member(self.db, self.admin["id"], self.gid, self.members[self.bola["id"]])
        self.assertEqual(result["contribution"]["id"], reported)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM contributions").fetchone()[0], 1)

    def test_refusals(self):
        member_id = self.members[self.bola["id"]]
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            contributions.record_for_member(self.db, self.bola["id"], self.gid, member_id)
        contributions.record_for_member(self.db, self.admin["id"], self.gid, member_id)
        with self.assertRaisesRegex(ServiceError, "already confirmed"):
            contributions.record_for_member(self.db, self.admin["id"], self.gid, member_id)
        with self.assertRaisesRegex(ServiceError, "not an active member"):
            contributions.record_for_member(self.db, self.admin["id"], self.gid, 99999)
        other = groups.create_group(self.db, self.outsider["id"], "Other", AMOUNT, "daily", 5, START, today=TODAY)
        stranger = groups.request_to_join(self.db, self.chidi["id"], other["invite_code"])["member"]
        groups.decide_join(self.db, self.outsider["id"], stranger["id"], True)
        with self.assertRaisesRegex(ServiceError, "not an active member"):  # member of a different group
            contributions.record_for_member(self.db, self.admin["id"], self.gid, stranger["id"])

    def test_not_possible_before_the_group_starts(self):
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, START, today=TODAY)
        admin_member = groups.list_members(self.db, forming["id"])[0]["member_id"]
        with self.assertRaisesRegex(ServiceError, "not started"):
            contributions.record_for_member(self.db, self.admin["id"], forming["id"], admin_member)


class ViewTests(ContributionTestCase):
    def test_round_status_counts_and_order(self):
        self.report(self.admin)
        cid = self.report(self.bola)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], cid, True)
        self.report(self.chidi)
        view = contributions.round_status(self.db, self.dami["id"], self.gid)
        self.assertEqual((view["confirmed_count"], view["total"]), (2, 4))
        self.assertEqual((view["confirmed_kobo"], view["expected_kobo"]), (2 * AMOUNT, 4 * AMOUNT))
        self.assertEqual(view["round"]["round_no"], 1)
        states = {r["name"]: r["state"] for r in view["rows"]}
        self.assertEqual(states, {"Admin A": "confirmed", "Bola": "confirmed", "Chidi": "reported", "Dami": "unpaid"})
        positions = [m["payout_position"] for m in groups.list_members(self.db, self.gid)]
        self.assertEqual(sorted(positions), [1, 2, 3, 4])
        recipient_names = [r["name"] for r in view["rows"]]
        order = rotation.get_schedule(self.db, self.gid, self.admin["id"])["order"]
        self.assertEqual(recipient_names, [m["name"] for m in order])
        self.assertEqual(view["collector"], order[0]["name"])

    def test_rejected_is_visible_only_to_admin_and_the_member(self):
        cid = self.report(self.bola)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], cid, False)
        def state_for(viewer):
            view = contributions.round_status(self.db, viewer["id"], self.gid)
            return next(r["state"] for r in view["rows"] if r["user_id"] == self.bola["id"])
        self.assertEqual(state_for(self.admin), "rejected")
        self.assertEqual(state_for(self.bola), "rejected")
        self.assertEqual(state_for(self.chidi), "unpaid")

    def test_round_status_is_private_to_the_group(self):
        with self.assertRaisesRegex(ServiceError, "not a member"):
            contributions.round_status(self.db, self.outsider["id"], self.gid)

    def test_pending_and_unpaid_lists_are_admin_only(self):
        self.report(self.bola)
        pending = contributions.pending_contributions(self.db, self.admin["id"], self.gid)
        self.assertEqual([p["name"] for p in pending], ["Bola"])
        self.report(self.admin)
        unpaid = contributions.unpaid_members(self.db, self.admin["id"], self.gid)
        self.assertEqual(sorted(u["name"] for u in unpaid), ["Bola", "Chidi", "Dami"])
        for person in (self.bola, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                contributions.pending_contributions(self.db, person["id"], self.gid)
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                contributions.unpaid_members(self.db, person["id"], self.gid)


class ReceiptTests(ContributionTestCase):
    def test_a_member_must_attach_a_receipt(self):
        for bad in (None, {}, {"file_id": "F", "unique_id": "U"}, {"file_id": "F", "unique_id": "U", "kind": "video"},
                    {"file_id": "", "unique_id": "U", "kind": "photo"}, {"file_id": "F", "unique_id": "x" * 301, "kind": "photo"},
                    "a screenshot"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ServiceError, "screenshot of your payment receipt"):
                    contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=bad)
        self.assertEqual(self.status_of(self.bola["id"]), "unpaid")

    def test_the_receipt_is_stored_with_the_payment(self):
        result = contributions.report_contribution(
            self.db, self.bola["id"], self.gid, receipt={"file_id": "F1", "unique_id": "U1", "kind": "document"})
        stored = result["contribution"]
        self.assertEqual((stored["source"], stored["receipt_file_id"], stored["receipt_unique_id"], stored["receipt_kind"]),
                         ("receipt", "F1", "U1", "document"))
        self.assertEqual(result["receipt"]["kind"], "document")
        self.assertIsNone(result["duplicate_of"])

    def test_the_admin_does_not_need_a_receipt_but_a_bad_one_is_still_refused(self):
        result = contributions.report_contribution(self.db, self.admin["id"], self.gid)
        self.assertEqual((result["contribution"]["source"], result["contribution"]["receipt_file_id"]), ("admin", None))
        other = groups.create_group(self.db, self.admin["id"], "Other", AMOUNT, "daily", 5, START, today=TODAY)
        self.assertEqual(other["status"], "forming")  # (a forming group would not accept the report anyway)
        with self.assertRaisesRegex(ServiceError, "screenshot"):
            contributions.report_contribution(self.db, self.chidi["id"], self.gid, receipt={"file_id": "F"})

    def test_the_same_image_used_twice_is_flagged(self):
        shared = {"file_id": "F-shared", "unique_id": "U-shared", "kind": "photo"}
        first = contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=shared)
        second = contributions.report_contribution(self.db, self.chidi["id"], self.gid, receipt=shared)
        self.assertIsNone(first["duplicate_of"])
        self.assertEqual((second["duplicate_of"]["name"], second["duplicate_of"]["round_no"], second["duplicate_of"]["status"]),
                         ("Bola", 1, "reported"))

    def test_resending_a_rejected_image_is_flagged_but_not_blocked(self):
        shared = {"file_id": "F-again", "unique_id": "U-again", "kind": "photo"}
        first = contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=shared)
        contributions.decide_contribution(self.db, self.admin["id"], first["contribution"]["id"], False, reason="img")
        again = contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=shared)
        self.assertEqual(again["duplicate_of"]["status"], "rejected")
        self.assertEqual(again["contribution"]["status"], "reported")

    def test_a_receipt_used_in_another_group_is_not_a_duplicate(self):
        shared = {"file_id": "F-x", "unique_id": "U-x", "kind": "photo"}
        contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=shared)
        other = groups.create_group(self.db, self.outsider["id"], "Other", AMOUNT, "weekly", 5, START, today=TODAY)
        member = groups.request_to_join(self.db, self.chidi["id"], other["invite_code"])["member"]
        groups.decide_join(self.db, self.outsider["id"], member["id"], True)
        rotation.draw_order(self.db, self.outsider["id"], other["id"])
        rotation.start_group(self.db, self.outsider["id"], other["id"], today=TODAY)
        result = contributions.report_contribution(self.db, self.chidi["id"], other["id"], receipt=shared)
        self.assertIsNone(result["duplicate_of"])

    def test_admin_reviews_the_receipt_and_sees_duplicates(self):
        shared = {"file_id": "F-s", "unique_id": "U-s", "kind": "photo"}
        contributions.report_contribution(self.db, self.bola["id"], self.gid, receipt=shared)
        cid = contributions.report_contribution(self.db, self.chidi["id"], self.gid, receipt=shared)["contribution"]["id"]
        review = contributions.get_receipt_for_review(self.db, self.admin["id"], cid)
        self.assertEqual((review["member_name"], review["round_no"], review["receipt"]["file_id"]), ("Chidi", 1, "F-s"))
        self.assertEqual(review["duplicate_of"]["name"], "Bola")
        pending = contributions.pending_contributions(self.db, self.admin["id"], self.gid)
        self.assertTrue(all(p["has_receipt"] for p in pending))

    def test_only_the_admin_can_open_a_receipt(self):
        cid = self.report(self.bola)["contribution"]["id"]
        for person in (self.bola, self.chidi, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                contributions.get_receipt_for_review(self.db, person["id"], cid)
        with self.assertRaisesRegex(ServiceError, "could not be found"):
            contributions.get_receipt_for_review(self.db, self.admin["id"], 9999)

    def test_a_payment_the_admin_recorded_has_no_receipt(self):
        cid = contributions.record_for_member(self.db, self.admin["id"], self.gid, self.members[self.dami["id"]])["contribution"]["id"]
        review = contributions.get_receipt_for_review(self.db, self.admin["id"], cid)
        self.assertIsNone(review["receipt"])
        self.assertEqual(review["contribution"]["source"], "admin")

    def test_round_status_tells_everyone_how_each_payment_was_made(self):
        self.report(self.admin)
        confirm_id = self.report(self.bola)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], confirm_id, True)
        contributions.record_for_member(self.db, self.admin["id"], self.gid, self.members[self.chidi["id"]])
        rows = {r["name"]: r for r in contributions.round_status(self.db, self.dami["id"], self.gid)["rows"]}
        self.assertEqual((rows["Admin A"]["source"], rows["Bola"]["source"], rows["Chidi"]["source"], rows["Dami"]["source"]),
                         ("admin", "receipt", "admin", None))


class RejectReasonTests(ContributionTestCase):
    def test_a_ready_made_reason_is_saved_and_returned(self):
        cid = self.report(self.bola)["contribution"]["id"]
        result = contributions.decide_contribution(self.db, self.admin["id"], cid, False, reason="amt")
        self.assertEqual(result["contribution"]["note"], contributions.REJECT_REASONS["amt"])
        self.assertEqual(result["reason_text"], contributions.REJECT_REASONS["amt"])
        with self.db.transaction() as conn:
            row = conn.execute("SELECT details FROM audit_log WHERE action = 'contribution_rejected'").fetchone()
        self.assertEqual(json.loads(row["details"])["reason"], contributions.REJECT_REASONS["amt"])

    def test_free_text_is_trimmed_and_no_reason_is_allowed(self):
        a = self.report(self.bola)["contribution"]["id"]
        self.assertEqual(contributions.decide_contribution(self.db, self.admin["id"], a, False, reason="  blurry  ")["reason_text"], "blurry")
        b = self.report(self.chidi)["contribution"]["id"]
        self.assertIsNone(contributions.decide_contribution(self.db, self.admin["id"], b, False)["reason_text"])

    def test_confirming_ignores_a_reason(self):
        cid = self.report(self.bola)["contribution"]["id"]
        result = contributions.decide_contribution(self.db, self.admin["id"], cid, True, reason="amt")
        self.assertIsNone(result["contribution"]["note"])


class CorrectionTests(ContributionTestCase):
    def confirmed(self, user):
        cid = self.report(user)["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], cid, True)
        return cid

    def test_the_admin_can_undo_a_confirmed_payment_with_a_reason(self):
        cid = self.confirmed(self.bola)
        result = contributions.correct_contribution(self.db, self.admin["id"], cid, "  Confirmed the wrong person by mistake ")
        self.assertEqual((result["contribution"]["status"], result["contribution"]["note"]),
                         ("rejected", "Confirmed the wrong person by mistake"))
        self.assertEqual(result["user"]["telegram_id"], 101)
        self.assertEqual(self.status_of(self.bola["id"]), "rejected")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM audit_log WHERE action = 'contribution_corrected'").fetchone()
        self.assertEqual(json.loads(row["details"])["reason"], "Confirmed the wrong person by mistake")
        self.assertEqual(row["actor_user_id"], self.admin["id"])

    def test_the_member_can_report_again_after_a_correction(self):
        cid = self.confirmed(self.bola)
        contributions.correct_contribution(self.db, self.admin["id"], cid, "Wrong amount received")
        again = self.report(self.bola)
        self.assertEqual(again["contribution"]["status"], "reported")

    def test_a_reason_is_required(self):
        cid = self.confirmed(self.bola)
        for bad in ("", "  ", "no", "x" * 201, None):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ServiceError, "reason of 3 to 200"):
                    contributions.correct_contribution(self.db, self.admin["id"], cid, bad)
        self.assertEqual(self.status_of(self.bola["id"]), "confirmed")

    def test_only_the_admin_and_only_confirmed_payments(self):
        cid = self.confirmed(self.bola)
        for person in (self.bola, self.chidi, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                contributions.correct_contribution(self.db, person["id"], cid, "I want this undone")
        waiting = self.report(self.chidi)["contribution"]["id"]
        with self.assertRaisesRegex(ServiceError, "Only a confirmed payment"):
            contributions.correct_contribution(self.db, self.admin["id"], waiting, "Not confirmed yet")
        with self.assertRaisesRegex(ServiceError, "could not be found"):
            contributions.correct_contribution(self.db, self.admin["id"], 9999, "Does not exist")

    def test_not_after_the_round_closes_or_a_payout_is_recorded(self):
        for user in (self.admin, self.bola, self.chidi, self.dami):
            self.report(user)
        for row in contributions.pending_contributions(self.db, self.admin["id"], self.gid):
            contributions.decide_contribution(self.db, self.admin["id"], row["contribution_id"], True)
        view = contributions.round_status(self.db, self.admin["id"], self.gid)
        target = next(r["contribution_id"] for r in view["rows"] if r["name"] == "Bola")
        record = payouts.record_payout(self.db, self.admin["id"], self.gid)
        with self.assertRaisesRegex(ServiceError, "payout has already been recorded"):
            contributions.correct_contribution(self.db, self.admin["id"], target, "Trying after payout")
        self.assertTrue(contributions.correctable_payments(self.db, self.admin["id"], self.gid)["blocked_by_payout"])
        payouts.void_payout(self.db, self.admin["id"], record["payout"]["id"])
        contributions.correct_contribution(self.db, self.admin["id"], target, "Fine once voided")
        # close the round for real, then try again
        self.report(self.bola)
        again = contributions.pending_contributions(self.db, self.admin["id"], self.gid)[0]["contribution_id"]
        contributions.decide_contribution(self.db, self.admin["id"], again, True)
        record = payouts.record_payout(self.db, self.admin["id"], self.gid)
        if record["advance"] is None:
            payouts.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
        with self.assertRaisesRegex(ServiceError, "already closed"):
            contributions.correct_contribution(self.db, self.admin["id"], again, "Too late now")

    def test_list_of_correctable_payments(self):
        self.confirmed(self.bola)
        self.report(self.chidi)  # still waiting, so not listed
        listing = contributions.correctable_payments(self.db, self.admin["id"], self.gid)
        self.assertEqual([p["name"] for p in listing["payments"]], ["Bola"])
        self.assertFalse(listing["blocked_by_payout"])
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            contributions.correctable_payments(self.db, self.bola["id"], self.gid)


class UpgradeTests(unittest.TestCase):
    def test_sprint_2_database_upgrades_to_contributions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            for script in MIGRATIONS[:2]:  # exactly what Sprint 2 created
                conn.executescript(script)
            conn.execute("PRAGMA user_version = 2")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.commit()
            conn.close()
            db = Database(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                self.assertEqual(conn.execute("SELECT name FROM users").fetchone()["name"], "Old User")
                conn.execute("SELECT * FROM contributions").fetchall()

    def test_sprint_5_payments_keep_working_and_are_marked_as_older_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            for script in MIGRATIONS[:6]:  # exactly what the previous version created
                conn.executescript(script)
            conn.execute("PRAGMA user_version = 6")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.execute(
                "INSERT INTO savings_groups (name, admin_user_id, contribution_kobo, frequency, max_members, "
                "start_date, invite_code, created_at) VALUES ('Old Group', 1, 1000, 'weekly', 5, '2026-12-01', 'abc12345', 'x')")
            conn.execute("INSERT INTO members (group_id, user_id, status, created_at) VALUES (1, 1, 'active', 'x')")
            conn.execute("INSERT INTO rounds (group_id, round_no, due_date, recipient_member_id, status) VALUES (1, 1, '2026-12-01', 1, 'open')")
            conn.execute("INSERT INTO contributions (round_id, member_id, amount_kobo, status, reported_at) VALUES (1, 1, 1000, 'confirmed', 'x')")
            conn.commit()
            conn.close()
            db = Database(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                row = conn.execute("SELECT source, receipt_file_id, note FROM contributions").fetchone()
                self.assertEqual((row["source"], row["receipt_file_id"], row["note"]), ("manual", None, None))
                group = conn.execute("SELECT cycle_no, previous_group_id FROM savings_groups").fetchone()
                self.assertEqual((group["cycle_no"], group["previous_group_id"]), (1, None))


if __name__ == "__main__":
    unittest.main()
