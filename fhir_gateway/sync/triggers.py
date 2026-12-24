"""`doc_events.on_submit` entry point: map the submitted record to FHIR and write it to the outbox.

Load-bearing rule: a failure in here must never block the clinical submit it is attached to. The
savepoint is taken first, so mapping (which reads the DB) and outbox writes share one rollback
point -- on Postgres any failed statement aborts the transaction until rolled back to it. Any
exception rolls back to the savepoint -- a submit leaves either every event it should, or none --
and is logged, never re-raised. Delivery jobs are scheduled only after every write succeeded,
because a savepoint rollback does not cancel after-commit callbacks.

The one exception that is re-raised: a deadlock or lock-wait timeout. The database has then already
rolled back the *whole* transaction, the clinical submit's own writes and our savepoint included, so
swallowing it would let the request carry on as if the record were submitted when it is not."""

import uuid
from typing import NamedTuple

import frappe

from fhir_gateway.mappers import (
	chief_complaint,
	condition,
	encounter,
	medication_request,
	observation,
	service_request,
)
from fhir_gateway.sync import annotate, held, outbox, patient_identity, policy

_SAVEPOINT = "fhir_gateway_sync"
_ENCOUNTER = "Patient Encounter"
_ENQUEUED_ON_INSERT = "fhir_gateway_enqueued_on_insert"


class SyncEvent(NamedTuple):
	resource_type: str
	payload: dict
	source_doctype: str
	source_name: str
	# An update event is one version of one resource: `version` goes into the payload's `meta.versionId`
	# by the builder, and `event_key` makes writing that version idempotent. Ordinary events keep both
	# defaults and behave exactly as before.
	version: int = 1
	event_key: str | None = None


def _patient_encounter(doc):
	events = [SyncEvent(encounter.RESOURCE_TYPE, encounter.to_fhir(doc), doc.doctype, doc.name)]
	# Diagnoses are child rows with no doc_events of their own, so their Conditions ride on the
	# encounter's submit; the row is the Condition's source (its name is the resource id).
	events += [
		SyncEvent(condition.RESOURCE_TYPE, condition.to_fhir(doc, row), row.doctype, row.name)
		for row in doc.diagnosis
	]
	complaint = chief_complaint.to_fhir(doc)
	if complaint:
		events.append(SyncEvent(chief_complaint.RESOURCE_TYPE, complaint, doc.doctype, doc.name))
	return events


def _single(mapper):
	return lambda doc: [SyncEvent(mapper.RESOURCE_TYPE, mapper.to_fhir(doc), doc.doctype, doc.name)]


_BUILDERS = {
	_ENCOUNTER: _patient_encounter,
	"Observation": _single(observation),
	"Vital Signs": _single(observation),
	"Medication Request": _single(medication_request),
	"Service Request": _single(service_request),
}


def hook_builder(doctype):
	"""(build_events, correlation_key) registered by an app for `doctype` through the
	`fhir_sync_builders` hook, or (None, None). `build_events(doc, event="submit"|"update")` returns
	SyncEvents; the optional sibling `correlation_key(doc)` in the same module returns a string that
	makes the record share a correlation id with others (see `correlation_id_for`)."""
	paths = (frappe.get_hooks("fhir_sync_builders") or {}).get(doctype) or []
	if not paths:
		return None, None
	path = paths[-1]  # the last registration wins
	module_path = path.rsplit(".", 1)[0]
	try:
		correlation_key = frappe.get_attr(f"{module_path}.correlation_key")
	except AttributeError:
		correlation_key = None
	return frappe.get_attr(path), correlation_key


def _events_for(doc, event):
	if event == "start":  # opt-in (see `on_start`): the Encounter alone, its diagnoses go with the submit
		if doc.doctype != _ENCOUNTER:
			return []
		payload = {**encounter.to_fhir(doc), "status": "in-progress"}
		return [SyncEvent(encounter.RESOURCE_TYPE, payload, doc.doctype, doc.name, event_key=f"{doc.doctype}/{doc.name}/start")]
	builtin = _BUILDERS.get(doc.doctype)
	if builtin:
		return builtin(doc) if event == "submit" else []
	build, _ = hook_builder(doc.doctype)
	if not build:
		return []
	events = build(doc, event=event)
	if event == "submit":
		return events
	# an update event is one version of the resource; the gateway owns the key, so a retry or a
	# concurrent save of the same version writes it once
	return [
		e._replace(
			event_key=e.event_key or f"{e.source_doctype}/{e.source_name}/{e.resource_type}/v{e.version}"
		)
		for e in events
	]


def build_events(doc, event="submit"):
	"""The doc's events, each naming its patient the way a destination keys patients (see
	patient_identity) and carrying the codings apps give it (see annotate). One lookup serves every
	event: they all belong to this doc's patient."""
	events = _events_for(doc, event)
	if not events:
		return events
	subject = patient_identity.subject_for(doc.patient)
	# a Patient resource is the subject: it names itself and has no `subject` to set
	named = [
		e if e.resource_type == "Patient" else e._replace(payload=patient_identity.apply(e.payload, subject))
		for e in events
	]
	return [
		e._replace(payload=annotate.apply(e.payload, e.resource_type, policy.annotations(doc, e.resource_type)))
		for e in named
	]


def _encounter_of(doc):
	"""The Patient Encounter a record belongs to, if any."""
	if doc.doctype == _ENCOUNTER:
		return doc.name
	if doc.doctype == "Medication Request":
		return doc.get("order_group")  # Link to Patient Encounter
	if doc.doctype == "Service Request" and doc.get("order_group_doctype") == _ENCOUNTER:
		return doc.get("order_group")
	if doc.doctype == "Vital Signs":
		return doc.get("encounter")
	if doc.doctype == "Observation" and doc.get("reference_doctype") == _ENCOUNTER:
		return doc.get("reference_docname")
	return None


def correlation_id_for(doc):
	"""Records from one encounter share a correlation id, so a destination can join them. Healthcare
	submits an encounter's Service/Medication Requests from inside the encounter's own on_submit --
	each fires this hook separately, before the encounter's -- so the id is derived from the
	encounter's name rather than carried in request state."""
	_, correlation_key = hook_builder(doc.doctype)
	if correlation_key and (key := correlation_key(doc)):
		return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{frappe.local.site}/{key}"))
	encounter_name = _encounter_of(doc)
	if not encounter_name:
		return str(uuid.uuid4())
	return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{frappe.local.site}/{_ENCOUNTER}/{encounter_name}"))


def on_submit(doc, method=None):
	_enqueue(doc, "submit")


def on_start(doc, method=None):
	"""Opt-in, for an app's `Patient Encounter.after_insert`: tell the destinations the visit has begun. The
	submit later sends the same resource as `finished`."""
	_enqueue(doc, "start")


def on_update_after_submit(doc, method=None):
	"""A change to an already-submitted record (an app's `allow_on_submit` field) that its builder
	turns into a new version of the same resource."""
	_enqueue(doc, "update")


def on_change(doc, method=None):
	"""For a doctype that is not submittable, so `on_submit` never fires: wire it to `after_insert` and
	`on_update`. The save that created the record is its "submit" event; every later save is an
	"update". An insert runs `after_insert` and then `on_update`, so that save is enqueued once."""
	if method == "after_insert" or doc.flags.in_insert:
		if doc.flags.get(_ENQUEUED_ON_INSERT):
			return
		doc.flags[_ENQUEUED_ON_INSERT] = True
		_enqueue(doc, "submit")
	else:
		_enqueue(doc, "update")


def _enqueue(doc, event):
	try:
		frappe.db.savepoint(_SAVEPOINT)
		try:
			deliveries = _write_outbox(doc, event)
		except Exception as e:
			if _transaction_lost(e):
				raise
			frappe.db.rollback(save_point=_SAVEPOINT)
			raise
		frappe.db.release_savepoint(_SAVEPOINT)
		outbox.schedule_deliveries(deliveries)
	except Exception as e:
		if _transaction_lost(e):
			raise
		# Deliberately broad otherwise: any bug in the sync path is logged (with traceback) and
		# swallowed so the clinical record still submits. See module docstring.
		frappe.log_error(
			title=f"FHIR sync enqueue failed for {doc.doctype}",
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)


def _write_outbox(doc, event="submit"):
	if policy.has_skip_hooks() and policy.skip_reason(doc):
		return []
	events = build_events(doc, event)
	if not events:
		return []
	correlation_id = correlation_id_for(doc)
	destinations = outbox.destinations_by_type([e.resource_type for e in events])
	# The emitter takes the UPID from `subject.reference`; a patient with none cannot be attributed,
	# so their events are written but held until a UPID is set (sync/held.py).
	hold_reason = None if patient_identity.has_upid(doc.patient) else held.REASON_NO_UPID
	deliveries = []
	for sync_event in events:
		deliveries += outbox.enqueue_sync_event(
			sync_event.resource_type,
			sync_event.payload,
			sync_event.source_doctype,
			sync_event.source_name,
			correlation_id=correlation_id,
			destinations=destinations.get(sync_event.resource_type),
			hold_reason=hold_reason,
			held_for_patient=doc.patient if hold_reason else None,
			event_key=sync_event.event_key,
		)
	return deliveries


def _transaction_lost(e):
	return frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e)
