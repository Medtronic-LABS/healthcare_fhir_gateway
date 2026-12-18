"""Unit tests for the mapper additions that bring outbound payloads closer to what the ebuzima
channel sends: complaint Observation, display names, UCUM-coded quantities, Condition asserter/onset
and ServiceRequest lab category/occurrence.

`frappe._dict` stand-ins keep these DB-free (same approach as test_service_request_mapper.py): none of
the fields exercised here need a real Healthcare document."""

import unittest

import frappe

from fhir_gateway.mappers import chief_complaint, condition, encounter, service_request, vital_signs
from fhir_gateway.sync import triggers
from fhir_gateway.tests._support import site_timezone


def _encounter(**overrides):
	values = dict(
		doctype="Patient Encounter",
		name="HLC-ENC-1",
		status="Open",
		patient="PAT-1",
		patient_name="Marie Claire",
		practitioner="HLC-PRAC-1",
		practitioner_name="Isaac N",
		appointment=None,
		appointment_type=None,
		encounter_date="2026-04-21",
		encounter_time="22:08:03",
		codification_table=[],
		symptoms=[],
		diagnosis=[],
		modified=None,
	)
	values.update(overrides)
	return frappe._dict(values)


def _symptoms(*names):
	return [frappe._dict(complaint=n) for n in names]


_site_tz = site_timezone()


def setUpModule():
	_site_tz.start()


def tearDownModule():
	_site_tz.stop()


class TestChiefComplaintMapper(unittest.TestCase):
	def test_one_survey_observation_with_every_complaint_on_its_own_line(self):
		resource = chief_complaint.to_fhir(_encounter(symptoms=_symptoms("excessive thirst", "polyuria")))

		self.assertEqual(resource["resourceType"], "Observation")
		self.assertEqual(resource["id"], "HLC-ENC-1-chief-complaint")
		self.assertEqual(resource["status"], "final")
		self.assertEqual(resource["code"]["coding"][0]["code"], "33747-0")
		self.assertEqual(resource["category"][0]["coding"][0]["code"], "survey")
		self.assertEqual(resource["valueString"], "excessive thirst\npolyuria")
		self.assertEqual(resource["subject"], {"reference": "Patient/PAT-1"})
		self.assertEqual(resource["encounter"], {"reference": "Encounter/HLC-ENC-1"})
		self.assertEqual(resource["effectiveDateTime"], "2026-04-21T19:08:03Z")
		self.assertEqual(
			resource["performer"], [{"reference": "Practitioner/HLC-PRAC-1", "display": "Isaac N"}]
		)

	def test_no_complaints_means_no_resource(self):
		self.assertIsNone(chief_complaint.to_fhir(_encounter(symptoms=[])))
		self.assertIsNone(chief_complaint.to_fhir(_encounter(symptoms=_symptoms(None, ""))))

	def test_omits_performer_without_a_practitioner(self):
		resource = chief_complaint.to_fhir(_encounter(symptoms=_symptoms("cough"), practitioner=None))
		self.assertNotIn("performer", resource)


class TestEncounterAdditions(unittest.TestCase):
	def test_subject_and_practitioner_carry_display_names(self):
		resource = encounter.to_fhir(_encounter())

		self.assertEqual(resource["subject"], {"reference": "Patient/PAT-1", "display": "Marie Claire"})
		individual = resource["participant"][0]["individual"]
		self.assertEqual(individual, {"reference": "Practitioner/HLC-PRAC-1", "display": "Isaac N"})

	def test_complaints_become_reason_code_text(self):
		resource = encounter.to_fhir(_encounter(symptoms=_symptoms("fever", "headache")))
		self.assertEqual(resource["reasonCode"], [{"text": "fever\nheadache"}])

	def test_complaints_follow_codified_reasons(self):
		coded = [frappe._dict(system="http://snomed.info/sct", code="386661006", display="Fever", oid=None)]
		resource = encounter.to_fhir(_encounter(codification_table=coded, symptoms=_symptoms("fever")))

		self.assertEqual(len(resource["reasonCode"]), 2)
		self.assertEqual(resource["reasonCode"][0]["coding"][0]["code"], "386661006")
		self.assertEqual(resource["reasonCode"][1], {"text": "fever"})

	def test_no_reason_code_without_either_source(self):
		self.assertNotIn("reasonCode", encounter.to_fhir(_encounter()))

	def test_omits_display_names_that_are_blank(self):
		resource = encounter.to_fhir(_encounter(patient_name=None, practitioner_name=None))
		self.assertEqual(resource["subject"], {"reference": "Patient/PAT-1"})
		self.assertEqual(resource["participant"][0]["individual"], {"reference": "Practitioner/HLC-PRAC-1"})


class TestVitalSignsQuantities(unittest.TestCase):
	def test_every_quantity_is_ucum_coded(self):
		doc = frappe._dict(
			name="VS-1",
			patient="PAT-1",
			temperature="37.7",
			pulse="79",
			respiratory_rate="",
			bp_systolic="154",
			bp_diastolic="76",
			height=1.67,
			weight=76.0,
			bmi=27.25,
			signs_date="2026-04-21",
			signs_time="21:57:48",
			encounter=None,
			modified=None,
		)
		components = vital_signs.to_fhir(doc)["component"]

		self.assertEqual(len(components), 7)  # respiratory_rate blank -> skipped
		for component in components:
			quantity = component["valueQuantity"]
			self.assertEqual(quantity["system"], "http://unitsofmeasure.org")
			self.assertEqual(quantity["code"], quantity["unit"])
		systolic = next(c for c in components if c["code"]["coding"][0]["code"] == "8480-6")
		self.assertEqual(systolic["valueQuantity"]["code"], "mm[Hg]")


class TestConditionAdditions(unittest.TestCase):
	def test_asserter_and_onset_mirror_recorder_and_recorded_date(self):
		row = frappe._dict(name="ROW-1", doctype="Patient Encounter Diagnosis", diagnosis=None)
		resource = condition.to_fhir(_encounter(), row)

		practitioner = {"reference": "Practitioner/HLC-PRAC-1"}
		self.assertEqual(resource["recorder"], practitioner)
		self.assertEqual(resource["asserter"], practitioner)
		self.assertEqual(resource["recordedDate"], "2026-04-21T19:08:03Z")
		self.assertEqual(resource["onsetDateTime"], "2026-04-21T19:08:03Z")

	def test_no_asserter_without_a_practitioner(self):
		row = frappe._dict(name="ROW-1", doctype="Patient Encounter Diagnosis", diagnosis=None)
		resource = condition.to_fhir(_encounter(practitioner=None), row)
		self.assertNotIn("asserter", resource)
		self.assertNotIn("recorder", resource)


def _service_request(**overrides):
	values = dict(
		doctype="Service Request",
		name="HSR-1",
		status=None,
		intent=None,
		priority=None,
		patient="PAT-1",
		practitioner="HLC-PRAC-1",
		template_dt="Lab Test Template",
		template_dn="Albumin",
		codification_table=[],
		order_date="2026-04-21",
		order_time="22:08:06",
		occurrence_date="2026-04-22",
		occurrence_time="08:00:00",
		order_group=None,
		order_group_doctype=None,
		order_description=None,
		modified=None,
	)
	values.update(overrides)
	return frappe._dict(values)


class TestServiceRequestAdditions(unittest.TestCase):
	def test_lab_order_is_categorised_as_a_laboratory_procedure(self):
		resource = service_request.to_fhir(_service_request())

		coding = resource["category"][0]["coding"][0]
		self.assertEqual((coding["system"], coding["code"]), ("http://snomed.info/sct", "108252007"))
		self.assertEqual(resource["occurrenceDateTime"], "2026-04-22T05:00:00Z")

	def test_non_lab_orders_get_no_category(self):
		resource = service_request.to_fhir(_service_request(template_dt="Clinical Procedure Template"))
		self.assertNotIn("category", resource)

	def test_no_occurrence_when_not_scheduled(self):
		resource = service_request.to_fhir(_service_request(occurrence_date=None, occurrence_time=None))
		self.assertNotIn("occurrenceDateTime", resource)


class TestEncounterEventsIncludeChiefComplaint(unittest.TestCase):
	def test_complaint_observation_is_queued_alongside_the_encounter(self):
		events = triggers._patient_encounter(_encounter(symptoms=_symptoms("cough")))

		self.assertEqual([e.resource_type for e in events], ["Encounter", "Observation"])
		complaint = events[1]
		self.assertEqual(
			(complaint.source_doctype, complaint.source_name), ("Patient Encounter", "HLC-ENC-1")
		)
		self.assertEqual(complaint.payload["valueString"], "cough")

	def test_no_complaint_event_without_symptoms(self):
		events = triggers._patient_encounter(_encounter())
		self.assertEqual([e.resource_type for e in events], ["Encounter"])
