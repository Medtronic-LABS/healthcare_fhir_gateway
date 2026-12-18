"""sync/held.py edge cases: several held encounters released together, repeated/changed/cleared UPIDs,
atomicity of a release that fails half way, destinations enabled/disabled around the hold, and how
Held rows interact with Bundle delivery, the sweep and retention. The read API's `Z` timestamps are
checked at the end through the real router."""

import json
import re
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from fhir_gateway import router
from fhir_gateway.sync import dispatcher, held, retention
from fhir_gateway.tests._support import (
	LoopbackServer,
	ensure_appointment_type,
	ensure_practitioner,
	local_request,
	make_patient,
	make_sync_destination,
	site_timezone,
)

DELIVERY = "FHIR Sync Delivery"
EVENT = "FHIR Sync Event"


class HeldFixtures(unittest.TestCase):
	def setUp(self):
		self._docs = []
		self._events = []
		self._started = now_datetime()
		tz = site_timezone()
		tz.start()
		self.addCleanup(tz.stop)
		enqueue = patch("fhir_gateway.sync.dispatcher.enqueue_attempt")
		self.enqueue_attempt = enqueue.start()
		self.addCleanup(enqueue.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		sources = [name for _, name in self._docs] or ["-"]
		events = set(self._events) | set(
			frappe.get_all(EVENT, filters={"source_name": ["in", sources]}, pluck="name")
		)
		for event in events:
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

	def _destination(self, **fields):
		fields.setdefault("destination_name", f"Held Edge {uuid.uuid4().hex[:8]}")
		fields.setdefault("resource_types", ["Encounter"])
		return self._track(make_sync_destination(**fields))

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
			fields=["name", "sync_event", "status", "attempt_count", "destination"],
		)

	def _payload(self, event_name):
		return json.loads(frappe.db.get_value(EVENT, event_name, "fhir_payload"))

	def _set_upid(self, patient, upid):
		patient.reload()
		patient.uid = upid
		patient.save(ignore_permissions=True)
		frappe.db.commit()


class TestHeldRelease(HeldFixtures):
	def setUp(self):
		super().setUp()
		self.destination = self._destination()

	def test_two_held_encounters_of_one_patient_are_released_together(self):
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		first, second = self._submit_encounter(patient), self._submit_encounter(patient)
		frappe.db.commit()
		upid = f"TEST-{uuid.uuid4()}"
		self._set_upid(patient, upid)
		for encounter in (first, second):
			[delivery] = self._deliveries(encounter)
			self.assertEqual(delivery.status, "Pending")
			self.assertEqual(self._payload(delivery.sync_event)["subject"]["reference"], f"Patient/{upid}")
		self.assertEqual(self.enqueue_attempt.call_count, 2)

	def test_release_is_idempotent(self):
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		[delivery] = self._deliveries(encounter)
		payload = frappe.db.get_value(EVENT, delivery.sync_event, "fhir_payload")
		self.enqueue_attempt.reset_mock()

		self.assertEqual(held.release_for_patient(patient.name), [])
		frappe.db.commit()

		self.assertEqual(frappe.db.get_value(EVENT, delivery.sync_event, "fhir_payload"), payload)
		self.enqueue_attempt.assert_not_called()

	def test_releasing_does_not_reset_a_delivery_that_has_moved_on(self):
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		[delivery] = self._deliveries(encounter)
		frappe.db.set_value(DELIVERY, delivery.name, {"status": "Delivered", "attempt_count": 1})
		held.release_for_patient(patient.name)
		self.assertEqual(self._deliveries(encounter)[0].status, "Delivered")

	def test_changing_a_released_patients_upid_does_not_touch_the_sent_events(self):
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		first = f"TEST-{uuid.uuid4()}"
		self._set_upid(patient, first)
		self.enqueue_attempt.reset_mock()
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		[delivery] = self._deliveries(encounter)
		self.assertEqual(self._payload(delivery.sync_event)["subject"]["reference"], f"Patient/{first}")
		self.enqueue_attempt.assert_not_called()

	def test_clearing_a_upid_holds_nothing_retroactively_and_releases_nothing(self):
		patient = self._track(make_patient(first_name="Held Edge"))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		self._set_upid(patient, "")
		self.assertEqual(self._deliveries(encounter)[0].status, "Pending")
		self.assertEqual(frappe.get_all("Error Log", filters={"method": ["like", "FHIR sync%"]}), [])

	def test_a_new_encounter_after_the_upid_was_cleared_is_held_again(self):
		patient = self._track(make_patient(first_name="Held Edge"))
		self._set_upid(patient, "")
		encounter = self._submit_encounter(patient)
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)

	def test_a_whitespace_only_upid_does_not_release(self):
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		self._set_upid(patient, "   ")
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)

	def test_inserting_a_patient_that_already_has_a_upid_is_a_harmless_no_op(self):
		other = self._track(make_patient(first_name="Held Other", uid=""))
		other_encounter = self._submit_encounter(other)
		frappe.db.commit()
		self._track(make_patient(first_name="Held New"))  # insert fires on_update with uid set
		frappe.db.commit()
		self.assertEqual(self._deliveries(other_encounter)[0].status, held.HELD)
		self.assertEqual(frappe.get_all("Error Log", filters={"method": ["like", "FHIR sync%"]}), [])

	def test_a_delivery_held_for_another_patient_is_left_held(self):
		"""Rows are found by `held_for_patient`, so a UPID set on one patient cannot touch a delivery
		that waits for someone else."""
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		[delivery] = self._deliveries(encounter)
		frappe.db.set_value(DELIVERY, delivery.name, "held_for_patient", "SOMEONE-ELSE")
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		self.assertEqual(self._deliveries(encounter)[0].status, held.HELD)

	def test_a_failure_scheduling_the_first_attempt_leaves_the_rows_pending_for_the_sweep(self):
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		with patch("fhir_gateway.sync.held.outbox.schedule_deliveries", side_effect=RuntimeError("boom")):
			self._set_upid(patient, f"TEST-{uuid.uuid4()}")  # the save must not fail
		[delivery] = self._deliveries(encounter)
		self.assertEqual(delivery.status, "Pending")
		dispatcher.sweep_due_deliveries()
		self.assertIn(delivery.name, [c.args[0] for c in self.enqueue_attempt.call_args_list])

	def test_a_release_that_fails_half_way_can_be_completed_by_a_later_release(self):
		"""The release is atomic (a savepoint): when the delivery write fails the payload rewrite is
		rolled back too, so a later release still finds the event and finishes the job."""
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		real_set_value = frappe.db.set_value

		def failing(doctype, name, *args, **kwargs):
			if doctype == DELIVERY:
				raise RuntimeError("deadlock")
			return real_set_value(doctype, name, *args, **kwargs)

		with patch("fhir_gateway.sync.held.frappe.db.set_value", side_effect=failing):
			self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		held.release_for_patient(patient.name)  # an administrator retries
		self.assertEqual(self._deliveries(encounter)[0].status, "Pending")


class TestHeldAndDestinations(HeldFixtures):
	def test_no_enabled_destination_at_submit_writes_nothing_and_a_later_upid_creates_nothing(self):
		destination = self._destination(enabled=0)
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		self.assertEqual(self._deliveries(encounter), [])
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		self.assertEqual(self._deliveries(encounter), [])
		self.assertTrue(frappe.db.exists("FHIR Sync Destination", destination.name))

	def test_a_destination_enabled_after_the_hold_gets_nothing_for_the_held_encounter(self):
		destination = self._destination(enabled=0)
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.set_value("FHIR Sync Destination", destination.name, "enabled", 1)
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		self.assertEqual(self._deliveries(encounter), [])

	def test_a_destination_disabled_after_the_hold_keeps_its_released_row_unswept_until_enabled(self):
		destination = self._destination()
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		frappe.db.set_value("FHIR Sync Destination", destination.name, "enabled", 0)
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		[delivery] = self._deliveries(encounter)
		self.assertEqual(delivery.status, "Pending")
		self.enqueue_attempt.reset_mock()
		dispatcher.sweep_due_deliveries()
		self.assertNotIn(delivery.name, [c.args[0] for c in self.enqueue_attempt.call_args_list])
		frappe.db.set_value("FHIR Sync Destination", destination.name, "enabled", 1)
		dispatcher.sweep_due_deliveries()
		self.assertIn(delivery.name, [c.args[0] for c in self.enqueue_attempt.call_args_list])

	def test_every_enabled_destination_gets_a_held_row_and_all_are_released(self):
		self._destination()
		self._destination()
		patient = self._track(make_patient(first_name="Held Edge", uid=""))
		encounter = self._submit_encounter(patient)
		frappe.db.commit()
		self.assertEqual({d.status for d in self._deliveries(encounter)}, {held.HELD})
		self.assertEqual(len(self._deliveries(encounter)), 2)
		self._set_upid(patient, f"TEST-{uuid.uuid4()}")
		self.assertEqual({d.status for d in self._deliveries(encounter)}, {"Pending"})
		self.assertEqual(self.enqueue_attempt.call_count, 2)


class TestHeldWithBundlesAndRetention(HeldFixtures):
	def _event_with_delivery(self, destination, status, correlation_id="corr-H", age_days=0):
		event_id = str(uuid.uuid4())
		frappe.get_doc(
			{
				"doctype": EVENT,
				"event_id": event_id,
				"correlation_id": correlation_id,
				"resource_type": "Encounter",
				"source_doctype": "Patient Encounter",
				"source_name": "HLC-ENC-HELD",
				"fhir_payload": json.dumps({"resourceType": "Encounter", "id": event_id[:6]}),
			}
		).insert(ignore_permissions=True)
		self._events.append(event_id)
		if age_days:
			frappe.db.set_value(
				EVENT, event_id, "creation", add_days(now_datetime(), -age_days), update_modified=False
			)
		return (
			frappe.get_doc(
				{
					"doctype": DELIVERY,
					"sync_event": event_id,
					"destination": destination.name,
					"status": status,
					"next_attempt_at": now_datetime(),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def test_a_held_member_of_a_correlation_group_is_not_swept_into_the_bundle(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(base_url=server.url, delivery_mode="Bundle")
			pending = [self._event_with_delivery(destination, "Pending") for _ in range(2)]
			held_name = self._event_with_delivery(destination, held.HELD)
			dispatcher.attempt_delivery(pending[0])
		[request] = server.requests
		self.assertEqual(len(json.loads(request["body"])["entry"]), 2)
		self.assertEqual(frappe.db.get_value(DELIVERY, held_name, "status"), held.HELD)
		self.assertEqual([frappe.db.get_value(DELIVERY, n, "status") for n in pending], ["Delivered"] * 2)

	def test_attempting_a_held_delivery_directly_sends_nothing(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(base_url=server.url, delivery_mode="Bundle")
			held_name = self._event_with_delivery(destination, held.HELD)
			dispatcher.attempt_delivery(held_name)
		self.assertEqual(server.requests, [])
		self.assertEqual(frappe.db.get_value(DELIVERY, held_name, "status"), held.HELD)

	def test_a_held_delivery_in_single_resource_mode_is_not_sent_either(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(base_url=server.url)
			held_name = self._event_with_delivery(destination, held.HELD)
			dispatcher.attempt_delivery(held_name)
		self.assertEqual(server.requests, [])

	def test_an_old_held_event_is_never_purged_but_a_delivered_one_beside_it_is(self):
		destination = self._destination()
		held_event_delivery = self._event_with_delivery(destination, held.HELD, age_days=400)
		delivered_delivery = self._event_with_delivery(destination, "Delivered", age_days=400)
		held_event = frappe.db.get_value(DELIVERY, held_event_delivery, "sync_event")
		delivered_event = frappe.db.get_value(DELIVERY, delivered_delivery, "sync_event")
		retention.purge_delivered_events()
		self.assertTrue(frappe.db.exists(EVENT, held_event))
		self.assertFalse(frappe.db.exists(EVENT, delivered_event))

	def test_an_event_with_one_held_and_one_delivered_delivery_is_kept(self):
		first, second = self._destination(), self._destination()
		kept = self._event_with_delivery(first, held.HELD, age_days=400)
		event = frappe.db.get_value(DELIVERY, kept, "sync_event")
		frappe.get_doc(
			{"doctype": DELIVERY, "sync_event": event, "destination": second.name, "status": "Delivered"}
		).insert(ignore_permissions=True)
		retention.purge_delivered_events()
		self.assertTrue(frappe.db.exists(EVENT, event))


class TestReadApiCarriesUtcInstants(HeldFixtures):
	def test_a_get_of_a_patient_has_a_utc_last_updated_with_a_z(self):
		patient = self._track(make_patient(first_name="Held Edge"))
		frappe.db.commit()
		with local_request(Request(EnvironBuilder(method="GET").get_environ())):
			response = router.route(f"fhir/Patient/{patient.name}")
		self.assertEqual(response.status_code, 200)
		last_updated = json.loads(response.get_data())["meta"]["lastUpdated"]
		self.assertRegex(last_updated, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

	def test_last_updated_is_the_modified_time_shifted_from_the_site_zone_to_utc(self):
		patient = self._track(make_patient(first_name="Held Edge"))
		frappe.db.set_value(
			"Patient", patient.name, "modified", "2026-01-01 10:00:00.250000", update_modified=False
		)
		response = router.route(f"fhir/Patient/{patient.name}")
		self.assertEqual(json.loads(response.get_data())["meta"]["lastUpdated"], "2026-01-01T07:00:00Z")

	def test_a_search_bundle_entries_all_carry_z_timestamps(self):
		patient = self._track(make_patient(first_name="Held Edge"))
		frappe.db.commit()
		request = frappe._dict(args={"identifier": patient.name})
		with patch.object(frappe.local, "request", request, create=True):
			response = router.route("fhir/Patient")
		body = json.loads(response.get_data())
		stamps = re.findall(r'"lastUpdated":\s*"([^"]+)"', json.dumps(body))
		self.assertTrue(stamps)
		for stamp in stamps:
			self.assertTrue(stamp.endswith("Z"), stamp)
