"""`healthcare` `Observation` -> FHIR `Observation`. Read-only (egress).

FHIR's `Observation` resource type is federated here across TWO source doctypes: `Observation`
itself (lab/general results) and `Vital Signs` (see vital_signs.py) -- both are genuinely
Observations in FHIR's model, just stored in two different Frappe doctypes. `get`/`search` check
both sources rather than assuming one doctype per resource type, unlike every other mapper in this
app.
"""

import frappe

from fhir_gateway.mappers import vital_signs
from fhir_gateway.mappers._shared import (
	UCUM_SYSTEM,
	as_float,
	as_str_datetime,
	codification_to_coding,
	fhir_instant_to_site_time,
	render_page,
	strip_fhir_date_prefix,
)
from fhir_gateway.sync import patient_identity

DOCTYPE = "Observation"  # the primary source; vital_signs.DOCTYPE is the secondary one
RESOURCE_TYPE = "Observation"

# router.py checks permission against every doctype here, not just DOCTYPE -- a caller reading
# this resource type must be permitted on BOTH source doctypes, since either one can produce data
# under it.
ALL_DOCTYPES = [DOCTYPE, vital_signs.DOCTYPE]

SEARCH_PARAMS = {
	"patient": "reference",
	"subject": "reference",
	"_lastUpdated": "date",
}

# Observation.status here is already a plain Select whose values match FHIR's own
# Observation.status ValueSet almost verbatim (http://hl7.org/fhir/ValueSet/observation-status,
# also seeded as Code Value data in healthcare/setup.py) -- just needs lowercasing and the one
# "Entered in Error" -> "entered-in-error" spelling difference.
_STATUS_MAP = {
	"Registered": "registered",
	"Preliminary": "preliminary",
	"Final": "final",
	"Amended": "amended",
	"Corrected": "corrected",
	"Cancelled": "cancelled",
	"Entered in Error": "entered-in-error",
	"Unknown": "unknown",
	"Approved": "final",
	"Rejected": "cancelled",
}

_CATEGORY_MAP = {
	"Social History": "social-history",
	"Vital Signs": "vital-signs",
	"Imaging": "imaging",
	"Laboratory": "laboratory",
	"Procedure": "procedure",
	"Survey": "survey",
	"Exam": "exam",
	"Therapy": "therapy",
	"Activity": "activity",
}


def to_fhir(doc, upids=None):
	if doc.doctype == vital_signs.DOCTYPE:
		return vital_signs.to_fhir(doc, upids)
	return _from_observation_doc(doc, upids)


def _from_observation_doc(doc, upids=None):
	resource = {
		"resourceType": RESOURCE_TYPE,
		"id": doc.name,
		"status": _STATUS_MAP.get(doc.status, "unknown"),
		"subject": patient_identity.read_reference(doc.patient, upids),
	}
	coding = codification_to_coding(doc.codification_table)
	resource["code"] = {"coding": coding} if coding else {"text": doc.observation_template or doc.name}
	if doc.observation_category:
		resource["category"] = [
			{
				"coding": [
					{
						"system": "http://terminology.hl7.org/CodeSystem/observation-category",
						"code": _CATEGORY_MAP.get(doc.observation_category, "exam"),
					}
				]
			}
		]
	effective = as_str_datetime(doc.result_datetime) or as_str_datetime(doc.posting_date)
	if effective:
		resource["effectiveDateTime"] = effective
	_set_value(resource, doc)
	if doc.get("reference_doctype") == "Patient Encounter" and doc.get("reference_docname"):
		resource["encounter"] = {"reference": f"Encounter/{doc.reference_docname}"}
	if doc.healthcare_practitioner:
		resource["performer"] = [{"reference": f"Practitioner/{doc.healthcare_practitioner}"}]
	if doc.modified:
		resource["meta"] = {"lastUpdated": as_str_datetime(doc.modified)}
	return resource


def _set_value(resource, doc):
	data_type = doc.permitted_data_type
	if data_type == "Quantity" or data_type == "Numeric":
		value = as_float(doc.result_float)
		if value is not None:
			quantity = {"value": value, "unit": doc.permitted_unit or ""}
			if doc.permitted_unit:  # a unit the receiver can compute with, not only display
				quantity.update({"system": UCUM_SYSTEM, "code": doc.permitted_unit})
			resource["valueQuantity"] = quantity
			return
	if data_type == "Boolean":
		if doc.result_boolean:
			resource["valueBoolean"] = doc.result_boolean == "Yes" or doc.result_boolean is True
			return
	if doc.result_text:
		resource["valueString"] = doc.result_text
	elif doc.result_data:
		resource["valueString"] = doc.result_data


def build_filters(args):
	filters = {}
	filters.update(patient_identity.patient_filters(args))
	if args.get("_lastUpdated"):
		filters["modified"] = (">=", fhir_instant_to_site_time(args["_lastUpdated"]))
	return filters


def get(name):
	"""Checks `Observation` first, then `Vital Signs` -- a FHIR `id` can belong to either source."""
	if frappe.db.exists(DOCTYPE, name):
		return frappe.get_doc(DOCTYPE, name)
	if frappe.db.exists(vital_signs.DOCTYPE, name):
		return frappe.get_doc(vital_signs.DOCTYPE, name)
	return None


def search(filters, limit, offset):
	"""Merges matches from both source doctypes, sorted by `modified desc`, then paginates across
	the combined set. Fetches every matching name (with `modified`) from both tables rather than
	pushing LIMIT/OFFSET to SQL -- the simplest correct way to paginate a UNION of two tables; fine
	at this app's expected data volumes, called out here as a known trade-off rather than silently
	accepted."""
	rows = frappe.get_all(DOCTYPE, filters=filters, fields=["name", "modified"]) + [
		dict(r, _source=vital_signs.DOCTYPE)
		for r in frappe.get_all(vital_signs.DOCTYPE, filters=filters, fields=["name", "modified"])
	]
	for r in rows:
		r.setdefault("_source", DOCTYPE)
	rows.sort(key=lambda r: r["modified"], reverse=True)

	total = len(rows)
	page = rows[offset : offset + limit]
	resources = render_page(to_fhir, [frappe.get_doc(r["_source"], r["name"]) for r in page])
	return resources, total
