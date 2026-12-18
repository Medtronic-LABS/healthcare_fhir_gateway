"""Real concurrency for the inbound state machine: worker threads, each with its own database
connection, racing the same event. The fencing claims in `process.py` and the duplicate handling in
`receive.py` are only worth anything if they hold here, not just in sequential calls."""

import threading
import time
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from fhir_gateway.inbound import EVENT, RUN, HandlerResult, process
from fhir_gateway.tests._inbound_support import SiteThread, post_event
from fhir_gateway.tests.test_inbound import InboundCase, _handlers, _hooks

PREFIX = "fhir_gateway.tests.test_inbound_concurrency"
CALLS = []
IN_HANDLER = threading.Event()


def _who():
	return threading.current_thread().name


def slow_handler(ctx):
	CALLS.append(("slow", _who()))
	time.sleep(0.8)
	return HandlerResult("OK", "Thing", "T-1")


def gate_handler(ctx):
	CALLS.append(("gate", _who()))
	IN_HANDLER.set()
	time.sleep(1.2)  # holds the event row lock the whole time
	return HandlerResult("OK", "Thing", "T-gate")


def second_handler(ctx):
	CALLS.append(("second", _who()))
	return HandlerResult("OK", "Thing", "T-second")


def _rewrite(registered):
	for entry in registered["ServiceRequest"]:
		entry["handler"] = entry["handler"].replace("fhir_gateway.tests.test_inbound.", f"{PREFIX}.")
	return registered


def hooks_for(*names):
	return _hooks(fhir_inbound_handlers=_rewrite(_handlers(*names)))


class ConcurrencyCase(InboundCase):
	def setUp(self):
		super().setUp()
		CALLS.clear()
		IN_HANDLER.clear()

	def queued_event(self, *handler_names, event_id=None):
		with hooks_for(*handler_names):
			response = self.post(event_id=event_id)
		frappe.db.commit()
		return self.event(response)

	def row(self, event, *fields):
		frappe.db.rollback()  # leave this connection's old snapshot
		return frappe.db.get_value(EVENT, event, list(fields), as_dict=True)


class TestRacingWorkers(ConcurrencyCase):
	def test_only_one_of_four_workers_racing_one_event_runs_the_handler(self):
		event = self.queued_event("slow_handler")
		barrier = threading.Barrier(4)

		def work():
			barrier.wait(10)
			process.process_event(event)

		threads = [SiteThread(work, name=f"W{i}").start() for i in range(4)]
		for t in threads:
			t.join()
		self.assertEqual([c[0] for c in CALLS], ["slow"], CALLS)
		row = self.row(event, "status", "claim_generation", "claim_token", "attempt_count")
		self.assertEqual(row.status, "Processed")
		self.assertEqual(row.claim_generation, 1)  # exactly one claim ever won
		self.assertFalse(row.claim_token)
		self.assertEqual(self.run_statuses(event), {"slow_handler": "OK"})

	def test_racing_the_claim_query_has_exactly_one_winner(self):
		for prepare in ("queued", "failed_due", "lease_expired"):
			with self.subTest(prepare):
				event = self.queued_event("slow_handler")
				if prepare == "failed_due":
					frappe.db.set_value(
						EVENT,
						event,
						{"status": "Failed", "next_attempt_at": add_to_date(now_datetime(), seconds=-5)},
					)
				elif prepare == "lease_expired":
					frappe.db.set_value(
						EVENT,
						event,
						{
							"status": "Processing",
							"claim_token": "dead-worker",
							"claimed_until": add_to_date(now_datetime(), minutes=-1),
						},
					)
				frappe.db.commit()
				barrier = threading.Barrier(8)

				def claim(i):
					barrier.wait(10)
					return process._claim(event, f"token-{i}")

				threads = [SiteThread(claim, i, name=f"C{i}").start() for i in range(8)]
				results = [t.join() for t in threads]
				self.assertEqual(results.count(True), 1, results)
				token = self.row(event, "claim_token").claim_token
				self.assertEqual(token, f"token-{results.index(True)}")

	def test_a_failed_event_that_is_not_due_cannot_be_claimed_by_any_worker(self):
		event = self.queued_event("slow_handler")
		frappe.db.set_value(
			EVENT, event, {"status": "Failed", "next_attempt_at": add_to_date(now_datetime(), minutes=10)}
		)
		frappe.db.commit()
		threads = [SiteThread(process._claim, event, f"t{i}", name=f"C{i}").start() for i in range(4)]
		self.assertEqual([t.join() for t in threads], [False] * 4)


class TestLeaseExpiry(ConcurrencyCase):
	def test_a_reclaimer_waits_for_the_slow_worker_then_the_slow_worker_is_fenced_out(self):
		event = self.queued_event("gate_handler", "second_handler")
		real_run_one, real_claim = process._run_one, process._claim
		b_done = threading.Event()
		seen = {"a_results": [], "b_claim_seconds": None}

		def run_one(*args):
			if _who() == "A" and len(seen["a_results"]) == 1:
				# worker A's next handler transaction starts only once B reclaimed and finished
				self.assertTrue(b_done.wait(30))
			result = real_run_one(*args)
			if _who() == "A":
				seen["a_results"].append(result)
			return result

		def claim(name, token):
			started = time.monotonic()
			won = real_claim(name, token)
			if _who() == "B":
				seen["b_claim_seconds"] = time.monotonic() - started
			return won

		def worker_b():
			try:
				process.process_event(event)
			finally:
				b_done.set()

		# A's lease is born expired, so B may reclaim as soon as A's row lock is released
		with (
			patch.object(process, "LEASE_MINUTES", -1),
			patch.object(process, "_run_one", side_effect=run_one),
			patch.object(process, "_claim", side_effect=claim),
		):
			a = SiteThread(process.process_event, event, name="A").start()
			self.assertTrue(IN_HANDLER.wait(20), "worker A never reached its handler")
			b = SiteThread(worker_b, name="B").start()
			a.join()
			b.join()
		self.assertGreater(seen["b_claim_seconds"], 0.5, "B reclaimed without waiting for A's row lock")
		self.assertEqual(seen["a_results"], ["ok", "lost"])
		self.assertEqual(CALLS, [("gate", "A"), ("second", "B")])  # nothing ran twice
		row = self.row(event, "status", "claim_token", "claim_generation")
		self.assertEqual((row.status, row.claim_token), ("Processed", None))
		self.assertEqual(row.claim_generation, 2)
		self.assertEqual(self.run_statuses(event), {"gate_handler": "OK", "second_handler": "OK"})


class TestRacingRequests(ConcurrencyCase):
	def test_two_requests_for_one_event_id_make_one_event_and_never_a_500(self):
		with hooks_for("slow_handler"):
			for attempt in range(5):
				event_id = f"race-{attempt}-{uuid.uuid4().hex[:6]}"
				body = self.resource()
				barrier = threading.Barrier(2)

				def send():
					barrier.wait(10)
					return post_event(self.user, "ServiceRequest", body, event_id)

				threads = [SiteThread(send, name=f"P{i}").start() for i in range(2)]
				codes = sorted(t.join() for t in threads)
				self.assertTrue(set(codes) <= {200, 202}, f"{event_id}: {codes}")
				frappe.db.rollback()
				rows = frappe.get_all(
					EVENT, filters={"source_event_id": event_id, "source": self.source_name}
				)
				self.assertEqual(len(rows), 1, event_id)
				self.assertEqual(
					len(frappe.get_all(RUN, filters={"event": rows[0].name})), 1, "one run per handler"
				)
				self.assertEqual(frappe.db.get_value(EVENT, rows[0].name, "status"), "Queued")
