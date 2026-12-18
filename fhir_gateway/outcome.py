"""FHIR `OperationOutcome` responses for every error path this gateway can hit.

A FHIR server signals errors with an OperationOutcome resource, not a generic error JSON shape --
callers (OpenHIM included) parse `issue[].code`/`severity`, not an ad-hoc `{"error": "..."}" body.
`code` values are from FHIR's own IssueType value set (http://hl7.org/fhir/valueset-issue-type.html);
only the ones this gateway actually produces are used here.
"""

import orjson
from werkzeug.wrappers import Response

FHIR_JSON = "application/fhir+json"


def _response(http_status, code, diagnostics, severity="error", resource_id=None, headers=None):
	body = {
		"resourceType": "OperationOutcome",
		"issue": [{"severity": severity, "code": code, "diagnostics": diagnostics}],
	}
	if resource_id:
		body["id"] = resource_id
	return Response(orjson.dumps(body), status=http_status, mimetype=FHIR_JSON, headers=headers)


def unauthorized(diagnostics="Authentication required."):
	return _response(401, "login", diagnostics)


def forbidden(diagnostics="Not permitted to access this resource."):
	return _response(403, "forbidden", diagnostics)


def not_found(diagnostics="Resource not found.", resource_id=None):
	return _response(404, "not-found", diagnostics, resource_id=resource_id)


def not_supported(diagnostics="Unsupported resource type."):
	return _response(404, "not-supported", diagnostics)


def bad_request(diagnostics="Malformed request."):
	return _response(400, "invalid", diagnostics)


def server_error(diagnostics="Internal error."):
	return _response(500, "exception", diagnostics)


def method_not_allowed(allowed="GET, HEAD", diagnostics="Method not allowed."):
	return _response(405, "not-supported", diagnostics, headers={"Allow": allowed})


def unsupported_media_type(diagnostics="Send application/fhir+json or application/json."):
	return _response(415, "not-supported", diagnostics)


def too_large(diagnostics="The body is too large."):
	return _response(413, "too-costly", diagnostics)


def too_many_requests(retry_after=60, diagnostics="Too many requests."):
	return _response(429, "throttled", diagnostics, headers={"Retry-After": str(retry_after)})


def unprocessable(diagnostics="The resource could not be processed.", resource_id=None):
	return _response(422, "processing", diagnostics, resource_id=resource_id)


def service_unavailable(diagnostics="Temporarily unavailable."):
	return _response(503, "transient", diagnostics)


def information(http_status, diagnostics, resource_id=None):
	"""An OperationOutcome that reports state, not an error (202 received, 200 already known)."""
	return _response(
		http_status, "informational", diagnostics, severity="information", resource_id=resource_id
	)
