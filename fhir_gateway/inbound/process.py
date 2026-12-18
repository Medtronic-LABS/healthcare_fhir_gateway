"""The background half of the inbound endpoint: a state machine over `FHIR Inbound Event`.

Why it is safe (design section 5.3.3):
- The claim token is committed before any handler starts and is re-checked, under a row lock on the
  event, inside every handler transaction and again when the event is finalised. The same lock is what a
  reclaim of an expired lease needs, so a stale worker can never commit after its token was replaced.
- Each handler runs in its own transaction, as the user the app registered it with; its domain writes and
  its run row commit or roll back together, and one failing handler never stops the others.
- Effects that cannot share the transaction (SMS, HTTP) are never made in a handler; they go through an
  outbox the handler writes."""

import time
import uuid

import frappe
from frappe.utils import add_to_date, now_datetime

from fhir_gateway import jobs
from fhir_gateway.inbound import (
	EVENT,
	FINAL_RUN_STATUSES,
	PROCESSOR_USER,
	RUN,
	SETTLED,
	SOURCE,
	HandlerResult,
	InboundContext,
	setting,
)
from fhir_gateway.sync import alerts
from fhir_gateway.sync.dispatcher import BACKOFF_SECONDS

LEASE_MINUTES = 5
_RESULT_STATUSES = ("OK", "NoOp", "Skipped", "Rejected")
_SAVEPOINT = "fhir_inbound_handler"
SWEEP_BATCH = 500


def process_event(event_name):
	with jobs.run_as(PROCESSOR_USER):
		_process(event_name)


def _process(event_name):
	token = uuid.uuid4().hex
	if not _claim(event_name, token):
		return
	runs = frappe.get_all(
		RUN,
		filters={"event": event_name},
		fields=["name", "status", "last_pass_token"],
		order_by="creation asc, handler asc",
	)
	# end the read transaction the query above opened: its REPEATABLE READ snapshot would otherwise be
	# what the first handler sees after it waits for the event lock
	frappe.db.commit()
	for run in runs:
		if run.status in FINAL_RUN_STATUSES:
			continue
		if _run_one(event_name, run.name, token) == "lost":
			return
	_finalise(event_name, token)


def _claim(event_name, token):
	"""Committed before any handler starts. 0 rows updated means another worker owns the event, or its
	retry is not due; the token read-back tells which."""
	now = now_datetime()
	frappe.db.sql(
		f"""update `tab{EVENT}`
		set status='Processing', claim_token=%(token)s, claim_generation=ifnull(claim_generation,0)+1,
			claimed_until=%(lease)s
		where name=%(name)s and (
			status='Queued'
			or (status='Failed' and (next_attempt_at is null or next_attempt_at <= %(now)s))
			or (status='Processing' and claimed_until < %(now)s)
		)""",
		{"token": token, "lease": add_to_date(now, minutes=LEASE_MINUTES), "name": event_name, "now": now},
	)
	frappe.db.commit()
	return frappe.db.get_value(EVENT, event_name, "claim_token") == token


def _holds_claim(event_name, token):
	"""Locks the event row until the transaction ends and says whether this pass still owns it."""
	row = frappe.db.sql(f"select claim_token from `tab{EVENT}` where name=%s for update", event_name)
	return bool(row) and row[0][0] == token


def _run_one(event_name, run_name, token):
	started = time.monotonic()
	if not _holds_claim(event_name, token):
		frappe.db.rollback()
		return "lost"
	run = frappe.db.sql(
		f"select status, last_pass_token, handler, run_as from `tab{RUN}` where name=%s for update",
		run_name,
		as_dict=True,
	)[0]
	if run.status in FINAL_RUN_STATUSES or (run.status == "Failed" and run.last_pass_token == token):
		frappe.db.commit()
		return "ok"
	try:
		frappe.db.savepoint(_SAVEPOINT)
		with jobs.run_as(run.run_as):
			result = frappe.get_attr(run.handler)(_context(event_name))
		if not isinstance(result, HandlerResult) or result.status not in _RESULT_STATUSES:
			raise TypeError("A handler must return a HandlerResult with a valid status.")
		frappe.db.set_value(
			RUN,
			run_name,
			{
				"status": result.status,
				"result_doctype": result.doctype,
				"result_name": result.name,
				"message": (result.message or "")[:500],
				"attempts": (frappe.db.get_value(RUN, run_name, "attempts") or 0) + 1,
				"duration_ms": int((time.monotonic() - started) * 1000),
				"last_pass_token": token,
			},
		)
		frappe.db.commit()
	except Exception as e:
		if frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e):
			frappe.db.rollback()
			raise
		frappe.db.rollback()
		# the class only: a traceback or message can quote payload values (names, UPIDs)
		frappe.log_error(
			title="FHIR inbound handler failed",
			message=type(e).__name__,
			reference_doctype=EVENT,
			reference_name=event_name,
		)
		return _record_failure(event_name, run_name, token, e)
	return "ok"


def _record_failure(event_name, run_name, token, error):
	"""A new transaction, after the handler's was rolled back: re-lock, re-check, then write `Failed`
	-- and never over a result another worker already committed."""
	if not _holds_claim(event_name, token):
		frappe.db.rollback()
		return "lost"
	status = frappe.db.get_value(RUN, run_name, "status")
	if status not in FINAL_RUN_STATUSES:
		frappe.db.set_value(
			RUN,
			run_name,
			{
				"status": "Failed",
				"message": type(error).__name__,
				"attempts": (frappe.db.get_value(RUN, run_name, "attempts") or 0) + 1,
				"last_pass_token": token,
			},
		)
	frappe.db.commit()
	return "ok"


def _finalise(event_name, token):
	"""From a fresh read of every run, under the lock, fenced by the claim token."""
	if not _holds_claim(event_name, token):
		frappe.db.rollback()
		return
	settings = frappe.get_single("FHIR Sync Settings")
	runs = frappe.get_all(
		RUN, filters={"event": event_name}, fields=["status", "result_doctype", "result_name"]
	)
	statuses = [r.status for r in runs]
	attempts = (frappe.db.get_value(EVENT, event_name, "attempt_count") or 0) + 1
	values = {"claim_token": None, "claimed_until": None, "error": ""}
	dead = False
	if not statuses:
		values.update(status="Unhandled", reject_reason="no_handler_claimed")
	elif any(s in ("Pending", "Running", "Failed") for s in statuses):
		if attempts >= setting(settings, "inbound_max_attempts", 6):
			values.update(status="Dead-lettered", attempt_count=attempts, next_attempt_at=None)
			dead = True
		else:
			delay = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
			values.update(
				status="Failed",
				attempt_count=attempts,
				next_attempt_at=add_to_date(now_datetime(), seconds=delay),
			)
	elif "Rejected" in statuses:
		values.update(status="Rejected", reject_reason="handler_rejected")
	elif all(s == "Skipped" for s in statuses):
		values.update(status="Unhandled", reject_reason="no_handler_claimed")
	else:
		values.update(
			status="Processed",
			reject_reason="",
			replay_until=add_to_date(now_datetime(), days=settings.payload_retention_days or 7),
		)
	values["summary"] = "; ".join(
		f"{r.result_doctype} {r.result_name}" for r in runs if r.status == "OK" and r.result_name
	)[:140]
	frappe.db.set_value(EVENT, event_name, values)
	frappe.db.commit()
	if dead:
		alerts.notify_inbound_dead_letter(frappe.get_doc(EVENT, event_name))


def _context(event_name):
	event = frappe.get_doc(EVENT, event_name)
	payload = frappe.db.get_value(EVENT, event_name, "payload")
	resource = payload if isinstance(payload, dict) else frappe.parse_json(payload or "{}")
	return InboundContext(
		event=event,
		resource=resource,
		resource_type=event.resource_type,
		patient=event.patient or None,
		source=frappe.get_doc(SOURCE, event.source),
	)


# ------------------------------------------------------------------ recovery and retention


def sweep():
	"""Every 5 minutes: re-enqueue what is stuck (bounded, and de-duplicated by job id so a busy queue
	does not collect a second job per event), re-accept events never queued, null payloads of settled
	events, delete old ones."""
	with jobs.run_as(PROCESSOR_USER):
		from fhir_gateway.inbound import receive

		now = now_datetime()
		stuck = []
		for filters in (
			{"status": "Queued", "modified": ["<", add_to_date(now, minutes=-2)]},
			{"status": "Processing", "claimed_until": ["<", now]},
			{"status": "Failed", "next_attempt_at": ["<=", now]},
		):
			stuck += frappe.get_all(
				EVENT, filters=filters, pluck="name", order_by="modified asc", limit=SWEEP_BATCH
			)
		for name in stuck[:SWEEP_BATCH]:
			receive.enqueue_processing(name)
		for name in frappe.get_all(
			EVENT,
			filters={"status": "Received", "modified": ["<", add_to_date(now, minutes=-5)]},
			pluck="name",
			limit=SWEEP_BATCH,
		):
			receive.reaccept(name)
		frappe.db.commit()
		_null_expired_payloads(now)
		_delete_old(now)


def _null_expired_payloads(now):
	# `replay_until is set` is explicit: Frappe compares a Datetime as ifnull(col, '0001-01-01'), so a bare
	# `< now` would also match every unresolved event, whose replay_until is empty by design.
	filters = [["replay_until", "is", "set"], ["replay_until", "<", now], ["payload", "is", "set"]]
	while names := frappe.get_all(EVENT, filters=filters, pluck="name", limit=1000):
		frappe.db.sql(f"update `tab{EVENT}` set payload=NULL where name in %(names)s", {"names": names})
		frappe.db.commit()
		if len(names) < 1000:
			break


def _delete_old(now):
	days = frappe.db.get_single_value("FHIR Sync Settings", "inbound_retention_days") or 90
	cutoff = add_to_date(now, days=-days)
	while names := frappe.get_all(
		EVENT, filters={"status": ["in", list(SETTLED)], "modified": ["<", cutoff]}, pluck="name", limit=1000
	):
		frappe.db.delete(RUN, {"event": ["in", names]})  # runs first: they link to their event
		frappe.db.delete(EVENT, {"name": ["in", names]})
		frappe.db.commit()
		if len(names) < 1000:
			break


# ------------------------------------------------------------------ operator actions


def _require_admin():
	if not {"System Manager", "FHIR Sync Administrator"} & set(frappe.get_roles()):
		frappe.throw("Not permitted.", frappe.PermissionError)


def _lock(event_name):
	"""The event row, locked. Raises if it does not exist."""
	row = frappe.db.sql(f"select status from `tab{EVENT}` where name=%s for update", event_name)
	if not row:
		frappe.throw(f"{event_name} does not exist.", frappe.DoesNotExistError)
	return row[0][0]


@frappe.whitelist(methods=["POST"])
def reprocess(event_name):
	"""Re-resolve the handlers registered now and, when one needs it, the patient; add any missing runs,
	reset the unfinished (and rejected) ones to Pending and queue the event again. Refused while a
	worker has it, and once its payload is gone."""
	_require_admin()
	from fhir_gateway.inbound import adapters, receive, registry

	status = _lock(event_name)
	if status in ("Processing", "Queued"):
		frappe.db.rollback()
		frappe.throw(f"The event is {status}; wait for it to settle, then reprocess.")
	event = frappe.get_doc(EVENT, event_name)
	payload = frappe.db.get_value(EVENT, event_name, "payload")
	if not payload:
		frappe.db.rollback()
		frappe.throw("The payload has been cleared; this event can no longer be replayed.")
	resource = payload if isinstance(payload, dict) else frappe.parse_json(payload)
	handlers = registry.handlers_for(event.resource_type)
	patient = event.patient or None
	if registry.needs_patient(handlers):
		patient = registry.resolve_patient(adapters.subject_upid(resource))
		if not patient:
			frappe.db.rollback()
			frappe.throw("The patient is still not known here.")
	for handler in handlers:
		receive._insert_run(event_name, handler)
	for run in frappe.get_all(RUN, filters={"event": event_name}, fields=["name", "status"]):
		if run.status not in FINAL_RUN_STATUSES or run.status == "Rejected":
			frappe.db.set_value(RUN, run.name, "status", "Pending")
	frappe.db.set_value(
		EVENT,
		event_name,
		{"status": "Queued", "attempt_count": 0, "error": "", "patient": patient, "reject_reason": ""},
	)
	event.add_comment("Info", f"Reprocessed by {frappe.session.user}.")
	frappe.db.after_commit.add(lambda: receive.enqueue_processing(event_name))
	frappe.db.commit()


@frappe.whitelist(methods=["POST"])
def skip_handler(event_name, handler, reason):
	"""Mark one handler's run Skipped (with a reason) so a permanently failing handler stops holding the
	event back. Refused while a worker has the event."""
	_require_admin()
	if not reason or not str(reason).strip():
		frappe.throw("A reason is required.")
	status = _lock(event_name)
	if status == "Processing":
		frappe.db.rollback()
		frappe.throw("A worker has this event right now; try again in a moment.")
	run = frappe.db.get_value(RUN, {"event": event_name, "handler": handler}, "name")
	if not run:
		frappe.db.rollback()
		frappe.throw(f"{handler} has no run on this event.")
	frappe.db.set_value(
		RUN, run, {"status": "Skipped", "message": f"Skipped by an administrator: {reason}"[:500]}
	)
	frappe.get_doc(EVENT, event_name).add_comment(
		"Info", f"{handler} skipped by {frappe.session.user}: {reason}"
	)
	frappe.db.commit()


@frappe.whitelist(methods=["POST"])
def close(event_name, reason=""):
	"""Mark an unresolved event as dealt with; its payload is then kept only for the usual retention.
	Only a Rejected, Unhandled or Dead-lettered event can be closed: a Failed or Queued one is still
	going to be retried and needs its payload."""
	_require_admin()
	status = _lock(event_name)
	if status not in ("Rejected", "Unhandled", "Dead-lettered"):
		frappe.db.rollback()
		frappe.throw(f"A {status} event cannot be closed.")
	settings = frappe.get_single("FHIR Sync Settings")
	frappe.db.set_value(
		EVENT,
		event_name,
		{
			"closed_by": frappe.session.user,
			"closed_on": now_datetime(),
			"replay_until": add_to_date(now_datetime(), days=setting(settings, "payload_retention_days", 7)),
		},
	)
	frappe.get_doc(EVENT, event_name).add_comment("Info", f"Closed by {frappe.session.user}: {reason}")
	frappe.db.commit()


def digest():
	"""Daily: one Error Log entry counting the events nobody has resolved, so a rejected or dead-lettered
	message does not sit unnoticed. Counts only; never the payload."""
	counts = frappe.db.sql(
		f"""select status, count(*) from `tab{EVENT}`
		where status in ('Rejected', 'Unhandled', 'Dead-lettered') and closed_on is null group by status""",
	)
	if counts:
		frappe.log_error(
			title="FHIR inbound: events waiting for an administrator",
			message=", ".join(f"{n} {status}" for status, n in counts),
		)
