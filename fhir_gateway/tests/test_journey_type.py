"""The journey type an app gives an outbound event (`fhir_sync_journey_type`): an Encounter carries it in
`type`, everything else as a `meta.tag`, and a failing hook never costs the event."""

import unittest
from unittest.mock import patch

import frappe

from fhir_gateway.sync import journey_type, policy, triggers
from fhir_gateway.sync.triggers import SyncEvent
from fhir_gateway.tests._support import _registered

SYSTEM = "http://example.org/journey"
STEP = {"system": SYSTEM, "code": "STEP_ONE", "display": "Step one"}
OTHER = {"system": SYSTEM, "code": "STEP_TWO"}
THIS = "fhir_gateway.tests.test_journey_type"


def answers_step(doc, resource_type):
	return STEP if resource_type != "Condition" else None


def answers_other(doc, resource_type):
	return OTHER


def raises(doc, resource_type):
	raise RuntimeError("a bug in an app")


def answers_junk(doc, resource_type):
	return {"code": "NO_SYSTEM"}


class TestApply(unittest.TestCase):
	def test_an_encounter_gets_the_coding_in_type_and_keeps_its_text(self):
		out = journey_type.apply({"resourceType": "Encounter", "type": [{"text": "Consultation"}]}, "Encounter", STEP)
		self.assertEqual(out["type"], [{"text": "Consultation", "coding": [STEP]}])

	def test_an_encounter_without_a_type_gets_one(self):
		out = journey_type.apply({"resourceType": "Encounter"}, "Encounter", STEP)
		self.assertEqual(out["type"], [{"coding": [STEP]}])

	def test_another_resource_gets_a_meta_tag_and_keeps_its_meta(self):
		payload = {"resourceType": "ServiceRequest", "meta": {"versionId": "2"}}
		out = journey_type.apply(payload, "ServiceRequest", STEP)
		self.assertEqual(out["meta"], {"versionId": "2", "tag": [STEP]})
		self.assertEqual(payload["meta"], {"versionId": "2"})  # the input is not changed

	def test_typing_twice_adds_nothing(self):
		for kind in ("Encounter", "Observation"):
			once = journey_type.apply({"resourceType": kind}, kind, STEP)
			self.assertEqual(journey_type.apply(once, kind, STEP), once)

	def test_a_different_code_is_added_beside_the_first(self):
		once = journey_type.apply({"resourceType": "Observation"}, "Observation", STEP)
		self.assertEqual([t["code"] for t in journey_type.apply(once, "Observation", OTHER)["meta"]["tag"]], ["STEP_ONE", "STEP_TWO"])

	def test_only_system_code_and_display_are_sent(self):
		out = journey_type.apply({"resourceType": "Observation"}, "Observation", {**STEP, "junk": 1})
		self.assertEqual(out["meta"]["tag"], [STEP])


class TestBuildEvents(unittest.TestCase):
	def setUp(self):
		self.doc = frappe._dict(doctype="Observation", name="OBS-1", patient="P-1")
		events = [
			SyncEvent("Encounter", {"resourceType": "Encounter", "type": [{"text": "Consultation"}]}, "Patient Encounter", "E-1"),
			SyncEvent("Observation", {"resourceType": "Observation", "meta": {"versionId": "1"}}, "Observation", "OBS-1"),
			SyncEvent("Condition", {"resourceType": "Condition"}, "Diagnosis", "D-1"),
			SyncEvent("Patient", {"resourceType": "Patient", "id": "U"}, "Patient", "P-1"),
		]
		for target in (
			patch.object(triggers, "_events_for", return_value=events),
			patch.object(triggers.patient_identity, "subject_for", return_value={"reference": "Patient/U"}),
		):
			target.start()
			self.addCleanup(target.stop)

	def build(self, *paths):
		with _registered("fhir_sync_journey_type", *paths):
			return {e.resource_type: e.payload for e in triggers.build_events(self.doc)}

	def test_every_event_is_typed_the_way_its_resource_type_needs(self):
		out = self.build(f"{THIS}.answers_step")
		self.assertEqual(out["Encounter"]["type"][0]["coding"], [STEP])
		self.assertEqual(out["Encounter"]["type"][0]["text"], "Consultation")
		self.assertEqual(out["Observation"]["meta"], {"versionId": "1", "tag": [STEP]})
		self.assertEqual(out["Patient"]["meta"]["tag"], [STEP])
		self.assertNotIn("meta", out["Condition"])  # the hook answered nothing for it

	def test_no_hook_leaves_every_payload_as_the_mappers_made_it(self):
		out = self.build()
		self.assertNotIn("meta", out["Condition"])
		self.assertEqual(out["Observation"], {"resourceType": "Observation", "meta": {"versionId": "1"}, "subject": {"reference": "Patient/U"}})
		self.assertEqual(out["Encounter"]["type"], [{"text": "Consultation"}])

	def test_the_first_answering_hook_wins(self):
		out = self.build(f"{THIS}.answers_other", f"{THIS}.answers_step")
		self.assertEqual(out["Observation"]["meta"]["tag"], [OTHER])

	def test_a_failing_hook_is_logged_and_the_event_is_still_sent_untyped(self):
		with patch.object(frappe, "log_error") as log:
			out = self.build(f"{THIS}.raises")
		self.assertEqual(sorted(out), ["Condition", "Encounter", "Observation", "Patient"])
		self.assertNotIn("tag", out["Observation"]["meta"])
		self.assertEqual(log.call_count, 4)

	def test_a_failing_hook_does_not_hide_the_next_one(self):
		with patch.object(frappe, "log_error"):
			out = self.build(f"{THIS}.raises", f"{THIS}.answers_step")
		self.assertEqual(out["Observation"]["meta"]["tag"], [STEP])

	def test_an_answer_without_a_system_is_ignored(self):
		self.assertIsNone(self.build(f"{THIS}.answers_junk")["Observation"]["meta"].get("tag"))

	def test_a_lost_transaction_is_not_swallowed(self):
		with _registered("fhir_sync_journey_type", f"{THIS}.raises"), patch.object(
			frappe.db, "is_deadlocked", return_value=True
		), self.assertRaises(RuntimeError):
			policy.journey_type(self.doc, "Observation")
