"""sync/bundle.py: the Bundle a Bundle-mode destination receives. Pure functions, no database."""

import json
import unittest

import frappe

from fhir_gateway.sync import bundle


def _event(event_id, resource_type, payload=None):
	return frappe._dict(
		event_id=event_id,
		resource_type=resource_type,
		fhir_payload=json.dumps(payload or {"resourceType": resource_type, "id": f"{resource_type}-1"}),
	)


EVENTS = [_event("e-1", "Encounter"), _event("e-2", "Condition")]


class TestBundleBuilder(unittest.TestCase):
	def test_transaction_entries_carry_the_resource_and_a_post_request(self):
		result = bundle.build(EVENTS, "transaction", "b-1")

		self.assertEqual(
			(result["resourceType"], result["id"], result["type"]), ("Bundle", "b-1", "transaction")
		)
		first, second = result["entry"]
		self.assertEqual(first["fullUrl"], "urn:uuid:e-1")
		self.assertEqual(first["resource"], {"resourceType": "Encounter", "id": "Encounter-1"})
		self.assertEqual(first["request"], {"method": "POST", "url": "Encounter"})
		self.assertEqual(second["request"], {"method": "POST", "url": "Condition"})

	def test_batch_also_carries_requests_but_a_collection_does_not(self):
		self.assertIn("request", bundle.build(EVENTS, "batch", "b")["entry"][0])
		for entry in bundle.build(EVENTS, "collection", "b")["entry"]:
			self.assertNotIn("request", entry)

	def test_entries_keep_the_order_given(self):
		reordered = bundle.build(list(reversed(EVENTS)), "collection", "b")
		self.assertEqual(
			[e["resource"]["resourceType"] for e in reordered["entry"]], ["Condition", "Encounter"]
		)

	def test_unknown_type_is_refused(self):
		with self.assertRaises(ValueError):
			bundle.build(EVENTS, "searchset", "b")

	def test_bundle_id_is_stable_whatever_the_order_and_differs_per_set(self):
		self.assertEqual(bundle.bundle_id(["a", "b"]), bundle.bundle_id(["b", "a"]))
		self.assertNotEqual(bundle.bundle_id(["a", "b"]), bundle.bundle_id(["a", "c"]))
		self.assertEqual(len(bundle.bundle_id(["a"])), 36)
