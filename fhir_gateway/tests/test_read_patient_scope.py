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
	_registered,
	declined_hook,
	local_request,
	make_patient,
	patient_scope_hook,
)

IN_SCOPE = {"blood_group": "A+"}
VITALS = {"signs_date": "2026-01-01", "signs_time": "09:00:00"}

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
		# registered first, so it runs last: after every record below is gone
		self.addCleanup(frappe.db.commit)
		DECLINED.clear()
		frappe.flags.pop("fhir_read_scope_failures", None)
		self.addCleanup(DECLINED.clear)
		# a site may register read hooks of its own (the Outreach app does): start from none, so what a
		# test sees is only what it registers
		for hook in ("fhir_read_excluded_patients", "fhir_read_patient_scope"):
			isolated = _registered(hook)
			isolated.start()
			self.addCleanup(isolated.stop)
		self.yes = self._patient("A+")
		self.no = self._patient("B+")
		self.blank = self._patient(None)
		# one record of every type per patient, plus one with no patient at all
		self.records = {p: self._records_of(p.name) for p in (self.yes, self.no, self.blank)}
		self.orphans = self._records_of(None)

	def _records_of(self, patient_name):
		records = {t: self._record(doctype, patient_name) for t, (_, doctype) in _MAPPERS.items()}
		records["VitalSigns"] = self._record("Vital Signs", patient_name, **VITALS)
		return records

	def _delete(self, doctype, name):
		if frappe.db.exists(doctype, name):
			frappe.delete_doc(doctype, name, ignore_permissions=True, delete_permanently=True, force=True)

	def _patient(self, blood_group, **fields):
		doc = make_patient(first_name="Scope", uid=f"UPID-{uuid.uuid4()}", **fields)
		self.addCleanup(self._delete, "Patient", doc.name)
		if blood_group:
			frappe.db.set_value("Patient", doc.name, "blood_group", blood_group)
			doc.reload()
		return doc

	def _record(self, doctype, patient_name, **values):
		"""Written past the controllers, which refuse a missing patient and want clinical detail this
		suite has no interest in."""
		doc = frappe.get_doc({"doctype": doctype, "patient": patient_name, **values})
		doc.set_new_name()
		doc.db_insert()
		self.addCleanup(self._delete, doctype, doc.name)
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

	def _pages(self, resource_type, count):
		"""Every page of a search, following the offsets: [(ids, total, has_next), ...]."""
		pages, offset = [], 0
		while True:
			bundle = self._search(resource_type, _count=str(count), _offset=str(offset))
			has_next = any(link["relation"] == "next" for link in bundle["link"])
			pages.append((self._ids(bundle), bundle["total"], has_next))
			if not has_next:
				return pages
			offset += count
			self.assertLess(len(pages), 100)


class TestPatientScope(_ScopeCase):
	def test_the_in_scope_patient_is_readable_everywhere(self):
		with patient_scope_hook(IN_SCOPE):
			self.assertEqual(self._read("Patient", self.yes.uid), 200)
			self.assertEqual(self._read("Patient", self.yes.name), 200)
			self.assertEqual(self._ids(self._search_patients(identifier=self.yes.uid)), [self.yes.uid])
			self.assertIn(self.yes.uid, self._ids(self._search_patients()))
			for resource_type in _MAPPERS:
				key = self.records[self.yes][resource_type]
				self.assertEqual(self._read(resource_type, key), 200, resource_type)
				self.assertIn(key, self._ids(self._search(resource_type, _count="200")), resource_type)
				expected = [key]
				if resource_type == "Observation":
					expected = sorted(expected + [self.records[self.yes]["VitalSigns"]])
				for args in (
					{"patient": self.yes.uid},
					{"patient": f"Patient/{self.yes.uid}"},
					{"subject": f"Patient/{self.yes.uid}"},
					{"patient": self.yes.name},
				):
					found = sorted(self._ids(self._search(resource_type, **args)))
					self.assertEqual(found, expected, (resource_type, args))

	def test_a_patient_outside_the_scope_or_with_no_answer_is_invisible_everywhere(self):
		with patient_scope_hook(IN_SCOPE):
			for hidden in (self.no, self.blank):
				self.assertEqual(self._read("Patient", hidden.uid), 404)
				self.assertEqual(self._read("Patient", hidden.name), 404)
				self.assertNotIn(hidden.uid, self._ids(self._search_patients(_count="200")))
				self.assertEqual(self._search_patients(identifier=hidden.uid)["total"], 0)
				self.assertEqual(self._search_patients(identifier=f"urn:x|{hidden.name}")["total"], 0)
				for variant in (hidden.name.lower(), hidden.name.upper()):
					self.assertEqual(self._read("Patient", variant), 404)
					self.assertEqual(self._search_patients(identifier=variant)["total"], 0)
				for resource_type in _MAPPERS:
					key = self.records[hidden][resource_type]
					self.assertEqual(self._read(resource_type, key), 404, resource_type)
					self.assertNotIn(key, self._ids(self._search(resource_type, _count="200")), resource_type)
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
		with patient_scope_hook(IN_SCOPE):
			for key_type in (*_MAPPERS, "VitalSigns"):
				key = self.orphans[key_type]
				resource_type = "Observation" if key_type == "VitalSigns" else key_type
				self.assertEqual(self._read(resource_type, key), 404, key_type)
				self.assertNotIn(key, self._ids(self._search(resource_type, _count="200")), key_type)
		# without a scope the same row is served, so it is the scope that hides it
		self.assertEqual(self._read("DiagnosticReport", self.orphans["DiagnosticReport"]), 200)

	def test_an_unresolved_value_still_returns_nothing(self):
		with patient_scope_hook(IN_SCOPE):
			for resource_type in _MAPPERS:
				bundle = self._search(resource_type, patient="Patient/UPID-no-such-patient")
				self.assertEqual((bundle["total"], bundle.get("entry", [])), (0, []), resource_type)

	def test_totals_count_only_what_is_in_scope(self):
		extra = self._patient("A+")
		self._record("Patient Encounter", extra.name)
		with patient_scope_hook(IN_SCOPE):
			expected = frappe.db.sql(
				"select count(*) from `tabPatient Encounter` e join `tabPatient` p on p.name = e.patient "
				"where p.blood_group = 'A+'"
			)[0][0]
			self.assertLess(expected, frappe.db.count("Patient Encounter"))
			full = self._search("Encounter", _count="200")
			self.assertEqual((full["total"], len(full["entry"])), (expected, expected))
			self.assertEqual(self._search_patients()["total"], frappe.db.count("Patient", filters=IN_SCOPE))

	def test_pages_partition_the_in_scope_rows(self):
		for _ in range(2):
			extra = self._patient("A+")
			self._record("Patient Encounter", extra.name)
		with patient_scope_hook(IN_SCOPE):
			in_scope = {
				r[0]
				for r in frappe.db.sql(
					"select e.name from `tabPatient Encounter` e join `tabPatient` p on p.name = e.patient "
					"where p.blood_group = 'A+'"
				)
			}
			self.assertGreaterEqual(len(in_scope), 3)
			pages = self._pages("Encounter", 2)
		self.assertGreater(len(pages), 1)
		self.assertEqual({total for _, total, _ in pages}, {len(in_scope)})
		self.assertEqual([has_next for _, _, has_next in pages], [True] * (len(pages) - 1) + [False])
		served = [i for ids, _, _ in pages for i in ids]
		self.assertEqual(sorted(served), sorted(in_scope))  # nothing repeated, nothing out of scope
		first, second = pages[0][0], pages[1][0]
		self.assertEqual(set(first) & set(second), set())

	def test_observation_merges_both_tables_and_paginates_inside_the_scope(self):
		extra = self._patient("A+")
		self._record("Observation", extra.name)
		self._record("Vital Signs", extra.name, **VITALS)
		with patient_scope_hook(IN_SCOPE):
			expected = {
				r[0]
				for table in ("Observation", "Vital Signs")
				for r in frappe.db.sql(
					f"select o.name from `tab{table}` o join `tabPatient` p on p.name = o.patient "
					"where p.blood_group = 'A+'"
				)
			}
			self.assertTrue({self.records[self.yes]["Observation"], self.records[self.yes]["VitalSigns"]} <= expected)
			for count in (2, 200):
				pages = self._pages("Observation", count)
				self.assertEqual({total for _, total, _ in pages}, {len(expected)})
				self.assertEqual(sorted(i for ids, _, _ in pages for i in ids), sorted(expected))
				self.assertEqual([n for _, _, n in pages][-1], False)
			self.assertGreater(len(self._pages("Observation", 2)), 1)

	def test_a_vital_signs_observation_is_read_by_id_only_inside_the_scope(self):
		with patient_scope_hook(IN_SCOPE):
			self.assertEqual(self._read("Observation", self.records[self.yes]["VitalSigns"]), 200)
			for hidden in (self.no, self.blank):
				self.assertEqual(self._read("Observation", self.records[hidden]["VitalSigns"]), 404)
			self.assertEqual(self._read("Observation", self.orphans["VitalSigns"]), 404)
			self.assertEqual(self._search("Observation", patient=self.no.uid)["total"], 0)
			self.assertEqual(self._search("Observation", subject=self.blank.name)["total"], 0)
		self.assertEqual(self._read("Observation", self.records[self.no]["VitalSigns"]), 200)

	def test_every_scope_must_hold(self):
		with patient_scope_hook({"blood_group": "A+", "sex": "Female"}):  # the test patients are Male
			self.assertEqual(self._read("Patient", self.yes.uid), 404)
			self.assertEqual(self._search("Encounter")["total"], 0)

	def test_scopes_of_several_apps_are_anded(self):
		both = self._patient("A+", sex="Female")
		only_group = self.yes  # A+, Male
		only_sex = self._patient("B+", sex="Female")
		with patient_scope_hook(IN_SCOPE, {"sex": "Female"}):
			self.assertEqual(policy.patient_scope(), [IN_SCOPE, {"sex": "Female"}])
			self.assertEqual(self._read("Patient", both.uid), 200)
			self.assertEqual(self._read("Patient", only_group.uid), 404)
			self.assertEqual(self._read("Patient", only_sex.uid), 404)
			ids = self._ids(self._search_patients(_count="200"))
			self.assertIn(both.uid, ids)
			self.assertNotIn(only_group.uid, ids)
			self.assertNotIn(only_sex.uid, ids)
		with patch.object(policy.frappe, "get_hooks", return_value=[]):
			self.assertIsNone(policy.patient_scope())

	def test_an_app_that_answers_none_adds_no_restriction(self):
		with patient_scope_hook(None):
			self.assertIsNone(policy.patient_scope())
			self.assertEqual(self._read("Patient", self.no.uid), 200)
			self.assertEqual(self._read("Encounter", self.records[self.no]["Encounter"]), 200)
		with patient_scope_hook(None, IN_SCOPE):  # another app's scope still applies
			self.assertEqual(policy.patient_scope(), [IN_SCOPE])
			self.assertEqual(self._read("Patient", self.no.uid), 404)

	def test_any_answer_but_none_or_filters_fails_closed(self):
		for answer in ({}, [], "", 0, False, ["blood_group", "=", "A+"], policy.NOTHING):
			with patient_scope_hook(answer), patch.object(policy.frappe, "log_error"):
				self.assertIs(policy.patient_scope(), policy.NOTHING, repr(answer))
				self.assertEqual(self._read("Patient", self.yes.uid), 404, repr(answer))
				self.assertEqual(self._search_patients()["total"], 0, repr(answer))
		with patient_scope_hook(None, {}), patch.object(policy.frappe, "log_error"):
			self.assertIs(policy.patient_scope(), policy.NOTHING)  # one bad scope is enough

	def test_a_failing_scope_fails_closed_and_is_logged_once(self):
		with patient_scope_hook(RuntimeError("scope unavailable")), patch.object(
			policy.frappe, "log_error"
		) as log:
			self.assertIs(policy.patient_scope(), policy.NOTHING)
			self.assertEqual(self._read("Patient", self.yes.uid), 404)
			self.assertEqual(self._search_patients()["total"], 0)
			for resource_type in _MAPPERS:
				self.assertEqual(self._read(resource_type, self.records[self.yes][resource_type]), 404)
				self.assertEqual(self._search(resource_type)["total"], 0)
			self.assertEqual(log.call_count, 1)
			# a doctype with no patient is not a patient read, so the scope does not touch it
			self.assertEqual(policy.scope_filters("Healthcare Practitioner", {}), {})

	def test_the_exclusion_hook_still_applies_on_top_of_the_scope(self):
		DECLINED.add(self.yes.name)
		with patient_scope_hook(IN_SCOPE), declined_hook():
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
		with patient_scope_hook(IN_SCOPE), declined_hook():
			filters = policy.scope_filters("Observation", {})
			self.assertEqual(filters[0], {"patient": ("not in", ["a", "b"])})
			self.assertIsNone(policy.scope_filters("Observation", {"patient": ("in", ["a"])}))


@unittest.skipUnless(
	frappe.get_meta("Patient").has_field("cce_sharing"), "the outreach app (Patient.cce_sharing) is not installed"
)
class TestTheRealConsentField(_ScopeCase):
	"""`Patient.cce_sharing` is a Select ("\\nYes\\nNo") the outreach app adds: only an explicit Yes shares."""

	def setUp(self):
		super().setUp()
		self.consent = {}
		for label, value in (("yes", "Yes"), ("no", "No"), ("null", None), ("empty", "")):
			doc = self._patient(None)
			# written past validation: a Select refuses "", and a patient never asked has NULL
			frappe.db.sql("update `tabPatient` set cce_sharing = %s where name = %s", (value, doc.name))
			self.consent[label] = (doc, self._records_of(doc.name))

	def test_only_yes_is_readable(self):
		with patient_scope_hook({"cce_sharing": "Yes"}):
			for label, (doc, records) in self.consent.items():
				visible = label == "yes"
				self.assertEqual(self._read("Patient", doc.uid), 200 if visible else 404, label)
				self.assertEqual(
					self._search_patients(identifier=doc.uid)["total"], 1 if visible else 0, label
				)
				for resource_type, key in (
					("Encounter", records["Encounter"]),
					("Observation", records["Observation"]),
					("Observation", records["VitalSigns"]),
				):
					self.assertEqual(self._read(resource_type, key), 200 if visible else 404, (label, key))
					found = self._search(resource_type, patient=doc.uid)
					self.assertEqual(found["total"] > 0, visible, (label, resource_type))
			everyone = self._ids(self._search_patients(_count="200"))
			self.assertIn(self.consent["yes"][0].uid, everyone)
			for label in ("no", "null", "empty"):
				self.assertNotIn(self.consent[label][0].uid, everyone, label)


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
		with patient_scope_hook(IN_SCOPE):
			filters = policy.scope_filters("Patient Encounter", {"status": "Open"})
			sql = frappe.qb.get_query("Patient Encounter", filters=filters, fields=["name"]).get_sql()
		self.assertIn("`patient` IN (SELECT `name` FROM `tabPatient` WHERE `blood_group`='A+')", sql)
		self.assertEqual(sql.count("SELECT"), 2)

	def test_building_the_scope_runs_no_query_of_its_own(self):
		with patient_scope_hook(IN_SCOPE):
			self.assertEqual(self._statements(lambda: policy.scope_filters("Patient Encounter", {})), 0)

	def test_more_patients_in_scope_do_not_add_statements(self):
		with patient_scope_hook(IN_SCOPE):
			get_all, count = self._queries()
			before = (self._statements(get_all), self._statements(count))
			for _ in range(5):
				extra = self._patient("A+")
				self._record("Patient Encounter", extra.name)
			after = (self._statements(get_all), self._statements(count))
		self.assertEqual(before, (1, 1))
		self.assertEqual(after, before)

	def test_a_single_read_costs_one_extra_lookup_whatever_the_scope_size(self):
		with patient_scope_hook(IN_SCOPE):
			doc = frappe.get_doc("Patient Encounter", self.records[self.yes]["Encounter"])
			self.assertEqual(self._statements(lambda: policy.is_excluded(doc)), 1)
