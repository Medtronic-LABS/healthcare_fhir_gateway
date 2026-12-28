"""`GET /fhir/Appointment`: how a patient app learns what was booked, by it or by the facility."""

import json
import unittest
import uuid

import frappe

from fhir_gateway import router
from fhir_gateway.mappers import appointment
from fhir_gateway.permissions import READ_ONLY_DOCTYPES
from fhir_gateway.tests._support import DECLINED, _registered, ensure_practitioner, make_patient


class TestAppointmentRead(unittest.TestCase):
	def setUp(self):
		DECLINED.clear()
		for hook in ("fhir_read_excluded_patients", "fhir_read_patient_scope"):
			isolated = _registered(hook)  # a site may register read hooks of its own: start from none
			isolated.start()
			self.addCleanup(isolated.stop)
		self.upid = f"UPID-{uuid.uuid4()}"
		self.patient = make_patient(first_name="Appointment Read", uid=self.upid, sex="Female")
		self.name = f"T-APPT-{uuid.uuid4().hex[:10]}"
		row = {"doctype": "Patient Appointment", "name": self.name, "patient": self.patient.name, "status": "Scheduled",
			"appointment_date": "2027-03-10", "appointment_time": "09:00:00", "duration": 30,
			"practitioner": ensure_practitioner(), "practitioner_name": "Dr Read Test", "company": "Read Test PHC"}
		if frappe.get_meta("Patient Appointment").has_field("outreach_referral"):
			row["outreach_referral"] = "REF-READ-TEST"
		frappe.get_doc(row).db_insert()  # written directly: a booking's rules are not what is under test
		self.addCleanup(self._cleanup)

	def _cleanup(self):
		DECLINED.clear()
		frappe.local.request = None
		frappe.db.delete("Patient Appointment", {"name": self.name})
		frappe.delete_doc("Patient", self.patient.name, ignore_permissions=True, force=True)
		frappe.db.commit()

	def search(self, **args):
		frappe.local.request = frappe._dict(args=args)
		body = json.loads(router._handle_search(appointment, "Appointment").get_data(as_text=True))
		return [entry["resource"] for entry in body.get("entry", [])]

	def test_a_patients_appointment_says_when_where_and_with_whom(self):
		[found] = self.search(patient=f"Patient/{self.upid}")
		self.assertEqual((found["resourceType"], found["id"], found["status"]), ("Appointment", self.name, "booked"))
		self.assertTrue(found["start"].endswith("Z") and found["end"] > found["start"])
		self.assertEqual(found["minutesDuration"], 30)
		actors = {p["actor"].get("type"): p["actor"] for p in found["participant"]}
		self.assertEqual(actors["Patient"]["reference"], f"Patient/{self.upid}")
		self.assertEqual(actors["Location"]["reference"], "Location/Read Test PHC")
		self.assertEqual(actors["Practitioner"]["display"], "Dr Read Test")
		if frappe.get_meta("Patient Appointment").has_field("outreach_referral"):
			self.assertEqual(found["basedOn"], [{"reference": "ServiceRequest/REF-READ-TEST"}])
			self.assertEqual([r["id"] for r in self.search(**{"based-on": "ServiceRequest/REF-READ-TEST"})], [self.name])

	def test_searching_by_date_and_by_an_unknown_patient(self):
		args = {"patient": self.upid}
		self.assertEqual(len(self.search(**args, date="2027-03-10")), 1)
		self.assertEqual(len(self.search(**args, date="ge2027-03-10")), 1)
		self.assertEqual(self.search(**args, date="gt2027-03-10"), [])
		self.assertEqual(self.search(patient="Patient/nobody"), [])
		self.assertEqual(self.search(**args, date="not-a-date"), [])

	def test_read_by_id_and_a_patient_who_is_not_shared_is_not_found(self):
		self.assertEqual(appointment.to_fhir(appointment.get(self.name))["id"], self.name)
		with _registered("fhir_read_excluded_patients", "fhir_gateway.tests._support.declined"):
			DECLINED.add(self.patient.name)
			self.assertEqual(self.search(patient=self.upid), [])
			self.assertEqual(router._handle_read(appointment, "Appointment", self.name).status_code, 404)

	def test_it_is_served_to_the_integration_role(self):
		self.assertIn("Patient Appointment", READ_ONLY_DOCTYPES)
		self.assertIn("Appointment", router.SUPPORTED_RESOURCES)
