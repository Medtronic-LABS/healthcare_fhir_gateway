"""The inbound endpoint through the real WSGI stack (`frappe.app.application`) with real API keys:
authentication, the guard that confines the sender's user, and what survives a response.

Each request runs on its own thread with its own database connection (see `_inbound_support`), so what
the tests read afterwards is what the request committed, not what a shared connection happens to see."""

import json
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import set_encrypted_password

from fhir_gateway.inbound import EVENT, RUN, process, receive
from fhir_gateway.tests._inbound_support import http_call
from fhir_gateway.tests.test_inbound import PREFIX, InboundCase, _handlers, _hooks

SECRET = "s3cret-" + uuid.uuid4().hex


def _issue_key(user):
	key = uuid.uuid4().hex[:15]
	frappe.db.set_value("User", user, "api_key", key)
	set_encrypted_password("User", user, SECRET, fieldname="api_secret")
	return key


class HttpCase(InboundCase):
	def setUp(self):
		super().setUp()
		self.key = _issue_key(self.user)
		self.control = f"control-{self.suffix}@example.com"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": self.control,
				"first_name": "Control",
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}
		).insert(ignore_permissions=True)
		self.control_key = _issue_key(self.control)
		frappe.db.commit()
		self.addCleanup(self._clean_control)

	def _clean_control(self):
		frappe.set_user("Administrator")
		frappe.delete_doc("User", self.control, force=True, ignore_permissions=True)
		frappe.db.commit()

	def send(self, resource=None, event_id=None, **kw):
		body = self.resource() if resource is None else resource
		headers = {"X-Source-Event-Id": event_id or f"ev-{uuid.uuid4().hex[:8]}"}
		return http_call(
			"POST",
			"/fhir/ServiceRequest",
			key=kw.pop("key", self.key),
			secret=kw.pop("secret", SECRET),
			json_body=body,
			headers=headers,
			**kw,
		)

	def as_sender(self, method, path, **kw):
		return http_call(method, path, key=self.key, secret=SECRET, **kw)

	def committed_events(self):
		frappe.db.rollback()  # leave this connection's old snapshot
		return self.events()


class TestHttpRoute(HttpCase):
	def test_the_route_works_with_a_real_api_key(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			status, text, _ = self.send()
		self.assertEqual(status, 202, text)
		[event] = self.committed_events()
		self.assertEqual(event.status, "Queued")

	def test_a_bad_secret_is_401_and_stores_nothing(self):
		status, text, _ = self.send(secret="wrong")
		self.assertEqual(status, 401, text)
		self.assertEqual(self.committed_events(), [])

	def test_an_unknown_key_is_401(self):
		status, text, _ = self.send(key="nosuchkey0000000")
		self.assertEqual(status, 401, text)

	def test_a_disabled_sender_cannot_authenticate(self):
		frappe.db.set_value("User", self.user, "enabled", 0)
		frappe.db.commit()
		status, text, _ = self.send()
		self.assertEqual(status, 401, text)

	def test_malformed_credentials_never_become_a_success_or_a_500(self):
		for authorization in ("token garbage", "token a:b:c", "basic !!!notbase64", "bearer nonsense"):
			with self.subTest(authorization=authorization):
				status, text, _ = http_call(
					"POST",
					"/fhir/ServiceRequest",
					authorization=authorization,
					json_body=self.resource(),
					headers={"X-Source-Event-Id": "x1"},
				)
				self.assertIn(status, (400, 401, 403), text)
		self.assertEqual(self.committed_events(), [])

	def test_no_credentials_is_401_from_the_route(self):
		status, text, _ = http_call(
			"POST", "/fhir/ServiceRequest", json_body=self.resource(), headers={"X-Source-Event-Id": "g1"}
		)
		self.assertEqual(status, 401, text)

	def test_disabled_endpoint_answers_503_over_http_and_stores_nothing(self):
		frappe.db.set_single_value("FHIR Sync Settings", "inbound_enabled", 0)
		frappe.db.commit()
		status, text, _ = self.send()
		self.assertEqual(status, 503, text)
		self.assertEqual(self.committed_events(), [])

	def test_the_guard_still_confines_the_sender_while_the_endpoint_is_disabled(self):
		frappe.db.set_single_value("FHIR Sync Settings", "inbound_enabled", 0)
		frappe.db.commit()
		status, _, _ = self.as_sender("GET", "/api/method/frappe.auth.get_logged_user")
		self.assertEqual(status, 403)


class TestHttpGuard(HttpCase):
	WHOAMI = "/api/method/frappe.auth.get_logged_user"

	def test_the_control_user_can_call_a_method_so_the_refusals_below_are_the_guard(self):
		status, text, _ = http_call("GET", self.WHOAMI, key=self.control_key, secret=SECRET)
		self.assertEqual(status, 200, text)
		self.assertEqual(json.loads(text)["message"], self.control)

	def test_the_sender_cannot_reach_any_other_route(self):
		for method, path in (
			("GET", self.WHOAMI),
			("POST", self.WHOAMI),
			("GET", "/api/method/frappe.ping"),
			("POST", "/api/method/frappe.client.get_list"),
			("GET", "/api/v2/method/frappe.auth.get_logged_user"),
			("GET", "/api/v2/document/User"),
			("GET", f"/api/v2/document/User/{self.user}"),
			("POST", "/api/v2/document/ToDo"),
			("GET", "/api/resource/User"),
			("GET", f"/api/resource/User/{self.user}"),
			("POST", "/api/resource/ToDo"),
			("PUT", f"/api/resource/User/{self.user}"),
			("DELETE", f"/api/resource/User/{self.user}"),
			("GET", "/app"),
			("GET", "/"),
			("GET", "/fhir/metadata"),
			("GET", "/fhir/Patient"),
			("GET", "/fhir/ServiceRequest"),
			("POST", "/fhir/ServiceRequest/some-id"),
			("PUT", "/fhir/ServiceRequest"),
			("DELETE", "/fhir/ServiceRequest"),
			("POST", "/fhir/ServiceRequest/../../api/method/frappe.ping"),
			("POST", "/FHIR/ServiceRequest"),
			("POST", "//fhir/ServiceRequest"),
		):
			with self.subTest(method=method, path=path):
				status, text, _ = self.as_sender(method, path)
				self.assertEqual(status, 403, text[:300])
		self.assertTrue(frappe.db.exists("User", self.user))  # the DELETE did nothing

	def test_cmd_in_a_json_body_cannot_dispatch_on_any_path(self):
		for path in (
			"/",
			"/app",
			"/anything",
			"/fhir/ServiceRequest",
			"/fhir/ServiceRequest/x",
			self.WHOAMI,
			"/api/v2/document/User",
		):
			with self.subTest(path=path):
				status, text, _ = self.as_sender(
					"POST", path, json_body={"cmd": "frappe.auth.get_logged_user"}
				)
				self.assertEqual(status, 403, text[:300])
				self.assertNotIn(self.user, text)

	def test_cmd_as_a_form_field_or_a_query_parameter_cannot_dispatch_either(self):
		for kwargs in (
			{"form": {"cmd": "frappe.auth.get_logged_user"}},
			{"query": "cmd=frappe.auth.get_logged_user"},
		):
			for path in ("/", "/fhir/ServiceRequest", "/api/method/frappe.ping"):
				with self.subTest(path=path, **kwargs):
					status, text, _ = self.as_sender("POST", path, **kwargs)
					self.assertEqual(status, 403, text[:300])

	def test_cmd_does_dispatch_for_an_unconfined_user_so_the_guard_is_what_stops_it(self):
		status, text, _ = http_call(
			"POST",
			"/",
			key=self.control_key,
			secret=SECRET,
			json_body={"cmd": "frappe.auth.get_logged_user"},
		)
		self.assertEqual(status, 200, text)
		self.assertEqual(json.loads(text)["message"], self.control)

	def test_cmd_cannot_ride_along_on_a_valid_event_post(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			status, text, _ = self.send(resource={**self.resource(), "cmd": "frappe.auth.get_logged_user"})
		self.assertEqual(status, 403, text[:300])
		self.assertEqual(self.committed_events(), [])


class TestHttpDurability(HttpCase):
	def test_a_404_for_an_unknown_patient_leaves_a_rejected_row_behind(self):
		body = self.resource(subject={"reference": f"Patient/TEST-{uuid.uuid4()}"})
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			status, _, _ = self.send(body, event_id="unknown-1")
		self.assertEqual(status, 404)
		[event] = self.committed_events()
		self.assertEqual((event.status, event.reject_reason), ("Rejected", "unknown_patient"))
		self.assertTrue(frappe.db.get_value(EVENT, event.name, "payload"))

	def test_a_422_leaves_a_rejected_row_behind(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			status, _, _ = self.send(self.resource(subject=None), event_id="nosubject-1")
		self.assertEqual(status, 422)
		[event] = self.committed_events()
		self.assertEqual((event.status, event.reject_reason), ("Rejected", "invalid_resource"))

	def test_a_422_for_a_resource_without_an_id_leaves_a_rejected_row_behind(self):
		resource = self.resource()
		resource.pop("id")
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			status, _, _ = self.send(resource, event_id="noid-1")
		self.assertEqual(status, 422)
		[event] = self.committed_events()
		self.assertEqual(event.status, "Rejected")

	def test_a_202_is_committed_with_its_runs(self):
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler", "other_ok_handler")):
			status, _, _ = self.send(event_id="runs-1")
		self.assertEqual(status, 202)
		[event] = self.committed_events()
		self.assertEqual(len(frappe.get_all(RUN, filters={"event": event.name})), 2)

	def test_a_crash_that_escapes_the_handler_answers_500_in_fhir_form_and_leaves_no_half_event(self):
		with (
			_hooks(fhir_inbound_handlers=_handlers("ok_handler")),
			patch.object(receive, "_accept", side_effect=RuntimeError("crash")),
		):
			status, text, _ = self.send(event_id="crash-1")
		self.assertEqual(status, 500)
		self.assertIn("OperationOutcome", text)  # the router's answer, not Frappe's error page
		for event in self.committed_events():
			self.assertNotEqual(event.status, "Queued")  # never a queued event without its runs
			self.assertEqual(frappe.get_all(RUN, filters={"event": event.name}), [])

	def test_a_sender_retry_after_such_a_crash_is_processed_not_silently_dropped(self):
		"""Whatever the crash left (nothing, or a `Received` row with no runs), the sender's retry plus the
		sweep must end in the registered handler running -- not in a settled `Unhandled` that answers
		200 'already received' for an event no handler ever saw."""
		resource = self.resource()
		with _hooks(fhir_inbound_handlers=_handlers("ok_handler")):
			with patch.object(receive, "_accept", side_effect=RuntimeError("crash")):
				self.assertEqual(self.send(resource, event_id="crash-2")[0], 500)
			frappe.db.rollback()
			for name in frappe.get_all(EVENT, filters={"source": self.source_name}, pluck="name"):
				frappe.db.set_value(
					EVENT, name, "modified", add_to_date(now_datetime(), minutes=-10), update_modified=False
				)
			frappe.db.commit()
			process.sweep()
			status, _, _ = self.send(resource, event_id="crash-2")  # the sender retries
			self.assertEqual(status, 202)
			[event] = self.committed_events()
			process.sweep()  # a retry that found a stuck `Received` row is finished by the sweep
			process.process_event(event.name)
		self.assertEqual(
			frappe.get_all(RUN, filters={"event": event.name}, pluck="handler"),
			[f"{PREFIX}.ok_handler"],
			"no handler run was ever created; event is "
			f"{frappe.db.get_value(EVENT, event.name, ['status', 'reject_reason'])}",
		)
		self.assertEqual(frappe.db.get_value(EVENT, event.name, "status"), "Processed")

	def test_a_payload_that_makes_acceptance_raise_is_a_422_with_a_row_not_a_500(self):
		"""Working-tree behaviour (`_accept` settles what it cannot read); the committed code answers 500."""
		with (
			_hooks(fhir_inbound_handlers=_handlers("ok_handler")),
			patch.object(receive, "_validate_and_queue", side_effect=RuntimeError("cannot read")),
		):
			status, text, _ = self.send(event_id="unreadable-1")
		self.assertEqual(status, 422, text)
		[event] = self.committed_events()
		self.assertEqual((event.status, event.reject_reason), ("Rejected", "invalid_resource"))
