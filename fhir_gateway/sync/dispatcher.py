"""Delivers one `FHIR Sync Delivery` to its destination. `attempt_delivery` is the single code path
for both the near-real-time job enqueued after submit and the 5-minute scheduler sweep.

Outcome per attempt:
- 2xx -> Delivered.
- 429 / 5xx / timeout / connection error -> Failed, retried after BACKOFF_SECONDS[attempt-1];
  once retries exceed the destination's max_retry_attempts -> Dead-lettered.
- anything else (4xx, unexpected 3xx, a request that can't even be built) -> Dead-lettered at
  once: resending an identical request that was rejected won't change the answer.

An attempt first *claims* the row in its own short transaction: it counts the attempt and pushes
`next_attempt_at` out by LEASE_SECONDS, then commits. No lock is held during the HTTP call. A second
job for the same row (immediate job vs. sweep) sees a future `next_attempt_at` and backs off; a job
killed mid-call (RQ timeout, worker crash) leaves the row to be re-picked once the lease expires,
and because the attempt was already counted, a row that keeps dying is eventually dead-lettered
rather than retried forever. The destination is still expected to be idempotent on the event-id
header for whatever slips through.

A Bundle-mode destination (`delivery_mode = "Bundle"`) takes several deliveries per request: the
attempt that claims one also claims every other due delivery to the same destination whose event
shares its correlation id (one encounter's records), up to `bundle_max_entries`, and sends them as
one Bundle. Single-resource mode is the same path with a group of one. A Bundle is a single message,
so its one outcome is recorded on every member, and a dead-lettered Bundle raises one alert."""

import json
from typing import NamedTuple

import frappe
import requests
from frappe.utils import add_to_date, get_datetime, now_datetime
from frappe.utils.background_jobs import MAX_QUEUED_JOBS, get_queue

from fhir_gateway.sync import DELIVERY, DESTINATION, EVENT, alerts, auth, bundle, policy

# 1m, 5m, 30m, 2h, 6h, 24h -- one step per retry, matching the default max_retry_attempts = 6.
BACKOFF_SECONDS = [60, 300, 1800, 7200, 21600, 86400]
# Longer than the `short` queue's job timeout (300s), so a lease outlives any live attempt.
LEASE_SECONDS = 600
# Retries share the site-wide `short` queue: take a small slice per tick and leave room for every
# other app's jobs (Frappe starts refusing enqueues at MAX_QUEUED_JOBS).
SWEEP_BATCH_SIZE = 50
_QUEUE = "short"
_QUEUE_HEADROOM = MAX_QUEUED_JOBS // 2
_RETRYABLE_STATUSES = ("Pending", "Failed")
_FHIR_JSON = "application/fhir+json"
BUNDLE_MODE = "Bundle"
DEFAULT_BUNDLE_MAX_ENTRIES = 50

# _post outcomes
_DELIVERED, _RETRY, _REJECTED = "delivered", "retry", "rejected"

# How much of a destination's reply is kept on the delivery row. Replies are small acknowledgements,
# but a destination may echo what it was sent, so the excerpt is capped rather than stored whole.
RESPONSE_EXCERPT_CHARS = 300


class Attempt(NamedTuple):
	"""What one POST came to. `http_status` / `response_excerpt` are None when no reply arrived."""

	outcome: str
	error: str | None = None
	http_status: int | None = None
	response_excerpt: str | None = None


def _excerpt(response):
	"""Start of the reply body as single-line text, at most RESPONSE_EXCERPT_CHARS long."""
	raw = response.content[: RESPONSE_EXCERPT_CHARS * 4].decode(
		response.encoding or "utf-8", errors="replace"
	)
	return " ".join(raw.split())[:RESPONSE_EXCERPT_CHARS] or None


# Raised by requests before anything is sent: a configuration error no retry can fix.
_UNSENDABLE = (
	requests.exceptions.InvalidURL,
	requests.exceptions.InvalidHeader,
	requests.exceptions.InvalidSchema,
	requests.exceptions.MissingSchema,
)


def enqueue_attempt(delivery_name):
	"""Best-effort: returns False (row left for the sweep) when the queue is near full or
	unreachable, instead of letting frappe.enqueue throw at the caller."""
	try:
		if get_queue(_QUEUE).count >= _QUEUE_HEADROOM:
			return False
		frappe.enqueue(
			"fhir_gateway.sync.dispatcher.attempt_delivery",
			queue=_QUEUE,
			job_id=f"fhir_sync_delivery::{delivery_name}",
			deduplicate=True,
			delivery_name=delivery_name,
		)
		return True
	except Exception:
		# Deliberately broad (Redis down, queue overloaded): every row this skips is already due, so
		# the next sweep retries it. Logged to file, not Error Log -- this may run after the
		# request's final commit.
		frappe.logger("fhir_gateway").warning(f"could not enqueue FHIR sync delivery {delivery_name}")
		return False


def sweep_due_deliveries():
	"""Scheduler safety net: re-enqueue retryable deliveries whose time has come, oldest first, for
	enabled destinations only (a disabled one's rows wait, untouched, until it's re-enabled)."""
	enabled = frappe.get_all(DESTINATION, filters={"enabled": 1}, pluck="name")
	if not enabled:
		return
	due = frappe.get_all(
		DELIVERY,
		filters={
			"status": ["in", _RETRYABLE_STATUSES],
			"next_attempt_at": ["<=", now_datetime()],
			"destination": ["in", enabled],
		},
		pluck="name",
		order_by="next_attempt_at asc",
		limit=SWEEP_BATCH_SIZE,
	)
	for name in due:
		if not enqueue_attempt(name):
			break


def attempt_delivery(delivery_name):
	if _cancelled_by_policy(delivery_name):
		return
	claim = _claim(delivery_name)
	if not claim:
		return
	destination, members = claim
	stale = [m for m in members if m.delivery.attempt_count > (destination.max_retry_attempts or 0) + 1]
	live = [m for m in members if m not in stale]
	dead = []
	for member in stale:
		# Every allowed attempt was already started; the last one(s) never finished.
		if (
			_record(member.delivery, destination, Attempt(_REJECTED, "Attempt did not complete"))
			== "Dead-lettered"
		):
			dead.append(member)
	if live:
		request_id = _request_id(destination, live)
		attempt = _post(destination, [m.event for m in live], request_id)
		bundle_id = request_id if destination.delivery_mode == BUNDLE_MODE else None
		dead += [m for m in live if _record(m.delivery, destination, attempt, bundle_id) == "Dead-lettered"]
	frappe.db.commit()
	if dead:
		first = dead[0]
		alerts.notify_dead_letter(
			frappe.get_doc(DELIVERY, first.delivery.name), first.event, destination, more=len(dead) - 1
		)


def _cancelled_by_policy(delivery_name):
	"""An app may withhold a record after its delivery was queued (a revoked sharing decision): the
	hook is asked again just before sending, and the delivery is Cancelled, never sent."""
	if not policy.has_skip_hooks():
		return False
	row = frappe.db.get_value(DELIVERY, delivery_name, ["status", "sync_event"], as_dict=True)
	if not row or row.status not in _RETRYABLE_STATUSES:
		return False
	event = frappe.db.get_value(EVENT, row.sync_event, ["source_doctype", "source_name"], as_dict=True)
	doc = policy.source_document(event.source_doctype, event.source_name) if event else None
	reason = policy.skip_reason(doc) if doc else None
	if not reason:
		return False
	frappe.db.set_value(
		DELIVERY, delivery_name, {"status": "Cancelled", "last_error": f"Cancelled: {reason}"}
	)
	frappe.db.commit()
	return True


class _Member(NamedTuple):
	delivery: "frappe.model.document.Document"
	event: "frappe.model.document.Document"


def _claim(delivery_name):
	"""Count the attempt and lease every delivery this attempt will send, committed before any
	network I/O. None when there is nothing to do: row gone, already final, leased by another job, or
	its destination disabled. Otherwise (destination, [_Member, ...], oldest first): just the named
	delivery in single-resource mode, plus its due siblings in Bundle mode."""
	trigger = _lock_claimable(delivery_name)
	if not trigger:
		return None
	destination = frappe.get_doc(DESTINATION, trigger.destination)
	if not destination.enabled:
		return None
	trigger_event = frappe.get_doc(EVENT, trigger.sync_event)
	members = [_Member(trigger, trigger_event)]
	if destination.delivery_mode == BUNDLE_MODE:
		members += _claimable_siblings(trigger, trigger_event, destination)
	members.sort(key=lambda m: m.delivery.creation)

	lease_until = add_to_date(now_datetime(), seconds=LEASE_SECONDS)
	for member in members:
		member.delivery.attempt_count = (member.delivery.attempt_count or 0) + 1
		frappe.db.set_value(
			DELIVERY,
			member.delivery.name,
			{"attempt_count": member.delivery.attempt_count, "next_attempt_at": lease_until},
			update_modified=False,
		)
	frappe.db.commit()
	return destination, members


def _lock_claimable(delivery_name):
	"""The locked delivery, or None when it is gone, final or leased (a live attempt owns it)."""
	if not frappe.db.exists(DELIVERY, delivery_name):
		return None
	delivery = frappe.get_doc(DELIVERY, delivery_name, for_update=True)
	leased = delivery.next_attempt_at and get_datetime(delivery.next_attempt_at) > now_datetime()
	if delivery.status not in _RETRYABLE_STATUSES or leased:
		return None
	return delivery


def _claimable_siblings(trigger, trigger_event, destination):
	"""Other due deliveries to this destination from the same correlation id (one encounter's
	records), as locked members. Each is re-checked after its lock, so one a concurrent job just
	claimed is skipped. At most `bundle_max_entries - 1`, oldest first."""
	if not trigger_event.correlation_id:
		return []
	room = (destination.bundle_max_entries or DEFAULT_BUNDLE_MAX_ENTRIES) - 1
	if room < 1:
		return []
	event_names = frappe.get_all(
		EVENT, filters={"correlation_id": trigger_event.correlation_id}, pluck="name"
	)
	names = frappe.get_all(
		DELIVERY,
		filters={
			"destination": destination.name,
			"sync_event": ["in", event_names],
			"status": ["in", _RETRYABLE_STATUSES],
			"name": ["!=", trigger.name],
		},
		pluck="name",
		order_by="creation asc",
		limit=room,
	)
	siblings = []
	for name in names:
		delivery = _lock_claimable(name)
		if delivery:
			siblings.append(_Member(delivery, frappe.get_doc(EVENT, delivery.sync_event)))
	return siblings


def _record(delivery, destination, attempt, bundle_id=None):
	values = {
		"last_error": attempt.error,
		# an Int column cannot be NULL: 0 reads as "no reply"
		"last_http_status": attempt.http_status or 0,
		"last_response_excerpt": attempt.response_excerpt,
		"bundle_id": bundle_id,
	}
	outcome = attempt.outcome
	if outcome == _DELIVERED:
		values.update(status="Delivered", delivered_at=now_datetime(), next_attempt_at=None)
	elif outcome == _RETRY and delivery.attempt_count <= (destination.max_retry_attempts or 0):
		delay = BACKOFF_SECONDS[min(delivery.attempt_count, len(BACKOFF_SECONDS)) - 1]
		values.update(status="Failed", next_attempt_at=add_to_date(now_datetime(), seconds=delay))
	else:
		values.update(status="Dead-lettered", next_attempt_at=None)
	frappe.db.set_value(DELIVERY, delivery.name, values)
	return values["status"]


def _request_id(destination, members):
	"""The id a destination sees for this request: the event's own id for a single resource, the
	Bundle's stable id (see bundle.bundle_id) for a Bundle."""
	if destination.delivery_mode == BUNDLE_MODE:
		return bundle.bundle_id([m.event.event_id for m in members])
	return members[0].event.event_id


def _url_and_body(destination, events, request_id):
	base = destination.base_url.rstrip("/")
	if destination.delivery_mode == BUNDLE_MODE:
		payload = bundle.build(events, destination.bundle_type or bundle.DEFAULT_BUNDLE_TYPE, request_id)
		return f"{base}/Bundle", json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
	[event] = events
	return f"{base}/{event.resource_type}", event.fhir_payload.encode()


def _post(destination, events, request_id):
	"""Returns an `Attempt` for one request carrying `events` (one resource, or a Bundle's worth).
	The error never carries a credential, the Authorization header, a URL or a traceback."""
	try:
		url, body = _url_and_body(destination, events, request_id)
	except ValueError as e:
		# a stored payload that is not JSON, or an unknown Bundle type: nothing a retry can fix
		return Attempt(_REJECTED, type(e).__name__)
	headers = {"Content-Type": _FHIR_JSON, "Accept": _FHIR_JSON}
	if destination.event_id_header_name:
		headers[destination.event_id_header_name] = request_id
	if destination.correlation_id_header_name and events[0].correlation_id:
		headers[destination.correlation_id_header_name] = events[0].correlation_id
	for row in destination.extra_headers:
		headers[row.header_name] = row.header_value

	try:
		request_kwargs = auth.apply_auth(
			destination,
			{
				"data": body,
				"headers": headers,
				"timeout": destination.timeout_seconds or 10,
				"allow_redirects": False,
			},
		)
	except auth.UnsupportedAuthType:
		return Attempt(_REJECTED, f"Unsupported auth type {destination.auth_type}")

	try:
		response = requests.post(url, **request_kwargs)
	except _UNSENDABLE as e:
		return Attempt(_REJECTED, type(e).__name__)
	except requests.RequestException as e:
		# timeout / connection refused / DNS: no answer at all, so worth retrying
		return Attempt(_RETRY, type(e).__name__)
	except Exception as e:
		# Anything else (e.g. UnicodeEncodeError from a non-latin-1 header value) is a request that
		# can never be sent as configured. Classify it rather than let the job die and the row be
		# re-picked forever.
		return Attempt(_REJECTED, type(e).__name__)
	code = response.status_code
	excerpt = _excerpt(response)
	if 200 <= code < 300:
		return Attempt(_DELIVERED, None, code, excerpt)
	error = f"HTTP {code} {response.reason or ''}".strip()
	return Attempt(_RETRY if code == 429 or code >= 500 else _REJECTED, error, code, excerpt)
