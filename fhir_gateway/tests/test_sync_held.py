"""sync/held.py: a patient with no UPID cannot be attributed by the CCE emitter, so their events are
written but their deliveries are Held -- and setting the UPID releases them, with the UPID in the
subject. Held rows are never swept, retried or purged in the meantime."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from fhir_gateway.sync import held
from fhir_gateway.tests._support import (
	ensure_appointment_type,
	ensure_practitioner,
	make_patient,
	make_sync_destination,
	site_timezone,
)

DELIVERY = "FHIR Sync Delivery"
EVENT = "FHIR Sync Event"


class TestHeldDeliveries(unittest.TestCase):
	def setUp(self):
		self._docs = []
		self._started = now_datetime()
		tz = site_timezone()
		tz.start()
		self.addCleanup(tz.stop)
		self.destination = self._track(
			make_sync_destination(
				destination_name=f"Held Test {uuid.uuid4().hex[:8]}", resource_types=["Encounter"]
			)
		)
		enqueue = patch("fhir_gateway.sync.dispatcher.enqueue_attempt")
		self.enqueue_attempt = enqueue.start()
		self.addCleanup(enqueue.stop)

	def tearDown(self):
		for event in frappe.get_all(
			EVENT, filters={"source_name": ["in", self._source_names()]}, pluck="name"
		):
			frappe.db.delete(DELIVERY, {"sync_event": event})
			frappe.db.delete(EVENT, {"name": event})
		for doctype, name in reversed(self._docs):
			if not frappe.db.exists(doctype, name):
				continue
			doc = frappe.get_doc(doctype, name)
			if doc.meta.is_submittable and doc.docstatus == 1:
				frappe.db.set_value(doctype, name, "docstatus", 2)
			frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
		frappe.db.delete("Error Log", {"method": ["like", "FHIR sync%"], "creation": [">=", self._started]})
		frappe.db.commit()

	def _track(self, doc):
		self._docs.append((doc.doctype, doc.name))
		return doc

	def _source_names(self):
		return [name for _, name in self._docs] or ["-"]

	def _submit_encounter(self, patient):
		doc = frappe.get_doc(
			{
				"doctype": "Patient Encounter",
				"patient": patient.name,
				"practitioner": ensure_practitioner(),
				"encounter_date": "2026-01-01",
				"encounter_time": "10:00:00",
				"appointment_type": ensure_appointment_type(),
			}
		)
		doc.insert(ignore_permissions=True)
		self._track(doc)
		doc.submit()
		return doc

	def _deliveries(self, encounter):
		events = frappe.get_all(EVENT, filters={"source_name": encounter.name}, pluck="name")
		return frappe.get_all(
			DELIVERY,
			filters={"sync_event": ["in", events or ["-"]]},
			fields=["name", "sync_event", "status", "last_error", "destination"],
		)

	def _payload(self, event_name):
		return json.loads(frappe.db.get_value(EVENT, event_name, "fhir_payload"))

	def test_a_patient_with_a_upid_is_sent_as_before(self):
		patient = self._track(make_patient(first_name="Held Test"))
		deliveries = self._deliveries(self._submit_encounter(patient))
		self.assertEqual([d.status for d in deliveries], ["Pending"])
		self.enqueue_attempt.assert_not_called()  # runs after commit
		frappe.db.commit()
		self.enqueue_attempt.assert_called_once()

	def test_a_patient_without_a_upid_has_their_events_held(self):
		for blank in ("", "   "):
			with self.subTest(uid=blank):
				self.enqueue_attempt.reset_mock()
				patient = self._track(make_patient(first_name="Held Test", uid=blank))
				deliveries = self._deliveries(self._submit_encounter(patient))
				self.assertEqual(len(deliveries), 1)
				self.assertEqual(deliveries[0].status, held.HELD)
				self.assertIn("no UPID", deliveries[0].last_error)
				frappe.db.commit()
				self.enqueue_attempt.assert_not_called()

	def test_the_held_event_is_still_stored_with_a_logical_reference(self):
		patient = self._track(make_patient(first_name="Held Test", uid=""))
		delivery = self._deliveries(self._submit_encounter(patient))[0]
		subject = self._payload(delivery.sync_event)["subject"]
		self.assertNotIn("reference", subject)
		self.assertEqual(subject["identifier"]["value"], patient.name)

	def test_setting_the_upid_releases_the_held_deliveries_with_the_upid_in_the_subject(self):
		patient = self._track(make_patient(first_name="Held Test", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)

		upid = f"TEST-{uuid.uuid4()}"
		patient.reload()
		patient.uid = upid
		patient.save(ignore_permissions=True)
		frappe.db.commit()

		delivery = self._deliveries(encounter)[0]
		self.assertEqual(delivery.status, "Pending")
		self.assertEqual(delivery.last_error or "", "")
		subject = self._payload(delivery.sync_event)["subject"]
		self.assertEqual(subject["reference"], f"Patient/{upid}")
		self.assertEqual(subject["identifier"]["value"], upid)
		self.enqueue_attempt.assert_called_once_with(delivery.name)

	def test_releasing_one_patient_leaves_another_patients_held_deliveries_alone(self):
		first = self._track(make_patient(first_name="Held One", uid=""))
		second = self._track(make_patient(first_name="Held Two", uid=""))
		first_encounter = self._submit_encounter(first)
		second_encounter = self._submit_encounter(second)
		frappe.db.commit()

		first.reload()
		first.uid = f"TEST-{uuid.uuid4()}"
		first.save(ignore_permissions=True)
		frappe.db.commit()

		self.assertEqual(self._deliveries(first_encounter)[0].status, "Pending")
		self.assertEqual(self._deliveries(second_encounter)[0].status, held.HELD)

	def test_saving_a_patient_without_changing_the_upid_releases_nothing(self):
		patient = self._track(make_patient(first_name="Held Test", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		patient.reload()
		patient.first_name = "Held Test Renamed"
		patient.save(ignore_permissions=True)
		frappe.db.commit()
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)
		self.enqueue_attempt.assert_not_called()

	def test_a_failure_while_releasing_never_blocks_the_patient_save(self):
		patient = self._track(make_patient(first_name="Held Test", uid=""))
		patient.reload()
		patient.uid = f"TEST-{uuid.uuid4()}"
		with patch("fhir_gateway.sync.held.release_for_patient", side_effect=RuntimeError("boom")):
			patient.save(ignore_permissions=True)  # must not raise
		self.assertEqual(frappe.db.get_value("Patient", patient.name, "uid"), patient.uid)

	def test_held_deliveries_are_not_swept_as_due(self):
		from fhir_gateway.sync import dispatcher

		patient = self._track(make_patient(first_name="Held Test", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		delivery = self._deliveries(encounter)[0]
		dispatcher.sweep_due_deliveries()  # enqueues through the patched attempt
		swept = [call.args[0] for call in self.enqueue_attempt.call_args_list]
		self.assertNotIn(delivery.name, swept)
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)
