"""Bundle-mode delivery (sync/dispatcher.py): deliveries to one destination that share a correlation
id travel in one request, share its outcome, and raise one dead-letter alert. Real loopback HTTP
servers, same as test_sync_dispatcher.py."""

import json
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from fhir_gateway.sync import alerts, dispatcher
from fhir_gateway.tests._support import LoopbackServer, make_sync_destination

TYPES = ["Encounter", "Condition", "Observation"]


class TestBundleDelivery(unittest.TestCase):
	def setUp(self):
		self._destinations = []
		self._events = []

	def tearDown(self):
		for event in self._events:
			frappe.db.delete("FHIR Sync Delivery", {"sync_event": event})
			frappe.db.delete("FHIR Sync Event", {"name": event})
		for name in self._destinations:
			frappe.delete_doc("FHIR Sync Destination", name, ignore_permissions=True, force=True)
		frappe.db.delete("Error Log", {"method": ["like", "FHIR sync%"]})
		frappe.db.commit()

	def _destination(self, base_url, **fields):
		fields.setdefault("delivery_mode", "Bundle")
		destination = make_sync_destination(
			destination_name=f"Bundle Test {uuid.uuid4().hex[:8]}",
			base_url=base_url,
			resource_types=TYPES,
			**fields,
		)
		self._destinations.append(destination.name)
		return destination.name

	def _delivery(self, destination, resource_type="Encounter", correlation_id="corr-A", **delivery):
		event_id = str(uuid.uuid4())
		payload = {"resourceType": resource_type, "id": f"{resource_type}-{event_id[:6]}"}
		frappe.get_doc(
			{
				"doctype": "FHIR Sync Event",
				"event_id": event_id,
				"correlation_id": correlation_id,
				"resource_type": resource_type,
				"source_doctype": "Patient Encounter",
				"source_name": "HLC-ENC-TEST",
				"fhir_payload": json.dumps(payload),
			}
		).insert(ignore_permissions=True)
		self._events.append(event_id)
		values = {
			"doctype": "FHIR Sync Delivery",
			"sync_event": event_id,
			"destination": destination,
			"status": "Pending",
			"next_attempt_at": now_datetime(),
		}
		values.update(delivery)
		return frappe.get_doc(values).insert(ignore_permissions=True).name

	def _group(self, destination, count=3, **delivery):
		return [self._delivery(destination, TYPES[i % len(TYPES)], **delivery) for i in range(count)]

	def _reload(self, name):
		return frappe.get_doc("FHIR Sync Delivery", name)

	def test_a_correlated_group_goes_out_as_one_bundle(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(server.url)
			names = self._group(destination)
			dispatcher.attempt_delivery(names[1])  # any member claims the whole group

		[request] = server.requests
		self.assertEqual(request["path"], "/Bundle")
		body = json.loads(request["body"])
		self.assertEqual((body["resourceType"], body["type"]), ("Bundle", "transaction"))
		self.assertEqual([e["resource"]["resourceType"] for e in body["entry"]], TYPES)
		self.assertEqual(request["headers"]["X-Source-Event-Id"], body["id"])
		self.assertEqual(request["headers"]["X-Correlation-Id"], "corr-A")
		for name in names:
			delivery = self._reload(name)
			self.assertEqual((delivery.status, delivery.attempt_count), ("Delivered", 1))
			self.assertEqual(delivery.bundle_id, body["id"])
			self.assertEqual(delivery.last_http_status, 200)

	def test_one_failure_outcome_applies_to_every_member(self):
		with LoopbackServer([500]) as server:
			destination = self._destination(server.url)
			names = self._group(destination)
			dispatcher.attempt_delivery(names[0])

		self.assertEqual(len(server.requests), 1)
		deliveries = [self._reload(n) for n in names]
		self.assertEqual({d.status for d in deliveries}, {"Failed"})
		self.assertEqual({d.attempt_count for d in deliveries}, {1})
		self.assertEqual({d.last_http_status for d in deliveries}, {500})
		self.assertTrue(all(d.next_attempt_at for d in deliveries))

	def test_other_correlation_ids_and_other_destinations_stay_out(self):
		with LoopbackServer([200]) as server, LoopbackServer([200]) as other_server:
			destination = self._destination(server.url)
			elsewhere = self._destination(other_server.url)
			grouped = self._group(destination, 2)
			other_encounter = self._delivery(destination, correlation_id="corr-B")
			other_destination = self._delivery(elsewhere)
			dispatcher.attempt_delivery(grouped[0])

		[request] = server.requests
		self.assertEqual(len(json.loads(request["body"])["entry"]), 2)
		self.assertEqual(self._reload(other_encounter).status, "Pending")
		self.assertEqual(self._reload(other_destination).status, "Pending")
		self.assertEqual(other_server.requests, [])

	def test_delivered_and_leased_siblings_are_not_sent_again(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(server.url)
			trigger, delivered, leased = self._group(destination)
			frappe.db.set_value("FHIR Sync Delivery", delivered, "status", "Delivered")
			frappe.db.set_value("FHIR Sync Delivery", leased, "next_attempt_at", add_to_date(None, minutes=5))
			dispatcher.attempt_delivery(trigger)

		[request] = server.requests
		self.assertEqual(len(json.loads(request["body"])["entry"]), 1)
		self.assertEqual(self._reload(leased).attempt_count, 0)

	def test_a_group_larger_than_the_cap_is_sent_as_several_bundles(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(server.url, bundle_max_entries=2)
			names = self._group(destination, 3)
			dispatcher.attempt_delivery(names[0])
			dispatcher.attempt_delivery(names[2])  # left over after the first Bundle

		sizes = [len(json.loads(r["body"])["entry"]) for r in server.requests]
		self.assertEqual(sizes, [2, 1])
		self.assertEqual({self._reload(n).status for n in names}, {"Delivered"})
		first, second = (json.loads(r["body"])["id"] for r in server.requests)
		self.assertNotEqual(first, second)

	def test_a_dead_lettered_bundle_raises_one_alert(self):
		with LoopbackServer([401]) as server, LoopbackServer([200]) as alert:
			destination = self._destination(server.url)
			names = self._group(destination)
			with patch.object(alerts, "alert_webhook_url", return_value=alert.url):
				dispatcher.attempt_delivery(names[0])

		self.assertEqual({self._reload(n).status for n in names}, {"Dead-lettered"})
		[alert_request] = alert.requests
		text = json.loads(alert_request["body"])["text"]
		self.assertIn("(+2 more in the same Bundle)", text)

	def test_single_resource_mode_still_sends_one_resource_per_request(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(server.url, delivery_mode="Single resource")
			first, second = self._group(destination, 2)
			dispatcher.attempt_delivery(first)

		[request] = server.requests
		self.assertEqual(request["path"], "/Encounter")
		self.assertEqual(self._reload(second).status, "Pending")
		self.assertFalse(self._reload(first).bundle_id)

	def test_a_stored_payload_that_is_not_json_dead_letters_the_group(self):
		with LoopbackServer([200]) as server:
			destination = self._destination(server.url)
			[name] = self._group(destination, 1)
			event = frappe.db.get_value("FHIR Sync Delivery", name, "sync_event")
			frappe.db.set_value("FHIR Sync Event", event, "fhir_payload", "{not json")
			with patch.object(alerts, "alert_webhook_url", return_value=None):
				dispatcher.attempt_delivery(name)

		self.assertEqual(server.requests, [])
		delivery = self._reload(name)
		self.assertEqual(delivery.status, "Dead-lettered")
		self.assertEqual(delivery.last_error, "JSONDecodeError")

	def test_destination_refuses_a_bundle_cap_below_one(self):
		with self.assertRaises(frappe.ValidationError):
			self._destination("http://localhost:1/fhir", bundle_max_entries=0)
