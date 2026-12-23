"""Who a patient is, as a payload says it -- outbound events and the read API alike.

A patient is identified outside this gateway by its UPID, read from Healthcare's `Patient.uid`
("Identification Number (UID)", unique) and never generated here. The Frappe document name is internal
(and is the patient's name), so it does not leave as an id or a reference.

Outbound, a patient with no `uid` is sent as a logical reference -- `identifier` only, in this gateway's
own patient-identifier system, no `reference` string. That is valid FHIR, and cannot be mistaken for a
UPID: a Frappe name may contain spaces, which a `Patient/{id}` reference must not.

On reads, a patient with no `uid` falls back to its Frappe name as the id / `Patient/{name}` reference,
so a resource is never served with an empty id. Input accepts either: a UPID, or (backwards
compatibility) the Frappe name."""

import frappe

from fhir_gateway.mappers._shared import PATIENT_IDENTIFIER_SYSTEM, strip_reference_prefix

UPID_FIELD = "uid"
UPID_TYPE = {"coding": [{"code": "UPID", "display": "UPID"}]}


def has_upid(patient_name):
	"""Whether the patient has a UPID. Without one the emitter has no `subject.reference` to take a
	UPID from, so the patient's events are held back rather than sent (see sync/held.py)."""
	return bool((frappe.db.get_value("Patient", patient_name, UPID_FIELD) or "").strip())


def _upid_reference(upid):
	return {
		"reference": f"Patient/{upid}",
		"type": "Patient",
		"identifier": {"type": UPID_TYPE, "value": upid},
	}


def subject_for(patient_name):
	"""The `subject` Reference for a patient, without a display name."""
	upid = (frappe.db.get_value("Patient", patient_name, UPID_FIELD) or "").strip()
	if upid:
		return _upid_reference(upid)
	return {"type": "Patient", "identifier": {"system": PATIENT_IDENTIFIER_SYSTEM, "value": patient_name}}


def apply(payload, subject):
	"""Replace the payload's `subject`, keeping the display name the mapper already set."""
	display = (payload.get("subject") or {}).get("display")
	payload["subject"] = {**subject, **({"display": display} if display else {})}
	return payload


def upids_for(patient_names):
	"""{Frappe name: UPID} for the patients that have one, in a single query -- resolve a whole result
	page at once rather than a patient at a time."""
	names = sorted({n for n in patient_names if n})
	if not names:
		return {}
	rows = frappe.get_all("Patient", filters={"name": ("in", names)}, fields=["name", UPID_FIELD])
	return {r.name: r[UPID_FIELD].strip() for r in rows if (r[UPID_FIELD] or "").strip()}


def read_id(patient_name, upids=None):
	"""The id a read serves for a patient: its UPID, else (no UPID yet) its Frappe name. `upids` is the
	map from `upids_for` when the caller has a page of patients; without it, one lookup."""
	if upids is None:
		upids = upids_for([patient_name])
	return upids.get(patient_name) or patient_name


def read_reference(patient_name, upids=None):
	"""The Patient Reference a read serves: `Patient/{UPID}` plus the UPID identifier, or a plain
	`Patient/{name}` for a patient with no UPID."""
	upid = (upids if upids is not None else upids_for([patient_name])).get(patient_name)
	return _upid_reference(upid) if upid else {"reference": f"Patient/{patient_name}"}


def resolve_name(value):
	"""A Patient's Frappe name for an input value: a UPID or the Frappe name, bare, `Patient/{id}` or
	`system|value`. None when nothing matches, or when the value is one patient's name and another's
	UPID (ambiguous: answer neither)."""
	value = strip_reference_prefix(value.rsplit("|", 1)[-1].strip(), "Patient")
	if not value:
		return None
	# the stored spelling, not the caller's: the database matches names case- and accent-insensitively,
	# and the read-exclusion policy compares exact names
	by_name = frappe.db.get_value("Patient", value, "name")
	by_upid = frappe.db.get_value("Patient", {UPID_FIELD: value}, "name")
	if by_name and by_upid and by_name != by_upid:
		return None
	return by_name or by_upid


def with_patient(filters, args):
	"""`filters` plus the `patient` (or `subject`) search param as a `patient` doctype filter. None
	when the value names no patient (unknown or ambiguous): the search matches nothing, which a filter
	cannot say -- an empty value would match every row that has no patient."""
	value = args.get("patient") or args.get("subject")
	if not value:
		return filters
	name = resolve_name(value)
	return {**filters, "patient": name} if name else None
