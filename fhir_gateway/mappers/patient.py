"""`healthcare` `Patient` -> FHIR `Patient`. Read-only (egress) for this MVP."""

from functools import partial

import frappe

from fhir_gateway.mappers._shared import (
	PATIENT_IDENTIFIER_SYSTEM,
	as_str_datetime,
	fhir_instant_to_site_time,
	get_doc,
	search_docs,
	strip_fhir_date_prefix,
)

DOCTYPE = "Patient"
RESOURCE_TYPE = "Patient"

# name -> FHIR search param type (declared in the CapabilityStatement; see capability.py)
SEARCH_PARAMS = {
	"identifier": "token",
	"_lastUpdated": "date",
}

UPID_FIELD = "uid"
_UPID_TYPE = {"coding": [{"code": "UPID", "display": "UPID"}]}

_GENDER_MAP = {
	"Male": "male",
	"Female": "female",
	"Other": "other",
	"Transgender": "other",
	"Genderqueer": "other",
	"Non-Conforming": "other",
	"Prefer not to say": "unknown",
}


def _gender_fhir(gender):
	return _GENDER_MAP.get(gender, "unknown")


def to_fhir(doc):
	name_text = doc.patient_name or " ".join(filter(None, [doc.first_name, doc.middle_name, doc.last_name]))
	resource = {
		"resourceType": RESOURCE_TYPE,
		"id": doc.name,
		"active": doc.status == "Active",
		"identifier": _identifiers(doc),
		"name": [
			{
				"text": name_text,
				"family": doc.last_name or None,
				"given": [p for p in (doc.first_name, doc.middle_name) if p],
			}
		],
		"gender": _gender_fhir(doc.sex),
	}
	if doc.dob:
		resource["birthDate"] = str(doc.dob)
	telecom = []
	if doc.phone or doc.mobile:
		telecom.append({"system": "phone", "value": doc.phone or doc.mobile})
	if doc.email:
		telecom.append({"system": "email", "value": doc.email})
	if telecom:
		resource["telecom"] = telecom
	if doc.modified:
		resource["meta"] = {"lastUpdated": as_str_datetime(doc.modified)}
	return resource


def _identifiers(doc):
	identifiers = [{"system": PATIENT_IDENTIFIER_SYSTEM, "value": doc.name}]
	upid = (doc.get(UPID_FIELD) or "").strip()
	if upid:
		identifiers.append({"type": _UPID_TYPE, "value": upid})
	return identifiers


def to_fhir_egress(doc):
	"""The Patient as a destination keys patients: `id` is the UPID, so `Patient/{UPID}` in the same
	Bundle's `subject` references resolve. None when the patient has no UPID (the event is held)."""
	upid = (doc.get(UPID_FIELD) or "").strip()
	if not upid:
		return None
	# the UPID is the only identifier that leaves: the Frappe name is internal (and is the patient's name)
	return {**to_fhir(doc), "id": upid, "identifier": [_identifiers(doc)[-1]]}


def _name_for(identifier):
	"""A Patient name for an identifier: the Frappe name or the UPID, as a bare value or `system|value`."""
	value = identifier.rsplit("|", 1)[-1].strip()
	if not value:
		return None
	by_name = value if frappe.db.exists(DOCTYPE, value) else None
	by_upid = frappe.db.get_value(DOCTYPE, {UPID_FIELD: value}, "name")
	if by_name and by_upid and by_name != by_upid:
		return None  # the value names one patient and is another's UPID: answer neither
	return by_name or by_upid


def get(resource_id):
	"""`Patient/{id}` where id is the Frappe name or the UPID."""
	name = _name_for(resource_id)
	return get_doc(DOCTYPE, name) if name else None


def build_filters(args):
	"""Translate the subset of query params this resource supports into Frappe `get_list` filters.
	Unknown params are ignored rather than erroring -- matches typical lenient FHIR server search
	behaviour for an unsupported param, rather than failing the whole request."""
	filters = {}
	if args.get("identifier"):
		filters["name"] = _name_for(args["identifier"]) or ""
	if args.get("_lastUpdated"):
		filters["modified"] = (">=", fhir_instant_to_site_time(args["_lastUpdated"]))
	return filters


search = partial(search_docs, DOCTYPE, to_fhir)
