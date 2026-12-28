"""`Company` -> FHIR `Location`: the health facilities. A facility's id is the company name, which is what an
Appointment already points at (`Location/<company>`). Read-only.

Where the site types its companies (a `facility_type` field, added by an app), only typed ones are facilities;
otherwise every company is."""

import frappe

from fhir_gateway.mappers._shared import as_str_datetime, search_docs

DOCTYPE = "Company"
RESOURCE_TYPE = "Location"

SEARCH_PARAMS = {
	"name": "string",
}

_TYPE_FIELD = "facility_type"


def _typed():
	return frappe.get_meta(DOCTYPE).has_field(_TYPE_FIELD)


def to_fhir(doc):
	resource = {"resourceType": RESOURCE_TYPE, "id": doc.name, "status": "active", "name": doc.company_name}
	if _typed() and doc.get(_TYPE_FIELD):
		resource["type"] = [{"text": doc.get(_TYPE_FIELD)}]
	telecom = [{"system": system, "value": value}
		for system, value in (("phone", doc.phone_no), ("email", doc.email)) if value]
	if telecom:
		resource["telecom"] = telecom
	if doc.country:
		resource["address"] = {"country": doc.country}
	if doc.modified:
		resource["meta"] = {"lastUpdated": as_str_datetime(doc.modified)}
	return resource


def build_filters(args):
	filters = {}
	if _typed():
		filters[_TYPE_FIELD] = ("is", "set")
	if args.get("name"):
		text = args["name"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
		filters["company_name"] = ("like", f"%{text}%")
	return filters


def get(name):
	if not frappe.db.exists(DOCTYPE, {**build_filters({}), "name": name}):
		return None
	return frappe.get_doc(DOCTYPE, name)


def search(filters, limit, offset):
	return search_docs(DOCTYPE, to_fhir, filters, limit, offset)
