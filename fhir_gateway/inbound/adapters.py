"""Wire shapes. Everything after an adapter sees a plain FHIR resource, so a sender whose contract
differs from the default changes one function and one setting, not the handlers."""


class InvalidResource(Exception):
	"""The body is not usable as a resource of the path's type."""


def unwrap(wire_format, body, resource_type):
	"""The FHIR resource inside `body` for this source's wire format."""
	if not isinstance(body, dict):
		raise InvalidResource("The body must be a JSON object.")
	resource = _ADAPTERS.get(wire_format or "fhir_resource", _fhir_resource)(body)
	if resource.get("resourceType") != resource_type:
		raise InvalidResource(f"resourceType must be {resource_type}.")
	if resource_type == "Bundle":
		raise InvalidResource("Bundles are not accepted.")
	return resource


def _fhir_resource(body):
	return body


def _cloudevent(body):
	data = body.get("data")
	if not isinstance(data, dict):
		raise InvalidResource("A CloudEvent must carry the resource in `data`.")
	return data


_ADAPTERS = {"fhir_resource": _fhir_resource, "cloudevent": _cloudevent}


def subject_upid(resource):
	"""The UPID a resource is about: `subject.reference` (`Patient/<upid>`), else `subject.identifier`."""
	subject = resource.get("subject")
	if not isinstance(subject, dict):
		return None
	reference = subject.get("reference")
	if isinstance(reference, str) and reference.startswith("Patient/") and len(reference) > len("Patient/"):
		return reference[len("Patient/") :]
	identifier = subject.get("identifier")
	value = identifier.get("value") if isinstance(identifier, dict) else None
	return value if isinstance(value, str) and value else None
