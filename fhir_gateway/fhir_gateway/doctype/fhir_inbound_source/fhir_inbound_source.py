# Copyright (c) 2026, Medtronic Labs and contributors
# For license information, please see license.txt

"""One sender of inbound events (the journey tracker). Its API user may hold no role but FHIR Inbound:
that role has no DocPerms at all, which is what confines a leaked key to the one endpoint it is for. The one
exception is opt-in (FHIR Sync Settings, `inbound_users_may_read`): then it may also hold FHIR Integration."""

import re

import frappe
from frappe import _
from frappe.model.document import Document

from fhir_gateway.inbound import INBOUND_ROLE, READ_ROLE, inbound_users_may_read

_IMPLICIT_ROLES = {"All", "Guest", INBOUND_ROLE}


_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class FHIRInboundSource(Document):
	def validate(self):
		self.event_id_header = (self.event_id_header or "").strip()
		if self.event_id_header and not _HEADER_NAME.match(self.event_id_header):
			frappe.throw(_("The other event id header must be a header name: letters, digits and hyphens."))
		for field in ("user", "user_next"):
			user = self.get(field)
			if user:
				self._check_user(user)
		if self.user and self.user == self.user_next:
			frappe.throw(_("The next API user must differ from the API user."))
		for user in filter(None, (self.user, self.user_next)):
			other = frappe.db.get_value(
				"FHIR Inbound Source", {"name": ["!=", self.name], "user": user}
			) or frappe.db.get_value("FHIR Inbound Source", {"name": ["!=", self.name], "user_next": user})
			if other:
				frappe.throw(_("User {0} already belongs to source {1}.").format(user, other))

	def _check_user(self, user):
		allowed = _IMPLICIT_ROLES | ({READ_ROLE} if inbound_users_may_read() else set())
		extra = set(frappe.get_roles(user)) - allowed
		if INBOUND_ROLE not in frappe.get_roles(user):
			frappe.throw(_("User {0} needs the {1} role.").format(user, INBOUND_ROLE))
		if extra:
			frappe.throw(
				_("User {0} may only have the {1} role, but also has: {2}").format(
					user, INBOUND_ROLE, ", ".join(sorted(extra))
				)
			)
