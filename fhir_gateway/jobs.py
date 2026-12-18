"""Execution identity for background jobs.

`frappe.enqueue()` takes no user argument: it captures `frappe.session.user` and restores it in the worker.
A job enqueued from an inbound request would therefore run as the (permissionless) API user, and one
enqueued by the scheduler as Administrator. So nothing here relies on the caller's identity: every
enqueue is made inside `run_as(<service user>)`, and every job entry point switches to its service user
itself, which also covers scheduler sweeps and direct calls."""

from contextlib import contextmanager

import frappe


@contextmanager
def run_as(user):
	previous = frappe.session.user
	frappe.set_user(user)
	try:
		yield
	finally:
		frappe.set_user(previous)
