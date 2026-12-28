"""Inbound: a journey tracker (CCE) pushes FHIR resources to this site, directly.

receive.py   POST /fhir/<Type>: authenticate, store the event durably, answer 202; handlers run later
process.py   the background state machine: claim, one transaction per handler, finalise, recover
registry.py  the `fhir_inbound_handlers` hook: which handlers an app registered for a resource type
adapters.py  wire shapes (a plain FHIR resource, a CloudEvent) reduced to the resource
guard.py     an `auth_hooks` check that confines the sender's API user to this one route
setup.py     the service user and its role"""

from typing import NamedTuple

EVENT = "FHIR Inbound Event"
RUN = "FHIR Inbound Handler Run"
SOURCE = "FHIR Inbound Source"

import frappe
from frappe.utils import cint

INBOUND_ROLE = "FHIR Inbound"
# the read API's role, which a sender may hold too only while the site lets inbound users read
READ_ROLE = "FHIR Integration"
PROCESSOR_ROLE = "FHIR Inbound Processor"
PROCESSOR_USER = "fhir.inbound.processor@system.local"


def setting(settings, name, default):
	"""A FHIR Sync Settings value, or `default` when it was never set. A Single's new fields hold NULL
	on a site that saved the document before they existed, and NULL is not the field's default."""
	value = settings.get(name)
	return default if value in (None, "") else value


SETTLED = ("Processed", "Unhandled", "Rejected", "Dead-lettered")
FINAL_RUN_STATUSES = ("OK", "NoOp", "Skipped", "Rejected")


class InboundContext(NamedTuple):
	event: object  # the FHIR Inbound Event document
	resource: dict
	resource_type: str
	patient: str | None  # a Frappe Patient name, None when the type needs no patient
	source: object  # the FHIR Inbound Source document


class HandlerResult(NamedTuple):
	status: str  # OK | NoOp | Skipped | Rejected
	doctype: str | None = None
	name: str | None = None
	message: str = ""


def inbound_users_may_read():
	"""Off by default: then a sender's key can only post."""
	return bool(cint(frappe.db.get_single_value("FHIR Sync Settings", "inbound_users_may_read")))
