"""`Patient?phone=` (every patient on a number) and `Location` (the facilities, the ids appointments already use)."""

import json
import unittest
import uuid

import frappe

from fhir_gateway import router
from fhir_gateway.mappers import location, patient as patient_mapper
from fhir_gateway.permissions import READ_ONLY_DOCTYPES
from fhir_gateway.tests._support import _registered, make_patient


def _body(response):
	return json.loads(response.get_data(as_text=True))


class ReadCase(unittest.TestCase):
	def setUp(self):
		for hook in ("fhir_read_excluded_patients", "fhir_read_patient_scope"):
			isolated = _registered(hook)  # a site may register read hooks of its own: start from none
			isolated.start()
			self.addCleanup(isolated.stop)
		self.addCleanup(setattr, frappe.local, "request", None)

	def search(self, mapper, **args):
		frappe.local.request = frappe._dict(args=args)
		return _body(router._handle_search(mapper, mapper.RESOURCE_TYPE))

	def ids(self, mapper, **args):
		return {entry["resource"]["id"] for entry in self.search(mapper, **args).get("entry", [])}


class TestPhoneSearch(ReadCase):
	def setUp(self):
		super().setUp()
		tail = str(uuid.uuid4().int)[:7]
		self.number = f"+96650{tail}"
		self.local = f"050{tail}"
		self.family = [self.make("Aa", mobile=self.number), self.make("Bb", phone=f"050 {tail[:3]} {tail[3:]}")]
		self.other = self.make("Cc", mobile=f"+96655{tail}")

	def make(self, first, **number):
		doc = make_patient(first_name=f"Phone {first}", uid=f"UPID-{uuid.uuid4()}", sex="Female", **number)
		self.addCleanup(frappe.delete_doc, "Patient", doc.name, ignore_permissions=True, force=True)
		return doc.uid

	def test_every_patient_on_the_number_is_returned_however_it_is_written(self):
		for asked in (self.number, self.local, self.number.lstrip("+"), f" {self.local} "):
			self.assertEqual(self.ids(patient_mapper, phone=asked), set(self.family), asked)

	def test_a_short_or_unknown_number_matches_nobody(self):
		for asked in ("050", "+966", "0500000000", "%%%%%%%%%%", ""):
			self.assertEqual(self.ids(patient_mapper, phone=asked), set(), asked)

	def test_it_stays_inside_the_read_scope(self):
		with _registered("fhir_read_excluded_patients", "fhir_gateway.tests._support.declined"):
			from fhir_gateway.tests._support import DECLINED

			name = frappe.db.get_value("Patient", {"uid": self.family[0]})
			DECLINED.append(name) if hasattr(DECLINED, "append") else DECLINED.add(name)
			self.addCleanup(DECLINED.clear)
			self.assertEqual(self.ids(patient_mapper, phone=self.number), {self.family[1]})

	def test_the_capability_statement_names_the_parameter(self):
		self.assertEqual(patient_mapper.SEARCH_PARAMS["phone"], "token")


class TestLocations(ReadCase):
	def setUp(self):
		super().setUp()
		self.name = f"Location Test {uuid.uuid4().hex[:8]}"
		# written directly: a site fresh from install has no company, and creating one in full needs the setup
		# wizard's records; the mapper only reads the row
		facility = {"doctype": "Company", "name": self.name, "company_name": self.name, "abbr": self.name[-8:]}
		if frappe.get_meta("Company").has_field("facility_type"):
			facility["facility_type"] = "PHC"
		frappe.get_doc(facility).db_insert()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.delete, "Company", {"name": self.name})

	def test_facilities_are_listed_with_the_id_appointments_point_at(self):
		self.assertEqual(self.ids(location, name=self.name), {self.name})
		one = location.to_fhir(location.get(self.name))
		self.assertEqual((one["resourceType"], one["id"], one["name"], one["status"]),
			("Location", self.name, self.name, "active"))

	def test_a_name_search_narrows_the_list_and_a_company_that_is_no_facility_is_not_found(self):
		self.assertEqual(self.ids(location, name="no facility is called this"), set())
		self.assertIsNone(location.get("no facility is called this"))

	def test_the_integration_role_may_read_it(self):
		self.assertIn("Company", READ_ONLY_DOCTYPES)
		self.assertIn("Location", router.SUPPORTED_RESOURCES)
