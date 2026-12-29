"""The inbound endpoint end to end, in process: authentication and validation, durable receipt, the
duplicate rules, the background state machine (fencing, per-handler isolation, retries, dead letter),
the guard that confines the sender's API user, and the operator actions.

Requests are real werkzeug Requests handed to `receive.handle`; handlers are registered by patching
`frappe.get_hooks` the way an installed app's hooks.py would. The processing job is run by hand, so the
tests decide when it happens."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from fhir_gateway.inbound import (
	EVENT,
	INBOUND_ROLE,
	PROCESSOR_USER,
	RUN,
	HandlerResult,
	guard,
	process,
	receive,
)
from fhir_gateway.tests._support import make_patient

PREFIX = "fhir_gateway.tests.test_inbound"
CALLS = []


def ok_handler(ctx):
	CALLS.append(("ok", ctx.event.name))
	return HandlerResult("OK", "Thing", "T-1", "made it")


def other_ok_handler(ctx):
	CALLS.append(("other", ctx.event.name))
	return HandlerResult("OK", "Thing", "T-2")


def failing_handler(ctx):
	CALLS.append(("failing", ctx.event.name))
	raise RuntimeError("boom")


def rejecting_handler(ctx):
	return HandlerResult("Rejected", message="no good")


def skipping_handler(ctx):
	return HandlerResult("Skipped")


def noop_handler(ctx):
	return HandlerResult("NoOp", message="nothing to do")


def _handlers(*paths, requires_patient=True):
	return {
		"ServiceRequest": [
			{"handler": f"{PREFIX}.{p}", "run_as": PROCESSOR_USER, "requires_patient": requires_patient}
			for p in paths
		]
	}


def _hooks(**registered):
	real = frappe.get_hooks

	def get_hooks(name=None, *args, **kwargs):
		return registered[name] if name in registered else real(name, *args, **kwargs)

	return patch("frappe.get_hooks", side_effect=get_hooks)


class InboundCase(unittest.TestCase):
	def setUp(self):
		CALLS.clear()
		self.suffix = uuid.uuid4().hex[:8]
		self.user = f"inbound-{self.suffix}@example.com"
		self.source_name = f"Test Source {self.suffix}"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": self.user,
				"first_name": "Inbound",
				"send_welcome_email": 0,
				"roles": [{"role": INBOUND_ROLE}],
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "FHIR Inbound Source",
				"source_name": self.source_name,
				"user": self.user,
				"allowed_resource_types": [
					{"resource_type": "ServiceRequest"},
					{"resource_type": "Communication"},
				],
			}
		).insert(ignore_permissions=True)
		self.patient = make_patient(first_name="Inbound Test")
		self.upid = frappe.db.get_value("Patient", self.patient.name, "uid")
		self._settings = {
			f: frappe.db.get_single_value("FHIR Sync Settings", f)
			for f in ("inbound_enabled", "inbound_mode", "inbound_rate_per_minute", "inbound_max_attempts")
		}
		for key, value in {
			"inbound_enabled": 1,
			"inbound_mode": "Async",
			"inbound_rate_per_minute": 0,
			"inbound_max_attempts": 3,
		}.items():
			frappe.db.set_single_value("FHIR Sync Settings", key, value)
		frappe.db.commit()
		enq = patch("fhir_gateway.inbound.receive.enqueue_processing")
		self.enqueued = enq.start()
		self.addCleanup(enq.stop)
		self.addCleanup(self._clean)
		had = hasattr(frappe.local, "request")
		previous = getattr(frappe.local, "request", None)
		self.addCleanup(self._restore_request, had, previous)

	def _clean(self):
		frappe.set_user("Administrator")
		names = frappe.get_all(EVENT, filters={"source": self.source_name}, pluck="name")
		frappe.db.delete(RUN, {"event": ["in", names or ["-"]]})
		frappe.db.delete(EVENT, {"name": ["in", names or ["-"]]})
		frappe.delete_doc("FHIR Inbound Source", self.source_name, force=True, ignore_permissions=True)
		frappe.delete_doc("User", self.user, force=True, ignore_permissions=True)
		frappe.delete_doc("Patient", self.patient.name, force=True, ignore_permissions=True)
		for key, value in self._settings.items():
			frappe.db.set_single_value("FHIR Sync Settings", key, value)
		frappe.db.delete("Error Log", {"method": ["like", "FHIR inbound%"]})
		frappe.db.commit()

	def _restore_request(self, had, previous):
		"""These tests build their own requests; leaving one behind breaks every later test that calls the router."""
		if had:
			frappe.local.request = previous
		elif hasattr(frappe.local, "request"):
			del frappe.local.request

	# ---- helpers
	def resource(self, **fields):
		resource = {
			"resourceType": "ServiceRequest",
			"id": f"sr-{uuid.uuid4().hex[:6]}",
			"status": "active",
			"subject": {"reference": f"Patient/{self.upid}"},
		}
		resource.update(fields)
		return resource

	def post(
		self,
		body=None,
		event_id=None,
		user=None,
		resource_type="ServiceRequest",
		content_type="application/fhir+json",
		headers=None,
		raw=None,
	):
		body = self.resource() if body is None else body
		data = raw if raw is not None else json.dumps(body)
		hdrs = {"X-Source-Event-Id": event_id or f"ev-{uuid.uuid4().hex[:8]}", **(headers or {})}
		hdrs = {k: v for k, v in hdrs.items() if v is not None}
		environ = EnvironBuilder(
			path=f"/fhir/{resource_type}", method="POST", data=data, content_type=content_type, headers=hdrs
		).get_environ()
		frappe.local.request = Request(environ)
		frappe.set_user(user or self.user)
		try:
			return receive.handle(resource_type)
		finally:
			frappe.set_user("Administrator")

	def status_of(self, response):
		return response.status_code

	def event(self, response):
		return json.loads(response.get_data())["id"]

	def events(self):
		return frappe.get_all(
			EVENT, filters={"source": self.source_name}, fields=["name", "status", "reject_reason", "patient"]
		)

	def run_job(self, event_name):
		process.process_event(event_name)
		return frappe.db.get_value(
			EVENT, event_name, ["status", "reject_reason", "attempt_count"], as_dict=True
		)

	def run_statuses(self, event_name):
		return {
			r.handler.rsplit(".", 1)[1]: r.status
			for r in frappe.get_all(RUN, filters={"event": event_name}, fields=["handler", "status"])
		}


class TestReceive(InboundCase):
	def test_disabled_answers_503(self):
		frappe.db.set_single_value("FHIR Sync Settings", "inbound_enabled", 0)
		self.assertEqual(self.post().status_code, 503)

	def test_authentication_and_authorisation(self):
		self.assertEqual(self.post(user="Guest").status_code, 401)
		self.assertEqual(self.post(user="Administrator").status_code, 403)  # not a source
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			self.assertEqual(
				self.post(resource_type="Patient", body={"resourceType": "Patient"}).status_code, 403
			)

	def test_request_validation(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			self.assertEqual(self.post(content_type="text/plain").status_code, 415)
			self.assertEqual(self.post(headers={"X-Source-Event-Id": "bad id!"}).status_code, 400)
			self.assertEqual(self.post(raw="{not json").status_code, 400)
			self.assertEqual(self.post(body={"resourceType": "Communication"}).status_code, 400)
			self.assertEqual(self.post(raw="[1,2]").status_code, 400)
		self.assertEqual(self.events(), [])  # nothing parseable and authenticated was stored

	def test_a_source_can_name_another_header_that_carries_its_event_id(self):
		delivery = {"X-Source-Event-Id": None, "X-CCE-Intelligence-Delivery-Id": str(uuid.uuid4())}
		body = self.resource()
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			self.assertEqual(self.post(body, headers=delivery).status_code, 400)  # not named by the source
			frappe.db.set_value(
				"FHIR Inbound Source", self.source_name, "event_id_header", "X-CCE-Intelligence-Delivery-Id"
			)
			accepted = self.post(body, headers=delivery)
			self.assertIn(accepted.status_code, (201, 202))
			self.assertIn(self.post(body, headers=delivery).status_code, (200, 202))  # the same delivery again
			# the standard header wins when a sender has both
			self.post(event_id="ours-1", headers={"X-CCE-Intelligence-Delivery-Id": "theirs-1"})
			# a source that names one still has to send one of the two
			self.assertEqual(self.post(headers={"X-Source-Event-Id": None}).status_code, 400)
		stored = frappe.get_all(EVENT, filters={"source": self.source_name}, pluck="source_event_id")
		self.assertEqual(sorted(stored), sorted([delivery["X-CCE-Intelligence-Delivery-Id"], "ours-1"]))

	def test_the_other_event_id_header_must_be_a_header_name(self):
		source = frappe.get_doc("FHIR Inbound Source", self.source_name)
		source.event_id_header = "X Delivery: Id"
		self.assertRaises(frappe.ValidationError, source.save, ignore_permissions=True)

	def test_the_alert_a_care_engine_really_sends_is_accepted(self):
		"""CCE's missed check-in alert: a CommunicationRequest without an id, posted to /fhir/Communication,
		with its own delivery id header."""
		source = frappe.get_doc("FHIR Inbound Source", self.source_name)
		source.append("allowed_resource_types", {"resource_type": "Communication"})
		source.event_id_header = "X-CCE-Intelligence-Delivery-Id"
		source.save(ignore_permissions=True)
		delivery = str(uuid.uuid4())
		alert = {
			"resourceType": "CommunicationRequest",
			"identifier": [{"system": "http://openphc.org/fhir/intelligence-delivery-id", "value": delivery}],
			"status": "active",
			"subject": {"type": "Patient", "identifier": {
				"system": "http://openphc.org/fhir/patient-upid", "value": self.upid}},
			"payload": [{"contentString": "PHC alerted: referred patient has not checked in"}],
		}
		handlers = {"Communication": _handlers("ok_handler")["ServiceRequest"]}
		with _hooks(fhir_inbound_handlers=handlers):
			response = self.post(alert, resource_type="Communication", headers={
				"X-Source-Event-Id": None, "X-CCE-Intelligence-Delivery-Id": delivery})
		self.assertIn(response.status_code, (201, 202))
		stored = frappe.db.get_value(EVENT, {"source": self.source_name}, ["resource_id", "status"], as_dict=True)
		self.assertEqual(stored.resource_id, delivery)

	def test_only_a_message_may_go_without_an_id_or_arrive_as_its_sibling(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			without_id = self.resource()
			del without_id["id"]
			self.assertEqual(self.post(without_id).status_code, 422)
			self.assertEqual(self.post(self.resource(resourceType="CommunicationRequest")).status_code, 400)

	def test_a_body_over_the_limit_is_refused(self):
		big = self.resource(note="x" * (receive.MAX_BODY_BYTES + 10))
		self.assertEqual(self.post(big).status_code, 413)

	def test_accepted_event_is_queued_with_a_run_per_handler_and_enqueued_after_commit(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler", "other_ok_handler")):
			response = self.post()
		self.assertEqual(response.status_code, 202)
		[event] = self.events()
		self.assertEqual((event.status, event.patient), ("Queued", self.patient.name))
		self.assertEqual(sorted(self.run_statuses(event.name)), ["ok_handler", "other_ok_handler"])
		self.enqueued.assert_called_once_with(event.name)

	def test_the_event_id_is_the_idempotency_key(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			first = self.post(event_id="same-id")
			second = self.post(event_id="same-id")
		self.assertEqual((first.status_code, second.status_code), (202, 202))
		self.assertEqual(len(self.events()), 1)
		self.assertEqual(self.event(first), self.event(second))

	def test_a_settled_duplicate_answers_200_with_the_current_status(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			first = self.post(event_id="dup-settled")
			self.run_job(self.event(first))
			again = self.post(event_id="dup-settled")
		self.assertEqual(again.status_code, 200)
		self.assertIn("Processed", json.loads(again.get_data())["issue"][0]["diagnostics"])
		self.assertEqual(len(CALLS), 1)  # never processed twice

	def test_a_failed_duplicate_is_requeued_once_due(self):
		with _hooks(fhir_inbound_handlers=_handlers("failing_handler")):
			event = self.event(self.post(event_id="dup-failed"))
			self.assertEqual(self.run_job(event).status, "Failed")
			frappe.db.set_value(EVENT, event, "next_attempt_at", add_to_date(now_datetime(), seconds=-1))
			self.enqueued.reset_mock()
			again = self.post(event_id="dup-failed")
		self.assertEqual(again.status_code, 202)
		self.assertEqual(frappe.db.get_value(EVENT, event, "status"), "Queued")
		self.enqueued.assert_called_once_with(event)

	def test_another_source_cannot_read_or_requeue_an_event(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			event = self.event(self.post(event_id="mine"))
		other = frappe._dict(name="Another Source")
		self.assertEqual(
			receive._duplicate(other, event, frappe.get_single("FHIR Sync Settings")).status_code, 409
		)

	def test_no_handler_is_accepted_and_unhandled(self):
		with _hooks(fhir_inbound_handlers={}):
			response = self.post()
		self.assertEqual(response.status_code, 202)
		self.assertEqual(self.events()[0].status, "Unhandled")

	def test_unknown_patient_is_a_404_that_can_be_retried_once_the_patient_exists(self):
		unknown = f"TEST-{uuid.uuid4()}"
		body = self.resource(subject={"reference": f"Patient/{unknown}"})
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			first = self.post(body, event_id="late-patient")
			self.assertEqual(first.status_code, 404)
			[event] = self.events()
			self.assertEqual((event.status, event.reject_reason), ("Rejected", "unknown_patient"))
			again = self.post(body, event_id="late-patient")
			self.assertEqual(again.status_code, 404)  # still unknown
			frappe.db.set_value("Patient", self.patient.name, "uid", unknown)
			ok = self.post(body, event_id="late-patient")
		self.assertEqual(ok.status_code, 202)
		self.assertEqual(frappe.db.get_value(EVENT, event.name, "status"), "Queued")
		self.assertEqual(len(self.events()), 1)

	def test_a_missing_subject_is_unprocessable_and_stored_as_evidence(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			response = self.post(self.resource(subject=None))
		self.assertEqual(response.status_code, 422)
		[event] = self.events()
		self.assertEqual((event.status, event.reject_reason), ("Rejected", "invalid_resource"))

	def test_a_patientless_type_needs_no_subject(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler", requires_patient=False)):
			response = self.post(self.resource(subject=None))
		self.assertEqual(response.status_code, 202)

	def test_the_rate_limit_answers_429(self):
		frappe.db.set_single_value("FHIR Sync Settings", "inbound_rate_per_minute", 2)
		frappe.cache.delete_keys("fhir_inbound_rate")
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			codes = [self.post().status_code for _ in range(4)]
		self.assertEqual(codes[:2], [202, 202])
		self.assertEqual(codes[2:], [429, 429])

	def test_a_cloudevent_is_unwrapped(self):
		frappe.db.set_value("FHIR Inbound Source", self.source_name, "wire_format", "cloudevent")
		envelope = {"specversion": "1.0", "id": "ce-1", "data": self.resource()}
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			response = self.post(envelope)
		self.assertEqual(response.status_code, 202)
		self.assertEqual(self.events()[0].patient, self.patient.name)


class TestProcess(InboundCase):
	def _queued(self, *handlers, event_id=None):
		with _hooks(fhir_inbound_handlers=_handlers(*handlers)):
			return self.event(self.post(event_id=event_id))

	def test_all_handlers_ok_is_processed_with_a_replay_deadline(self):
		event = self._queued("ok_handler", "other_ok_handler")
		self.assertEqual(self.run_job(event).status, "Processed")
		self.assertTrue(frappe.db.get_value(EVENT, event, "replay_until"))
		self.assertIn("Thing T-1", frappe.db.get_value(EVENT, event, "summary"))
		self.assertEqual({c[0] for c in CALLS}, {"ok", "other"})

	def test_one_failure_does_not_stop_the_others_and_only_the_failed_run_is_retried(self):
		event = self._queued("ok_handler", "failing_handler")
		result = self.run_job(event)
		self.assertEqual(result.status, "Failed")
		self.assertEqual(self.run_statuses(event), {"ok_handler": "OK", "failing_handler": "Failed"})
		self.assertTrue(frappe.db.get_value(EVENT, event, "next_attempt_at"))
		CALLS.clear()
		frappe.db.set_value(EVENT, event, "next_attempt_at", add_to_date(now_datetime(), seconds=-1))
		self.run_job(event)
		self.assertEqual([c[0] for c in CALLS], ["failing"])  # the OK handler was not run again

	def test_a_retry_that_is_not_due_does_nothing(self):
		event = self._queued("failing_handler")
		self.run_job(event)
		CALLS.clear()
		process.process_event(event)
		self.assertEqual(CALLS, [])

	def test_attempts_are_capped_and_the_event_is_dead_lettered_with_an_alert(self):
		event = self._queued("failing_handler")
		with patch("fhir_gateway.inbound.process.alerts.notify_inbound_dead_letter") as alert:
			for _ in range(3):
				frappe.db.set_value(EVENT, event, "next_attempt_at", add_to_date(now_datetime(), seconds=-1))
				result = self.run_job(event)
		self.assertEqual(result.status, "Dead-lettered")
		alert.assert_called_once()

	def test_a_rejection_is_terminal_unless_a_failure_is_still_retryable(self):
		event = self._queued("rejecting_handler")
		self.assertEqual(self.run_job(event).reject_reason, "handler_rejected")
		event2 = self._queued("rejecting_handler", "failing_handler")
		self.assertEqual(self.run_job(event2).status, "Failed")  # the failure wins while retries remain

	def test_an_event_nobody_claimed_is_unhandled_not_processed(self):
		event = self._queued("skipping_handler")
		result = self.run_job(event)
		self.assertEqual((result.status, result.reject_reason), ("Unhandled", "no_handler_claimed"))

	def test_a_noop_counts_as_processed(self):
		event = self._queued("noop_handler")
		self.assertEqual(self.run_job(event).status, "Processed")

	def test_a_handler_must_return_a_handler_result(self):
		with patch(f"{PREFIX}.ok_handler", return_value=None):
			event = self._queued("ok_handler")
			self.assertEqual(self.run_job(event).status, "Failed")

	def test_a_stale_worker_is_fenced_out(self):
		event = self._queued("ok_handler")
		run = frappe.get_all(RUN, filters={"event": event}, pluck="name")[0]
		frappe.db.set_value(EVENT, event, {"status": "Processing", "claim_token": "newer-worker"})
		frappe.db.commit()
		self.assertEqual(process._run_one(event, run, "stale-worker"), "lost")
		self.assertEqual(CALLS, [])
		self.assertEqual(frappe.db.get_value(RUN, run, "status"), "Pending")

	def test_a_failure_never_overwrites_a_result_another_worker_committed(self):
		event = self._queued("ok_handler")
		run = frappe.get_all(RUN, filters={"event": event}, pluck="name")[0]
		frappe.db.set_value(RUN, run, "status", "OK")
		frappe.db.set_value(EVENT, event, {"status": "Processing", "claim_token": "me"})
		frappe.db.commit()
		process._record_failure(event, run, "me", RuntimeError("late"))
		self.assertEqual(frappe.db.get_value(RUN, run, "status"), "OK")

	def test_a_finalise_by_a_stale_worker_changes_nothing(self):
		event = self._queued("ok_handler")
		frappe.db.set_value(EVENT, event, {"status": "Processing", "claim_token": "newer"})
		frappe.db.commit()
		process._finalise(event, "stale")
		self.assertEqual(frappe.db.get_value(EVENT, event, "status"), "Processing")

	def test_two_claims_cannot_both_win(self):
		event = self._queued("ok_handler")
		self.assertTrue(process._claim(event, "first"))
		self.assertFalse(process._claim(event, "second"))

	def test_inline_mode_runs_the_handlers_in_the_request(self):
		frappe.db.set_single_value("FHIR Sync Settings", "inbound_mode", "Inline")
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			response = self.post()
		self.assertEqual(response.status_code, 201)
		self.assertEqual(len(CALLS), 1)


class TestOperations(InboundCase):
	def test_reprocess_adds_runs_for_a_handler_registered_later(self):
		with _hooks(fhir_inbound_handlers={}):
			event = self.event(self.post())
		self.assertEqual(frappe.db.get_value(EVENT, event, "status"), "Unhandled")
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			process.reprocess(event)
			self.assertEqual(frappe.db.get_value(EVENT, event, "status"), "Queued")
			self.assertEqual(self.run_job(event).status, "Processed")

	def test_reprocess_is_refused_once_the_payload_is_gone(self):
		with _hooks(fhir_inbound_handlers={}):
			event = self.event(self.post())
		frappe.db.set_value(EVENT, event, "payload", None)
		with self.assertRaises(frappe.ValidationError):
			process.reprocess(event)

	def test_the_sweep_requeues_stuck_events_and_clears_expired_payloads(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			stuck = self.event(self.post())
			done = self.event(self.post())
		self.run_job(done)
		frappe.db.set_value(
			EVENT, stuck, "modified", add_to_date(now_datetime(), minutes=-10), update_modified=False
		)
		frappe.db.set_value(
			EVENT, done, "replay_until", add_to_date(now_datetime(), days=-1), update_modified=False
		)
		self.enqueued.reset_mock()
		process.sweep()
		self.enqueued.assert_any_call(stuck)
		self.assertFalse(frappe.db.get_value(EVENT, done, "payload"))
		self.assertTrue(frappe.db.get_value(EVENT, stuck, "payload"))

	def test_old_settled_events_are_deleted_runs_first(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			event = self.event(self.post())
		self.run_job(event)
		frappe.db.set_value(
			EVENT, event, "modified", add_to_date(now_datetime(), days=-100), update_modified=False
		)
		process.sweep()
		self.assertFalse(frappe.db.exists(EVENT, event))
		self.assertEqual(frappe.get_all(RUN, filters={"event": event}), [])

	def test_close_starts_the_payload_clock(self):
		with _hooks(fhir_inbound_handlers={}):
			event = self.event(self.post())
		frappe.set_user("Administrator")
		process.close(event, "fixed by hand")
		self.assertTrue(frappe.db.get_value(EVENT, event, "replay_until"))


class TestGuardAndSource(InboundCase):
	def _request(self, path="/fhir/ServiceRequest", method="POST", body=None):
		environ = EnvironBuilder(
			path=path, method=method, data=json.dumps(body or {}), content_type="application/json"
		).get_environ()
		frappe.local.request = Request(environ)
		frappe.local.form_dict = frappe._dict(body or {})

	def _guard(self, **kw):
		frappe.set_user(self.user)  # resets form_dict, so the request is built after it
		try:
			self._request(**kw)
			guard.validate_inbound_request()
		finally:
			frappe.set_user("Administrator")

	def test_the_fhir_route_is_allowed(self):
		self._guard()

	def test_every_other_route_method_and_the_cmd_bypass_are_refused(self):
		for kwargs in (
			{"path": "/api/method/frappe.ping"},
			{"path": "/api/v2/document/User"},
			{"path": "/fhir/ServiceRequest", "method": "GET"},
			{"path": "/fhir/ServiceRequest/abc"},
			{"path": "/fhir/ServiceRequest", "body": {"cmd": "ping"}},
		):
			with (
				self.subTest(**{k: str(v) for k, v in kwargs.items()}),
				self.assertRaises(frappe.PermissionError),
			):
				self._guard(**kwargs)

	def test_other_users_are_not_confined(self):
		frappe.set_user("Administrator")
		self._request(path="/api/method/frappe.ping")
		guard.validate_inbound_request()

	def test_a_source_user_may_hold_only_the_inbound_role(self):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": f"extra-{self.suffix}@example.com",
				"first_name": "Extra",
				"send_welcome_email": 0,
				"roles": [{"role": INBOUND_ROLE}, {"role": "System Manager"}],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc, "User", f"extra-{self.suffix}@example.com", force=True, ignore_permissions=True
		)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "FHIR Inbound Source",
					"source_name": f"Bad {self.suffix}",
					"user": f"extra-{self.suffix}@example.com",
				}
			).insert(ignore_permissions=True)

	def test_the_processor_user_and_roles_exist(self):
		self.assertTrue(frappe.db.exists("User", PROCESSOR_USER))
		self.assertIn("FHIR Inbound Processor", frappe.get_roles(PROCESSOR_USER))


class TestSubjectUpid(unittest.TestCase):
	def test_a_resource_with_a_subject_reference_or_identifier(self):
		from fhir_gateway.inbound import adapters

		self.assertEqual(adapters.subject_upid({"subject": {"reference": "Patient/U1"}}), "U1")
		self.assertEqual(adapters.subject_upid({"subject": {"identifier": {"value": "U2"}}}), "U2")
		self.assertIsNone(adapters.subject_upid({"resourceType": "Observation"}))

	def test_an_appointment_takes_the_upid_from_its_patient_participant(self):
		from fhir_gateway.inbound import adapters

		location = {"actor": {"reference": "Location/Clinic A"}}
		by_reference = {"actor": {"reference": "Patient/U3"}}
		by_identifier = {"actor": {"type": "Patient", "identifier": {"value": "U4"}}}
		for participant, upid in ((by_reference, "U3"), (by_identifier, "U4")):
			resource = {"resourceType": "Appointment", "participant": [location, participant]}
			self.assertEqual(adapters.subject_upid(resource), upid)
		self.assertIsNone(adapters.subject_upid({"resourceType": "Appointment", "participant": [location]}))
		with_subject = {"resourceType": "Appointment", "subject": {"reference": "Patient/X"}}
		self.assertIsNone(adapters.subject_upid(with_subject))
