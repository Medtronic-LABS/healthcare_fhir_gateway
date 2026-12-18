"""Dead-letter alert: a short summary POSTed to the deployment's existing alert webhook (the same
`ALERT_WEBHOOK_URL` backup.sh uses, same `{"text": ...}` body), so no new notification channel.

The summary names the resource type, event, destination and error -- never patient data or a
credential. Alerting is best-effort: a missing or failing webhook is logged, never raised, so it
can't undo the dead-letter it reports."""

import os

import frappe
import requests

_TIMEOUT_SECONDS = 10


def alert_webhook_url():
	"""Site config `alert_webhook_url` first, then the container's `ALERT_WEBHOOK_URL` env var."""
	return frappe.conf.get("alert_webhook_url") or os.environ.get("ALERT_WEBHOOK_URL")


def notify_dead_letter(delivery, event, destination, more=0):
	"""`more` is how many other deliveries dead-lettered in the same request (a Bundle): one alert
	covers them all."""
	url = alert_webhook_url()
	if not url:
		return
	text = (
		f"FHIR sync dead-lettered ({frappe.local.site}): {event.resource_type} event {event.name}"
		+ (f" (+{more} more in the same Bundle)" if more else "")
		+ f" -> {destination.name}: {delivery.last_error}"
	)
	try:
		requests.post(url, json={"text": text}, timeout=_TIMEOUT_SECONDS).raise_for_status()
	except requests.RequestException as e:
		# An explicit message, never the traceback: requests puts the full URL in its exception
		# text, and for Slack-style webhooks the URL path *is* the credential.
		status = getattr(e.response, "status_code", None)
		frappe.log_error(
			title="FHIR sync dead-letter alert failed",
			message=f"{type(e).__name__}" + (f" (HTTP {status})" if status else ""),
			reference_doctype=delivery.doctype,
			reference_name=delivery.name,
		)


def notify_inbound_dead_letter(event):
	"""The inbound twin of `notify_dead_letter`: an event that exhausted its attempts. Names the event,
	its resource type and source, never the payload."""
	url = alert_webhook_url()
	if not url:
		return
	text = (
		f"FHIR inbound dead-lettered ({frappe.local.site}): {event.resource_type} event {event.name} "
		f"from {event.source}: {event.summary or 'a handler kept failing'}"
	)
	try:
		requests.post(url, json={"text": text}, timeout=_TIMEOUT_SECONDS).raise_for_status()
	except requests.RequestException as e:
		status = getattr(e.response, "status_code", None)
		frappe.log_error(
			title="FHIR inbound dead-letter alert failed",
			message=f"{type(e).__name__}" + (f" (HTTP {status})" if status else ""),
			reference_doctype=event.doctype,
			reference_name=event.name,
		)
