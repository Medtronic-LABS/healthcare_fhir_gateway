"""Helpers for the inbound hardening tests: real worker threads against the site's database, and the
real WSGI stack. Not a test module."""

import contextvars
import json
import threading
import traceback

import frappe
from werkzeug.test import Client, EnvironBuilder
from werkzeug.wrappers import Request

from fhir_gateway.inbound import receive
from fhir_gateway.tests._support import local_request


class SiteThread:
	"""Runs `fn(*args)` on its own thread with its own `frappe.local` and database connection, the way a
	background worker or a web worker would. `join()` re-raises what the thread raised."""

	def __init__(self, fn, *args, name=None):
		self.site = frappe.local.site
		self.sites_path = frappe.local.sites_path
		self.fn, self.args = fn, args
		self.value = None
		self.error = None
		self.thread = threading.Thread(target=self._start, name=name, daemon=True)

	def _start(self):
		contextvars.Context().run(self._run)

	def _run(self):
		try:
			frappe.init(self.site, sites_path=self.sites_path, force=True)
			frappe.connect()
			frappe.flags.in_test = True
			self.value = self.fn(*self.args)
		except BaseException as e:
			self.error = (e, traceback.format_exc())
		finally:
			try:
				frappe.destroy()
			except Exception:
				pass

	def start(self):
		self.thread.start()
		return self

	def join(self, timeout=60):
		self.thread.join(timeout)
		if self.thread.is_alive():
			raise AssertionError(f"thread {self.thread.name} did not finish in {timeout}s")
		if self.error:
			raise AssertionError(f"thread {self.thread.name} raised:\n{self.error[1]}")
		return self.value


def post_event(user, resource_type, body, event_id):
	"""What `POST /fhir/<Type>` does after authentication, for use inside a SiteThread."""
	environ = EnvironBuilder(
		path=f"/fhir/{resource_type}",
		method="POST",
		data=json.dumps(body),
		content_type="application/fhir+json",
		headers={"X-Source-Event-Id": event_id},
	).get_environ()
	with local_request(Request(environ)):
		frappe.set_user(user)
		response = receive.handle(resource_type)
		return response.status_code


def http_call(
	method,
	path,
	key=None,
	secret=None,
	authorization=None,
	json_body=None,
	form=None,
	query=None,
	headers=None,
	site=None,
):
	"""One request through `frappe.app.application` (init_request, validate_auth, auth_hooks, routing,
	commit or rollback), on a thread of its own because the application destroys `frappe.local` when the
	response closes. Returns (status, text, headers)."""
	import frappe.app

	site = site or frappe.local.site
	hdrs = {"X-Frappe-Site-Name": site, **(headers or {})}
	if authorization:
		hdrs["Authorization"] = authorization
	elif key:
		hdrs["Authorization"] = f"token {key}:{secret}"

	def call():
		client = Client(frappe.app.application)
		kwargs = {"method": method, "headers": hdrs, "query_string": query, "buffered": True}
		if json_body is not None:
			kwargs["json"] = json_body
		elif form is not None:
			kwargs["data"] = form
		response = client.open(path, **kwargs)
		return response.status_code, response.get_data(as_text=True), dict(response.headers)

	return SiteThread(call, name=f"http {method} {path}").start().join()
