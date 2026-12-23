"""`healthcare` `Patient Encounter` -> FHIR `Encounter`. Read-only (egress) for this MVP."""

from functools import partial

from fhir_gateway.mappers import chief_complaint
from fhir_gateway.mappers._shared import (
	as_str_datetime,
	codification_to_coding,
	combine_date_time,
	fhir_instant_to_site_time,
	get_doc,
	search_docs,
	strip_fhir_date_prefix,
)
from fhir_gateway.sync import patient_identity

DOCTYPE = "Patient Encounter"
RESOURCE_TYPE = "Encounter"

SEARCH_PARAMS = {
	"patient": "reference",
	"subject": "reference",
	"_lastUpdated": "date",
}

# Patient Encounter.status (plain Select: Open/Ordered/Completed/Cancelled) isn't drawn from a
# Code Value/FHIR ValueSet the way Medication Request/Service Request's status fields are -- this
# app's own translation into FHIR's Encounter.status vocabulary.
_STATUS_MAP = {
	"Open": "in-progress",
	"Ordered": "in-progress",
	"Completed": "finished",
	"Cancelled": "cancelled",
}


def to_fhir(doc, upids=None):
	resource = {
		"resourceType": RESOURCE_TYPE,
		"id": doc.name,
		"status": _STATUS_MAP.get(doc.status, "unknown"),
		"class": {
			"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
			"code": "AMB",
			"display": "ambulatory",
		},
		"subject": patient_identity.read_reference(doc.patient, upids),
	}
	if doc.patient_name:
		resource["subject"]["display"] = doc.patient_name
	if doc.appointment_type:
		resource["type"] = [{"text": doc.appointment_type}]
	if doc.practitioner:
		participant = {"individual": {"reference": f"Practitioner/{doc.practitioner}"}}
		if doc.practitioner_name:
			participant["individual"]["display"] = doc.practitioner_name
			participant["type"] = [{"text": doc.practitioner_name}]
		resource["participant"] = [participant]
	if doc.appointment:
		resource["appointment"] = [{"reference": f"Appointment/{doc.appointment}"}]
	start = combine_date_time(doc.encounter_date, doc.encounter_time)
	if start:
		resource["period"] = {"start": start}
	reason_code = []
	coding = codification_to_coding(doc.codification_table)
	if coding:
		reason_code.append({"coding": coding})
	complaints = chief_complaint.complaint_text(doc)
	if complaints:
		reason_code.append({"text": complaints})
	if reason_code:
		resource["reasonCode"] = reason_code
	if doc.modified:
		resource["meta"] = {"lastUpdated": as_str_datetime(doc.modified)}
	return resource


def build_filters(args):
	filters = {}
	filters.update(patient_identity.patient_filters(args))
	if args.get("_lastUpdated"):
		filters["modified"] = (">=", fhir_instant_to_site_time(args["_lastUpdated"]))
	return filters


get = partial(get_doc, DOCTYPE)
search = partial(search_docs, DOCTYPE, to_fhir)
