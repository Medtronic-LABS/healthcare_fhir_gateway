"""Fixes from the phase 0 review: held rows are found by patient, a release is atomic and also runs
from the scheduler, a rename keeps the rows, a manual release cannot send an identifier-only payload,
and the read API's `_lastUpdated` filter understands the UTC instants it now emits."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime

from fhir_gateway.mappers import encounter as encounter_mapper
from fhir_gateway.mappers._shared import fhir_instant_to_site_time
from fhir_gateway.sync import held
from fhir_gateway.tests._support import make_patient, site_timezone
from fhir_gateway.tests.test_sync_held_edges import HeldFixtures

DELIVERY = "FHIR Sync Delivery"
EVENT = "FHIR Sync Event"


class TestHeldLookupAndRelease(HeldFixtures):
	def setUp(self):
		super().setUp()
		self._destination()

	def _held_delivery(self, patient):
		encounter = self._submit_encounter(patient)
		return encounter, self._deliveries(encounter)[0]

	def test_a_held_delivery_is_tagged_with_its_patient_and_released_untagged(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		encounter, delivery = self._held_delivery(patient)
		self.assertEqual(frappe.db.get_value(DELIVERY, delivery.name, "held_for_patient"), patient.name)

		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		self.assertEqual(self._deliveries(encounter)[0].status, "Pending")
		self.assertFalse(frappe.db.get_value(DELIVERY, delivery.name, "held_for_patient"))

	def test_a_patient_with_a_upid_is_never_tagged(self):
		patient = self._track(make_patient(first_name="Held Fix"))
		encounter = self._submit_encounter(patient)
		delivery = self._deliveries(encounter)[0]
		self.assertFalse(frappe.db.get_value(DELIVERY, delivery.name, "held_for_patient"))

	def test_a_new_patient_does_not_trigger_a_release_scan(self):
		new = frappe.get_doc(
			{"doctype": "Patient", "first_name": "Held Fix", "sex": "Male", "uid": "TEST-NEW"}
		)
		new.flags.in_insert = True
		with patch("fhir_gateway.sync.held.release_for_patient") as release:
			held.on_patient_update(new)
		release.assert_not_called()

	def test_the_scheduler_releases_rows_whose_patient_got_a_upid_without_the_hook(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		encounter, _ = self._held_delivery(patient)
		frappe.db.commit()
		# the UPID arrives by a path that never ran the hook (the race the review described)
		frappe.db.set_value("Patient", patient.name, "uid", f"TEST-{uuid.uuid4()}")
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)

		held.release_resolvable()

		delivery = self._deliveries(encounter)[0]
		self.assertEqual(delivery.status, "Pending")
		self.assertTrue(
			self._payload(delivery.sync_event)["subject"]["reference"].startswith("Patient/TEST-")
		)

	def test_the_scheduler_leaves_patients_without_a_upid_alone(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		encounter, _ = self._held_delivery(patient)
		held.release_resolvable()
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)

	def test_a_rename_retags_the_held_rows_and_their_payload(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		old = patient.name
		_, delivery = self._held_delivery(patient)

		held.on_patient_rename(patient, "after_rename", old, "RENAMED-PATIENT", False)

		self.assertEqual(frappe.db.get_value(DELIVERY, delivery.name, "held_for_patient"), "RENAMED-PATIENT")
		subject = self._payload(delivery.sync_event)["subject"]
		self.assertEqual(subject["identifier"]["value"], "RENAMED-PATIENT")

	def test_a_manual_release_is_refused_until_the_patient_has_a_upid(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		_, row = self._held_delivery(patient)
		delivery = frappe.get_doc(DELIVERY, row.name)
		delivery.status = "Pending"
		with self.assertRaises(frappe.ValidationError):
			delivery.save(ignore_permissions=True)

	def test_a_manual_release_after_the_upid_rewrites_the_subject(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		_, row = self._held_delivery(patient)
		upid = f"TEST-{uuid.uuid4()}"
		frappe.db.set_value("Patient", patient.name, "uid", upid)  # no hook: the row is still Held

		delivery = frappe.get_doc(DELIVERY, row.name)
		delivery.status = "Pending"
		delivery.save(ignore_permissions=True)

		self.assertEqual(self._payload(row.sync_event)["subject"]["reference"], f"Patient/{upid}")
		self.assertFalse(frappe.db.get_value(DELIVERY, row.name, "held_for_patient"))

	def test_stale_held_rows_raise_one_error_log_entry(self):
		patient = self._track(make_patient(first_name="Held Fix", uid=""))
		_, row = self._held_delivery(patient)
		with patch("fhir_gateway.sync.held.frappe.log_error") as log_error:
			held.warn_stale()
			log_error.assert_not_called()  # fresh
			frappe.db.set_value(
				DELIVERY, row.name, "creation", add_days(now_datetime(), -8), update_modified=False
			)
			held.warn_stale()
			log_error.assert_called_once()


class TestLastUpdatedFilter(unittest.TestCase):
	def test_a_utc_instant_is_compared_in_site_time(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(fhir_instant_to_site_time("ge2026-01-01T07:00:00Z"), "2026-01-01 10:00:00")

	def test_an_offset_is_converted_too(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(fhir_instant_to_site_time("2026-01-01T10:00:00+03:00"), "2026-01-01 10:00:00")
			self.assertEqual(fhir_instant_to_site_time("gt2026-01-01T10:00:00+00:00"), "2026-01-01 13:00:00")

	def test_a_zone_west_of_utc_does_not_lose_hours(self):
		with site_timezone("America/New_York"):
			self.assertEqual(fhir_instant_to_site_time("ge2026-01-01T07:00:00Z"), "2026-01-01 02:00:00")

	def test_a_naive_value_is_taken_as_site_time_and_a_bare_date_is_left_alone(self):
		with site_timezone("Asia/Riyadh"):
			self.assertEqual(fhir_instant_to_site_time("2026-01-01T07:00:00"), "2026-01-01 07:00:00")
			self.assertEqual(fhir_instant_to_site_time("ge2026-01-01"), "2026-01-01")

	def test_the_round_trip_a_client_does_returns_no_duplicates(self):
		"""A client takes `meta.lastUpdated` from a resource and sends it back as `_lastUpdated`."""
		from fhir_gateway.mappers._shared import as_str_datetime

		with site_timezone("Asia/Riyadh"):
			modified = "2026-01-01 10:00:00.250000"
			instant = as_str_datetime(modified)
			self.assertEqual(instant, "2026-01-01T07:00:00Z")
			filters = encounter_mapper.build_filters({"_lastUpdated": f"ge{instant}"})
			self.assertEqual(filters["modified"], (">=", "2026-01-01 10:00:00"))
