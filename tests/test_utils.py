import unittest
from datetime import date

from bot.errors import ServiceError
from bot.utils import format_naira, parse_date, parse_naira


class ParseNairaTests(unittest.TestCase):
    def test_plain_and_formatted_amounts(self):
        self.assertEqual(parse_naira("5000"), 500_000)
        self.assertEqual(parse_naira("5,000"), 500_000)
        self.assertEqual(parse_naira("₦5000"), 500_000)
        self.assertEqual(parse_naira(" N 2,500.50 "), 250_050)
        self.assertEqual(parse_naira("NGN100"), 10_000)

    def test_rejects_bad_amounts(self):
        for bad in ["", "abc", "0", "-100", "12.345", "nan", "inf", "999999999999"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ServiceError):
                    parse_naira(bad)


class FormatNairaTests(unittest.TestCase):
    def test_formatting(self):
        self.assertEqual(format_naira(500_000), "₦5,000")
        self.assertEqual(format_naira(250_050), "₦2,500.50")
        self.assertEqual(format_naira(5), "₦0.05")


class ParseDateTests(unittest.TestCase):
    def test_accepted_formats(self):
        expected = date(2026, 11, 1)
        for text in ["2026-11-01", "01/11/2026", "01-11-2026", " 2026-11-01 "]:
            with self.subTest(text=text):
                self.assertEqual(parse_date(text), expected)

    def test_rejects_bad_dates(self):
        for bad in ["", "tomorrow", "2026-13-01", "32/01/2026"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ServiceError):
                    parse_date(bad)


if __name__ == "__main__":
    unittest.main()
