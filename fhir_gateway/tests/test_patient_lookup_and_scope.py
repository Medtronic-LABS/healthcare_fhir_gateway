"""Patient lookup by UPID and the read-scope hook (`fhir_read_excluded_patients`)."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe

from fhir_gateway import router
from fhir_gateway.mappers import observation, patient as patient_mapper
from fhir_gateway.sync import policy
from fhir_gateway.tests._support import make_patient

DECLINED = set()


def _declined():
	return set(DECLINED)


def _hooks():
	real = frappe.get_hooks

	def get_hooks(name=None, *args, **kwargs):
		if name == "fhir_read_excluded_patients":
			return ["fhir_gateway.tests.test_patient_lookup_and_scope._declined"]
		return real(name, *args, **kwargs)

	return patch("frappe.get_hooks", side_effect=get_hooks)


def _body(response):
	return json.loads(response.get_data(as_text=True))


class TestPatientLookup(unittest.TestCase):
	def setUp(self):
		self._docs = []
		DECLINED.clear()
		self.upid = f"UPID-{uuid.uuid4()}"
		self.patient = make_patient(first_name="Lookup", last_name="Case", uid=self.upid, dob="1970-01-01", sex="Female")
		self._docs.append(("Patient", self.patient.name))

	def tearDown(self):
		DECLINED.clear()
		frappe.local.request = None
		for doctype, name in reversed(self._docs):
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, ignore_permissions=True, delete_permanently=True, force=True)
		frappe.db.commit()

	def _search(self, **args):
		frappe.local.request = frappe._dict(args=args)
		return _body(router._handle_search(patient_mapper, "Patient"))

	def test_the_resource_carries_the_upid_as_an_identifier(self):
		identifiers = patient_mapper.to_fhir(self.patient)["identifier"]
		upid = [i for i in identifiers if i.get("type", {}).get("coding", [{}])[0].get("code") == "UPID"]
		self.assertEqual([i["value"] for i in upid], [self.upid])
		self.assertEqual(identifiers[0]["value"], self.patient.name)

	def test_read_by_upid_or_by_name(self):
		for key in (self.upid, self.patient.name):
			doc = patient_mapper.get(key)
			self.assertEqual(doc.name, self.patient.name)
		self.assertIsNone(patient_mapper.get("no-such-patient"))

	def test_read_over_the_router_by_upid_returns_demographics(self):
		resource = _body(router._handle_read(patient_mapper, "Patient", self.upid))
		self.assertEqual(resource["gender"], "female")
		self.assertEqual(resource["birthDate"], "1970-01-01")
		self.assertTrue(resource["name"][0]["text"])

	def test_search_by_identifier_accepts_a_upid_or_system_and_value(self):
		for ident in (self.upid, f"urn:fhir-gateway:patient|{self.patient.name}", self.patient.name):
			bundle = self._search(identifier=ident)
			self.assertEqual(bundle["total"], 1, ident)
		self.assertEqual(self._search(identifier="unknown")["total"], 0)

	def test_the_list_returns_patients(self):
		self.assertGreaterEqual(self._search()["total"], 1)

	def test_egress_resource_is_keyed_by_the_upid(self):
		resource = patient_mapper.to_fhir_egress(self.patient)
		self.assertEqual(resource["id"], self.upid)
		self.assertNotIn("subject", resource)

	def test_egress_resource_carries_only_the_upid_identifier(self):
		resource = patient_mapper.to_fhir_egress(self.patient)
		self.assertEqual([i["value"] for i in resource["identifier"]], [self.upid])

	def test_a_value_that_is_one_patients_name_and_anothers_upid_resolves_to_neither(self):
		other = make_patient(first_name="Other", uid=self.patient.name)
		self._docs.append(("Patient", other.name))
		self.assertIsNone(patient_mapper.get(self.patient.name))
		self.assertEqual(patient_mapper.get(self.upid).name, self.patient.name)

	def test_egress_resource_needs_a_upid(self):
		self.patient.uid = ""
		self.assertIsNone(patient_mapper.to_fhir_egress(self.patient))

	def test_a_declined_patient_cannot_be_read_or_listed(self):
		DECLINED.add(self.patient.name)
		with _hooks():
			self.assertEqual(router._handle_read(patient_mapper, "Patient", self.upid).status_code, 404)
			self.assertEqual(router._handle_read(patient_mapper, "Patient", self.patient.name).status_code, 404)
			self.assertEqual(self._search(identifier=self.upid)["total"], 0)
			listed = [e["resource"]["id"] for e in self._search().get("entry", [])]
			self.assertNotIn(self.patient.name, listed)

	def test_an_undeclined_patient_is_still_served_when_the_hook_is_registered(self):
		DECLINED.add("someone-else")
		with _hooks():
			self.assertEqual(router._handle_read(patient_mapper, "Patient", self.upid).status_code, 200)
			self.assertEqual(self._search(identifier=self.upid)["total"], 1)

	def test_scope_filters_combine_with_the_callers_own_filter(self):
		DECLINED.update({"a", "b"})
		with _hooks():
			self.assertIsNone(policy.scope_filters("Patient", {"name": "a"}))
			self.assertEqual(policy.scope_filters("Patient", {"name": ("in", ["a", "c"])}), {"name": ("in", ["c"])})
			self.assertIsNone(policy.scope_filters("Observation", {"patient": ("in", ["a", "b"])}))
			self.assertEqual(policy.scope_filters("Observation", {}), {"patient": ("not in", ["a", "b"])})
			# a doctype with no patient link is left alone
			self.assertEqual(policy.scope_filters("Healthcare Practitioner", {}), {})

	def test_other_operators_keep_the_callers_filter_and_add_the_exclusion(self):
		DECLINED.update({"a", "b"})
		with _hooks():
			rows = policy.scope_filters("Observation", {"patient": ("not in", ["x"]), "status": "Final"})
		self.assertIn(["patient", "not in", ["x"]], rows)
		self.assertIn(["status", "=", "Final"], rows)
		self.assertIn(["patient", "not in", ["a", "b"]], rows)

	def test_no_hook_means_no_scope(self):
		self.assertEqual(policy.scope_filters("Patient", {"name": "x"}), {"name": "x"})
		self.assertFalse(policy.is_excluded(self.patient))


class TestObservationEncounterAndUnit(unittest.TestCase):
	def _doc(self, **over):
		base = {
			"doctype": "Observation", "name": "OBS-1", "patient": "P", "status": "Final", "observation_template": "T",
			"permitted_data_type": "Numeric", "result_float": 250.0, "permitted_unit": "mg/dL",
			"codification_table": [], "observation_category": "Laboratory", "result_datetime": None, "posting_date": None,
			"healthcare_practitioner": None, "modified": None, "reference_doctype": "Patient Encounter",
			"reference_docname": "ENC-1",
		}
		base.update(over)
		return frappe._dict(base)

	def test_a_lab_result_names_its_encounter_and_a_computable_unit(self):
		resource = observation.to_fhir(self._doc())
		self.assertEqual(resource["encounter"], {"reference": "Encounter/ENC-1"})
		self.assertEqual(resource["valueQuantity"], {"value": 250.0, "unit": "mg/dL",
			"system": "http://unitsofmeasure.org", "code": "mg/dL"})

	def test_no_unit_and_no_encounter_stay_as_they_were(self):
		resource = observation.to_fhir(self._doc(permitted_unit=None, reference_doctype=None, reference_docname=None))
		self.assertNotIn("encounter", resource)
		self.assertEqual(resource["valueQuantity"], {"value": 250.0, "unit": ""})
