"""Inbound: settings that are NULL on an existing site, handler isolation and identity, and retention."""

import json
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from fhir_gateway.inbound import EVENT, INBOUND_ROLE, PROCESSOR_USER, RUN, HandlerResult, process
from fhir_gateway.tests.test_inbound import InboundCase, _hooks

PREFIX = "fhir_gateway.tests.test_inbound_state"
SEEN = []
MARK = "inbound-state-test"


def ok(ctx):
	SEEN.append(("ok", ctx.event.name))
	return HandlerResult("OK", "Thing", "T-ok", "fine")


def second_ok(ctx):
	SEEN.append(("second_ok", ctx.event.name))
	return HandlerResult("OK", "Thing", "T-2")


def skip(ctx):
	SEEN.append(("skip", ctx.event.name))
	return HandlerResult("Skipped")


def reject(ctx):
	return HandlerResult("Rejected", message="no")


def fail(ctx):
	SEEN.append(("fail", ctx.event.name))
	raise RuntimeError("boom")


def zeta(ctx):
	SEEN.append(("zeta", ctx.event.name))
	return HandlerResult("OK")


def alpha(ctx):
	SEEN.append(("alpha", ctx.event.name))
	return HandlerResult("OK")


def whoami(ctx):
	SEEN.append(("user", frappe.session.user))
	return HandlerResult("OK")


def whoami_then_fail(ctx):
	SEEN.append(("user", frappe.session.user))
	raise ValueError("after noting the user")


def sees_context(ctx):
	SEEN.append(
		("ctx", ctx.patient, ctx.resource.get("id"), ctx.resource_type, ctx.source.name, ctx.event.name)
	)
	return HandlerResult("OK")


def todo_then_ok(ctx):
	frappe.get_doc({"doctype": "Note", "title": f"{MARK} kept {uuid.uuid4().hex[:6]}"}).insert(
		ignore_permissions=True
	)
	return HandlerResult("OK", "Note", "x")


def todo_then_raise(ctx):
	frappe.get_doc({"doctype": "Note", "title": f"{MARK} lost {uuid.uuid4().hex[:6]}"}).insert(
		ignore_permissions=True
	)
	raise RuntimeError("after writing")


def todo_then_bad_result(ctx):
	frappe.get_doc({"doctype": "Note", "title": f"{MARK} bad result {uuid.uuid4().hex[:6]}"}).insert(
		ignore_permissions=True
	)
	return "not a HandlerResult"


def make_role(ctx):
	frappe.get_doc({"doctype": "Role", "role_name": f"{MARK} {ctx.event.name[:8]}"}).insert()
	return HandlerResult("OK")


def _registered(*entries):
	"""entries: (function name, run_as or None)"""
	return {
		"ServiceRequest": [
			{"handler": f"{PREFIX}.{name}", "run_as": run_as or PROCESSOR_USER, "requires_patient": True}
			for name, run_as in entries
		]
	}


class StateCase(InboundCase):
	SETTINGS = (
		"payload_retention_days",
		"inbound_retention_days",
		"unknown_patient_window_hours",
		"inbound_max_attempts",
		"inbound_rate_per_minute",
		"inbound_mode",
	)

	def setUp(self):
		super().setUp()
		SEEN.clear()
		self.addCleanup(self._clean_notes)

	def _clean_notes(self):
		frappe.db.rollback()
		frappe.db.delete("Note", {"title": ["like", f"{MARK}%"]})
		for role in frappe.get_all("Role", filters={"role_name": ["like", f"{MARK}%"]}, pluck="name"):
			frappe.delete_doc("Role", role, force=True, ignore_permissions=True)
		frappe.db.commit()

	def clear_setting(self, field):
		"""What an existing site has for a field added after its Single was last saved: no value at all."""
		saved = frappe.db.sql(
			"select value from tabSingles where doctype='FHIR Sync Settings' and field=%s", field
		)
		frappe.db.sql("delete from tabSingles where doctype='FHIR Sync Settings' and field=%s", field)
		frappe.clear_document_cache("FHIR Sync Settings")
		frappe.db.commit()
		self.addCleanup(self._restore_setting, field, saved[0][0] if saved else None)
		self.assertIsNone(frappe.get_single("FHIR Sync Settings").get(field))

	def _restore_setting(self, field, value):
		frappe.db.sql("delete from tabSingles where doctype='FHIR Sync Settings' and field=%s", field)
		if value is not None:
			frappe.db.sql(
				"insert into tabSingles (doctype, field, value) values ('FHIR Sync Settings', %s, %s)",
				(field, value),
			)
		frappe.clear_document_cache("FHIR Sync Settings")
		frappe.db.commit()

	def queued(self, *entries, event_id=None):
		with _hooks(fhir_inbound_handlers=_registered(*entries)):
			response = self.post(event_id=event_id)
		self.assertEqual(response.status_code, 202, response.get_data())
		return self.event(response)

	def make_due(self, event):
		frappe.db.set_value(EVENT, event, "next_attempt_at", add_to_date(now_datetime(), seconds=-1))


class TestNullSettings(StateCase):
	def test_a_null_max_attempts_means_six_not_one(self):
		self.clear_setting("inbound_max_attempts")
		event = self.queued(("fail", None))
		statuses = []
		for _ in range(6):
			self.make_due(event)
			statuses.append(self.run_job(event).status)
		self.assertEqual(statuses, ["Failed"] * 5 + ["Dead-lettered"])

	def test_a_null_payload_retention_means_seven_days(self):
		self.clear_setting("payload_retention_days")
		event = self.queued(("ok", None))
		self.run_job(event)
		replay = frappe.db.get_value(EVENT, event, "replay_until")
		self.assertAlmostEqual((replay - now_datetime()).total_seconds(), 7 * 86400, delta=300)

	def test_a_null_unknown_patient_window_means_seventy_two_hours(self):
		self.clear_setting("unknown_patient_window_hours")
		unknown = f"TEST-{uuid.uuid4()}"
		body = self.resource(subject={"reference": f"Patient/{unknown}"})
		with _hooks(fhir_inbound_handlers=_registered(("ok", None))):
			self.assertEqual(self.post(body, event_id="inside").status_code, 404)
			self.assertEqual(self.post(body, event_id="outside").status_code, 404)
			by_id = {e.name: e for e in self.events()}
			names = {}
			for event_id, hours in (("inside", 71), ("outside", 73)):
				name = next(n for n in by_id if frappe.db.get_value(EVENT, n, "source_event_id") == event_id)
				names[event_id] = name
				frappe.db.set_value(EVENT, name, "received_at", add_to_date(now_datetime(), hours=-hours))
			frappe.db.set_value("Patient", self.patient.name, "uid", unknown)
			self.assertEqual(self.post(body, event_id="inside").status_code, 202)
			self.assertEqual(self.post(body, event_id="outside").status_code, 200)
		self.assertEqual(frappe.db.get_value(EVENT, names["inside"], "status"), "Queued")
		self.assertEqual(frappe.db.get_value(EVENT, names["outside"], "status"), "Rejected")

	def test_null_rate_mode_and_retention_fall_back_to_their_defaults(self):
		for field in ("inbound_rate_per_minute", "inbound_mode", "inbound_retention_days"):
			self.clear_setting(field)
		with _hooks(fhir_inbound_handlers=_registered(("ok", None))):
			codes = [self.post().status_code for _ in range(4)]
		self.assertEqual(codes, [202] * 4)  # not throttled to 0 and not run inline
		event = self.events()[0].name
		self.run_job(event)
		frappe.db.set_value(
			EVENT, event, "modified", add_to_date(now_datetime(), days=-89), update_modified=False
		)
		process._delete_old(now_datetime())
		self.assertTrue(frappe.db.exists(EVENT, event))  # 89 days < the default 90
		frappe.db.set_value(
			EVENT, event, "modified", add_to_date(now_datetime(), days=-91), update_modified=False
		)
		process._delete_old(now_datetime())
		self.assertFalse(frappe.db.exists(EVENT, event))

	def test_inbound_disabled_stores_nothing_and_does_not_enqueue(self):
		frappe.db.set_single_value("FHIR Sync Settings", "inbound_enabled", 0)
		with _hooks(fhir_inbound_handlers=_registered(("ok", None))):
			for user in (self.user, "Guest"):
				self.assertEqual(self.post(user=user).status_code, 503)
		self.assertEqual(self.events(), [])
		self.enqueued.assert_not_called()


class TestHandlers(StateCase):
	def test_a_handler_runs_as_its_run_as_user_and_the_session_user_is_restored(self):
		event = self.queued(("whoami", "Administrator"))
		frappe.set_user(self.user)
		try:
			self.run_job(event)
			self.assertEqual(frappe.session.user, self.user)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(SEEN, [("user", "Administrator")])

	def test_the_default_run_as_is_the_service_user(self):
		event = self.queued(("whoami", None))
		self.run_job(event)
		self.assertEqual(SEEN, [("user", PROCESSOR_USER)])

	def test_the_session_user_is_restored_when_a_handler_raises(self):
		event = self.queued(("whoami_then_fail", "Administrator"))
		frappe.set_user(self.user)
		try:
			self.assertEqual(self.run_job(event).status, "Failed")
			self.assertEqual(frappe.session.user, self.user)
		finally:
			frappe.set_user("Administrator")

	def test_run_as_is_enforced_by_permissions_not_just_recorded(self):
		event = self.queued(("make_role", self.user))  # the inbound role may not create a Role
		self.assertEqual(self.run_job(event).status, "Failed")
		self.assertIn("PermissionError", frappe.db.get_value(RUN, {"event": event}, "message"))
		self.assertFalse(frappe.db.exists("Role", {"role_name": ["like", f"{MARK}%"]}))

	def test_the_handler_gets_the_parsed_resource_patient_and_source(self):
		event = self.queued(("sees_context", None))
		self.run_job(event)
		[seen] = SEEN
		self.assertEqual(seen[1], self.patient.name)
		self.assertEqual(
			seen[2:],
			(
				json.loads(frappe.db.get_value(EVENT, event, "payload"))["id"],
				"ServiceRequest",
				self.source_name,
				event,
			),
		)

	def test_a_handler_that_writes_then_raises_is_rolled_back_but_earlier_handlers_are_kept(self):
		event = self.queued(("todo_then_ok", None), ("todo_then_raise", None))
		self.assertEqual(self.run_job(event).status, "Failed")
		runs = frappe.get_all(
			RUN, filters={"event": event}, fields=["handler", "status", "message", "creation"]
		)
		frappe.db.rollback()
		titles = frappe.get_all("Note", filters={"title": ["like", f"{MARK}%"]}, pluck="title")
		self.assertEqual(len(titles), 1, runs)
		self.assertTrue(titles[0].startswith(f"{MARK} kept"), titles)
		self.assertEqual(self.run_statuses(event), {"todo_then_ok": "OK", "todo_then_raise": "Failed"})

	def test_a_handler_that_writes_then_returns_garbage_is_rolled_back(self):
		event = self.queued(("todo_then_bad_result", None))
		self.assertEqual(self.run_job(event).status, "Failed")
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Note", {"title": ["like", f"{MARK} bad result%"]}))

	def test_handlers_run_in_registration_order(self):
		event = self.queued(("zeta", None), ("alpha", None))
		self.run_job(event)
		self.assertEqual([s[0] for s in SEEN], ["zeta", "alpha"])

	def test_a_skip_beside_an_ok_is_processed_and_the_summary_names_only_the_ok(self):
		event = self.queued(("skip", None), ("ok", None))
		result = self.run_job(event)
		self.assertEqual(result.status, "Processed")
		self.assertEqual(frappe.db.get_value(EVENT, event, "summary"), "Thing T-ok")
		self.assertEqual(self.run_statuses(event), {"skip": "Skipped", "ok": "OK"})

	def test_a_rejection_beside_an_ok_is_rejected_and_the_ok_stays_done(self):
		event = self.queued(("ok", None), ("reject", None))
		result = self.run_job(event)
		self.assertEqual((result.status, result.reject_reason), ("Rejected", "handler_rejected"))
		self.assertEqual(self.run_statuses(event), {"ok": "OK", "reject": "Rejected"})

	def test_a_settled_event_is_never_run_again(self):
		event = self.queued(("ok", None))
		self.run_job(event)
		SEEN.clear()
		process.process_event(event)
		self.assertEqual(SEEN, [])


def _insert_events(source, count, **values):
	"""Raw rows, 1000s of them cheaply. Returns their names."""
	stamp = now_datetime()
	names = [f"bulk-{uuid.uuid4().hex}" for _ in range(count)]
	fields = [
		"name", "creation", "modified", "modified_by", "owner", "docstatus", "idx", "event_hash", "source",
		"source_event_id", "resource_type", "status", "received_at", "payload", "replay_until",
	]  # fmt: skip
	rows = [
		[
			n, stamp, values.get("modified", stamp), "Administrator", "Administrator", 0, 0, n, source,
			n[:60], "ServiceRequest", values.get("status", "Processed"), stamp, '{"a": 1}',
			values.get("replay_until"),
		]
		for n in names
	]  # fmt: skip
	frappe.db.bulk_insert(EVENT, fields, rows)
	return names


class TestRetention(StateCase):
	def _payload(self, name):
		return frappe.db.get_value(EVENT, name, "payload")

	def test_nulling_payloads_only_touches_settled_events_whose_replay_deadline_has_passed(self):
		past, future = add_to_date(now_datetime(), days=-1), add_to_date(now_datetime(), days=1)
		expired = _insert_events(self.source_name, 1, replay_until=past)[0]
		unexpired = _insert_events(self.source_name, 1, replay_until=future)[0]
		unresolved = {
			status: _insert_events(self.source_name, 1, status=status)[0]
			for status in (
				"Received",
				"Queued",
				"Processing",
				"Failed",
				"Dead-lettered",
				"Rejected",
				"Unhandled",
			)
		}
		frappe.db.commit()
		process._null_expired_payloads(now_datetime())
		frappe.db.rollback()
		self.assertFalse(self._payload(expired))
		self.assertTrue(self._payload(unexpired))
		for status, name in unresolved.items():
			self.assertTrue(
				self._payload(name), f"payload of a {status} event with no replay deadline was cleared"
			)

	def test_nulling_payloads_works_through_more_than_one_chunk(self):
		past = add_to_date(now_datetime(), days=-1)
		names = _insert_events(self.source_name, 1005, replay_until=past)
		frappe.db.commit()
		process._null_expired_payloads(now_datetime())
		frappe.db.rollback()
		left = frappe.db.count(EVENT, {"name": ["in", names], "payload": ["is", "set"]})
		self.assertEqual(left, 0)

	def test_nulling_payloads_stops_cleanly_at_exactly_one_full_chunk(self):
		past = add_to_date(now_datetime(), days=-1)
		names = _insert_events(self.source_name, 1000, replay_until=past)
		frappe.db.commit()
		process._null_expired_payloads(now_datetime())
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(EVENT, {"name": ["in", names], "payload": ["is", "set"]}), 0)

	def test_deleting_old_events_works_through_more_than_one_chunk_and_spares_the_unsettled(self):
		old = add_to_date(now_datetime(), days=-200)
		settled = _insert_events(self.source_name, 1005, modified=old)
		stuck = _insert_events(self.source_name, 1, modified=old, status="Failed")[0]
		recent = _insert_events(self.source_name, 1)[0]
		frappe.db.commit()
		process._delete_old(now_datetime())
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(EVENT, {"name": ["in", settled]}), 0)
		self.assertTrue(frappe.db.exists(EVENT, stuck), "an unsettled event was deleted by age")
		self.assertTrue(frappe.db.exists(EVENT, recent))

	def test_runs_are_deleted_before_their_events(self):
		with _hooks(fhir_inbound_handlers=_registered(("ok", None), ("second_ok", None))):
			event = self.event(self.post())
		self.run_job(event)
		frappe.db.set_value(
			EVENT, event, "modified", add_to_date(now_datetime(), days=-200), update_modified=False
		)
		frappe.db.commit()
		order = []
		real_delete = frappe.db.delete

		def delete(doctype, *args, **kwargs):
			order.append(doctype)
			return real_delete(doctype, *args, **kwargs)

		with patch.object(frappe.db, "delete", side_effect=delete):
			process._delete_old(now_datetime())
		self.assertEqual(order[:2], [RUN, EVENT])
		self.assertEqual(frappe.get_all(RUN, filters={"event": event}), [])

	def test_sweep_leaves_a_dead_lettered_event_and_its_payload_alone(self):
		event = self.queued(("fail", None))
		with patch("fhir_gateway.inbound.process.alerts.notify_inbound_dead_letter"):
			frappe.db.set_single_value("FHIR Sync Settings", "inbound_max_attempts", 1)
			self.make_due(event)
			self.assertEqual(self.run_job(event).status, "Dead-lettered")
		process.sweep()
		self.assertTrue(self._payload(event))
		self.assertEqual(frappe.db.get_value(EVENT, event, "status"), "Dead-lettered")
