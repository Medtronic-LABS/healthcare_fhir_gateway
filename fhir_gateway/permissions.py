"""Grants the `FHIR Integration` role read access to the doctypes the gateway exposes.

This must not be shipped as a `Custom DocPerm` fixture. As soon as a doctype has any Custom DocPerm
row, Frappe ignores that doctype's standard permissions (`Meta.get_permissions`), so a fixture row
for our role silently removes create/write/submit from Physician, Nursing User and every other
role on Patient, Patient Encounter and the rest. Frappe's own `add_permission` avoids that by
copying the standard rows first (`setup_custom_perms`); this module does the same, idempotently,
and also repairs sites where the fixture already did the damage.
"""

import frappe
from frappe.permissions import copy_perms

ROLE = "FHIR Integration"

# Exactly the doctypes the read API exposes; nothing else is reachable through this role.
READ_ONLY_DOCTYPES = (
	"Patient",
	"Patient Encounter",
	"Observation",
	"Vital Signs",
	"Healthcare Practitioner",
	"Medication Request",
	"Diagnostic Report",
	"Company",  # served as Location
	"Patient Appointment",
)


def ensure_integration_permissions():
	"""Idempotent; run after install and after every migrate."""
	_ensure_role()
	for doctype in READ_ONLY_DOCTYPES:
		if not frappe.db.exists("DocType", doctype):
			continue
		_keep_standard_permissions(doctype)
		_ensure_read_only_grant(doctype)
		frappe.clear_cache(doctype=doctype)


def _ensure_role():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 0}).insert(
			ignore_permissions=True
		)


def _keep_standard_permissions(doctype):
	"""Copy the standard rows into Custom DocPerm unless a standard role already survives there.

	If none of the doctype's standard roles has a Custom DocPerm row, the standard permissions are
	not in effect (either no customisation exists yet, or a bare fixture row displaced them). If at
	least one is present, an administrator has customised the doctype on purpose and it is left alone.
	"""
	standard_roles = set(frappe.get_all("DocPerm", filters={"parent": doctype}, pluck="role"))
	custom_roles = set(frappe.get_all("Custom DocPerm", filters={"parent": doctype}, pluck="role"))
	if standard_roles and not (standard_roles & custom_roles):
		copy_perms(doctype)


def _ensure_read_only_grant(doctype):
	if frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": ROLE, "permlevel": 0, "if_owner": 0}):
		return
	frappe.get_doc(
		{
			"doctype": "Custom DocPerm",
			"parent": doctype,
			"parenttype": "DocType",
			"parentfield": "permissions",
			"role": ROLE,
			"permlevel": 0,
			"read": 1,
			"report": 1,
		}
	).insert(ignore_permissions=True)
