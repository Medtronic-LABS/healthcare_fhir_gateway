"""`Patient Appointment` -> FHIR `Appointment`. Read-only: how a patient app learns what was booked.

Bookings are made through `POST /fhir/Appointment` or at the facility. Where an app links a booking to the referral
it answers (an `outreach_referral` field), the resource carries it as `basedOn`."""

from datetime import datetime, timedelta
from functools import partial

import frappe
from frappe.utils import cint, get_time, getdate

from fhir_gateway.mappers._shared import (
	as_str_datetime,
	combine_date_time,
	fhir_instant_to_site_time,
	get_doc,
	search_docs,
	strip_fhir_date_prefix,
	to_utc_instant,
)
from fhir_gateway.sync import patient_identity

DOCTYPE = "Patient Appointment"
RESOURCE_TYPE = "Appointment"

SEARCH_PARAMS = {
	"patient": "reference",
	"based-on": "reference",
	"date": "date",
	"_lastUpdated": "date",
}

_STATUS_MAP = {
	"Open": "booked", "Scheduled": "booked", "Confirmed": "booked", "Checked In": "checked-in",
	"Checked Out": "fulfilled", "Closed": "fulfilled", "Cancelled": "cancelled", "No Show": "noshow",
}
_DATE_OPERATORS = {"ge": ">=", "le": "<=", "gt": ">", "lt": "<", "eq": "="}
_REFERRAL_FIELD = "outreach_referral"
_DEFAULT_MINUTES = 30


def to_fhir(doc, upids=None):
	resource = {"resourceType": RESOURCE_TYPE, "id": doc.name, "status": _STATUS_MAP.get(doc.status, "booked")}
	if doc.get(_REFERRAL_FIELD):
		resource["basedOn"] = [{"reference": f"ServiceRequest/{doc.get(_REFERRAL_FIELD)}"}]
	start = combine_date_time(doc.appointment_date, doc.appointment_time)
	if start:
		resource["start"] = start
		if doc.appointment_time is not None:
			minutes = cint(doc.duration) or _DEFAULT_MINUTES
			begins = datetime.combine(getdate(doc.appointment_date), get_time(doc.appointment_time))
			resource["end"] = to_utc_instant(begins + timedelta(minutes=minutes))
			resource["minutesDuration"] = minutes
	participants = [{**patient_identity.read_reference(doc.patient, upids), "type": "Patient"}]
	if doc.company:
		participants.append({"reference": f"Location/{doc.company}", "type": "Location", "display": doc.company})
	if doc.practitioner:
		participants.append({"reference": f"Practitioner/{doc.practitioner}", "type": "Practitioner",
			"display": doc.practitioner_name or doc.practitioner})
	resource["participant"] = [{"actor": actor, "status": "accepted"} for actor in participants]
	if doc.modified:
		resource["meta"] = {"lastUpdated": as_str_datetime(doc.modified)}
	return resource


def _on_date(value):
	"""`date=[ge|le|gt|lt|eq]YYYY-MM-DD` as a filter, or None when it is not a date."""
	day = strip_fhir_date_prefix(value)
	try:
		datetime.strptime(day, "%Y-%m-%d")
	except ValueError:
		return None
	return (_DATE_OPERATORS.get(value[: len(value) - len(day)], "="), day)


def build_filters(args):
	filters = {}
	if args.get("date"):
		on = _on_date(args["date"])
		if not on:
			return None
		filters["appointment_date"] = on
	if args.get("based-on"):
		if not frappe.get_meta(DOCTYPE).has_field(_REFERRAL_FIELD):
			return None
		filters[_REFERRAL_FIELD] = args["based-on"].strip().removeprefix("ServiceRequest/") or None
		if not filters[_REFERRAL_FIELD]:
			return None
	if args.get("_lastUpdated"):
		filters["modified"] = (">=", fhir_instant_to_site_time(args["_lastUpdated"]))
	return patient_identity.with_patient(filters, args)


get = partial(get_doc, DOCTYPE)
search = partial(search_docs, DOCTYPE, to_fhir)
