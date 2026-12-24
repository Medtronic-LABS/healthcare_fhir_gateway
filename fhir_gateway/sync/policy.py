"""Hook-driven policy for the outbound sync, so an app can steer it without the gateway knowing why.

`fhir_sync_should_skip`: callables `fn(doc) -> bool | str`; any truthy answer stops the record's events
at creation (`triggers`) and again at dispatch (`dispatcher`), where a delivery that was already queued
is Cancelled. The answer may be a string, used as the reason. The gateway knows nothing about the
purpose -- consent, a programme, test data.

`fhir_sync_annotate`: callables `fn(doc, resource_type) -> {"tag" | "type" | "category" | "code": [Coding]} | None`;
the codings every app answers are put on that record's event (see `annotate`). The gateway knows nothing about the
vocabulary.

`fhir_read_excluded_patients`: callables returning Patient names to keep out of the read API.
`fhir_read_patient_scope`: callables returning a dict of Patient filters; only patients matching them
are readable (see `patient_scope`). Reads outside either are answered as not found."""

import frappe
from pypika import Field

from fhir_gateway.sync import annotate

# What `patient_scope` answers when a registered scope could not be evaluated: nothing is readable.
NOTHING = object()


def skip_reason(doc):
	"""The reason an app wants this record's events withheld, or None."""
	for path in frappe.get_hooks("fhir_sync_should_skip") or []:
		answer = frappe.get_attr(path)(doc)
		if answer:
			return answer if isinstance(answer, str) else f"withheld by {path}"
	return None


def annotations(doc, resource_type):
	"""Every app's codings for the event of `resource_type` built from `doc`, as `{kind: [Coding, ...]}` (see
	`annotate`); empty when no app answers. A hook that fails is logged and counts as no answer: a missing code must
	not lose the clinical event; only a lost transaction (deadlock, lock timeout) is re-raised, as everywhere on the
	sync path."""
	merged = {}
	for path in frappe.get_hooks("fhir_sync_annotate") or []:
		try:
			answer = frappe.get_attr(path)(doc, resource_type) or {}
			for kind in annotate.KINDS:
				codings = answer.get(kind)
				for coding in codings if isinstance(codings, list) else []:
					if isinstance(coding, dict) and coding.get("system") and coding.get("code"):
						merged.setdefault(kind, []).append(coding)
		except Exception as e:
			if frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e):
				raise
			frappe.log_error(
				title=f"FHIR annotate hook failed for {doc.doctype}",
				reference_doctype=doc.doctype,
				reference_name=doc.name,
			)
	return merged


def excluded_patients():
	"""Patient names an app wants kept out of the read API (`fhir_read_excluded_patients`: callables
	returning an iterable of Patient names). The sync skip policy withholds what is sent; this keeps the
	same patients from being read or listed back. Names, not a filter: a decline is rare, and a
	`not in` list works for every doctype that has a patient link."""
	names = set()
	for path in frappe.get_hooks("fhir_read_excluded_patients") or []:
		names.update(frappe.get_attr(path)() or [])
	return names


def patient_scope():
	"""The allow-scope the apps put on the read API: `fhir_read_patient_scope`, callables
	`fn() -> dict | None` returning Frappe filters on Patient (for example `{"some_field": "Yes"}`).
	Only patients matching every app's filters are readable; a record with no patient is not. The
	gateway knows nothing about why (consent, a programme).

	Only `None` means "no restriction from this app". Any other answer that is not a non-empty dict of
	filters -- `{}`, `""`, `0`, a list -- is a scope that is missing or broken, and failing open would
	serve every patient, so it counts as nothing readable (an app returns `NOTHING` to say so itself).

	A list of filter dicts, or None when no app restricts reads, or NOTHING."""
	scopes = []
	for path in frappe.get_hooks("fhir_read_patient_scope") or []:
		try:
			scope = frappe.get_attr(path)()
		# deliberately broad: whatever a hook raises (a bad field name, a database error, a bug), the
		# only safe answer is "nothing readable", never "everything readable"
		except Exception:
			_scope_failed(path, frappe.get_traceback())
			return NOTHING
		if scope is None:
			continue
		if scope is NOTHING or not isinstance(scope, dict) or not scope:
			_scope_failed(path, f"answered {scope!r}: None, or a non-empty dict of Patient filters, expected")
			return NOTHING
		scopes.append(scope)
	return scopes or None


def _scope_failed(path, detail):
	"""Logs a failing scope once per request: every read path asks for the scope again."""
	logged = frappe.flags.setdefault("fhir_read_scope_failures", set())
	if path not in logged:
		logged.add(path)
		frappe.log_error(detail, f"fhir_gateway: read scope {path} failed")


def in_scope_patients(scopes):
	"""A query returning the names of the patients inside `scopes` (from `patient_scope`)."""
	return frappe.qb.get_query("Patient", filters=scopes, fields=["name"])


def _links_patient(doctype):
	return doctype == "Patient" or frappe.get_meta(doctype).has_field("patient")


def _within_scope(doctype, filters):
	"""`filters` with the patient allow-scope ANDed on, or None when nothing may be read.

	A subquery, not a list of names: the database joins on the patient index however many patients
	are in scope, one statement per search and no per-patient fan-out. A row whose `patient` is empty
	matches no patient, so it is never readable under a scope."""
	scopes = patient_scope()
	if scopes is None or not _links_patient(doctype):
		return filters
	if scopes is NOTHING:
		return None
	own = [filters] if isinstance(filters, dict) else list(filters)
	if doctype == "Patient":
		return [*own, *scopes]
	return [*own, Field("patient").isin(in_scope_patients(scopes))]


def scope_filters(doctype, filters):
	"""`filters` (a dict) narrowed to leave out the excluded patients and to stay inside the patient
	allow-scope, or None when nothing is left."""
	filters = _without_excluded(doctype, filters)
	return None if filters is None else _within_scope(doctype, filters)


def _without_excluded(doctype, filters):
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
	"""Whether a single read of `doc` must be refused as if it did not exist: its patient is excluded,
	or outside the patient allow-scope (a record with no patient is outside any scope)."""
	patient_name = doc.name if doc.doctype == "Patient" else doc.get("patient")
	if patient_name in excluded_patients():
		return True
	scopes = patient_scope()
	if scopes is None or not _links_patient(doc.doctype):
		return False
	if scopes is NOTHING or not patient_name:
		return True
	return not frappe.db.count("Patient", filters=[{"name": patient_name}, *scopes])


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
