"""Helpers shared by the resource mappers."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone, get_time, getdate

UCUM_SYSTEM = "http://unitsofmeasure.org"
PATIENT_IDENTIFIER_SYSTEM = "urn:fhir-gateway:patient"
SNOMED_SYSTEM = "http://snomed.info/sct"
LOINC_SYSTEM = "http://loinc.org"
OBSERVATION_CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/observation-category"


def strip_reference_prefix(value, resource_type):
	prefix = f"{resource_type}/"
	return value[len(prefix) :] if value.startswith(prefix) else value


def strip_fhir_date_prefix(value):
	for prefix in ("gt", "ge", "lt", "le", "eq"):
		if value.startswith(prefix):
			return value[len(prefix) :]
	return value


def fhir_instant_to_site_time(value):
	"""A `_lastUpdated` search value as text comparable with Frappe's naive `modified` column.
	Resources now carry `meta.lastUpdated` as a UTC instant, so a client that feeds it back as
	`_lastUpdated=ge2026-01-01T07:00:00Z` must be compared in the site's timezone, not as if the
	`07:00` were local. A bare date has no time to convert and is left alone."""
	text = strip_fhir_date_prefix(value)
	if "T" not in text and " " not in text:
		return text
	parsed = get_datetime(text)
	if parsed.tzinfo is not None:
		parsed = parsed.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)
	return parsed.strftime("%Y-%m-%d %H:%M:%S")


def code_value_string(code_value_name):
	"""Resolve a `Code Value` Link field's value to the actual FHIR vocabulary string.

	The Link's stored value is the Code Value doc's *name*, a composite key like
	"active-Medication Request Status" -- not the FHIR string itself. The real value (e.g.
	"active") lives in that doc's own `code_value` field. Confirmed empirically: `Medication
	Request.status` already holds real Code Value names seeded from FHIR's own ValueSets (see the
	FHIR deep dive earlier in this project), so this is a straight lookup, not a translation."""
	if not code_value_name:
		return None
	return frappe.db.get_value("Code Value", code_value_name, "code_value")


def fhir_enum_code(value):
	"""Normalize a resolved Code Value string into FHIR's exact code casing.

	Verified against the live data: `healthcare`'s "Medication Request Status" and "Request Status"
	Code Value entries are already correctly lowercase-hyphenated ("active", "entered-in-error"),
	but its "Intent" and
	"Priority" Code Systems -- despite being correctly flagged `is_fhir_defined` with the right
	canonical `uri` -- store Title-Case display labels as `code_value` ("Original Order", "Routine"),
	not the actual FHIR enum code ("original-order", "routine"). Lowercasing + dashing spaces is a
	safe, lossless fix here because this label *is* the FHIR code's display form, and is a no-op on
	already-correct values like "active"."""
	if not value:
		return None
	return value.lower().replace(" ", "-")


def get_doc(doctype, name):
	"""Shared `read` implementation every mapper's `get()` delegates to."""
	if not frappe.db.exists(doctype, name):
		return None
	return frappe.get_doc(doctype, name)


def search_docs(doctype, to_fhir, filters, limit, offset):
	"""Shared `search-type` implementation every mapper's `search()` delegates to: count + one
	page of names + map each to FHIR. Pushes LIMIT/OFFSET to SQL rather than fetching everything
	and slicing in Python."""
	total = frappe.db.count(doctype, filters=filters)
	names = frappe.get_all(
		doctype,
		filters=filters,
		pluck="name",
		order_by="modified desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return render_page(to_fhir, [frappe.get_doc(doctype, n) for n in names]), total


def render_page(to_fhir, docs):
	"""`docs` as FHIR resources. A doc with a `patient` link gets that patient's UPID from one query for
	the whole page (see sync/patient_identity.py), not one per resource."""
	from fhir_gateway.sync import patient_identity  # imported here: patient_identity imports this module

	patients = {d.get("patient") for d in docs}
	if not patients - {None}:
		return [to_fhir(d) for d in docs]
	upids = patient_identity.upids_for(patients)
	return [to_fhir(d, upids=upids) for d in docs]


def codification_to_coding(codification_table):
	"""`healthcare`'s `Codification Table` child rows already carry system/code/display --
	structurally identical to FHIR's `CodeableConcept.coding[]`. See the FHIR deep-dive earlier in
	this project: this is the data-model alignment that makes these mappers mostly field copies."""
	coding = []
	for row in codification_table or []:
		system = row.system or (f"urn:oid:{row.oid}" if row.oid else None)
		if not row.code and not row.display:
			continue
		entry = {}
		if system:
			entry["system"] = system
		if row.code:
			entry["code"] = row.code
		if row.display:
			entry["display"] = row.display
		coding.append(entry)
	return coding


def as_float(value):
	if value in (None, ""):
		return None
	try:
		return float(value)
	except TypeError, ValueError:
		return None


def to_utc_instant(value):
	"""A datetime as a FHIR instant: UTC, with a `Z`. Frappe stores date-times naive, in the site's
	system timezone, so a naive value is read as that zone and converted; an aware one is converted
	as it is. Without the zone a receiver cannot tell 10:00 in Riyadh from 10:00 in UTC, which
	matters when it measures a follow-up window from the timestamp."""
	if value.tzinfo is None:
		value = value.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def as_str_datetime(value):
	"""Frappe datetime/date fields come back as datetime.datetime/date objects (or strings); FHIR
	wants an ISO-8601 string. A moment in time becomes a UTC instant (see `to_utc_instant`); a bare
	date stays a date, since it has no time to convert."""
	if not value:
		return None
	if isinstance(value, datetime):
		return to_utc_instant(value)
	if isinstance(value, date):
		return str(value)
	text = str(value)
	if " " in text or "T" in text:
		return to_utc_instant(get_datetime(text))
	return text


def combine_date_time(date_val, time_val):
	"""Frappe keeps a record's date and time in two fields (e.g. `encounter_date`/`encounter_time`);
	FHIR wants one dateTime. The time arrives as a timedelta or an unpadded string (`3:46:32` for
	03:46:32), so it is parsed and re-formatted rather than concatenated -- FHIR needs `HH:MM:SS`.
	The result is a UTC instant (`...Z`), converted from the site's timezone. Falls back to the
	bare date when no time was recorded."""
	if not date_val:
		return None
	if time_val:
		return to_utc_instant(datetime.combine(getdate(date_val), get_time(time_val)))
	return str(date_val)
