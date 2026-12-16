import random
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from bot.db import MIGRATIONS, Database
from bot.errors import ServiceError
from bot.services import groups, rotation, users

TODAY = date(2026, 10, 8)
START = TODAY + timedelta(days=7)


class AddMonthsTests(unittest.TestCase):
    def test_keeps_day_and_clamps_to_month_end(self):
        self.assertEqual(rotation.add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(rotation.add_months(date(2028, 1, 31), 1), date(2028, 2, 29))  # leap year
        self.assertEqual(rotation.add_months(date(2026, 1, 31), 2), date(2026, 3, 31))
        self.assertEqual(rotation.add_months(date(2026, 11, 15), 3), date(2027, 2, 15))  # year rollover
        self.assertEqual(rotation.add_months(date(2026, 5, 10), 0), date(2026, 5, 10))

    def test_due_dates_are_counted_from_the_first_date(self):
        first = date(2026, 1, 31)
        monthly = [rotation.due_date(first, "monthly", i) for i in range(4)]
        self.assertEqual(monthly, [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)])
        self.assertEqual(rotation.due_date(first, "weekly", 2), date(2026, 2, 14))
        self.assertEqual(rotation.due_date(first, "daily", 3), date(2026, 2, 3))
        with self.assertRaises(ValueError):
            rotation.due_date(first, "yearly", 1)


class RotationTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.admin = users.get_or_create_user(self.db, 100, "Admin A")
        self.people = [users.get_or_create_user(self.db, 200 + i, f"Person {i}") for i in range(5)]

    def make_group(self, joined=3, **overrides):
        """A forming group with `joined` extra approved members (so joined + 1 in total)."""
        args = dict(admin_user_id=self.admin["id"], name="Market Ajo", contribution_kobo=500_000,
                    frequency="weekly", max_members=10, start_date=START, today=TODAY)
        args.update(overrides)
        group = groups.create_group(self.db, **args)
        for person in self.people[:joined]:
            member = groups.request_to_join(self.db, person["id"], group["invite_code"])["member"]
            groups.decide_join(self.db, self.admin["id"], member["id"], True)
        return group

    def member_ids(self, group):
        return [m["member_id"] for m in groups.list_members(self.db, group["id"])]

    def audit(self, action):
        with self.db.transaction() as conn:
            return conn.execute("SELECT * FROM audit_log WHERE action = ?", (action,)).fetchall()


class DrawOrderTests(RotationTestCase):
    def test_draw_gives_every_member_a_unique_position(self):
        group = self.make_group()
        order = rotation.draw_order(self.db, self.admin["id"], group["id"])
        self.assertEqual(sorted(m["payout_position"] for m in order), [1, 2, 3, 4])
        self.assertEqual({m["member_id"] for m in order}, set(self.member_ids(group)))
        detail = groups.get_group_detail(self.db, group["id"], self.admin["id"])
        self.assertTrue(detail["order_set"])
        self.assertEqual(detail["group"]["order_method"], "random")

    def test_draw_is_really_shuffled_and_logged(self):
        group = self.make_group()
        ids = self.member_ids(group)
        order = rotation.draw_order(self.db, self.admin["id"], group["id"], rng=random.Random(3))
        expected = list(ids)
        random.Random(3).shuffle(expected)
        self.assertEqual([m["member_id"] for m in order], expected)
        import json
        self.assertEqual(json.loads(self.audit("order_drawn")[0]["details"]), {"order": expected})

    def test_different_draws_can_differ(self):
        group = self.make_group(joined=4)
        seen = {tuple(m["member_id"] for m in rotation.draw_order(self.db, self.admin["id"], group["id"]))
                for _ in range(30)}
        self.assertGreater(len(seen), 1)

    def test_only_admin_only_forming_and_needs_two_members(self):
        group = self.make_group()
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            rotation.draw_order(self.db, self.people[0]["id"], group["id"])
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            rotation.draw_order(self.db, self.admin["id"], 9999)
        alone = groups.create_group(self.db, self.people[4]["id"], "Solo", 100_000, "daily", 5, START, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "at least 2"):
            rotation.draw_order(self.db, self.people[4]["id"], alone["id"])
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        with self.assertRaisesRegex(ServiceError, "already started"):
            rotation.draw_order(self.db, self.admin["id"], group["id"])


class SetOrderTests(RotationTestCase):
    def test_manual_order_is_saved_in_the_given_sequence(self):
        group = self.make_group()
        ids = self.member_ids(group)
        wanted = [ids[2], ids[0], ids[3], ids[1]]
        order = rotation.set_order(self.db, self.admin["id"], group["id"], wanted)
        self.assertEqual([m["member_id"] for m in order], wanted)
        self.assertEqual([m["payout_position"] for m in order], [1, 2, 3, 4])
        self.assertEqual(groups.get_group_detail(self.db, group["id"], self.admin["id"])["group"]["order_method"], "manual")
        self.assertEqual(len(self.audit("order_set")), 1)

    def test_invalid_orders_are_refused(self):
        group = self.make_group()
        ids = self.member_ids(group)
        other = self.make_group(name="Other")
        bad_orders = [ids[:3], ids + [ids[0]], [ids[0]] * 4, ids[:3] + self.member_ids(other)[:1], []]
        for bad in bad_orders:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ServiceError, "every member exactly once"):
                    rotation.set_order(self.db, self.admin["id"], group["id"], bad)

    def test_only_admin_can_set(self):
        group = self.make_group()
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            rotation.set_order(self.db, self.people[0]["id"], group["id"], self.member_ids(group))

    def test_order_candidates_checks_permission(self):
        group = self.make_group()
        self.assertEqual(len(rotation.order_candidates(self.db, self.admin["id"], group["id"])), 4)
        with self.assertRaises(ServiceError):
            rotation.order_candidates(self.db, self.people[0]["id"], group["id"])


class OrderResetTests(RotationTestCase):
    def test_new_member_clears_the_order(self):
        group = self.make_group()
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        pending = groups.request_to_join(self.db, self.people[4]["id"], group["invite_code"])["member"]
        result = groups.decide_join(self.db, self.admin["id"], pending["id"], True)
        self.assertTrue(result["order_cleared"])
        detail = groups.get_group_detail(self.db, group["id"], self.admin["id"])
        self.assertFalse(detail["order_set"])
        self.assertIsNone(detail["group"]["order_method"])
        self.assertTrue(all(m["payout_position"] is None for m in detail["members"]))
        self.assertEqual(len(self.audit("order_reset")), 1)

    def test_removing_a_member_clears_the_order(self):
        group = self.make_group()
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        member_id = self.member_ids(group)[1]
        result = groups.remove_member(self.db, self.admin["id"], member_id)
        self.assertTrue(result["order_cleared"])
        self.assertFalse(groups.get_group_detail(self.db, group["id"], self.admin["id"])["order_set"])

    def test_rejecting_or_no_order_does_not_report_a_reset(self):
        group = self.make_group()
        pending = groups.request_to_join(self.db, self.people[4]["id"], group["invite_code"])["member"]
        self.assertFalse(groups.decide_join(self.db, self.admin["id"], pending["id"], False)["order_cleared"])
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        again = groups.request_to_join(self.db, self.people[4]["id"], group["invite_code"])["member"]
        self.assertFalse(groups.decide_join(self.db, self.admin["id"], again["id"], False)["order_cleared"])
        self.assertTrue(groups.get_group_detail(self.db, group["id"], self.admin["id"])["order_set"])


class StartGroupTests(RotationTestCase):
    def test_cannot_start_without_order_or_enough_members_or_permission(self):
        group = self.make_group()
        with self.assertRaisesRegex(ServiceError, "Set the payout order first"):
            rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            rotation.start_group(self.db, self.people[0]["id"], group["id"], today=TODAY)
        alone = groups.create_group(self.db, self.people[4]["id"], "Solo", 100_000, "daily", 5, START, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "at least 2"):
            rotation.start_group(self.db, self.people[4]["id"], alone["id"], today=TODAY)

    def test_start_creates_one_round_per_member_in_order(self):
        group = self.make_group()
        order = rotation.draw_order(self.db, self.admin["id"], group["id"])
        result = rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)

        self.assertEqual(result["group"]["status"], "active")
        self.assertIsNotNone(result["group"]["started_at"])
        rounds = result["rounds"]
        self.assertEqual([r["round_no"] for r in rounds], [1, 2, 3, 4])
        self.assertEqual([r["member_id"] for r in rounds], [m["member_id"] for m in order])
        self.assertEqual([r["status"] for r in rounds], ["open", "upcoming", "upcoming", "upcoming"])
        self.assertEqual([r["due_date"] for r in rounds],
                         [(START + timedelta(weeks=i)).isoformat() for i in range(4)])
        self.assertEqual(len(self.audit("group_started")), 1)

    def test_monthly_dates_clamp_at_month_end(self):
        group = self.make_group(joined=3, frequency="monthly", start_date=date(2027, 1, 31))
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        rounds = rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)["rounds"]
        self.assertEqual([r["due_date"] for r in rounds], ["2027-01-31", "2027-02-28", "2027-03-31", "2027-04-30"])

    def test_late_start_moves_first_round_to_today(self):
        group = self.make_group()
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        late = START + timedelta(days=3)
        result = rotation.start_group(self.db, self.admin["id"], group["id"], today=late)
        self.assertEqual(result["rounds"][0]["due_date"], late.isoformat())
        self.assertEqual(result["group"]["start_date"], late.isoformat())

    def test_pending_requests_are_closed_and_returned(self):
        group = self.make_group()
        groups.request_to_join(self.db, self.people[4]["id"], group["invite_code"])
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        result = rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        self.assertEqual([r["user_id"] for r in result["closed_requests"]], [self.people[4]["id"]])
        self.assertEqual(groups.list_user_groups(self.db, self.people[4]["id"]), [])
        with self.assertRaisesRegex(ServiceError, "already started"):
            groups.request_to_join(self.db, self.people[4]["id"], group["invite_code"])

    def test_cannot_start_twice_and_membership_is_locked(self):
        group = self.make_group()
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        with self.assertRaisesRegex(ServiceError, "already started"):
            rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        with self.assertRaisesRegex(ServiceError, "after the group has started"):
            groups.remove_member(self.db, self.admin["id"], self.member_ids(group)[1])

    def test_preview_changes_nothing_and_reports_the_pool(self):
        group = self.make_group()
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        preview = rotation.preview_start(self.db, self.admin["id"], group["id"], today=TODAY)
        self.assertEqual(preview["pool_kobo"], 2_000_000)
        self.assertEqual(len(preview["dates"]), 4)
        self.assertEqual(preview["dates"][0], START)
        detail = groups.get_group_detail(self.db, group["id"], self.admin["id"])
        self.assertEqual(detail["group"]["status"], "forming")
        self.assertEqual(detail["round_count"], 0)

    def test_group_detail_shows_current_round_after_start(self):
        group = self.make_group()
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        detail = groups.get_group_detail(self.db, group["id"], self.people[0]["id"])
        self.assertEqual(detail["round_count"], 4)
        self.assertEqual(detail["current_round"]["round_no"], 1)
        self.assertEqual([m["payout_position"] for m in detail["members"]], [1, 2, 3, 4])


class ScheduleTests(RotationTestCase):
    def test_members_see_order_before_and_rounds_after_start(self):
        group = self.make_group()
        before = rotation.get_schedule(self.db, group["id"], self.people[0]["id"])
        self.assertEqual((before["order"], before["rounds"]), ([], []))
        rotation.draw_order(self.db, self.admin["id"], group["id"])
        self.assertEqual(len(rotation.get_schedule(self.db, group["id"], self.people[0]["id"])["order"]), 4)
        rotation.start_group(self.db, self.admin["id"], group["id"], today=TODAY)
        after = rotation.get_schedule(self.db, group["id"], self.people[0]["id"])
        self.assertEqual(len(after["rounds"]), 4)

    def test_outsiders_cannot_see_schedule(self):
        group = self.make_group()
        with self.assertRaisesRegex(ServiceError, "not a member"):
            rotation.get_schedule(self.db, group["id"], self.people[4]["id"])
        with self.assertRaisesRegex(ServiceError, "not a member"):
            rotation.get_schedule(self.db, 9999, self.admin["id"])


class UpgradeTests(unittest.TestCase):
    def test_database_from_sprint_1_upgrades_without_losing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            conn.executescript(MIGRATIONS[0])  # exactly what Sprint 1 created
            conn.execute("PRAGMA user_version = 1")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.execute(
                "INSERT INTO savings_groups (name, admin_user_id, contribution_kobo, frequency, max_members, "
                "start_date, invite_code, created_at) VALUES ('Old Group', 1, 1000, 'weekly', 5, '2026-12-01', 'abc12345', 'x')"
            )
            conn.commit()
            conn.close()

            db = Database(path)  # opening applies migration 2
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                row = conn.execute("SELECT name, order_method, started_at FROM savings_groups").fetchone()
                self.assertEqual((row["name"], row["order_method"], row["started_at"]), ("Old Group", None, None))
                conn.execute("SELECT * FROM rounds").fetchall()  # table exists


if __name__ == "__main__":
    unittest.main()
