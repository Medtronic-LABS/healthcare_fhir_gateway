"""Who a patient is, as an outbound payload says it.

The mappers refer to a patient as `Patient/{Frappe name}` -- right for the read API, where that name
is the Patient resource's own id, but not for a destination that keys patients by UPID (the CCE
channel's samples all read `Patient/{UPID}` with a UPID identifier). A UPID is issued outside this
system, so it is read from Healthcare's `Patient.uid` ("Identification Number (UID)", unique) and
never generated here.

A patient with no `uid` is sent as a logical reference -- `identifier` only, in this gateway's own
patient-identifier system, no `reference` string. That is valid FHIR, and cannot be mistaken for a
UPID: a Frappe name may contain spaces, which a `Patient/{id}` reference must not."""

import frappe

from fhir_gateway.mappers._shared import PATIENT_IDENTIFIER_SYSTEM

UPID_FIELD = "uid"
_UPID_TYPE = {"coding": [{"code": "UPID", "display": "UPID"}]}


def has_upid(patient_name):
	"""Whether the patient has a UPID. Without one the emitter has no `subject.reference` to take a
	UPID from, so the patient's events are held back rather than sent (see sync/held.py)."""
	return bool((frappe.db.get_value("Patient", patient_name, UPID_FIELD) or "").strip())


def subject_for(patient_name):
	"""The `subject` Reference for a patient, without a display name."""
	upid = (frappe.db.get_value("Patient", patient_name, UPID_FIELD) or "").strip()
	if upid:
		return {
			"reference": f"Patient/{upid}",
			"type": "Patient",
			"identifier": {"type": _UPID_TYPE, "value": upid},
		}
	return {"type": "Patient", "identifier": {"system": PATIENT_IDENTIFIER_SYSTEM, "value": patient_name}}


def apply(payload, subject):
	"""Replace the payload's `subject`, keeping the display name the mapper already set."""
	display = (payload.get("subject") or {}).get("display")
	payload["subject"] = {**subject, **({"display": display} if display else {})}
	return payload
