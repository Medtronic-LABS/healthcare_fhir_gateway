"""`healthcare` `Patient` -> FHIR `Patient`. Read-only (egress) for this MVP.

`id` is the UPID (see sync/patient_identity.py), falling back to the Frappe name for a patient with none."""

from functools import partial

from fhir_gateway.mappers._shared import (
	PATIENT_IDENTIFIER_SYSTEM,
	as_str_datetime,
	fhir_instant_to_site_time,
	get_doc,
	search_docs,
	strip_fhir_date_prefix,
)
from fhir_gateway.sync import patient_identity

DOCTYPE = "Patient"
RESOURCE_TYPE = "Patient"

# name -> FHIR search param type (declared in the CapabilityStatement; see capability.py)
SEARCH_PARAMS = {
	"identifier": "token",
	"_lastUpdated": "date",
}

UPID_FIELD = patient_identity.UPID_FIELD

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
		"id": (doc.get(UPID_FIELD) or "").strip() or doc.name,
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
	"""The UPID is the identifier that leaves; the Frappe name is internal (and is the patient's name),
	so it is only an identifier for a patient with no UPID yet."""
	upid = (doc.get(UPID_FIELD) or "").strip()
	if upid:
		return [{"type": patient_identity.UPID_TYPE, "value": upid}]
	return [{"system": PATIENT_IDENTIFIER_SYSTEM, "value": doc.name}]


def to_fhir_egress(doc):
	"""The Patient as a destination keys patients: `id` is the UPID, so `Patient/{UPID}` in the same
	Bundle's `subject` references resolve. None when the patient has no UPID (the event is held)."""
	upid = (doc.get(UPID_FIELD) or "").strip()
	if not upid:
		return None
	return to_fhir(doc)


def get(resource_id):
	"""`Patient/{id}` where id is the Frappe name or the UPID."""
	name = patient_identity.resolve_name(resource_id)
	return get_doc(DOCTYPE, name) if name else None


def build_filters(args):
	"""Translate the subset of query params this resource supports into Frappe `get_list` filters.
	None means the search matches nothing. Unknown params are ignored rather than erroring -- matches typical lenient FHIR server search
	behaviour for an unsupported param, rather than failing the whole request."""
	filters = {}
	if args.get("identifier"):
		name = patient_identity.resolve_name(args["identifier"])
		if not name:
			return None  # matches nothing
		filters["name"] = name
	if args.get("_lastUpdated"):
		filters["modified"] = (">=", fhir_instant_to_site_time(args["_lastUpdated"]))
	return filters


search = partial(search_docs, DOCTYPE, to_fhir)
