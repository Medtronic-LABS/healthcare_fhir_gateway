"""The "inbound users may also read" setting: off by default; on, one key may read /fhir and post to it, and do
nothing else."""

import json
import unittest
import uuid

import frappe

from fhir_gateway.inbound import INBOUND_ROLE, guard

SETTINGS = "FHIR Sync Settings"
FIELD = "inbound_users_may_read"


class TestInboundReads(unittest.TestCase):
	def setUp(self):
		self.user = f"reads-{uuid.uuid4().hex[:8]}@example.com"
		frappe.get_doc({"doctype": "User", "email": self.user, "first_name": "Reads", "send_welcome_email": 0,
			"roles": [{"role": INBOUND_ROLE}, {"role": "FHIR Integration"}]}).insert(ignore_permissions=True)
		before = frappe.db.get_single_value(SETTINGS, FIELD)
		self.addCleanup(self._restore, before)

	def _restore(self, before):
		frappe.set_user("Administrator")
		frappe.local.request = None
		self.allow(before)
		frappe.delete_doc("User", self.user, force=True, ignore_permissions=True)
		frappe.db.commit()

	def allow(self, on):
		frappe.db.set_single_value(SETTINGS, FIELD, 1 if on else 0)
		frappe.clear_document_cache(SETTINGS, SETTINGS)

	def call(self, method, path, **form):
		frappe.set_user(self.user)
		try:
			frappe.local.request = frappe._dict(method=method, path=path, args={})
			frappe.local.form_dict = frappe._dict(form)
			guard.validate_inbound_request()
		finally:
			frappe.set_user("Administrator")

	def source(self):
		return frappe.get_doc({"doctype": "FHIR Inbound Source", "source_name": f"Reads {self.user}", "user": self.user})

	def test_off_by_default_an_inbound_user_only_posts(self):
		self.assertEqual(frappe.get_meta(SETTINGS).get_field(FIELD).default or "0", "0")
		self.allow(False)
		for path in ("/fhir/Patient", "/fhir/Patient/abc", "/fhir/metadata"):
			self.assertRaises(frappe.PermissionError, self.call, "GET", path)
		self.assertRaises(frappe.ValidationError, self.source().validate)

	def test_on_it_reads_fhir_and_still_nothing_else(self):
		self.allow(True)
		for method, path in (("GET", "/fhir/Patient"), ("GET", "/fhir/Patient/abc-1.2"), ("HEAD", "/fhir/metadata"),
				("GET", "/fhir/Location/Some%20PHC"), ("POST", "/fhir/Communication")):
			self.call(method, path)
		for method, path, form in (("GET", "/api/method/frappe.ping", {}), ("GET", "/api/resource/Patient", {}),
				("DELETE", "/fhir/Patient/abc", {}), ("POST", "/fhir/Patient/abc", {}), ("GET", "/fhir/Patient", {"cmd": "ping"}),
				("GET", "/fhir/Patient/a/b", {})):
			self.assertRaises(frappe.PermissionError, self.call, method, path, **form)

	def test_on_a_source_user_may_also_hold_the_read_role_and_no_other(self):
		self.allow(True)
		self.source().validate()
		frappe.get_doc("User", self.user).add_roles("System Manager")
		self.assertRaises(frappe.ValidationError, self.source().validate)
