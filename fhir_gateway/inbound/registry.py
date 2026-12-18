"""The `fhir_inbound_handlers` hook. An app registers, per resource type, a list of entries:

	fhir_inbound_handlers = {
		"ServiceRequest": [{"handler": "myapp.inbound.service_request.handle",
		                    "run_as": "myapp.processor@system.local",
		                    "requires_patient": True}],
	}

`handler(ctx: InboundContext) -> HandlerResult` runs in its own transaction, as `run_as`. `requires_patient`
defaults to true; a resource type needs a resolvable patient if any of its handlers requires one."""

from typing import NamedTuple

import frappe

from fhir_gateway.inbound import PROCESSOR_USER


class Handler(NamedTuple):
	path: str
	run_as: str
	requires_patient: bool


def handlers_for(resource_type):
	registered = (frappe.get_hooks("fhir_inbound_handlers") or {}).get(resource_type) or []
	handlers, seen = [], set()
	for entry in _flatten(registered):
		if isinstance(entry, str):
			entry = {"handler": entry}
		path = entry["handler"]
		if path in seen:
			continue
		seen.add(path)
		handlers.append(
			Handler(path, entry.get("run_as") or PROCESSOR_USER, entry.get("requires_patient", True))
		)
	return handlers


def needs_patient(handlers):
	return any(h.requires_patient for h in handlers)


def resolve_patient(upid):
	"""A Patient name for a UPID: the exact `Patient.uid` first, then each app's
	`fhir_inbound_patient_resolvers` callable (`fn(upid) -> name | None`)."""
	if not upid:
		return None
	name = frappe.db.get_value("Patient", {"uid": upid}, "name")
	if name:
		return name
	for path in frappe.get_hooks("fhir_inbound_patient_resolvers") or []:
		name = frappe.get_attr(path)(upid)
		if name:
			return name
	return None


def _flatten(items):
	for item in items:
		if isinstance(item, list | tuple):
			yield from _flatten(item)
		else:
			yield item
