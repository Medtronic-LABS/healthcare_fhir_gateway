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
