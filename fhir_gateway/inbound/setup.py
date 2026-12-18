"""Creates what the inbound side needs on a site: its roles and the service user that runs its jobs.
Idempotent; run after install and after every migrate."""

import frappe

from fhir_gateway.inbound import INBOUND_ROLE, PROCESSOR_ROLE, PROCESSOR_USER


def ensure_inbound_setup():
	for role in (INBOUND_ROLE, PROCESSOR_ROLE):
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert(
				ignore_permissions=True
			)
	if not frappe.db.exists("User", PROCESSOR_USER):
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": PROCESSOR_USER,
				"first_name": "FHIR Inbound Processor",
				"user_type": "System User",
				"send_welcome_email": 0,
				"enabled": 1,
				"new_password": frappe.generate_hash(length=32),
				"roles": [{"role": PROCESSOR_ROLE}],
			}
		)
		user.flags.no_welcome_mail = True
		user.insert(ignore_permissions=True)
