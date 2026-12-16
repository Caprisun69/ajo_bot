import csv
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from bot import pdf as pdfmod
from bot.db import Database
from bot.errors import ServiceError
from bot.services import contributions, groups, payouts, reports, rotation, statements, users
from tests.helpers import fake_receipt

TODAY = date(2026, 10, 8)
START = date(2026, 10, 12)
AMOUNT = 500_000


class StatementTestCase(unittest.TestCase):
    """Started weekly group, order: Bola, Chidi, Dami, Admin. Round 1 (Bola) due on START."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.admin = users.get_or_create_user(self.db, 100, 'Ada "Ace", Jr')  # awkward name on purpose
        self.bola = users.get_or_create_user(self.db, 101, "Bola")
        self.chidi = users.get_or_create_user(self.db, 102, "Chidi Ọkafor")
        self.dami = users.get_or_create_user(self.db, 103, "Dami")
        self.outsider = users.get_or_create_user(self.db, 104, "Outsider")
        self.group = groups.create_group(self.db, self.admin["id"], "Market Ajo", AMOUNT, "weekly", 10, START, today=TODAY)
        self.gid = self.group["id"]
        self.members = {}
        for user in (self.bola, self.chidi, self.dami):
            member = groups.request_to_join(self.db, user["id"], self.group["invite_code"])["member"]
            groups.decide_join(self.db, self.admin["id"], member["id"], True)
            self.members[user["id"]] = member["id"]
        self.members[self.admin["id"]] = groups.list_members(self.db, self.gid)[0]["member_id"]
        rotation.set_order(self.db, self.admin["id"], self.gid,
                           [self.members[u["id"]] for u in (self.bola, self.chidi, self.dami, self.admin)])
        rotation.start_group(self.db, self.admin["id"], self.gid, today=TODAY)

    def pay(self, user):
        result = contributions.report_contribution(self.db, user["id"], self.gid, receipt=fake_receipt())
        if not result["auto_confirmed"]:
            contributions.decide_contribution(self.db, self.admin["id"], result["contribution"]["id"], True)

    def close_round(self, skip=()):
        """Everyone (except `skip`) pays, the admin records the payout, the collector confirms."""
        for user in (self.admin, self.bola, self.chidi, self.dami):
            if user["id"] not in [s["id"] for s in skip]:
                self.pay(user)
        record = payouts.record_payout(self.db, self.admin["id"], self.gid)
        if record["advance"] is None:
            payouts.respond_to_payout(self.db, record["recipient"]["user_id"], record["payout"]["id"], True)

    def finish_group(self):
        for _ in range(4):
            self.close_round()


class StatementTests(StatementTestCase):
    def test_early_in_round_one(self):
        st = statements.member_statement(self.db, self.bola["id"], self.gid, today=START - timedelta(days=1))
        self.assertEqual([r["state"] for r in st["rows"]], ["unpaid", "upcoming", "upcoming", "upcoming"])
        self.assertEqual((st["paid_kobo"], st["due_so_far_kobo"], st["owed_now_kobo"], st["future_kobo"]),
                         (0, AMOUNT, AMOUNT, 3 * AMOUNT))
        self.assertEqual(st["collecting"]["round_no"], 1)
        self.assertFalse(any(r["overdue"] for r in st["rows"]))

    def test_paying_updates_the_totals_and_the_method_is_shown(self):
        self.pay(self.bola)
        st = statements.member_statement(self.db, self.bola["id"], self.gid, today=START)
        row = st["rows"][0]
        self.assertEqual((row["state"], row["source"], row["paid_kobo"]), ("confirmed", "receipt", AMOUNT))
        self.assertEqual((st["paid_kobo"], st["owed_now_kobo"]), (AMOUNT, 0))

    def test_a_waiting_payment_is_not_counted_as_paid(self):
        contributions.report_contribution(self.db, self.chidi["id"], self.gid, receipt=fake_receipt())
        st = statements.member_statement(self.db, self.chidi["id"], self.gid, today=START)
        self.assertEqual((st["rows"][0]["state"], st["paid_kobo"]), ("reported", 0))

    def test_overdue_and_rejected_states(self):
        cid = contributions.report_contribution(self.db, self.dami["id"], self.gid, receipt=fake_receipt())["contribution"]["id"]
        contributions.decide_contribution(self.db, self.admin["id"], cid, False, reason="img")
        st = statements.member_statement(self.db, self.dami["id"], self.gid, today=START + timedelta(days=3))
        row = st["rows"][0]
        self.assertEqual((row["state"], row["overdue"], row["days_overdue"]), ("rejected", True, 3))
        self.assertIn("unclear", row["note"])

    def test_after_a_round_closes_the_collector_sees_what_they_received(self):
        self.close_round()
        st = statements.member_statement(self.db, self.bola["id"], self.gid, today=START + timedelta(days=1))
        self.assertEqual(st["received_kobo"], 4 * AMOUNT)
        self.assertEqual((st["rows"][0]["is_collector"], st["rows"][0]["received_kobo"]), (True, 4 * AMOUNT))
        self.assertEqual(st["rows"][1]["state"], "unpaid")  # round 2 is open now
        other = statements.member_statement(self.db, self.chidi["id"], self.gid, today=START + timedelta(days=1))
        self.assertEqual(other["received_kobo"], 0)

    def test_missing_a_closed_round_is_recorded_as_missed(self):
        self.close_round(skip=[self.dami])
        st = statements.member_statement(self.db, self.dami["id"], self.gid, today=START + timedelta(days=1))
        self.assertEqual((st["rows"][0]["state"], st["missed_rounds"]), ("missed", [1]))
        self.assertEqual(st["owed_now_kobo"], 2 * AMOUNT)  # round 1 missed + round 2 now open

    def test_a_finished_group_has_nothing_in_the_future(self):
        self.finish_group()
        st = statements.member_statement(self.db, self.admin["id"], self.gid, today=START + timedelta(days=40))
        self.assertEqual((st["paid_kobo"], st["owed_now_kobo"], st["future_kobo"], st["received_kobo"]),
                         (4 * AMOUNT, 0, 0, 4 * AMOUNT))
        self.assertTrue(all(r["state"] == "confirmed" for r in st["rows"]))

    def test_outsiders_and_unstarted_groups_are_refused(self):
        with self.assertRaisesRegex(ServiceError, "not a member"):
            statements.member_statement(self.db, self.outsider["id"], self.gid)
        with self.assertRaisesRegex(ServiceError, "not a member"):
            statements.member_statement(self.db, self.bola["id"], 9999)
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, START, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "not started"):
            statements.member_statement(self.db, self.admin["id"], forming["id"])


class ReportTests(StatementTestCase):
    def report(self):
        return reports.build_report(self.db, self.admin["id"], self.gid, today=START + timedelta(days=2))

    def test_numbers_after_one_closed_round(self):
        self.close_round()
        self.pay(self.bola)
        rep = self.report()
        t = rep["totals"]
        self.assertEqual((t["collected_kobo"], t["paid_out_kobo"], t["held_kobo"]), (5 * AMOUNT, 4 * AMOUNT, AMOUNT))
        self.assertEqual((t["rounds_closed"], t["rounds_total"]), (1, 4))
        first, second = rep["rounds"][0], rep["rounds"][1]
        self.assertEqual((first["paid_count"], first["status"], first["payout_status"], first["payout_kobo"]),
                         (4, "closed", "received", 4 * AMOUNT))
        self.assertEqual((second["paid_count"], second["status"], second["payout_status"]), (1, "open", "none"))
        self.assertEqual(rep["rounds"][3]["status"], "upcoming")
        self.assertEqual(len(rep["ledger"]), 8)  # two started rounds x four members

    def test_the_method_of_each_payment_is_reported(self):
        for user in (self.admin, self.bola, self.chidi):
            self.pay(user)
        contributions.record_for_member(self.db, self.admin["id"], self.gid, self.members[self.dami["id"]])
        methods = {x["member"]: x["method"] for x in self.report()["ledger"] if x["round_no"] == 1}
        self.assertEqual(methods['Ada "Ace", Jr'], "admin")
        self.assertEqual(methods["Bola"], "receipt")
        self.assertEqual(methods["Dami"], "admin")

    def test_a_member_who_misses_a_round_is_reported_as_missed(self):
        self.close_round(skip=[self.dami])
        rep = self.report()
        dami = next(m for m in rep["member_summary"] if m["member"] == "Dami")
        self.assertEqual((dami["missed_rounds"], dami["paid_kobo"]), ([1], 0))
        states = {x["member"]: x["state"] for x in rep["ledger"] if x["round_no"] == 1}
        self.assertEqual(states["Dami"], "missed")
        self.assertEqual(rep["rounds"][0]["paid_count"], 3)
        self.assertEqual(rep["totals"]["collected_kobo"], 3 * AMOUNT)

    def test_admin_only_and_not_before_the_start(self):
        for person in (self.bola, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                reports.build_report(self.db, person["id"], self.gid)
        forming = groups.create_group(self.db, self.admin["id"], "New", AMOUNT, "daily", 5, START, today=TODAY)
        with self.assertRaisesRegex(ServiceError, "not started"):
            reports.build_report(self.db, self.admin["id"], forming["id"])

    def test_csv_is_a_clean_table_that_excel_can_open(self):
        self.close_round()
        data = reports.to_csv(self.report())
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))  # byte-order mark for Excel
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["Round", "Due date", "Member", "Status", "Amount (NGN)", "Method", "Date"])
        by_member = {r[2]: r for r in rows[1:] if r[0] == "1"}
        self.assertEqual(by_member['Ada "Ace", Jr'][3:5], ["confirmed", "5000.00"])  # comma and quotes survive
        self.assertIn("Chidi Ọkafor", by_member)
        self.assertEqual(by_member["Bola"][5], "receipt")
        self.assertEqual(len(rows) - 1, 8)

    def test_unpaid_rows_have_no_amount(self):
        rows = list(csv.reader(io.StringIO(reports.to_csv(self.report()).decode("utf-8-sig"))))
        self.assertTrue(all(r[4] == "" for r in rows[1:]))
        self.assertTrue(all(r[3] == "unpaid" for r in rows[1:]))

    def test_pdf_is_valid_and_readable(self):
        self.close_round()
        data = reports.to_pdf(self.report())
        self.assertTrue(data.startswith(b"%PDF-1.4"))
        self.assertTrue(data.rstrip().endswith(b"%%EOF"))
        if shutil.which("pdftotext"):
            path = Path(self._tmp.name) / "r.pdf"
            path.write_bytes(data)
            text = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True).stdout
            for expected in ("Group Savings Report", "Market Ajo", "NGN 5,000", "Bola", "Chidi Okafor", "Page 1 of"):
                self.assertIn(expected, text)
        if shutil.which("qpdf"):
            check = subprocess.run(["qpdf", "--check", str(Path(self._tmp.name) / "r.pdf")], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_filename_is_safe(self):
        self.assertEqual(reports.report_filename("Market Ajo", "pdf", "2026-10-17"), "report-market-ajo-2026-10-17.pdf")
        self.assertEqual(reports.report_filename("../../etc/Passwd Ọ!", "csv", "2026-10-17"), "report-etc-passwd-o-2026-10-17.csv")
        self.assertEqual(reports.report_filename("???", "csv", "2026-10-17"), "report-group-2026-10-17.csv")


class PdfWriterTests(unittest.TestCase):
    def test_text_is_made_safe_for_standard_fonts(self):
        self.assertEqual(pdfmod.ascii_text("₦5,000 Ọkafor Ñandú"), "NGN 5,000 Okafor Nandu")
        self.assertEqual(pdfmod.ascii_text("tab\there\x00"), "tab here ")
        self.assertEqual(pdfmod.ascii_text("emoji 😀"), "emoji ?")

    def test_many_rows_flow_onto_extra_pages_with_footers(self):
        doc = pdfmod.SimplePdf("Long", "left footer")
        doc.heading("Title")
        doc.table(["N", "Name"], [[str(i), f"Row {i}"] for i in range(200)], "rl")
        data = doc.render()
        self.assertGreaterEqual(len(doc.pages), 3)
        if shutil.which("pdftotext"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "long.pdf"
                path.write_bytes(data)
                text = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True).stdout
                self.assertIn(f"Page 1 of {len(doc.pages)}", text)
                self.assertIn(f"Page {len(doc.pages)} of {len(doc.pages)}", text)
                self.assertIn("Row 199", text)

    def test_brackets_and_backslashes_do_not_break_the_file(self):
        doc = pdfmod.SimplePdf("Odd (title) \\", "f")
        doc.paragraph("a (b) c \\ d)))")
        self.assertTrue(doc.render().startswith(b"%PDF-1.4"))
        if shutil.which("qpdf"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "odd.pdf"
                path.write_bytes(doc.render())
                self.assertEqual(subprocess.run(["qpdf", "--check", str(path)], capture_output=True).returncode, 0)

    def test_a_wide_table_is_squeezed_to_fit_the_page(self):
        doc = pdfmod.SimplePdf("Wide", "f")
        doc.table(["A", "B"], [["x" * 150, "y" * 150]], "ll")
        longest = max(len(c.split("(")[-1]) for c in doc.pages[0] if "Tj" in c)
        self.assertLess(longest, 200)


class NewCycleTests(StatementTestCase):
    def test_next_cycle_keeps_settings_and_members(self):
        groups.set_payment_details(self.db, self.admin["id"], self.gid, "GTBank 0123456789")
        self.finish_group()
        new_start = START + timedelta(days=60)
        result = groups.start_new_cycle(self.db, self.admin["id"], self.gid, new_start, today=START + timedelta(days=40))
        g = result["group"]
        self.assertEqual((g["name"], g["cycle_no"], g["previous_group_id"], g["status"]), ("Market Ajo (cycle 2)", 2, self.gid, "forming"))
        self.assertEqual((g["contribution_kobo"], g["frequency"], g["max_members"], g["start_date"]),
                         (AMOUNT, "weekly", 10, new_start.isoformat()))
        self.assertEqual(g["payment_details"], "GTBank 0123456789")
        self.assertNotEqual(g["invite_code"], self.group["invite_code"])
        names = [m["name"] for m in groups.list_members(self.db, g["id"])]
        self.assertEqual(names[0], 'Ada "Ace", Jr')  # the admin comes first
        self.assertEqual(sorted(names), sorted(['Ada "Ace", Jr', "Bola", "Chidi Ọkafor", "Dami"]))
        self.assertEqual(groups.get_group_detail(self.db, g["id"], self.bola["id"])["group"]["status"], "forming")

    def test_the_next_cycle_can_be_run_like_any_group(self):
        self.finish_group()
        g = groups.start_new_cycle(self.db, self.admin["id"], self.gid, START + timedelta(days=60), today=START + timedelta(days=40))["group"]
        rotation.draw_order(self.db, self.admin["id"], g["id"])
        started = rotation.start_group(self.db, self.admin["id"], g["id"], today=START + timedelta(days=41))
        self.assertEqual(len(started["rounds"]), 4)

    def test_name_does_not_pile_up_suffixes_and_stays_short(self):
        self.finish_group()
        long_name = "N" * 50
        with self.db.transaction() as conn:
            conn.execute("UPDATE savings_groups SET name = ?, cycle_no = 2 WHERE id = ?", (long_name + " (cycle 2)"[:0] or long_name, self.gid))
        g = groups.start_new_cycle(self.db, self.admin["id"], self.gid, START + timedelta(days=60), today=START + timedelta(days=40))["group"]
        self.assertTrue(g["name"].endswith(" (cycle 3)"))
        self.assertLessEqual(len(g["name"]), groups.NAME_MAX)

    def test_cycle_three_replaces_the_old_suffix(self):
        self.finish_group()
        with self.db.transaction() as conn:
            conn.execute("UPDATE savings_groups SET name = 'Market Ajo (cycle 2)', cycle_no = 2 WHERE id = ?", (self.gid,))
        g = groups.start_new_cycle(self.db, self.admin["id"], self.gid, START + timedelta(days=60), today=START + timedelta(days=40))["group"]
        self.assertEqual(g["name"], "Market Ajo (cycle 3)")

    def test_refusals(self):
        later = START + timedelta(days=60)
        with self.assertRaisesRegex(ServiceError, "only after this one has completed"):
            groups.start_new_cycle(self.db, self.admin["id"], self.gid, later, today=TODAY)
        self.finish_group()
        today = START + timedelta(days=40)
        for person in (self.bola, self.outsider):
            with self.assertRaisesRegex(ServiceError, "Only the group admin"):
                groups.start_new_cycle(self.db, person["id"], self.gid, later, today=today)
        with self.assertRaisesRegex(ServiceError, "cannot be in the past"):
            groups.start_new_cycle(self.db, self.admin["id"], self.gid, today - timedelta(days=1), today=today)
        groups.start_new_cycle(self.db, self.admin["id"], self.gid, later, today=today)
        with self.assertRaisesRegex(ServiceError, "already been started"):
            groups.start_new_cycle(self.db, self.admin["id"], self.gid, later, today=today)

    def test_it_is_written_to_the_audit_log(self):
        self.finish_group()
        g = groups.start_new_cycle(self.db, self.admin["id"], self.gid, START + timedelta(days=60), today=START + timedelta(days=40))["group"]
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM audit_log WHERE action = 'cycle_started'").fetchone()
        self.assertEqual(row["group_id"], g["id"])
        self.assertEqual(json.loads(row["details"]), {"from_group": self.gid, "cycle_no": 2, "members": 4})


if __name__ == "__main__":
    unittest.main()
