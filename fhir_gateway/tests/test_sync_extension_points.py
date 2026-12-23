"""The gateway's extension points for other apps: `fhir_sync_builders` (a doctype the gateway does not
know, with versioned updates and a shared correlation id) and `fhir_sync_should_skip` (an app withholds
a record at creation, and a queued delivery is Cancelled at dispatch).

The fake builder below stands in for an app's hook target; `frappe.get_hooks` is patched to register it,
the way an installed app's hooks.py would."""

import unittest
import uuid
from unittest.mock import patch

import frappe

from fhir_gateway.sync import dispatcher, retention, triggers
from fhir_gateway.sync.triggers import SyncEvent
from fhir_gateway.tests._support import (
	ensure_appointment_type,
	ensure_practitioner,
	make_patient,
	make_sync_destination,
	site_timezone,
)

PREFIX = "fhir_gateway.tests.test_sync_extension_points"
EVENT = "FHIR Sync Event"
DELIVERY = "FHIR Sync Delivery"


def fake_build(doc, event="submit"):
	version = doc.get("status_version") or 1
	payload = {"resourceType": "ServiceRequest", "id": doc.name, "meta": {"versionId": str(version)}}
	return [SyncEvent("ServiceRequest", payload, doc.doctype, doc.name, version=version)]


def correlation_key(doc):
	return f"Patient Encounter/{doc.encounter}"


def skip_everything(doc):
	return "sharing declined"


def _hooks(**registered):
	real = frappe.get_hooks

	def get_hooks(name=None, *args, **kwargs):
		return registered[name] if name in registered else real(name, *args, **kwargs)

	return patch("frappe.get_hooks", side_effect=get_hooks)


class _Fixtures(unittest.TestCase):
	def setUp(self):
		self._docs = []
		self._source_names = []
		tz = site_timezone()
		tz.start()
		self.addCleanup(tz.stop)
		self.destination = self._track(
			make_sync_destination(
				destination_name=f"Ext Test {uuid.uuid4().hex[:8]}",
				resource_types=["ServiceRequest", "Encounter"],
			)
		)
		self.patient = self._track(make_patient(first_name="Ext Test"))
		enqueue = patch("fhir_gateway.sync.dispatcher.enqueue_attempt")
		enqueue.start()
		self.addCleanup(enqueue.stop)

	def tearDown(self):
		for event in frappe.get_all(
			EVENT, filters={"source_name": ["in", self._source_names or ["-"]]}, pluck="name"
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
		frappe.db.commit()

	def _track(self, doc):
		self._docs.append((doc.doctype, doc.name))
		return doc

	def _fake(self, name="FAKE-1", status_version=1, encounter="ENC-X"):
		self._source_names.append(name)
		return frappe._dict(
			doctype="Fake Referral",
			name=name,
			patient=self.patient.name,
			status_version=status_version,
			encounter=encounter,
		)

	def _events(self, name):
		return frappe.get_all(
			EVENT,
			filters={"source_name": name},
			fields=["name", "event_id", "event_key", "correlation_id", "fhir_payload"],
		)


class TestBuilderHook(_Fixtures):
	def test_a_doctype_the_gateway_does_not_know_is_built_by_the_registered_app(self):
		doc = self._fake()
		with _hooks(fhir_sync_builders={"Fake Referral": [f"{PREFIX}.fake_build"]}):
			triggers._write_outbox(doc, "submit")
		[event] = self._events("FAKE-1")
		self.assertEqual(frappe.db.get_value(EVENT, event.name, "resource_type"), "ServiceRequest")
		self.assertIsNone(event.event_key)
		self.assertIn("Patient/", event.fhir_payload)  # the gateway still names the patient

	def test_an_unregistered_doctype_makes_no_events(self):
		doc = self._fake()
		with _hooks(fhir_sync_builders={}):
			self.assertEqual(triggers._write_outbox(doc, "submit"), [])
		self.assertEqual(self._events("FAKE-1"), [])

	def test_an_update_is_one_idempotent_version_of_the_resource(self):
		hooks = {"fhir_sync_builders": {"Fake Referral": [f"{PREFIX}.fake_build"]}}
		with _hooks(**hooks):
			triggers._write_outbox(self._fake(status_version=2), "update")
			triggers._write_outbox(self._fake(status_version=2), "update")  # a retry of the same version
			triggers._write_outbox(self._fake(status_version=3), "update")
		events = self._events("FAKE-1")
		self.assertEqual(len(events), 2)
		self.assertEqual(
			sorted(e.event_key for e in events),
			["Fake Referral/FAKE-1/ServiceRequest/v2", "Fake Referral/FAKE-1/ServiceRequest/v3"],
		)
		by_key = {e.event_key: e for e in events}
		expected = uuid.uuid5(
			uuid.NAMESPACE_URL, f"{frappe.local.site}/Fake Referral/FAKE-1/ServiceRequest/v2"
		)
		self.assertEqual(by_key["Fake Referral/FAKE-1/ServiceRequest/v2"].event_id, str(expected))

	def test_two_saves_of_one_version_race_into_a_single_event(self):
		"""The unique index is the backstop when the existence check is raced."""
		with _hooks(fhir_sync_builders={"Fake Referral": [f"{PREFIX}.fake_build"]}):
			triggers._write_outbox(self._fake(status_version=2), "update")
			with patch("fhir_gateway.sync.outbox.frappe.db.exists", return_value=None):
				with self.assertRaises(frappe.DuplicateEntryError):
					triggers._write_outbox(self._fake(status_version=2), "update")

	def test_the_registered_correlation_key_joins_the_records_of_an_encounter(self):
		doc = self._fake(encounter="ENC-X")
		with _hooks(fhir_sync_builders={"Fake Referral": [f"{PREFIX}.fake_build"]}):
			triggers._write_outbox(doc, "submit")
		[event] = self._events("FAKE-1")
		expected = uuid.uuid5(uuid.NAMESPACE_URL, f"{frappe.local.site}/Patient Encounter/ENC-X")
		self.assertEqual(event.correlation_id, str(expected))

	def test_a_built_in_doctype_makes_no_update_events(self):
		self.assertEqual(triggers._events_for(frappe._dict(doctype="Patient Encounter"), "update"), [])


class TestSkipHook(_Fixtures):
	def test_a_withheld_record_makes_no_events(self):
		doc = self._fake()
		with _hooks(
			fhir_sync_builders={"Fake Referral": [f"{PREFIX}.fake_build"]},
			fhir_sync_should_skip=[f"{PREFIX}.skip_everything"],
		):
			self.assertEqual(triggers._write_outbox(doc, "submit"), [])
		self.assertEqual(self._events("FAKE-1"), [])

	def test_a_queued_delivery_is_cancelled_at_dispatch_and_never_sent(self):
		encounter = frappe.get_doc(
			{
				"doctype": "Patient Encounter",
				"patient": self.patient.name,
				"practitioner": ensure_practitioner(),
				"encounter_date": "2026-01-01",
				"encounter_time": "10:00:00",
				"appointment_type": ensure_appointment_type(),
			}
		)
		encounter.insert(ignore_permissions=True)
		self._track(encounter)
		encounter.submit()
		self._source_names.append(encounter.name)
		[delivery] = frappe.get_all(
			DELIVERY,
			filters={"sync_event": ["in", [e.name for e in self._events(encounter.name)]]},
			pluck="name",
		)
		self.assertEqual(frappe.db.get_value(DELIVERY, delivery, "status"), "Pending")

		with (
			_hooks(fhir_sync_should_skip=[f"{PREFIX}.skip_everything"]),
			patch.object(dispatcher, "_post", side_effect=AssertionError("must not send")),
		):
			dispatcher.attempt_delivery(delivery)

		self.assertEqual(frappe.db.get_value(DELIVERY, delivery, "status"), "Cancelled")
		self.assertIn("sharing declined", frappe.db.get_value(DELIVERY, delivery, "last_error"))

	def test_without_skip_hooks_dispatch_does_not_look_at_the_source(self):
		with (
			_hooks(fhir_sync_should_skip=[]),
			patch("fhir_gateway.sync.policy.source_document") as source,
		):
			self.assertFalse(dispatcher._cancelled_by_policy("anything"))
		source.assert_not_called()

	def test_cancelled_events_are_purged_with_the_delivered_ones(self):
		with _hooks(fhir_sync_builders={"Fake Referral": [f"{PREFIX}.fake_build"]}):
			triggers._write_outbox(self._fake(), "submit")
		[event] = self._events("FAKE-1")
		frappe.db.set_value(DELIVERY, {"sync_event": event.name}, "status", "Cancelled")
		frappe.db.set_value(EVENT, event.name, "creation", "2000-01-01 00:00:00", update_modified=False)
		retention.purge_delivered_events()
		self.assertFalse(frappe.db.exists(EVENT, event.name))


class TestOnChange(_Fixtures):
	"""`on_change` serves a doctype that is not submittable: the insert is the "submit" event, every
	later save an "update"."""

	def _run(self, doc, *methods):
		with patch.object(triggers, "_enqueue") as enqueue:
			for method in methods:
				triggers.on_change(doc, method)
		return [c.args[1] for c in enqueue.call_args_list]

	def test_an_insert_is_one_submit_event_even_though_on_update_follows_it(self):
		doc = frappe._dict(flags=frappe._dict(in_insert=True))
		self.assertEqual(self._run(doc, "after_insert", "on_update"), ["submit"])

	def test_an_insert_wired_only_to_on_update_is_still_a_submit(self):
		doc = frappe._dict(flags=frappe._dict(in_insert=True))
		self.assertEqual(self._run(doc, "on_update"), ["submit"])

	def test_a_later_save_is_an_update_version(self):
		doc = frappe._dict(flags=frappe._dict(in_insert=False))
		self.assertEqual(self._run(doc, "on_update"), ["update"])
