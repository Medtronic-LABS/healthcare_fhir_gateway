"""sync/patient_identity.py: outbound payloads name the patient by UPID (`Patient.uid`), or by a
logical identifier when there is none -- never by a Frappe name posing as a reference."""

import unittest
from unittest.mock import patch

import frappe

from fhir_gateway.sync import patient_identity, triggers
from fhir_gateway.tests._support import _registered, make_patient, site_timezone

UPID = "260225-0002-5501"


def _encounter():
	return frappe._dict(
		doctype="Patient Encounter",
		name="HLC-ENC-1",
		status="Open",
		patient="Marie Claire",
		patient_name="Marie Claire",
		practitioner=None,
		practitioner_name=None,
		appointment=None,
		appointment_type=None,
		encounter_date="2026-12-17",
		encounter_time="09:30:00",
		codification_table=[],
		symptoms=[frappe._dict(complaint="cough")],
		diagnosis=[],
		modified=None,
	)


class TestPatientIdentity(unittest.TestCase):
	def test_upid_becomes_reference_and_identifier(self):
		with patch.object(frappe.db, "get_value", return_value=f" {UPID} "):
			subject = patient_identity.subject_for("Marie Claire")

		self.assertEqual(subject["reference"], f"Patient/{UPID}")
		self.assertEqual(subject["identifier"]["value"], UPID)
		self.assertEqual(subject["identifier"]["type"]["coding"][0]["code"], "UPID")

	def test_missing_uid_is_a_logical_reference_with_no_reference_string(self):
		for uid in (None, "", "   "):
			with self.subTest(uid=uid), patch.object(frappe.db, "get_value", return_value=uid):
				subject = patient_identity.subject_for("Marie Claire")

			self.assertNotIn("reference", subject)
			self.assertEqual(
				subject["identifier"], {"system": "urn:fhir-gateway:patient", "value": "Marie Claire"}
			)

	def test_apply_keeps_the_display_name_the_mapper_set(self):
		payload = {"subject": {"reference": "Patient/Marie Claire", "display": "Marie Claire"}}
		patient_identity.apply(payload, {"reference": f"Patient/{UPID}"})

		self.assertEqual(payload["subject"], {"reference": f"Patient/{UPID}", "display": "Marie Claire"})

	def test_apply_without_a_display_adds_none(self):
		payload = patient_identity.apply({}, {"reference": f"Patient/{UPID}"})
		self.assertEqual(payload["subject"], {"reference": f"Patient/{UPID}"})

	def test_every_event_of_a_submit_carries_the_upid_subject(self):
		# the timezone is pinned: reading it would otherwise go through the patched get_value
		# no app's annotate hook: an app installed on the site may read the database while classifying
		with _registered("fhir_sync_annotate"), site_timezone(), patch.object(
			frappe.db, "get_value", return_value=UPID
		) as lookup:
			events = triggers.build_events(_encounter())

		self.assertEqual([e.resource_type for e in events], ["Encounter", "Observation"])
		for event in events:
			self.assertEqual(event.payload["subject"]["reference"], f"Patient/{UPID}", event.resource_type)
		self.assertEqual(events[0].payload["subject"]["display"], "Marie Claire")
		lookup.assert_called_once()  # one lookup serves the whole submit


class TestPatientIdentityAgainstARealPatient(unittest.TestCase):
	def setUp(self):
		self.patient = None

	def tearDown(self):
		if self.patient and frappe.db.exists("Patient", self.patient.name):
			frappe.delete_doc("Patient", self.patient.name, ignore_permissions=True, force=True)
			frappe.db.commit()

	def test_reads_uid_from_the_patient_record(self):
		self.patient = make_patient(first_name="Identity Test", uid=UPID.replace("5501", "9901"))
		subject = patient_identity.subject_for(self.patient.name)

		self.assertEqual(subject["reference"], f"Patient/{UPID.replace('5501', '9901')}")

	def test_unknown_patient_falls_back_rather_than_raising(self):
		subject = patient_identity.subject_for("No Such Patient")
		self.assertEqual(subject["identifier"]["value"], "No Such Patient")
