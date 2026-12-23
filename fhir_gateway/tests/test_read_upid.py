"""The read API identifies a patient by its UPID: Patient `id`, every `subject` reference, and the
`patient`/`subject` search params. The Frappe document name is accepted on input only, and never leaves."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe

from fhir_gateway import router
from fhir_gateway.mappers import diagnostic_report, encounter, medication_request, observation, patient as patient_mapper
from fhir_gateway.sync import patient_identity
from fhir_gateway.mappers._shared import render_page
from fhir_gateway.sync import policy
from fhir_gateway.tests._support import (
	DECLINED,
	declined_hook,
	ensure_appointment_type,
	ensure_practitioner,
	local_request,
	make_patient,
)

_MAPPERS = {
	"Encounter": encounter,
	"Observation": observation,
	"MedicationRequest": medication_request,
	"DiagnosticReport": diagnostic_report,
}


def _body(response):
	return json.loads(response.get_data(as_text=True))


class TestReadsUseTheUpid(unittest.TestCase):
	def setUp(self):
		self._docs = []
		DECLINED.clear()
		self.upid = f"UPID-{uuid.uuid4()}"
		self.patient = self._patient(uid=self.upid)
		self.encounter = self._encounter(self.patient)
		self.report = self._insert("Diagnostic Report", patient=self.patient.name, title="R")

	def tearDown(self):
		DECLINED.clear()
		for doctype, name in reversed(self._docs):
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, ignore_permissions=True, delete_permanently=True, force=True)
		frappe.db.commit()

	def _patient(self, **fields):
		doc = make_patient(first_name="Upid Read", **fields)
		self._docs.append(("Patient", doc.name))
		return doc

	def _insert(self, doctype, **values):
		doc = frappe.get_doc({"doctype": doctype, **values})
		doc.insert(ignore_permissions=True)
		self._docs.append((doctype, doc.name))
		return doc

	def _encounter(self, patient):
		return self._insert(
			"Patient Encounter",
			patient=patient.name,
			practitioner=ensure_practitioner(),
			encounter_date="2026-01-01",
			encounter_time="10:00:00",
			appointment_type=ensure_appointment_type(),
		)

	def _search(self, resource_type, **args):
		with local_request(frappe._dict(args=args)):
			return _body(router._handle_search(_MAPPERS[resource_type], resource_type))

	def _ids(self, bundle):
		return [e["resource"]["id"] for e in bundle.get("entry", [])]

	def test_patient_id_is_the_upid_and_the_name_does_not_leave(self):
		for key in (self.upid, self.patient.name):
			response = router._handle_read(patient_mapper, "Patient", key)
			self.assertEqual(response.status_code, 200)
			resource = _body(response)
			self.assertEqual(resource["id"], self.upid)
			self.assertEqual([i["value"] for i in resource["identifier"]], [self.upid])
			# the Frappe name is also the patient's display name, so only ids and references are checked
			self.assertNotEqual(resource["id"], self.patient.name)

	def test_encounter_subject_is_the_upid_reference(self):
		resource = encounter.to_fhir(self.encounter)
		self.assertEqual(resource["subject"]["reference"], f"Patient/{self.upid}")
		self.assertEqual(resource["subject"]["identifier"]["value"], self.upid)
		self.assertNotIn(self.patient.name, resource["subject"]["reference"])

	def test_every_served_type_searches_by_reference_bare_upid_subject_and_legacy_name(self):
		for resource_type, key in (("Encounter", self.encounter.name), ("DiagnosticReport", self.report.name)):
			for args in (
				{"patient": f"Patient/{self.upid}"},
				{"patient": self.upid},
				{"subject": f"Patient/{self.upid}"},
				{"patient": f"Patient/{self.patient.name}"},
				{"patient": self.patient.name},
			):
				bundle = self._search(resource_type, **args)
				self.assertEqual(self._ids(bundle), [key], (resource_type, args))
				subject = bundle["entry"][0]["resource"]["subject"]
				self.assertEqual(subject["reference"], f"Patient/{self.upid}")
				self.assertEqual(subject["identifier"]["value"], self.upid)

	def test_observation_and_medication_request_filters_resolve_the_upid(self):
		for mapper in (observation, medication_request):
			for value in (f"Patient/{self.upid}", self.upid, self.patient.name):
				self.assertEqual(mapper.build_filters({"patient": value}), {"patient": self.patient.name})
			self.assertEqual(mapper.build_filters({"subject": self.upid}), {"patient": self.patient.name})

	def test_observation_search_serves_the_upid(self):
		vitals = self._insert(
			"Vital Signs", patient=self.patient.name, signs_date="2026-01-01", signs_time="09:00:00"
		)
		bundle = self._search("Observation", patient=f"Patient/{self.upid}")
		self.assertEqual(self._ids(bundle), [vitals.name])
		self.assertEqual(bundle["entry"][0]["resource"]["subject"]["reference"], f"Patient/{self.upid}")

	def test_an_unknown_upid_gives_an_empty_bundle(self):
		for resource_type in _MAPPERS:
			bundle = self._search(resource_type, patient="Patient/UPID-no-such-patient")
			self.assertEqual((bundle["total"], bundle.get("entry", [])), (0, []), resource_type)

	def test_a_patient_without_a_upid_falls_back_to_the_frappe_name(self):
		bare = self._patient(uid="")
		self.assertEqual(patient_mapper.to_fhir(bare)["id"], bare.name)
		self.assertEqual(patient_mapper.to_fhir(bare)["identifier"][0]["value"], bare.name)
		enc = self._encounter(bare)
		self.assertEqual(encounter.to_fhir(enc)["subject"]["reference"], f"Patient/{bare.name}")
		self.assertEqual(self._ids(self._search("Encounter", patient=f"Patient/{bare.name}")), [enc.name])

	def test_a_declined_patient_is_not_served_by_upid(self):
		with declined_hook():  # registered, nobody declined yet: the same reads are served
			self.assertEqual(router._handle_read(patient_mapper, "Patient", self.upid).status_code, 200)
			self.assertEqual(self._search("Encounter", subject=f"Patient/{self.upid}")["total"], 1)
		DECLINED.add(self.patient.name)
		with declined_hook():
			self.assertEqual(router._handle_read(patient_mapper, "Patient", self.upid).status_code, 404)
			for resource_type in ("Encounter", "DiagnosticReport"):
				for param in ("patient", "subject"):
					bundle = self._search(resource_type, **{param: f"Patient/{self.upid}"})
					self.assertEqual(bundle["total"], 0, (resource_type, param))
			self.assertNotIn(self.encounter.name, self._ids(self._search("Encounter")))

	def test_a_page_of_resources_resolves_its_upids_in_one_query(self):
		second = self._patient(uid=f"UPID-{uuid.uuid4()}")
		self._encounter(second)
		with_calls = []
		real = patient_identity.upids_for

		def counting(names):
			with_calls.append(set(names))
			return real(names)

		patient_identity.upids_for = counting
		try:
			bundle = self._search("Encounter", _count="200")
		finally:
			patient_identity.upids_for = real
		self.assertGreaterEqual(len(self._ids(bundle)), 2)
		self.assertEqual(len(with_calls), 1)

	def test_upids_for_ignores_patients_without_one_and_blank_names(self):
		bare = self._patient(uid="")
		self.assertEqual(
			patient_identity.upids_for([self.patient.name, bare.name, None, ""]),
			{self.patient.name: self.upid},
		)
		self.assertEqual(patient_identity.upids_for([]), {})

	def test_the_outbound_subject_still_uses_the_upid(self):
		subject = patient_identity.subject_for(self.patient.name)
		self.assertEqual(subject["reference"], f"Patient/{self.upid}")
		self.assertEqual(subject["identifier"]["value"], self.upid)

	def test_a_patient_less_report_is_not_matched_by_an_unresolved_value(self):
		# the controller refuses a report with no patient, so the row is written past it
		orphan = frappe.get_doc({"doctype": "Diagnostic Report", "title": "No patient"})
		orphan.set_new_name()
		orphan.db_insert()
		self._docs.append(("Diagnostic Report", orphan.name))
		other = self._patient(uid="")
		clash = self._patient(uid=other.name)  # `other`'s name is `clash`'s UPID: ambiguous
		for value in ("Patient/NO-SUCH-UPID", "NO-SUCH-UPID", f"Patient/{other.name}", other.name):
			for param in ("patient", "subject"):
				bundle = self._search("DiagnosticReport", **{param: value})
				self.assertEqual(self._ids(bundle), [], (param, value))
		self.assertEqual(clash.uid, other.name)
		self.assertEqual(self._search("Encounter", patient="NO-SUCH-UPID")["total"], 0)
		self.assertNotIn(orphan.name, self._ids(self._search("DiagnosticReport", patient="NO-SUCH-UPID")))

	def test_the_ambiguity_rule_holds_for_patient_and_subject(self):
		other = self._patient(uid="")
		self._patient(uid=other.name)
		for mapper in _MAPPERS.values():
			for param in ("patient", "subject"):
				self.assertIsNone(mapper.build_filters({param: other.name}), (mapper, param))
		self.assertIsNone(patient_mapper.build_filters({"identifier": other.name}))

	def test_a_page_of_medication_requests_resolves_its_upids_in_one_query(self):
		second = self._patient(uid=f"UPID-{uuid.uuid4()}")
		docs = [
			frappe._dict(
				doctype="Medication Request", name=f"HMR-{i}", status=None, intent=None, priority=None,
				patient=p.name, practitioner=None, medication=None, item_code="Tab", codification_table=[],
				order_date=None, order_time=None, dosage_form=None, dosage=None, quantity=None,
				order_group=None, modified=None,
			)
			for i, p in enumerate((self.patient, second, self.patient))
		]
		calls = []
		real = patient_identity.upids_for
		with patch.object(patient_identity, "upids_for", side_effect=lambda n: calls.append(set(n)) or real(n)):
			resources = render_page(medication_request.to_fhir, docs)
		self.assertEqual(len(calls), 1)
		self.assertEqual(
			[r["subject"]["reference"] for r in resources],
			[f"Patient/{self.upid}", f"Patient/{second.uid}", f"Patient/{self.upid}"],
		)

	def test_a_user_without_patient_read_cannot_read_patient_linked_types(self):
		real = frappe.has_permission

		def has_permission(doctype=None, *args, **kwargs):
			return False if doctype == "Patient" else real(doctype, *args, **kwargs)

		frappe.set_user("Administrator")
		with patch("frappe.has_permission", side_effect=has_permission):
			for path in ("fhir/Encounter", "fhir/Observation", "fhir/MedicationRequest", "fhir/DiagnosticReport"):
				with local_request(frappe._dict(method="GET", args={})):
					self.assertEqual(router.route(path).status_code, 403, path)
			with local_request(frappe._dict(method="GET", args={})):
				self.assertEqual(router.route("fhir/Practitioner").status_code, 200)


class TestDeclinedNameVariants(unittest.TestCase):
	"""The database matches a name case- and accent-insensitively; the exclusion compares exact names, so
	a search must resolve to the stored spelling before it is scoped."""

	def setUp(self):
		DECLINED.clear()
		suffix = uuid.uuid4().hex[:6]
		self.patient = make_patient(first_name=f"Arjína{suffix}", uid=f"UPID-{uuid.uuid4()}")
		self.variants = [self.patient.name.lower(), self.patient.name.upper(), f"Arjina{suffix}", f"arjina{suffix}"]
		DECLINED.add(self.patient.name)

	def tearDown(self):
		DECLINED.clear()
		frappe.delete_doc("Patient", self.patient.name, ignore_permissions=True, delete_permanently=True, force=True)
		frappe.db.commit()

	def _scoped(self, mapper, args):
		filters = mapper.build_filters(args)
		return None if filters is None else policy.scope_filters(mapper.DOCTYPE, filters)

	def test_no_spelling_of_a_declined_name_reaches_any_resource_type(self):
		with declined_hook():
			for mapper in _MAPPERS.values():
				for variant in self.variants:
					for args in (
						{"patient": variant},
						{"subject": variant},
						{"patient": f"Patient/{variant}"},
						{"subject": f"Patient/{variant}"},
					):
						self.assertIsNone(self._scoped(mapper, args), (mapper.RESOURCE_TYPE, args))
			for variant in self.variants:
				self.assertIsNone(self._scoped(patient_mapper, {"identifier": variant}), variant)
				self.assertIsNone(self._scoped(patient_mapper, {"identifier": f"urn:x|{variant}"}), variant)

	def test_the_name_in_another_spelling_resolves_to_the_stored_one(self):
		for variant in self.variants:
			resolved = patient_identity.resolve_name(variant)
			self.assertIn(resolved, (None, self.patient.name))  # None only if the collation is accent-sensitive
		self.assertEqual(patient_identity.resolve_name(self.patient.name.lower()), self.patient.name)

	def test_a_variant_name_is_not_read_over_the_router(self):
		with declined_hook():
			for variant in self.variants:
				self.assertEqual(router._handle_read(patient_mapper, "Patient", variant).status_code, 404, variant)
