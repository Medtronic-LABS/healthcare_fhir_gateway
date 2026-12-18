"""Deliveries held back because their patient has no UPID.

The CCE emitter reads the UPID from `subject.reference` and cannot attribute an event that has only an
identifier. Such events are still written -- the clinical record is real and must not be lost -- but
their deliveries are `Held`: not sent, not swept, not retried. When the patient's UPID (`Patient.uid`)
is set, `release_for_patient` rewrites each held event's `subject` with the UPID and makes the
deliveries Pending again.

Each held delivery carries `held_for_patient`, so a release looks up only that patient's rows. A held
delivery is never purged (retention only removes events whose deliveries are all Delivered), so a
patient who never gets a UPID leaves a visible `Held` row; `warn_stale` reports the old ones.

Three things can leave a row held for a patient who already has a UPID, and all are covered:
a UPID set while the hold was being written (the scheduled `release_resolvable` finds it), a rename or
merge (`on_patient_rename`), and a release that failed (it is atomic, so it is simply retried)."""

import json

import frappe
from frappe.utils import add_days, now_datetime

from fhir_gateway.sync import DELIVERY, EVENT, outbox, patient_identity

HELD = "Held"
REASON_NO_UPID = "Held: the patient has no UPID (Patient.uid). Released when one is set."
STALE_AFTER_DAYS = 7
_SAVEPOINT = "fhir_gateway_release"


def on_patient_update(doc, method=None):
	"""`doc_events` entry point for Patient. It must never block the save it is attached to: any
	failure is logged and swallowed, and the held rows stay held (the scheduled job retries them).
	A new patient has no events yet, so only an existing one is looked at."""
	try:
		if doc.is_new() or doc.flags.in_insert:
			return
		if (doc.get(patient_identity.UPID_FIELD) or "").strip() and doc.has_value_changed(
			patient_identity.UPID_FIELD
		):
			release_for_patient(doc.name)
	except Exception as e:
		if _transaction_lost(e):
			raise
		frappe.log_error(
			title="FHIR sync: releasing held deliveries failed",
			reference_doctype="Patient",
			reference_name=doc.name,
		)


def on_patient_rename(doc, method=None, old=None, new=None, merge=False):
	"""A renamed or merged Patient keeps its held rows: retag them and rewrite the name in their
	payloads, then release them if the patient already has a UPID."""
	try:
		for row in frappe.get_all(
			DELIVERY, filters={"status": HELD, "held_for_patient": old}, fields=["name", "sync_event"]
		):
			frappe.db.set_value(DELIVERY, row.name, "held_for_patient", new)
			payload = _load(row.sync_event)
			identifier = (payload.get("subject") or {}).get("identifier") or {}
			if identifier.get("value") == old:
				identifier["value"] = new
				_store(row.sync_event, payload)
		if patient_identity.has_upid(new):
			release_for_patient(new)
	except Exception as e:
		if _transaction_lost(e):
			raise
		frappe.log_error(
			title="FHIR sync: retagging held deliveries after a rename failed",
			reference_doctype="Patient",
			reference_name=new,
		)


def release_for_patient(patient_name):
	"""Make the Held deliveries waiting for this patient Pending, with the UPID in their subject.
	Atomic: on any error the savepoint is rolled back, so no event is half rewritten and a later call
	completes the job. Returns the released Delivery names; their first attempts are scheduled once
	the caller's transaction commits."""
	held = frappe.get_all(
		DELIVERY, filters={"status": HELD, "held_for_patient": patient_name}, fields=["name", "sync_event"]
	)
	if not held:
		return []
	by_event = {}
	for row in held:
		by_event.setdefault(row.sync_event, []).append(row.name)

	subject = patient_identity.subject_for(patient_name)
	released = []
	frappe.db.savepoint(_SAVEPOINT)
	try:
		for event_name, deliveries in by_event.items():
			payload = patient_identity.apply(_load(event_name), subject)
			_store(event_name, payload)
			for delivery in deliveries:
				frappe.db.set_value(
					DELIVERY,
					delivery,
					{
						"status": "Pending",
						"last_error": "",
						"held_for_patient": None,
						"attempt_count": 0,
						"next_attempt_at": now_datetime(),
					},
				)
			released += deliveries
	except Exception:
		frappe.db.rollback(save_point=_SAVEPOINT)
		raise
	frappe.db.release_savepoint(_SAVEPOINT)
	outbox.schedule_deliveries(released)
	return released


def release_resolvable():
	"""Scheduled safety net: release Held rows whose patient has a UPID by now (the UPID was set while
	the hold was being written, or the hook failed). Cheap: one query for the distinct patients."""
	patients = frappe.get_all(
		DELIVERY,
		filters={"status": HELD, "held_for_patient": ["is", "set"]},
		pluck="held_for_patient",
		distinct=True,
	)
	for patient in patients:
		if frappe.db.exists("Patient", patient) and patient_identity.has_upid(patient):
			try:
				release_for_patient(patient)
				frappe.db.commit()
			except Exception as e:
				if _transaction_lost(e):
					raise
				frappe.db.rollback()
				frappe.log_error(
					title="FHIR sync: scheduled release of held deliveries failed",
					reference_doctype="Patient",
					reference_name=patient,
				)


def warn_stale():
	"""Daily: a delivery held for more than a week is a patient who never got a UPID (or a deleted
	patient). Raise one Error Log entry so an administrator looks."""
	count = frappe.db.count(
		DELIVERY, {"status": HELD, "creation": ["<", add_days(now_datetime(), -STALE_AFTER_DAYS)]}
	)
	if count:
		frappe.log_error(
			title="FHIR sync: deliveries held without a UPID",
			message=f"{count} deliveries have been Held for more than {STALE_AFTER_DAYS} days. "
			"Give those patients a UPID (Patient.uid), or close the deliveries.",
		)


def _load(event_name):
	return json.loads(frappe.db.get_value(EVENT, event_name, "fhir_payload") or "{}")


def _store(event_name, payload):
	frappe.db.set_value(EVENT, event_name, "fhir_payload", frappe.as_json(payload, indent=None))


def _transaction_lost(e):
	"""A deadlock or lock-wait timeout has rolled back the whole transaction, the caller's writes
	included; swallowing it would let the request carry on as if they had been saved."""
	return frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e)
