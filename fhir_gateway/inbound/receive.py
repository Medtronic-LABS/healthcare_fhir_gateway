"""POST /fhir/<ResourceType>: the receive half of the inbound endpoint.

Durable first: an authenticated, parseable request always leaves an event row, even a rejected one, and
a 202 means the row is committed and its processing job enqueued -- not that the business outcome is
known. The sender learns the outcome by re-posting the same `X-Source-Event-Id`, which answers with the
event's current status. Nothing here raises: every outcome is a returned response, because Frappe rolls
a request back only when an exception escapes, and the rows written before an error response must stay.
See docs/superpowers/specs/2026-12-18-cce-journey-integration-design.md section 5.3."""

import hashlib
import json
import re
from functools import partial

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime

from fhir_gateway import jobs, outcome
from fhir_gateway.inbound import (
	EVENT,
	PROCESSOR_USER,
	RUN,
	SETTLED,
	SOURCE,
	adapters,
	registry,
	setting,
)

MAX_BODY_BYTES = 1024 * 1024
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_JSON_TYPES = ("application/fhir+json", "application/json")


def handle(resource_type):
	settings = frappe.get_single("FHIR Sync Settings")
	if not settings.inbound_enabled:
		return outcome.service_unavailable("Inbound is not enabled on this site.")
	user = frappe.session.user
	if user == "Guest":
		return outcome.unauthorized()
	source = _source_for(user)
	if not source or not source.enabled:
		return outcome.forbidden("This user is not an enabled inbound source.")
	if resource_type not in {row.resource_type for row in source.allowed_resource_types}:
		return outcome.forbidden(f"This source may not send {resource_type}.")
	request = frappe.local.request
	facility = frappe.get_request_header("X-Facility-Id")
	if source.facility_id and facility != source.facility_id:
		return outcome.forbidden("X-Facility-Id does not match this source.")
	if (request.content_type or "").split(";")[0].strip().lower() not in _JSON_TYPES:
		return outcome.unsupported_media_type()
	if (request.content_length or 0) > MAX_BODY_BYTES:
		return outcome.too_large()
	event_id = frappe.get_request_header("X-Source-Event-Id") or ""
	if not _EVENT_ID.match(event_id):
		return outcome.bad_request("X-Source-Event-Id is required (1-128 of A-Z a-z 0-9 . _ : -).")
	if _over_rate_limit(source.name, setting(settings, "inbound_rate_per_minute", 600)):
		return outcome.too_many_requests()
	body = request.get_data()
	if len(body) > MAX_BODY_BYTES:
		return outcome.too_large()
	try:
		parsed = json.loads(body)
	except ValueError:
		return outcome.bad_request("The body is not valid JSON.")
	if not isinstance(parsed, dict):
		return outcome.bad_request("The body must be a JSON object.")
	if parsed.get("resourceType") != resource_type and source.wire_format != "cloudevent":
		return outcome.bad_request(f"resourceType must be {resource_type}.")

	event_hash = hashlib.sha256(f"{source.name}:{event_id}".encode()).hexdigest()
	if frappe.db.exists(EVENT, event_hash):
		return _duplicate(source, event_hash, settings)
	try:
		event = frappe.get_doc(
			{
				"doctype": EVENT,
				"event_hash": event_hash,
				"source": source.name,
				"source_event_id": event_id,
				"correlation_id": frappe.get_request_header("X-Correlation-Id"),
				"resource_type": resource_type,
				"payload": parsed,
				"payload_sha256": hashlib.sha256(body).hexdigest(),
				"received_at": now_datetime(),
				"status": "Received",
			}
		).insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		# Lost the race for this event id. Discard this transaction's stale snapshot (MariaDB's
		# REPEATABLE READ would not show the winner's row) before answering from the committed one.
		frappe.db.rollback()
		return _duplicate(source, event_hash, settings)
	return _accept(event, source, parsed, resource_type, settings)


def _accept(event, source, parsed, resource_type, settings):
	handlers = registry.handlers_for(resource_type)
	try:
		resource = adapters.unwrap(source.wire_format, parsed, resource_type)
	except adapters.InvalidResource as e:
		return _reject(event, "invalid_resource", str(e), outcome.unprocessable)
	upid = adapters.subject_upid(resource)
	values = {
		"resource_id": resource.get("id"),
		"subject_upid": upid,
		"payload": frappe.as_json(resource, indent=None),
	}
	if not handlers:
		_settle(event, {**values, "status": "Unhandled", "reject_reason": "no_handler_claimed"})
		return outcome.information(
			202, "Accepted; no handler is registered for this resource type.", event.name
		)
	if not resource.get("id"):
		return _reject(event, "invalid_resource", "The resource has no id.", outcome.unprocessable, values)
	patient = None
	if registry.needs_patient(handlers):
		if not upid:
			return _reject(event, "invalid_resource", "subject is required.", outcome.unprocessable, values)
		patient = registry.resolve_patient(upid)
		if not patient:
			return _reject(
				event, "unknown_patient", "The patient is not known here.", outcome.not_found, values
			)
	return _queue(event, handlers, {**values, "patient": patient}, settings)


def _queue(event, handlers, values, settings):
	for handler in handlers:
		_insert_run(event.name, handler)
	frappe.db.set_value(EVENT, event.name, {**values, "status": "Queued", "reject_reason": ""})
	frappe.db.after_commit.add(partial(enqueue_processing, event.name))
	frappe.db.commit()
	if settings.inbound_mode == "Inline":
		return _inline_result(event.name)
	return outcome.information(202, "Received.", event.name)


def _inline_result(event_name):
	from fhir_gateway.inbound import process

	process.process_event(event_name)
	status, reason = frappe.db.get_value(EVENT, event_name, ["status", "reject_reason"])
	if status == "Processed":
		return outcome.information(201, "Processed.", event_name)
	if status == "Rejected" or status == "Unhandled":
		return outcome.unprocessable(f"{status}: {reason}", event_name)
	return outcome.service_unavailable("Could not be processed now; it will be retried.")


def _insert_run(event_name, handler):
	run_key = hashlib.sha256(f"{event_name}:{handler.path}".encode()).hexdigest()
	if frappe.db.exists(RUN, run_key):
		return
	frappe.get_doc(
		{
			"doctype": RUN,
			"run_key": run_key,
			"event": event_name,
			"handler": handler.path,
			"run_as": handler.run_as,
			"status": "Pending",
		}
	).insert(ignore_permissions=True)


def _reject(event, reason, message, response, values=None):
	_settle(event, {**(values or {}), "status": "Rejected", "reject_reason": reason, "error": message})
	if response is outcome.not_found:
		return outcome.not_found(message)
	return response(message, event.name) if response is outcome.unprocessable else response(message)


def _settle(event, values):
	frappe.db.set_value(EVENT, event.name, values)
	frappe.db.commit()


def _duplicate(source, event_hash, settings):
	"""The same event id again: answer from the event's current state, and re-queue what is stuck."""
	row = frappe.db.get_value(
		EVENT,
		event_hash,
		[
			"name",
			"source",
			"status",
			"reject_reason",
			"next_attempt_at",
			"subject_upid",
			"received_at",
			"resource_type",
		],
		as_dict=True,
	)
	if not row or row.source != source.name:
		return outcome._response(409, "conflict", "This event id cannot be used.")
	status = row.status
	if status == "Rejected" and row.reject_reason == "unknown_patient" and _inside_window(row, settings):
		return _retry_unknown_patient(row, settings)
	if status in SETTLED:
		return outcome.information(200, f"Already received: {status}.", row.name)
	if status == "Failed" and (
		not row.next_attempt_at or get_datetime(row.next_attempt_at) <= now_datetime()
	):
		frappe.db.set_value(EVENT, row.name, "status", "Queued")
		frappe.db.after_commit.add(partial(enqueue_processing, row.name))
		frappe.db.commit()
	return outcome.information(202, f"Already received: {status}.", row.name)


def _inside_window(row, settings):
	hours = setting(settings, "unknown_patient_window_hours", 72)
	return get_datetime(row.received_at) >= add_to_date(now_datetime(), hours=-hours)


def _retry_unknown_patient(row, settings):
	frappe.db.sql(f"select name from `tab{EVENT}` where name=%s for update", row.name)
	patient = registry.resolve_patient(row.subject_upid)
	if not patient:
		frappe.db.rollback()
		return outcome.not_found("The patient is not known here.")
	handlers = registry.handlers_for(row.resource_type)
	if not handlers:
		_settle(frappe._dict(name=row.name), {"status": "Unhandled", "reject_reason": "no_handler_claimed"})
		return outcome.information(
			202, "Accepted; no handler is registered for this resource type.", row.name
		)
	for handler in handlers:
		if not frappe.db.exists(RUN, hashlib.sha256(f"{row.name}:{handler.path}".encode()).hexdigest()):
			_insert_run(row.name, handler)
	return _queue(frappe._dict(name=row.name), handlers, {"patient": patient}, settings)


def enqueue_processing(event_name):
	"""Never raises: a lost enqueue is picked up by the sweep. Made inside `run_as` because
	`frappe.enqueue` carries the caller's user into the worker."""
	try:
		with jobs.run_as(PROCESSOR_USER):
			frappe.enqueue(
				"fhir_gateway.inbound.process.process_event",
				queue="default",
				event_name=event_name,
				enqueue_after_commit=False,
			)
	except Exception:
		frappe.log_error(title="FHIR inbound: could not enqueue processing", reference_name=event_name)


def _source_for(user):
	name = frappe.db.get_value(SOURCE, {"user": user}) or frappe.db.get_value(SOURCE, {"user_next": user})
	return frappe.get_doc(SOURCE, name) if name else None


def _over_rate_limit(source_name, limit):
	"""A per-source, per-minute counter. Burst-tolerant by construction: the limit is on requests per
	minute, and receiving is cheap (one insert, one enqueue), so it protects the database, not the
	handlers, which are queued. Never blocks on a cache failure."""
	if not limit:
		return False
	try:
		minute = now_datetime().strftime("%Y%m%d%H%M")
		key = frappe.cache.make_key(f"fhir_inbound_rate:{source_name}:{minute}")
		count = frappe.cache.incrby(key, 1)
		if count == 1:
			frappe.cache.expire(key, 120)
		return count > limit
	except Exception:
		return False
