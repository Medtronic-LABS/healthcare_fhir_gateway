"""The FHIR Integration grants must be added without displacing a doctype's standard permissions: any
Custom DocPerm row makes Frappe ignore the standard ones, which once locked Physicians out of Patient
Encounter. Each test runs inside a transaction that is rolled back."""

import frappe
from frappe.permissions import reset_perms
from frappe.tests import IntegrationTestCase

from fhir_gateway import permissions

DOCTYPE = "Patient Encounter"


def _custom_roles(doctype=DOCTYPE):
	return frappe.get_all("Custom DocPerm", filters={"parent": doctype}, pluck="role")


def _effective_roles(doctype=DOCTYPE):
	frappe.clear_cache(doctype=doctype)
	return {p.role for p in frappe.get_meta(doctype).permissions}


class TestIntegrationPermissions(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()
		frappe.clear_cache(doctype=DOCTYPE)

	def _standard_roles(self):
		return set(frappe.get_all("DocPerm", filters={"parent": DOCTYPE}, pluck="role"))

	def test_clean_doctype_keeps_standard_roles_and_gains_the_grant(self):
		reset_perms(DOCTYPE)
		permissions.ensure_integration_permissions()
		effective = _effective_roles()
		self.assertTrue(self._standard_roles() <= effective)
		self.assertIn(permissions.ROLE, effective)

	def test_repairs_a_doctype_that_only_has_the_bare_fixture_row(self):
		reset_perms(DOCTYPE)
		permissions._ensure_read_only_grant(DOCTYPE)  # what the old fixture left behind
		self.assertEqual(_effective_roles(), {permissions.ROLE})

		permissions.ensure_integration_permissions()

		effective = _effective_roles()
		self.assertTrue(self._standard_roles() <= effective)
		physician = [p for p in frappe.get_meta(DOCTYPE).permissions if p.role == "Physician"]
		self.assertTrue(physician and physician[0].create)

	def test_the_grant_is_read_only(self):
		permissions.ensure_integration_permissions()
		row = frappe.get_all(
			"Custom DocPerm",
			filters={"parent": DOCTYPE, "role": permissions.ROLE},
			fields=["read", "write", "create", "delete", "submit"],
		)[0]
		self.assertEqual((row.read, row.write, row.create, row.delete, row.submit), (1, 0, 0, 0, 0))

	def test_is_idempotent(self):
		permissions.ensure_integration_permissions()
		first = sorted(_custom_roles())
		permissions.ensure_integration_permissions()
		self.assertEqual(sorted(_custom_roles()), first)

	def test_a_deliberate_customisation_is_left_alone(self):
		reset_perms(DOCTYPE)
		frappe.permissions.copy_perms(DOCTYPE)
		keep = frappe.get_all(
			"Custom DocPerm", filters={"parent": DOCTYPE, "role": "Physician"}, pluck="name"
		)
		for name in frappe.get_all("Custom DocPerm", filters={"parent": DOCTYPE}, pluck="name"):
			if name not in keep:
				frappe.delete_doc("Custom DocPerm", name, force=True, ignore_permissions=True)
		before = sorted(_custom_roles())

		permissions.ensure_integration_permissions()

		self.assertEqual(sorted(_custom_roles()), sorted([*before, permissions.ROLE]))
