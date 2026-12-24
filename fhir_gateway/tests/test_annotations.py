"""The codings an app puts on an outbound event (`fhir_sync_annotate`): tags, an Encounter's type, categories and
codes are added beside what the mapper wrote, every hook's answer counts, and a failing hook never costs the event."""

import unittest
from unittest.mock import patch

import frappe

from fhir_gateway.sync import annotate, policy, triggers
from fhir_gateway.sync.triggers import SyncEvent
from fhir_gateway.tests._support import _registered

SYSTEM = "http://example.org/journey"
STEP = {"system": SYSTEM, "code": "step-one", "display": "Step one"}
OTHER = {"system": SYSTEM, "code": "step-two"}
THIS = "fhir_gateway.tests.test_annotations"


def answers_step(doc, resource_type):
	return {"tag": [STEP]} if resource_type != "Condition" else None


def answers_other(doc, resource_type):
	return {"tag": [OTHER]}


def raises(doc, resource_type):
	raise RuntimeError("a bug in an app")


def answers_junk(doc, resource_type):
	return {"tag": [{"code": "no-system"}, "text"], "type": "not a list"}


class TestApply(unittest.TestCase):
	def test_a_tag_is_added_and_the_rest_of_meta_is_kept(self):
		payload = {"resourceType": "ServiceRequest", "meta": {"versionId": "2"}}
		out = annotate.apply(payload, "ServiceRequest", {"tag": [STEP]})
		self.assertEqual(out["meta"], {"versionId": "2", "tag": [STEP]})
		self.assertEqual(payload["meta"], {"versionId": "2"})  # the input is not changed

	def test_an_encounter_type_keeps_its_text(self):
		out = annotate.apply({"type": [{"text": "Consultation"}]}, "Encounter", {"type": [STEP]})
		self.assertEqual(out["type"], [{"text": "Consultation", "coding": [STEP]}])

	def test_a_type_is_only_for_an_encounter(self):
		self.assertNotIn("type", annotate.apply({}, "Observation", {"type": [STEP]}))

	def test_a_category_is_appended_beside_the_mappers_own(self):
		mine = {"coding": [OTHER]}
		out = annotate.apply({"category": [mine]}, "ServiceRequest", {"category": [STEP]})
		self.assertEqual(out["category"], [mine, {"coding": [STEP]}])

	def test_a_category_answered_twice_is_sent_once_and_cleaned(self):
		out = annotate.apply({}, "ServiceRequest", {"category": [{**STEP, "junk": 1}, STEP]})
		self.assertEqual(out["category"], [{"coding": [STEP]}])

	def test_a_code_is_added_to_the_codings(self):
		out = annotate.apply({"code": {"coding": [OTHER], "text": "Glucose"}}, "Observation", {"code": [STEP]})
		self.assertEqual(out["code"], {"coding": [OTHER, STEP], "text": "Glucose"})

	def test_annotating_twice_adds_nothing(self):
		annotation = {"tag": [STEP], "type": [STEP], "category": [STEP], "code": [STEP]}
		once = annotate.apply({}, "Encounter", annotation)
		self.assertEqual(annotate.apply(once, "Encounter", annotation), once)

	def test_only_system_code_and_display_are_sent(self):
		out = annotate.apply({}, "Observation", {"tag": [{**STEP, "junk": 1}]})
		self.assertEqual(out["meta"]["tag"], [STEP])


class TestBuildEvents(unittest.TestCase):
	def setUp(self):
		self.doc = frappe._dict(doctype="Observation", name="OBS-1", patient="P-1")
		events = [
			SyncEvent("Observation", {"resourceType": "Observation", "meta": {"versionId": "1"}}, "Observation", "OBS-1"),
			SyncEvent("Condition", {"resourceType": "Condition"}, "Diagnosis", "D-1"),
		]
		for target in (
			patch.object(triggers, "_events_for", return_value=events),
			patch.object(triggers.patient_identity, "subject_for", return_value={"reference": "Patient/U"}),
		):
			target.start()
			self.addCleanup(target.stop)

	def build(self, *paths):
		with _registered("fhir_sync_annotate", *paths):
			return {e.resource_type: e.payload for e in triggers.build_events(self.doc)}

	def test_the_hooks_answer_is_on_each_event_it_answered_for(self):
		out = self.build(f"{THIS}.answers_step")
		self.assertEqual(out["Observation"]["meta"], {"versionId": "1", "tag": [STEP]})
		self.assertNotIn("meta", out["Condition"])

	def test_every_hooks_answer_is_merged(self):
		out = self.build(f"{THIS}.answers_step", f"{THIS}.answers_other")
		self.assertEqual(out["Observation"]["meta"]["tag"], [STEP, OTHER])

	def test_a_failing_hook_is_logged_and_does_not_hide_the_next(self):
		with patch.object(frappe, "log_error") as log:
			out = self.build(f"{THIS}.raises", f"{THIS}.answers_step")
		self.assertEqual(out["Observation"]["meta"]["tag"], [STEP])
		self.assertEqual(log.call_count, 2)

	def test_codings_without_a_system_are_ignored(self):
		out = self.build(f"{THIS}.answers_junk")
		self.assertNotIn("tag", out["Observation"]["meta"])

	def test_a_lost_transaction_is_not_swallowed(self):
		with _registered("fhir_sync_annotate", f"{THIS}.raises"), patch.object(
			frappe.db, "is_deadlocked", return_value=True
		), self.assertRaises(RuntimeError):
			policy.annotations(self.doc, "Observation")
