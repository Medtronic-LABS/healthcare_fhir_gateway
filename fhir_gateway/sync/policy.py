"""Hook-driven policy for the outbound sync, so an app can steer it without the gateway knowing why.

`fhir_sync_should_skip`: callables `fn(doc) -> bool | str`; any truthy answer stops the record's events
at creation (`triggers`) and again at dispatch (`dispatcher`), where a delivery that was already queued
is Cancelled. The answer may be a string, used as the reason. The gateway knows nothing about the
purpose -- consent, a programme, test data."""

import frappe


def skip_reason(doc):
	"""The reason an app wants this record's events withheld, or None."""
	for path in frappe.get_hooks("fhir_sync_should_skip") or []:
		answer = frappe.get_attr(path)(doc)
		if answer:
			return answer if isinstance(answer, str) else f"withheld by {path}"
	return None


def excluded_patients():
	"""Patient names an app wants kept out of the read API (`fhir_read_excluded_patients`: callables
	returning an iterable of Patient names). The sync skip policy withholds what is sent; this keeps the
	same patients from being read or listed back. Names, not a filter: a decline is rare, and a
	`not in` list works for every doctype that has a patient link."""
	names = set()
	for path in frappe.get_hooks("fhir_read_excluded_patients") or []:
		names.update(frappe.get_attr(path)() or [])
	return names


def scope_filters(doctype, filters):
	"""`filters` (a dict) narrowed to leave out the excluded patients, or None when nothing is left."""
	excluded = excluded_patients()
	if not excluded or (doctype != "Patient" and not frappe.get_meta(doctype).has_field("patient")):
		return filters
	key = "name" if doctype == "Patient" else "patient"
	current = filters.get(key)
	if current is None:
		return {**filters, key: ("not in", sorted(excluded))}
	if isinstance(current, str):
		return None if current in excluded else filters
	if isinstance(current, (list, tuple)) and current and current[0] == "in":
		remaining = [n for n in current[1] if n not in excluded]
		return {**filters, key: ("in", remaining)} if remaining else None
	# any other operator (not in, !=, like ...): keep the caller's filter and add ours next to it
	rows = [[k, *v] if isinstance(v, (list, tuple)) else [k, "=", v] for k, v in filters.items()]
	return [*rows, [key, "not in", sorted(excluded)]]


def is_excluded(doc):
	"""Whether a single read of `doc` must be refused as if it did not exist."""
	excluded = excluded_patients()
	if not excluded:
		return False
	return (doc.name if doc.doctype == "Patient" else doc.get("patient")) in excluded


def has_skip_hooks():
	return bool(frappe.get_hooks("fhir_sync_should_skip"))


def source_document(source_doctype, source_name):
	"""The clinical document an event came from -- the parent for a child row (a diagnosis is the source
	of a Condition) -- or None when it no longer exists."""
	if frappe.get_meta(source_doctype).istable:
		parent = frappe.db.get_value(source_doctype, source_name, ["parenttype", "parent"])
		if not parent or not parent[1]:
			return None
		source_doctype, source_name = parent
	if not frappe.db.exists(source_doctype, source_name):
		return None
	return frappe.get_doc(source_doctype, source_name)
