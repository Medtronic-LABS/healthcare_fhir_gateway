"""Confines the sender's API user to `POST /fhir/<Type>`, and, where the site allows it, `GET /fhir/...`.

Frappe dispatches a JSON body's `cmd` to any whitelisted method before it routes the path
(`frappe/app.py`: `elif frappe.form_dict.cmd`), so without this a sender with the inbound key could call
whatever any logged-in user may, through `/fhir/...`, `/api/v2/...` or anywhere else. The check is an
`auth_hooks` entry, not `before_request`: Frappe runs `before_request` hooks before it reads an API key,
so the user is not known there; `auth_hooks` run right after, and before the `cmd` branch."""

import re

import frappe

from fhir_gateway.inbound import INBOUND_ROLE, inbound_users_may_read

_ROUTE = re.compile(r"^/fhir/[A-Za-z]+/?$")
_READ_ROUTE = re.compile(r"^/fhir/[A-Za-z]+(/[^/]+)?/?$")


def validate_inbound_request():
	user = frappe.session.user
	if user in ("Guest", "Administrator") or INBOUND_ROLE not in frappe.get_roles(user):
		return
	request = frappe.local.request
	if frappe.form_dict.get("cmd") or request.args.get("cmd"):
		raise frappe.PermissionError
	if request.method == "POST" and _ROUTE.match(request.path):
		return
	if request.method in ("GET", "HEAD") and _READ_ROUTE.match(request.path) and inbound_users_may_read():
		return
	raise frappe.PermissionError
