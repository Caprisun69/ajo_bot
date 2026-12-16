import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from bot.db import MIGRATIONS, Database
from bot.errors import ServiceError
from bot.services import contributions, groups, payouts, reminders, rotation, users
from bot.utils import local_now, local_today
from tests.helpers import fake_receipt

TODAY = date(2026, 10, 8)
D0 = date(2026, 10, 12)  # due date of round 1; weekly, so round 2 is due on D0 + 7 days
AMOUNT = 500_000


def at(day: date, hour: int, minute: int = 0) -> datetime:
    """A UTC moment that is `hour:minute` local time (UTC+1) on `day`."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc) - timedelta(hours=1)


class ReminderTestCase(unittest.TestCase):
    """Started weekly group: admin + Bola, Chidi, Dami. Round 1 due on D0."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"TZ_OFFSET_HOURS": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.admin = users.get_or_create_user(self.db, 100, "Admin A")
        self.bola = users.get_or_create_user(self.db, 101, "Bola")
        self.chidi = users.get_or_create_user(self.db, 102, "Chidi")
        self.dami = users.get_or_create_user(self.db, 103, "Dami")
        self.group = groups.create_group(self.db, self.admin["id"], "Market Ajo", AMOUNT, "weekly", 10, D0, today=TODAY)
        self.gid = self.group["id"]
        for user in (self.bola, self.chidi, self.dami):
            member = groups.request_to_join(self.db, user["id"], self.group["invite_code"])["member"]
            groups.decide_join(self.db, self.admin["id"], member["id"], True)
        rotation.draw_order(self.db, self.admin["id"], self.gid)
        rotation.start_group(self.db, self.admin["id"], self.gid, today=TODAY)

    def claim(self, when):
        return reminders.claim_due_reminders(self.db, when)

    def names_by_kind(self, items):
        users_by_id = {u["id"]: u["name"] for u in (self.admin, self.bola, self.chidi, self.dami)}
        out = {}
        for i in items:
            out.setdefault((i["type"], i["kind"]), set()).add(users_by_id[i["user_id"]])
        return out

    def pay(self, user, confirm=True):
        result = contributions.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())
        if confirm and not result["auto_confirmed"]:
            contributions.decide_contribution(self.db, self.admin["id"], result["contribution"]["id"], True)
        return result

    def reminder_rows(self):
        with self.db.transaction() as conn:
            return conn.execute("SELECT * FROM reminders_sent").fetchall()


class LocalTimeTests(unittest.TestCase):
    def test_offset_is_applied_and_can_be_changed(self):
        moment = datetime(2026, 10, 12, 23, 30, tzinfo=timezone.utc)
        with mock.patch.dict(os.environ, {"TZ_OFFSET_HOURS": "1"}):
            self.assertEqual(local_now(moment), datetime(2026, 10, 13, 0, 30))
            self.assertEqual(local_today(moment), date(2026, 10, 13))
        with mock.patch.dict(os.environ, {"TZ_OFFSET_HOURS": "0"}):
            self.assertEqual(local_today(moment), date(2026, 10, 12))
        with mock.patch.dict(os.environ, {"TZ_OFFSET_HOURS": "3"}):
            self.assertEqual(local_now(moment).hour, 2)


class WindowTests(ReminderTestCase):
    def test_nothing_is_sent_at_night(self):
        for hour in (0, 6, 7, 20, 23):
            self.assertEqual(self.claim(at(D0 - timedelta(days=1), hour)), [], f"hour {hour}")
        self.assertEqual(self.reminder_rows(), [])

    def test_window_opens_at_eight_and_closes_at_eight_in_the_evening(self):
        self.assertEqual(len(self.claim(at(D0 - timedelta(days=1), 19, 59))), 4)

    def test_eight_oclock_sharp_is_inside_the_window(self):
        self.assertEqual(len(self.claim(at(D0 - timedelta(days=1), 8, 0))), 4)


class AutomaticTests(ReminderTestCase):
    def test_day_before_every_unpaid_member_is_reminded_once(self):
        items = self.claim(at(D0 - timedelta(days=1), 9))
        self.assertEqual(len(items), 4)
        self.assertEqual({i["kind"] for i in items}, {"before"})
        self.assertEqual({i["telegram_id"] for i in items}, {100, 101, 102, 103})
        first = items[0]
        self.assertEqual((first["group_name"], first["round_no"], first["round_count"]), ("Market Ajo", 1, 4))
        self.assertEqual((first["due_date"], first["amount_kobo"], first["days_to_due"]), (D0.isoformat(), AMOUNT, 1))
        self.assertEqual(self.claim(at(D0 - timedelta(days=1), 9, 30)), [])  # never twice
        self.assertEqual(len(self.reminder_rows()), 4)

    def test_people_who_paid_or_are_waiting_are_not_reminded(self):
        self.pay(self.admin)
        self.pay(self.chidi)  # confirmed
        self.pay(self.bola, confirm=False)  # waiting for the admin
        items = self.claim(at(D0 - timedelta(days=1), 9))
        self.assertEqual(self.names_by_kind(items), {("member", "before"): {"Dami"}})

    def test_a_rejected_payment_still_counts_as_unpaid(self):
        result = self.pay(self.bola, confirm=False)
        contributions.decide_contribution(self.db, self.admin["id"], result["contribution"]["id"], False)
        items = self.claim(at(D0 - timedelta(days=1), 9))
        self.assertIn("Bola", self.names_by_kind(items)[("member", "before")])

    def test_due_day_then_overdue_days(self):
        self.claim(at(D0 - timedelta(days=1), 9))
        due = self.claim(at(D0, 9))
        self.assertEqual({(i["type"], i["kind"]) for i in due}, {("member", "due")})
        self.assertEqual(self.claim(at(D0, 15)), [])

        day1 = self.claim(at(D0 + timedelta(days=1), 9))
        kinds = self.names_by_kind(day1)
        self.assertEqual(kinds[("member", "overdue1")], {"Admin A", "Bola", "Chidi", "Dami"})
        digest = [i for i in day1 if i["type"] == "admin"]
        self.assertEqual(len(digest), 1)
        self.assertEqual(digest[0]["telegram_id"], 100)
        self.assertEqual(sorted(digest[0]["names"]), ["Admin A", "Bola", "Chidi", "Dami"])
        self.assertEqual(digest[0]["days_overdue"], 1)
        self.assertEqual(self.claim(at(D0 + timedelta(days=2), 9)), [])  # nothing new on day 2

        day3 = self.claim(at(D0 + timedelta(days=3), 9))
        self.assertEqual({(i["type"], i["kind"]) for i in day3}, {("member", "overdue3"), ("admin", "admin_overdue3")})
        self.assertEqual({i["days_overdue"] for i in day3}, {3})
        self.assertEqual(self.claim(at(D0 + timedelta(days=9), 9)), [])  # and then it stops

    def test_digest_lists_only_people_who_are_still_unpaid(self):
        self.pay(self.admin)
        self.pay(self.bola)
        items = self.claim(at(D0 + timedelta(days=1), 9))
        digest = next(i for i in items if i["type"] == "admin")
        self.assertEqual(sorted(digest["names"]), ["Chidi", "Dami"])

    def test_no_digest_and_no_reminders_when_everyone_has_paid(self):
        for user in (self.admin, self.bola, self.chidi, self.dami):
            self.pay(user)
        self.assertEqual(self.claim(at(D0 + timedelta(days=1), 9)), [])

    def test_after_downtime_only_the_latest_message_is_sent_to_each_person(self):
        items = self.claim(at(D0 + timedelta(days=5), 10))
        members = [i for i in items if i["type"] == "member"]
        self.assertEqual(len(members), 4)
        self.assertEqual({i["kind"] for i in members}, {"overdue3"})
        self.assertEqual({i["days_overdue"] for i in members}, {5})
        self.assertEqual([i["kind"] for i in items if i["type"] == "admin"], ["admin_overdue3"])
        self.assertEqual(self.claim(at(D0 + timedelta(days=5), 11)), [])
        self.assertEqual(self.claim(at(D0 + timedelta(days=6), 9)), [])

    def test_before_and_due_reminders_are_only_for_their_own_day(self):
        items = self.claim(at(D0, 9))  # nothing was sent yesterday
        self.assertEqual({i["kind"] for i in items}, {"due"})
        self.assertEqual([r for r in self.reminder_rows() if r["kind"] == "before"], [])  # 'before' is not sent late
        self.assertEqual(self.claim(at(D0, 10)), [])

    def test_evening_misses_that_day_and_the_next_day_sends_the_right_one(self):
        self.assertEqual(self.claim(at(D0 - timedelta(days=1), 21)), [])
        self.assertEqual({i["kind"] for i in self.claim(at(D0, 9))}, {"due"})

    def test_only_the_open_round_gets_reminders_and_the_next_round_follows_its_own_dates(self):
        for user in (self.admin, self.bola, self.chidi, self.dami):
            self.pay(user)
        record = payouts.record_payout(self.db, self.admin["id"], self.gid)
        if record["advance"] is None:  # the admin was not the collector, so the collector must confirm
            payouts.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
        self.assertEqual(self.claim(at(D0 + timedelta(days=1), 9)), [])  # round 1 closed, round 2 not due yet
        items = self.claim(at(D0 + timedelta(days=6), 9))  # the day before round 2 is due
        self.assertEqual({(i["kind"], i["round_no"]) for i in items}, {("before", 2)})

    def test_forming_groups_get_no_reminders(self):
        groups.create_group(self.db, self.admin["id"], "Not started", AMOUNT, "weekly", 5, D0, today=TODAY)
        items = self.claim(at(D0 - timedelta(days=1), 9))
        self.assertEqual({i["group_name"] for i in items}, {"Market Ajo"})


class ManualTests(ReminderTestCase):
    def test_admin_nudges_everyone_who_has_not_paid_once_per_day(self):
        self.pay(self.bola)
        day = at(D0, 12)
        result = reminders.claim_manual_reminders(self.db, self.admin["id"], self.gid, day)
        self.assertEqual({i["telegram_id"] for i in result["reminders"]}, {102, 103})  # not the admin, not Bola
        self.assertTrue(all(i["kind"] == "manual" for i in result["reminders"]))
        self.assertEqual((result["already_reminded"], result["unpaid_count"]), (0, 2))

        again = reminders.claim_manual_reminders(self.db, self.admin["id"], self.gid, at(D0, 18))
        self.assertEqual((again["reminders"], again["already_reminded"]), ([], 2))
        tomorrow = reminders.claim_manual_reminders(self.db, self.admin["id"], self.gid, at(D0 + timedelta(days=1), 12))
        self.assertEqual(len(tomorrow["reminders"]), 2)

    def test_manual_nudges_work_at_night_and_do_not_use_up_the_automatic_ones(self):
        reminders.claim_manual_reminders(self.db, self.admin["id"], self.gid, at(D0 - timedelta(days=1), 3))
        self.assertEqual(len(self.claim(at(D0 - timedelta(days=1), 9))), 4)

    def test_only_the_admin_and_only_for_a_running_group(self):
        for person in (self.bola, self.dami):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                reminders.claim_manual_reminders(self.db, person["id"], self.gid, at(D0, 12))
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, D0, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "not started"):
            reminders.claim_manual_reminders(self.db, self.admin["id"], forming["id"], at(D0, 12))

    def test_nobody_to_remind_when_everyone_has_paid(self):
        for user in (self.admin, self.bola, self.chidi, self.dami):
            self.pay(user)
        result = reminders.claim_manual_reminders(self.db, self.admin["id"], self.gid, at(D0, 12))
        self.assertEqual((result["reminders"], result["unpaid_count"]), ([], 0))


class DefaultersTests(ReminderTestCase):
    def test_nobody_is_overdue_before_the_due_date(self):
        result = reminders.defaulters(self.db, self.admin["id"], self.gid, at(D0, 12))
        self.assertEqual((result["overdue"], result["missed"]), ([], []))
        self.assertEqual(result["round"]["round_no"], 1)

    def test_overdue_members_with_days(self):
        self.pay(self.bola)
        self.pay(self.chidi, confirm=False)  # reported: waiting for the admin, so not a defaulter
        result = reminders.defaulters(self.db, self.admin["id"], self.gid, at(D0 + timedelta(days=3), 12))
        self.assertEqual({(d["name"], d["days_overdue"]) for d in result["overdue"]}, {("Admin A", 3), ("Dami", 3)})

    def test_missed_rounds_are_remembered_after_the_round_closes(self):
        for user in (self.admin, self.bola, self.chidi):  # Dami never pays round 1
            self.pay(user)
        record = payouts.record_payout(self.db, self.admin["id"], self.gid)
        if record["advance"] is None:
            payouts.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
        result = reminders.defaulters(self.db, self.admin["id"], self.gid, at(D0 + timedelta(days=2), 12))
        self.assertEqual(result["missed"], [{"name": "Dami", "rounds": [1]}])
        self.assertEqual(result["round"]["round_no"], 2)
        self.assertEqual(result["overdue"], [])  # round 2 is not due yet

    def test_admin_only_and_not_for_forming_groups(self):
        with self.assertRaisesRegex(ServiceError, "Only the group admin"):
            reminders.defaulters(self.db, self.bola["id"], self.gid, at(D0, 12))
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, D0, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "not started"):
            reminders.defaulters(self.db, self.admin["id"], forming["id"], at(D0, 12))

    def test_a_finished_group_still_shows_who_missed_rounds(self):
        everyone = (self.admin, self.bola, self.chidi, self.dami)
        for round_no in range(1, 5):
            for user in everyone:
                if round_no == 2 and user["id"] == self.dami["id"]:
                    continue
                self.pay(user)
            record = payouts.record_payout(self.db, self.admin["id"], self.gid)
            if record["advance"] is None:
                payouts.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)
        result = reminders.defaulters(self.db, self.admin["id"], self.gid, at(D0 + timedelta(days=60), 12))
        self.assertIsNone(result["round"])
        self.assertEqual(result["missed"], [{"name": "Dami", "rounds": [2]}])
        self.assertEqual(result["group"]["status"], "completed")


class RoundStatusOverdueTests(ReminderTestCase):
    def rows(self, viewer, days_after_due):
        today = D0 + timedelta(days=days_after_due)
        view = contributions.round_status(self.db, viewer["id"], self.gid, today)
        return {r["name"]: r for r in view["rows"]}

    def test_overdue_is_shown_only_to_the_admin_and_the_member_concerned(self):
        self.pay(self.bola)
        as_admin = self.rows(self.admin, 2)
        self.assertTrue(as_admin["Chidi"]["overdue"])
        self.assertEqual(as_admin["Chidi"]["days_overdue"], 2)
        self.assertFalse(as_admin["Bola"]["overdue"])
        self.assertTrue(self.rows(self.chidi, 2)["Chidi"]["overdue"])
        as_other = self.rows(self.dami, 2)
        self.assertFalse(as_other["Chidi"]["overdue"])  # a neighbour cannot see it
        self.assertTrue(as_other["Dami"]["overdue"])  # but sees their own

    def test_nobody_is_overdue_on_or_before_the_due_date(self):
        self.assertFalse(any(r["overdue"] for r in self.rows(self.admin, 0).values()))
        self.assertFalse(any(r["overdue"] for r in self.rows(self.admin, -3).values()))

    def test_a_waiting_payment_is_not_overdue(self):
        self.pay(self.chidi, confirm=False)
        self.assertFalse(self.rows(self.admin, 4)["Chidi"]["overdue"])


class UpgradeTests(unittest.TestCase):
    def test_sprint_4_database_upgrades_to_reminders(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            for script in MIGRATIONS[:4]:
                conn.executescript(script)
            conn.execute("PRAGMA user_version = 4")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.commit()
            conn.close()
            db = Database(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                self.assertEqual(conn.execute("SELECT name FROM users").fetchone()["name"], "Old User")
                conn.execute("SELECT * FROM reminders_sent").fetchall()

    def test_sprint_5_database_gets_the_payment_details_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(path)
            for script in MIGRATIONS[:5]:
                conn.executescript(script)
            conn.execute("PRAGMA user_version = 5")
            conn.execute("INSERT INTO users (telegram_id, name, created_at) VALUES (1, 'Old User', 'x')")
            conn.execute(
                "INSERT INTO savings_groups (name, admin_user_id, contribution_kobo, frequency, max_members, "
                "start_date, invite_code, created_at) VALUES ('Old Group', 1, 1000, 'weekly', 5, '2026-12-01', 'abc12345', 'x')")
            conn.commit()
            conn.close()
            db = Database(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                row = conn.execute("SELECT name, payment_details FROM savings_groups").fetchone()
                self.assertEqual((row["name"], row["payment_details"]), ("Old Group", None))


if __name__ == "__main__":
    unittest.main()
