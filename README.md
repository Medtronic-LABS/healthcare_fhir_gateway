### FHIR Gateway

A FHIR R4 REST API over Frappe Healthcare clinical data, for consumption by external systems such as OpenHIM.

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch version-16
bench install-app fhir_gateway
```

### Outbound sync

Besides the read API, the gateway pushes newly-**submitted** clinical records to external systems
(e.g. an OpenHIM channel) as FHIR R4 resources. Design: `docs/superpowers/specs/2026-10-22-outbound-sync-design.md`.

| Submitted doctype | Pushed as |
|---|---|
| Patient Encounter | `Encounter`, plus one `Condition` per diagnosis row and, when symptoms were recorded, one chief-complaint `Observation` (LOINC 33747-0) |
| Observation, Vital Signs | `Observation` |
| Medication Request | `MedicationRequest` |
| Service Request | `ServiceRequest` |

**Configure a destination** (role **FHIR Sync Administrator**): create a *FHIR Sync Destination* with
its base URL (`https://` required except for localhost), Basic-auth client ID/secret, the resource
types it should receive, and any static headers such as `X-Facility-Id` (header values are stored in
plain text — never put a credential there). Each resource is `POST`ed to
`{base_url}/{resourceType}` with `X-Source-Event-Id` / `X-Correlation-Id` headers (names configurable,
blank omits). Only records submitted after a destination exists are sent — there is no backfill, and
cancellations/amendments are not propagated.

**Delivery mode.** *Single resource* (the default) sends one request per resource. *Bundle* sends the
resources of one submit together: every due delivery to the destination whose event shares a
correlation id (one encounter's records) is POSTed in one FHIR `Bundle` to `{base_url}/Bundle`, up to
*Bundle Max Entries* (default 50; a larger group goes out as several Bundles). *Bundle Type* is
`transaction` (default), `batch` or `collection`; the first two give each entry a
`request: {method: POST, url: <ResourceType>}` block. The Bundle's `id` and the event-id header are a
stable hash of its member events, so a retry is recognisably the same message. A Bundle is one
message: its outcome (status, retry, dead-letter) applies to every member and a dead-lettered
Bundle raises one alert. A `transaction` is all-or-nothing at the destination, so one rejected
resource dead-letters the rest of its Bundle. Which Bundle type and entry shape a channel expects is
the destination owner's call; confirm it before switching a real channel to Bundle mode.

**Delivery** is attempted right after the submit commits, and a scheduler sweep every 5 minutes
retries anything still due. Each *FHIR Sync Delivery* ends as:

- `Delivered` — 2xx response.
- `Failed` — 429/5xx/timeout; retried after 1m, 5m, 30m, 2h, 6h, 24h (up to the destination's
  *Max Retry Attempts*), then `Dead-lettered`.
- `Dead-lettered` — any other 4xx, or retries exhausted. A short summary (no patient data) is POSTed
  to the alert webhook: site config `alert_webhook_url`, else the `ALERT_WEBHOOK_URL` env var.
  To retry one by hand, set its status back to `Pending` (this restores its full retry budget).

A sync failure never blocks the clinical submit; it is recorded in the Error Log instead. Fully
delivered events are purged daily after *FHIR Sync Settings → Retention Days* (default 30);
dead-lettered ones are kept.

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/fhir_gateway
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### License

gpl-3.0

## Read-scope hooks

An app can narrow what the read API serves without the gateway knowing why (consent, a programme):

- `fhir_read_excluded_patients`: callables returning the names of Patients to hide.
- `fhir_read_patient_scope`: callables `fn() -> dict | None` returning Frappe filters on **Patient**,
  for example `{"sharing": "Yes"}`. Only patients matching them are readable; several apps' scopes are
  ANDed. `None` means "no restriction from this app"; any other answer that is not a non-empty dict
  (`{}`, `""`, a list) counts as nothing readable, and so does a hook that raises (logged once per
  request). A record with no patient is hidden under a scope.

Anything outside the scope is answered as not found (404 on a read by id, absent from searches and
totals), whatever the way it is asked for: id, UPID, name, `subject`, `identifier`.
