"""The FHIR Bundle a Bundle-mode destination receives: several queued events in one request.

Pure functions -- no database, no network -- so the shape is testable on its own.

Entries carry the resource exactly as it was snapshotted into its `FHIR Sync Event`. A `transaction`
or `batch` Bundle also needs a `request` per entry (a `collection` does not): POST of the resource's
own type, the convention of the CCE collection's sample Bundle. References inside the resources stay
as the mappers wrote them (`Encounter/{id}`); `fullUrl` is a `urn:uuid` of the event, which is
unique per entry and, unlike a relative URL, a valid absolute `fullUrl`."""

import json
import uuid

BUNDLE_TYPES = ("transaction", "batch", "collection")
DEFAULT_BUNDLE_TYPE = "transaction"
_TYPES_WITH_REQUEST = ("transaction", "batch")


def bundle_id(event_ids):
	"""Stable for a given set of events, whatever order they arrive in: a retry of the same group is
	recognisably the same message to a destination that de-duplicates on it."""
	return str(uuid.uuid5(uuid.NAMESPACE_URL, "|".join(sorted(event_ids))))


def build(events, bundle_type, bundle_name):
	"""`events` are FHIR Sync Events (anything with `.event_id`, `.resource_type`, `.fhir_payload`)."""
	if bundle_type not in BUNDLE_TYPES:
		raise ValueError(f"Unknown Bundle type {bundle_type!r}")
	return {
		"resourceType": "Bundle",
		"id": bundle_name,
		"type": bundle_type,
		"entry": [_entry(event, bundle_type) for event in events],
	}


def _entry(event, bundle_type):
	entry = {"fullUrl": f"urn:uuid:{event.event_id}", "resource": json.loads(event.fhir_payload)}
	if bundle_type in _TYPES_WITH_REQUEST:
		entry["request"] = {"method": "POST", "url": event.resource_type}
	return entry
