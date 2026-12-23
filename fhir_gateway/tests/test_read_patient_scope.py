"""The read API's patient allow-scope (`fhir_read_patient_scope`): only patients inside it are readable,
by search, by id, by UPID, by `subject`, by `identifier`, and in every total."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe

from fhir_gateway import router
from fhir_gateway.mappers import (
	diagnostic_report,
	encounter,
	medication_request,
	observation,
	patient as patient_mapper,
)
from fhir_gateway.sync import policy
from fhir_gateway.tests._support import (
	DECLINED,
	PATIENT_SCOPE,
	_registered,
	declined_hook,
	local_request,
	make_patient,
	patient_scope_hook,
)

IN_SCOPE = {"blood_group": "A+"}

_MAPPERS = {
	"Encounter": (encounter, "Patient Encounter"),
	"Observation": (observation, "Observation"),
	"MedicationRequest": (medication_request, "Medication Request"),
	"DiagnosticReport": (diagnostic_report, "Diagnostic Report"),
}


def _body(response):
	return json.loads(response.get_data(as_text=True))


class _ScopeCase(unittest.TestCase):
	def setUp(self):
		self._docs = []
		DECLINED.clear()
		# a site may register read hooks of its own (the Outreach app does): start from none, so what a
		# test sees is only what it registers
		for hook in ("fhir_read_excluded_patients", "fhir_read_patient_scope"):
			isolated = _registered(hook)
			isolated.start()
			self.addCleanup(isolated.stop)
		PATIENT_SCOPE["filters"] = IN_SCOPE
		self.yes = self._patient("A+")
		self.no = self._patient("B+")
		self.blank = self._patient(None)
		# one record of every type per patient, plus one with no patient at all
		self.records = {
			p: {t: self._record(doctype, p.name) for t, (_, doctype) in _MAPPERS.items()}
			for p in (self.yes, self.no, self.blank)
		}
		self.orphans = {t: self._record(doctype, None) for t, (_, doctype) in _MAPPERS.items()}

	def tearDown(self):
		DECLINED.clear()
		PATIENT_SCOPE["filters"] = None
		for doctype, name in reversed(self._docs):
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, ignore_permissions=True, delete_permanently=True, force=True)
		frappe.db.commit()

	def _patient(self, blood_group):
		doc = make_patient(first_name="Scope", uid=f"UPID-{uuid.uuid4()}")
		if blood_group:
			frappe.db.set_value("Patient", doc.name, "blood_group", blood_group)
			doc.reload()
		self._docs.append(("Patient", doc.name))
		return doc

	def _record(self, doctype, patient_name):
		"""Written past the controllers, which refuse a missing patient and want clinical detail this
		suite has no interest in."""
		doc = frappe.get_doc({"doctype": doctype, "patient": patient_name})
		doc.set_new_name()
		doc.db_insert()
		self._docs.append((doctype, doc.name))
		return doc.name

	def _search(self, resource_type, **args):
		with local_request(frappe._dict(args=args)):
			return _body(router._handle_search(_MAPPERS[resource_type][0], resource_type))

	def _search_patients(self, **args):
		with local_request(frappe._dict(args=args)):
			return _body(router._handle_search(patient_mapper, "Patient"))

	def _ids(self, bundle):
		return [e["resource"]["id"] for e in bundle.get("entry", [])]

	def _read(self, resource_type, key):
		mapper = patient_mapper if resource_type == "Patient" else _MAPPERS[resource_type][0]
		return router._handle_read(mapper, resource_type, key).status_code


class TestPatientScope(_ScopeCase):
	def test_the_in_scope_patient_is_readable_everywhere(self):
		with patient_scope_hook():
			self.assertEqual(self._read("Patient", self.yes.uid), 200)
			self.assertEqual(self._read("Patient", self.yes.name), 200)
			self.assertEqual(self._ids(self._search_patients(identifier=self.yes.uid)), [self.yes.uid])
			self.assertIn(self.yes.uid, self._ids(self._search_patients()))
			for resource_type in _MAPPERS:
				key = self.records[self.yes][resource_type]
				self.assertEqual(self._read(resource_type, key), 200, resource_type)
				self.assertIn(key, self._ids(self._search(resource_type)), resource_type)
				for args in (
					{"patient": self.yes.uid},
					{"patient": f"Patient/{self.yes.uid}"},
					{"subject": f"Patient/{self.yes.uid}"},
					{"patient": self.yes.name},
				):
					self.assertEqual(self._ids(self._search(resource_type, **args)), [key], (resource_type, args))

	def test_a_patient_outside_the_scope_or_with_no_answer_is_invisible_everywhere(self):
		with patient_scope_hook():
			for hidden in (self.no, self.blank):
				self.assertEqual(self._read("Patient", hidden.uid), 404)
				self.assertEqual(self._read("Patient", hidden.name), 404)
				self.assertNotIn(hidden.uid, self._ids(self._search_patients()))
				self.assertEqual(self._search_patients(identifier=hidden.uid)["total"], 0)
				self.assertEqual(self._search_patients(identifier=f"urn:x|{hidden.name}")["total"], 0)
				for variant in (hidden.name.lower(), hidden.name.upper()):
					self.assertEqual(self._read("Patient", variant), 404)
					self.assertEqual(self._search_patients(identifier=variant)["total"], 0)
				for resource_type in _MAPPERS:
					key = self.records[hidden][resource_type]
					self.assertEqual(self._read(resource_type, key), 404, resource_type)
					self.assertNotIn(key, self._ids(self._search(resource_type)), resource_type)
					for args in (
						{"patient": hidden.uid},
						{"patient": f"Patient/{hidden.uid}"},
						{"subject": f"Patient/{hidden.uid}"},
						{"patient": hidden.name},
						{"patient": hidden.name.lower()},
						{"subject": hidden.name.upper()},
					):
						bundle = self._search(resource_type, **args)
						self.assertEqual((bundle["total"], self._ids(bundle)), (0, []), (resource_type, args))

	def test_a_record_with_no_patient_is_not_readable_under_a_scope(self):
		with patient_scope_hook():
			for resource_type in _MAPPERS:
				key = self.orphans[resource_type]
				self.assertEqual(self._read(resource_type, key), 404, resource_type)
				self.assertNotIn(key, self._ids(self._search(resource_type, _count="200")), resource_type)
		# without a scope the same row is served, so it is the scope that hides it
		self.assertEqual(self._read("DiagnosticReport", self.orphans["DiagnosticReport"]), 200)

	def test_an_unresolved_value_still_returns_nothing(self):
		with patient_scope_hook():
			for resource_type in _MAPPERS:
				bundle = self._search(resource_type, patient="Patient/UPID-no-such-patient")
				self.assertEqual((bundle["total"], bundle.get("entry", [])), (0, []), resource_type)

	def test_totals_and_pages_count_only_what_is_in_scope(self):
		extra = self._patient("A+")
		self._record("Patient Encounter", extra.name)
		with patient_scope_hook():
			expected = frappe.db.sql(
				"select count(*) from `tabPatient Encounter` e join `tabPatient` p on p.name = e.patient "
				"where p.blood_group = 'A+'"
			)[0][0]
			everyone = frappe.db.count("Patient Encounter")
			self.assertLess(expected, everyone)
			full = self._search("Encounter", _count="200")
			self.assertEqual(full["total"], expected)
			self.assertEqual(len(full["entry"]), expected)
			page = self._search("Encounter", _count="1", _getpagesoffset="1")
			self.assertEqual(page["total"], expected)
			self.assertEqual(len(page["entry"]), 1)
			self.assertEqual(self._search_patients()["total"], frappe.db.count("Patient", filters=IN_SCOPE))

	def test_every_scope_must_hold(self):
		PATIENT_SCOPE["filters"] = {"blood_group": "A+", "sex": "Female"}  # the test patients are Male
		with patient_scope_hook("fhir_gateway.tests._support.patient_scope"):
			self.assertEqual(self._read("Patient", self.yes.uid), 404)
			self.assertEqual(self._search("Encounter")["total"], 0)

	def test_scopes_of_several_apps_are_anded(self):
		with patient_scope_hook(
			"fhir_gateway.tests._support.patient_scope", "fhir_gateway.tests._support.patient_scope"
		):
			self.assertEqual(self._read("Patient", self.yes.uid), 200)
			self.assertEqual(policy.patient_scope(), [IN_SCOPE, IN_SCOPE])
		with patch.object(policy.frappe, "get_hooks", return_value=[]):
			self.assertIsNone(policy.patient_scope())

	def test_an_app_that_answers_none_adds_no_restriction(self):
		PATIENT_SCOPE["filters"] = None
		with patient_scope_hook():
			self.assertIsNone(policy.patient_scope())
			self.assertEqual(self._read("Patient", self.no.uid), 200)
			self.assertEqual(self._read("Encounter", self.records[self.no]["Encounter"]), 200)

	def test_a_failing_scope_fails_closed_and_is_logged(self):
		with patient_scope_hook("fhir_gateway.tests._support.failing_patient_scope"):
			with patch.object(policy.frappe, "log_error") as log:
				self.assertIs(policy.patient_scope(), policy.NOTHING)
				self.assertEqual(self._read("Patient", self.yes.uid), 404)
				self.assertEqual(self._search_patients()["total"], 0)
				for resource_type in _MAPPERS:
					self.assertEqual(self._read(resource_type, self.records[self.yes][resource_type]), 404)
					self.assertEqual(self._search(resource_type)["total"], 0)
			self.assertTrue(log.called)
			# a doctype with no patient is not a patient read, so the scope does not touch it
			self.assertEqual(policy.scope_filters("Healthcare Practitioner", {}), {})

	def test_a_scope_that_is_not_filters_fails_closed(self):
		PATIENT_SCOPE["filters"] = ["blood_group", "=", "A+"]
		with patient_scope_hook(), patch.object(policy.frappe, "log_error"):
			self.assertIs(policy.patient_scope(), policy.NOTHING)
			self.assertEqual(self._read("Patient", self.yes.uid), 404)

	def test_the_exclusion_hook_still_applies_on_top_of_the_scope(self):
		DECLINED.add(self.yes.name)
		with patient_scope_hook(), declined_hook():
			self.assertEqual(self._read("Patient", self.yes.uid), 404)
			for resource_type in _MAPPERS:
				self.assertEqual(self._read(resource_type, self.records[self.yes][resource_type]), 404)
				self.assertEqual(self._search(resource_type, patient=self.yes.uid)["total"], 0)

	def test_without_a_scope_hook_reads_are_unchanged(self):
		self.assertIsNone(policy.patient_scope())
		self.assertEqual(policy.scope_filters("Observation", {"status": "Final"}), {"status": "Final"})
		self.assertEqual(policy.scope_filters("Patient", {}), {})
		self.assertFalse(policy.is_excluded(frappe.get_doc("Patient", self.no.name)))
		self.assertEqual(self._read("Patient", self.no.uid), 200)

	def test_the_exclusion_only_filters_keep_their_shape_alongside_a_scope(self):
		DECLINED.update({"a", "b"})
		with patient_scope_hook(), declined_hook():
			filters = policy.scope_filters("Observation", {})
			self.assertEqual(filters[0], {"patient": ("not in", ["a", "b"])})
			self.assertIsNone(policy.scope_filters("Observation", {"patient": ("in", ["a"])}))


class TestScopeIsBounded(_ScopeCase):
	"""The scope is part of the search statement itself: it never lists patients, so the work does not
	grow with the number of patients in scope."""

	def _statements(self, run):
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			run()
		return sql.call_count

	def _queries(self):
		filters = policy.scope_filters("Patient Encounter", {})
		return (
			lambda: frappe.get_all("Patient Encounter", filters=filters, pluck="name", limit=20),
			lambda: frappe.db.count("Patient Encounter", filters=filters),
		)

	def test_the_scope_is_one_subquery_and_resolves_to_no_name_list(self):
		with patient_scope_hook():
			filters = policy.scope_filters("Patient Encounter", {"status": "Open"})
			sql = frappe.qb.get_query("Patient Encounter", filters=filters, fields=["name"]).get_sql()
		self.assertIn("`patient` IN (SELECT `name` FROM `tabPatient` WHERE `blood_group`='A+')", sql)
		self.assertEqual(sql.count("SELECT"), 2)

	def test_building_the_scope_runs_no_query_of_its_own(self):
		with patient_scope_hook():
			self.assertEqual(self._statements(lambda: policy.scope_filters("Patient Encounter", {})), 0)

	def test_more_patients_in_scope_do_not_add_statements(self):
		with patient_scope_hook():
			get_all, count = self._queries()
			before = (self._statements(get_all), self._statements(count))
			for _ in range(5):
				extra = self._patient("A+")
				self._record("Patient Encounter", extra.name)
			after = (self._statements(get_all), self._statements(count))
		self.assertEqual(before, (1, 1))
		self.assertEqual(after, before)

	def test_a_single_read_costs_one_extra_lookup_whatever_the_scope_size(self):
		with patient_scope_hook():
			doc = frappe.get_doc("Patient Encounter", self.records[self.yes]["Encounter"])
			self.assertEqual(self._statements(lambda: policy.is_excluded(doc)), 1)
