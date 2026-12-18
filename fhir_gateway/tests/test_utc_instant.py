"""to_utc_instant / as_str_datetime / combine_date_time: a naive Frappe date-time is read in the site's
timezone and sent as a UTC instant with a `Z`, so a receiver measuring a follow-up window from the
timestamp cannot mistake 10:00 in Riyadh for 10:00 UTC."""

import datetime
import unittest
from unittest.mock import patch

from fhir_gateway.mappers._shared import as_str_datetime, combine_date_time, to_utc_instant
from fhir_gateway.tests._support import site_timezone


class TestToUtcInstant(unittest.TestCase):
	def test_naive_value_is_read_in_the_site_timezone(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 1, 1, 10, 0, 0)), "2026-01-01T07:00:00Z")

	def test_a_time_just_after_midnight_lands_on_the_previous_day_in_utc(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 1, 1, 1, 0, 0)), "2025-12-31T22:00:00Z")

	def test_utc_site_is_unchanged(self):
		with site_timezone("UTC"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 1, 1, 10, 0, 0)), "2026-01-01T10:00:00Z")

	def test_daylight_saving_follows_the_date(self):
		with site_timezone("America/New_York"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 7, 1, 10, 0, 0)), "2026-07-01T14:00:00Z")
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 1, 1, 10, 0, 0)), "2026-01-01T15:00:00Z")

	def test_an_aware_value_is_converted_not_reinterpreted(self):
		aware = datetime.datetime(2026, 1, 1, 10, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5)))
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(to_utc_instant(aware), "2026-01-01T05:00:00Z")

	def test_fractional_seconds_are_dropped(self):
		with site_timezone("UTC"):
			self.assertEqual(
				to_utc_instant(datetime.datetime(2026, 1, 1, 10, 0, 0, 123456)), "2026-01-01T10:00:00Z"
			)


class TestAsStrDatetime(unittest.TestCase):
	def setUp(self):
		patcher = site_timezone("Asia/Riyadh")
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_empty_values_give_none(self):
		for value in (None, "", 0):
			self.assertIsNone(as_str_datetime(value))

	def test_datetime_object_becomes_a_utc_instant(self):
		self.assertEqual(as_str_datetime(datetime.datetime(2026, 1, 1, 10, 0, 0)), "2026-01-01T07:00:00Z")

	def test_a_datetime_string_with_a_space_or_a_T_is_converted(self):
		self.assertEqual(as_str_datetime("2026-01-01 10:00:00"), "2026-01-01T07:00:00Z")
		self.assertEqual(as_str_datetime("2026-01-01 10:00:00.123456"), "2026-01-01T07:00:00Z")
		self.assertEqual(as_str_datetime("2026-01-01T10:00:00"), "2026-01-01T07:00:00Z")

	def test_a_bare_date_stays_a_date(self):
		self.assertEqual(as_str_datetime(datetime.date(2026, 1, 1)), "2026-01-01")
		self.assertEqual(as_str_datetime("2026-01-01"), "2026-01-01")


class TestCombineDateTimeIsUtc(unittest.TestCase):
	def test_date_and_time_become_a_utc_instant(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(combine_date_time("2026-12-18", "3:46:32"), "2026-12-18T00:46:32Z")

	def test_the_site_timezone_is_read_at_call_time(self):
		with patch("fhir_gateway.mappers._shared.get_system_timezone", return_value="UTC"):
			self.assertEqual(combine_date_time("2026-12-18", "03:46:32"), "2026-12-18T03:46:32Z")


class TestUtcInstantEdges(unittest.TestCase):
	def test_a_nonexistent_dst_gap_time_is_read_with_the_pre_transition_offset(self):
		# 2026-03-08 02:30 never happened in New York (clocks jump 02:00 -> 03:00); it must still
		# convert, deterministically, rather than raise.
		with site_timezone("America/New_York"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 3, 8, 2, 30, 0)), "2026-03-08T07:30:00Z")

	def test_an_ambiguous_dst_overlap_time_is_read_as_the_first_occurrence(self):
		# 2026-11-01 01:30 happens twice in New York; the first (EDT, UTC-4) is used.
		with site_timezone("America/New_York"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 11, 1, 1, 30, 0)), "2026-11-01T05:30:00Z")

	def test_the_instants_either_side_of_a_dst_change_are_an_hour_apart_in_wall_time_only(self):
		with site_timezone("America/New_York"):
			before = to_utc_instant(datetime.datetime(2026, 3, 8, 1, 59, 0))
			after = to_utc_instant(datetime.datetime(2026, 3, 8, 3, 0, 0))
		self.assertEqual((before, after), ("2026-03-08T06:59:00Z", "2026-03-08T07:00:00Z"))

	def test_a_site_ahead_of_utc_crosses_midnight_backwards_and_one_behind_crosses_forwards(self):
		with site_timezone("Pacific/Auckland"):  # UTC+13 in January
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 1, 1, 5, 0, 0)), "2025-12-31T16:00:00Z")
		with site_timezone("America/Los_Angeles"):  # UTC-8 in January
			self.assertEqual(
				to_utc_instant(datetime.datetime(2026, 12, 31, 20, 0, 0)), "2027-01-01T04:00:00Z"
			)

	def test_a_fractional_hour_zone_is_converted_exactly(self):
		with site_timezone("Asia/Kolkata"):
			self.assertEqual(to_utc_instant(datetime.datetime(2026, 1, 1, 10, 0, 0)), "2026-01-01T04:30:00Z")

	def test_modified_with_microseconds_has_no_fraction_in_the_instant(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(
				as_str_datetime(datetime.datetime(2026, 1, 1, 10, 0, 0, 999999)), "2026-01-01T07:00:00Z"
			)
			self.assertEqual(as_str_datetime("2026-01-01 10:00:00.999999"), "2026-01-01T07:00:00Z")

	def test_a_string_that_already_carries_an_offset_is_converted_not_reinterpreted(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(as_str_datetime("2026-01-01T10:00:00+05:00"), "2026-01-01T05:00:00Z")

	def test_a_string_already_in_utc_is_not_shifted_again(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(as_str_datetime("2026-01-01T10:00:00Z"), "2026-01-01T10:00:00Z")

	def test_a_datetime_at_exact_midnight_converts_and_is_not_mistaken_for_a_date(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(as_str_datetime(datetime.datetime(2026, 1, 1, 0, 0, 0)), "2025-12-31T21:00:00Z")

	def test_a_time_before_the_offset_in_combine_date_time_moves_the_date_back(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(combine_date_time("2026-01-01", "02:59:59"), "2025-12-31T23:59:59Z")

	def test_combine_date_time_accepts_a_timedelta_time(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(
				combine_date_time(datetime.date(2026, 1, 1), datetime.timedelta(hours=10, minutes=5)),
				"2026-01-01T07:05:00Z",
			)

	def test_combine_date_time_without_a_time_stays_a_bare_date(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(combine_date_time("2026-01-01", None), "2026-01-01")
			self.assertIsNone(combine_date_time(None, "10:00:00"))

	def test_every_instant_matches_the_fhir_instant_pattern(self):
		with site_timezone("Asia/Riyadh"):
			for value in (datetime.datetime(2026, 1, 1, 10, 0, 1, 5), "2026-06-30 23:59:59"):
				self.assertRegex(as_str_datetime(value), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
