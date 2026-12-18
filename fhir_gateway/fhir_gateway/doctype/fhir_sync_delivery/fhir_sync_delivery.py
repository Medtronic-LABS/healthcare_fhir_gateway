# Copyright (c) 2026, Medtronic Labs and contributors
# For license information, please see license.txt

"""One (event, destination) delivery. The dispatcher writes outcomes with db.set_value, so this
controller only runs for an administrator's own edits -- the manual replay."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class FHIRSyncDelivery(Document):
	def validate(self):
		before = self.get_doc_before_save()
		if before and before.status == "Held" and self.status == "Pending":
			self._release_by_hand()
		if before and before.status != "Pending" and self.status == "Pending":
			# Manual replay: due now, with the destination's full retry budget again -- otherwise a
			# row that already exhausted its retries would get exactly one more try.
			self.attempt_count = 0
			self.next_attempt_at = now_datetime()

	def _release_by_hand(self):
		"""Held exists because the payload names the patient without a UPID, which the receiver cannot
		use. Releasing it by hand before the UPID is set would send exactly that payload, so that is
		refused; once it is set the event's subject is rewritten here, as `sync/held.py` does."""
		import json

		from fhir_gateway.sync import EVENT, patient_identity

		patient = self.held_for_patient
		if not patient or not frappe.db.exists("Patient", patient):
			return
		if not patient_identity.has_upid(patient):
			frappe.throw(
				_("Set the UPID of patient {0} first; it releases this delivery by itself.").format(patient)
			)
		payload = json.loads(frappe.db.get_value(EVENT, self.sync_event, "fhir_payload") or "{}")
		payload = patient_identity.apply(payload, patient_identity.subject_for(patient))
		frappe.db.set_value(EVENT, self.sync_event, "fhir_payload", frappe.as_json(payload, indent=None))
		self.held_for_patient = None
