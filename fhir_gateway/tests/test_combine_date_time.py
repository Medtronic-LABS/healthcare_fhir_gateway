"""combine_date_time: Frappe hands the time over as a timedelta or an unpadded string, and the OpenHIM
channel rejects `2026-12-18T3:46:32` (HTTP 422, HAPI-1821), so every hour before 10:00 must be padded."""

import datetime
import unittest

from fhir_gateway.mappers._shared import combine_date_time


class TestCombineDateTime(unittest.TestCase):
	def test_early_morning_string_is_zero_padded(self):
		self.assertEqual(combine_date_time("2026-12-18", "3:46:32"), "2026-12-18T03:46:32")

	def test_timedelta_is_zero_padded(self):
		self.assertEqual(
			combine_date_time(
				datetime.date(2026, 12, 18), datetime.timedelta(hours=3, minutes=46, seconds=32)
			),
			"2026-12-18T03:46:32",
		)

	def test_already_padded_time_is_unchanged(self):
		self.assertEqual(combine_date_time("2026-04-21", "22:08:03"), "2026-04-21T22:08:03")

	def test_time_object(self):
		self.assertEqual(combine_date_time("2026-01-01", datetime.time(9, 5)), "2026-01-01T09:05:00")

	def test_no_time_gives_the_bare_date(self):
		self.assertEqual(combine_date_time("2026-01-01", None), "2026-01-01")

	def test_no_date_gives_none(self):
		self.assertIsNone(combine_date_time(None, "10:00:00"))
