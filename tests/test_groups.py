import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from bot.db import MIGRATIONS, Database
from bot.errors import ServiceError
from bot.services import groups, users

TODAY = date(2026, 10, 8)
START = TODAY + timedelta(days=7)


class GroupTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.admin = users.get_or_create_user(self.db, 100, "Admin A", "admin_a")
        self.bola = users.get_or_create_user(self.db, 101, "Bola", None)
        self.chidi = users.get_or_create_user(self.db, 102, "Chidi", None)
        self.dami = users.get_or_create_user(self.db, 103, "Dami", None)

    def make_group(self, max_members=3, **overrides):
        args = dict(
            admin_user_id=self.admin["id"], name="Market Ajo", contribution_kobo=500_000,
            frequency="weekly", max_members=max_members, start_date=START, today=TODAY,
        )
        args.update(overrides)
        return groups.create_group(self.db, **args)

    def audit_actions(self):
        with self.db.transaction() as conn:
            return [r["action"] for r in conn.execute("SELECT action FROM audit_log ORDER BY id")]


class UserTests(GroupTestCase):
    def test_same_telegram_id_gives_same_user_and_updates_name(self):
        again = users.get_or_create_user(self.db, 100, "Admin Renamed", "new_handle")
        self.assertEqual(again["id"], self.admin["id"])
        self.assertEqual(again["name"], "Admin Renamed")
        self.assertEqual(again["username"], "new_handle")

    def test_blank_name_gets_a_placeholder(self):
        user = users.get_or_create_user(self.db, 555, "   ")
        self.assertEqual(user["name"], "Unknown")


class CreateGroupTests(GroupTestCase):
    def test_creates_group_with_admin_as_first_member(self):
        group = self.make_group()
        self.assertEqual(group["status"], "forming")
        self.assertEqual(len(group["invite_code"]), 8)
        members = groups.list_members(self.db, group["id"])
        self.assertEqual([m["user_id"] for m in members], [self.admin["id"]])
        self.assertIn("group_created", self.audit_actions())

    def test_invite_codes_are_unique(self):
        codes = {self.make_group()["invite_code"] for _ in range(20)}
        self.assertEqual(len(codes), 20)

    def test_validation(self):
        bad_inputs = [
            dict(name="A"), dict(name="x" * 51), dict(contribution_kobo=0),
            dict(contribution_kobo=-5), dict(frequency="yearly"), dict(max_members=1),
            dict(max_members=51), dict(start_date=TODAY - timedelta(days=1)),
        ]
        for overrides in bad_inputs:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ServiceError):
                    self.make_group(**overrides)

    def test_start_date_today_is_allowed(self):
        self.assertEqual(self.make_group(start_date=TODAY)["start_date"], TODAY.isoformat())


class JoinTests(GroupTestCase):
    def test_request_then_approval(self):
        group = self.make_group()
        result = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])
        self.assertEqual(result["member"]["status"], "pending")
        self.assertEqual(result["group"]["id"], group["id"])

        detail = groups.get_group_detail(self.db, group["id"], self.admin["id"])
        self.assertEqual(len(detail["pending"]), 1)
        self.assertEqual(len(detail["members"]), 1)

        approved = groups.decide_join(self.db, self.admin["id"], result["member"]["id"], True)
        self.assertEqual(approved["member"]["status"], "active")
        self.assertEqual(approved["user"]["telegram_id"], 101)
        self.assertEqual(len(groups.list_members(self.db, group["id"])), 2)

    def test_rejection_and_fresh_request(self):
        group = self.make_group()
        member = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])["member"]
        rejected = groups.decide_join(self.db, self.admin["id"], member["id"], False)
        self.assertEqual(rejected["member"]["status"], "rejected")
        again = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])
        self.assertEqual(again["member"]["status"], "pending")
        self.assertEqual(again["member"]["id"], member["id"])

    def test_invalid_code(self):
        with self.assertRaises(ServiceError):
            groups.request_to_join(self.db, self.bola["id"], "nope1234")

    def test_duplicate_requests_blocked(self):
        group = self.make_group()
        groups.request_to_join(self.db, self.bola["id"], group["invite_code"])
        with self.assertRaisesRegex(ServiceError, "waiting"):
            groups.request_to_join(self.db, self.bola["id"], group["invite_code"])
        with self.assertRaisesRegex(ServiceError, "already a member"):
            groups.request_to_join(self.db, self.admin["id"], group["invite_code"])

    def test_only_the_admin_can_decide(self):
        group = self.make_group()
        member = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])["member"]
        for outsider in (self.bola, self.chidi):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                groups.decide_join(self.db, outsider["id"], member["id"], True)

    def test_request_cannot_be_handled_twice(self):
        group = self.make_group()
        member = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        with self.assertRaisesRegex(ServiceError, "already been handled"):
            groups.decide_join(self.db, self.admin["id"], member["id"], True)

    def test_full_group_blocks_approval_and_requests(self):
        group = self.make_group(max_members=2)
        first = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])["member"]
        second = groups.request_to_join(self.db, self.chidi["id"], group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], first["id"], True)
        with self.assertRaisesRegex(ServiceError, "full"):
            groups.decide_join(self.db, self.admin["id"], second["id"], True)
        with self.assertRaisesRegex(ServiceError, "full"):
            groups.request_to_join(self.db, self.dami["id"], group["invite_code"])

    def test_started_group_is_closed(self):
        group = self.make_group()
        with self.db.transaction() as conn:
            conn.execute("UPDATE savings_groups SET status = 'active' WHERE id = ?", (group["id"],))
        with self.assertRaisesRegex(ServiceError, "already started"):
            groups.request_to_join(self.db, self.bola["id"], group["invite_code"])


class RemoveMemberTests(GroupTestCase):
    def setUp(self):
        super().setUp()
        self.group = self.make_group()
        self.member = groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], self.member["id"], True)

    def test_admin_can_remove_member_and_member_can_rejoin(self):
        removed = groups.remove_member(self.db, self.admin["id"], self.member["id"])
        self.assertEqual(removed["member"]["status"], "removed")
        self.assertEqual(len(groups.list_members(self.db, self.group["id"])), 1)
        again = groups.request_to_join(self.db, self.bola["id"], self.group["invite_code"])
        self.assertEqual(again["member"]["status"], "pending")

    def test_non_admin_cannot_remove(self):
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            groups.remove_member(self.db, self.bola["id"], self.member["id"])

    def test_admin_cannot_remove_self(self):
        admin_member = groups.list_members(self.db, self.group["id"])[0]
        with self.assertRaisesRegex(ServiceError, "admin cannot be removed"):
            groups.remove_member(self.db, self.admin["id"], admin_member["member_id"])

    def test_cannot_remove_after_start(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE savings_groups SET status = 'active' WHERE id = ?", (self.group["id"],))
        with self.assertRaisesRegex(ServiceError, "after the group has started"):
            groups.remove_member(self.db, self.admin["id"], self.member["id"])

    def test_cannot_remove_someone_who_is_not_active(self):
        pending = groups.request_to_join(self.db, self.chidi["id"], self.group["invite_code"])["member"]
        with self.assertRaisesRegex(ServiceError, "not an active member"):
            groups.remove_member(self.db, self.admin["id"], pending["id"])


class ViewTests(GroupTestCase):
    def test_outsiders_and_pending_users_cannot_see_group(self):
        group = self.make_group()
        groups.request_to_join(self.db, self.bola["id"], group["invite_code"])
        for outsider in (self.bola, self.chidi):
            with self.assertRaisesRegex(ServiceError, "not a member"):
                groups.get_group_detail(self.db, group["id"], outsider["id"])
        with self.assertRaisesRegex(ServiceError, "not a member"):
            groups.get_group_detail(self.db, 9999, self.admin["id"])

    def test_regular_member_does_not_see_pending_requests(self):
        group = self.make_group(max_members=4)
        member = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        groups.request_to_join(self.db, self.chidi["id"], group["invite_code"])
        detail = groups.get_group_detail(self.db, group["id"], self.bola["id"])
        self.assertFalse(detail["is_admin"])
        self.assertEqual(detail["pending"], [])

    def test_list_user_groups_shows_roles_and_counts(self):
        mine = self.make_group(name="Mine")
        theirs = groups.create_group(
            self.db, self.chidi["id"], "Theirs", 100_000, "monthly", 5, START, today=TODAY
        )
        groups.request_to_join(self.db, self.admin["id"], theirs["invite_code"])
        listing = {g["name"]: g for g in groups.list_user_groups(self.db, self.admin["id"])}
        self.assertTrue(listing["Mine"]["is_admin"])
        self.assertEqual(listing["Mine"]["my_status"], "active")
        self.assertEqual(listing["Mine"]["active_members"], 1)
        self.assertFalse(listing["Theirs"]["is_admin"])
        self.assertEqual(listing["Theirs"]["my_status"], "pending")
        self.assertEqual(groups.list_user_groups(self.db, self.dami["id"]), [])
        self.assertEqual(mine["name"], "Mine")


class AuditTests(GroupTestCase):
    def test_every_change_is_logged_with_actor(self):
        group = self.make_group()
        member = groups.request_to_join(self.db, self.bola["id"], group["invite_code"])["member"]
        groups.decide_join(self.db, self.admin["id"], member["id"], True)
        groups.remove_member(self.db, self.admin["id"], member["id"])
        self.assertEqual(
            self.audit_actions(),
            ["group_created", "join_requested", "member_approved", "member_removed"],
        )
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM audit_log WHERE action = 'member_approved'").fetchone()
        self.assertEqual(row["actor_user_id"], self.admin["id"])
        self.assertEqual(json.loads(row["details"]), {"member_id": member["id"]})


class PaymentDetailsTests(GroupTestCase):
    def test_admin_sets_changes_and_clears_the_details(self):
        group = self.make_group()
        updated = groups.set_payment_details(self.db, self.admin["id"], group["id"], "  GTBank 0123456789 Ada  ")
        self.assertEqual(updated["payment_details"], "GTBank 0123456789 Ada")
        again = groups.set_payment_details(self.db, self.admin["id"], group["id"], "Cash to Ada")
        self.assertEqual(again["payment_details"], "Cash to Ada")
        for word in ("clear", "CLEAR", "none", "remove"):
            groups.set_payment_details(self.db, self.admin["id"], group["id"], "Something")
            self.assertIsNone(groups.set_payment_details(self.db, self.admin["id"], group["id"], word)["payment_details"])

    def test_only_the_admin_can_change_them(self):
        group = self.make_group()
        for person in (self.bola, self.chidi):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                groups.set_payment_details(self.db, person["id"], group["id"], "My own account")
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            groups.set_payment_details(self.db, self.admin["id"], 9999, "x")

    def test_bad_text_is_refused(self):
        group = self.make_group()
        for bad in ("", "   ", "\x00\x07"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ServiceError, "Please send"):
                    groups.set_payment_details(self.db, self.admin["id"], group["id"], bad)
        with self.assertRaisesRegex(ServiceError, "under 300 characters"):
            groups.set_payment_details(self.db, self.admin["id"], group["id"], "x" * 301)
        self.assertEqual(len(groups.set_payment_details(self.db, self.admin["id"], group["id"], "x" * 300)["payment_details"]), 300)

    def test_control_characters_are_removed_but_new_lines_stay(self):
        group = self.make_group()
        saved = groups.set_payment_details(self.db, self.admin["id"], group["id"], "Bank\x00 GTB\nAcc 0123\x07")
        self.assertEqual(saved["payment_details"], "Bank GTB\nAcc 0123")

    def test_the_audit_log_records_the_change_but_not_the_account_details(self):
        group = self.make_group()
        groups.set_payment_details(self.db, self.admin["id"], group["id"], "GTBank 0123456789")
        groups.set_payment_details(self.db, self.admin["id"], group["id"], "clear")
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT action, details FROM audit_log WHERE action LIKE 'payment_details%' ORDER BY id").fetchall()
        self.assertEqual([r["action"] for r in rows], ["payment_details_updated", "payment_details_cleared"])
        self.assertEqual(json.loads(rows[0]["details"]), {"length": 17})
        self.assertNotIn("0123456789", " ".join(str(r["details"]) for r in rows))

    def test_a_finished_group_is_read_only(self):
        group = self.make_group()
        with self.db.transaction() as conn:
            conn.execute("UPDATE savings_groups SET status = 'completed' WHERE id = ?", (group["id"],))
        with self.assertRaisesRegex(ServiceError, "has finished"):
            groups.set_payment_details(self.db, self.admin["id"], group["id"], "New account")


class MigrationTests(GroupTestCase):
    def test_reopening_database_keeps_data_and_does_not_reapply_migrations(self):
        group = self.make_group()
        reopened = Database(self.db.path)
        self.assertEqual(len(groups.list_members(reopened, group["id"])), 1)
        with reopened.transaction() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))


if __name__ == "__main__":
    unittest.main()
