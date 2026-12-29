"""Wire shapes. Everything after an adapter sees a plain FHIR resource, so a sender whose contract
differs from the default changes one function and one setting, not the handlers."""


class InvalidResource(Exception):
	"""The body is not usable as a resource of the path's type."""


# A message to a person arrives under either of these two names, with the same fields
MESSAGE_TYPES = ("Communication", "CommunicationRequest")


def accepts(resource_type, body_type):
	"""Whether a body of `body_type` may be posted to the `resource_type` path. `/Communication` also takes a
	CommunicationRequest; every other path takes its own type only."""
	if resource_type == "Communication":
		return body_type in MESSAGE_TYPES
	return body_type == resource_type


def unwrap(wire_format, body, resource_type):
	"""The FHIR resource inside `body` for this source's wire format."""
	if not isinstance(body, dict):
		raise InvalidResource("The body must be a JSON object.")
	resource = _ADAPTERS.get(wire_format or "fhir_resource", _fhir_resource)(body)
	if not accepts(resource_type, resource.get("resourceType")):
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
	"""The UPID a resource is about: its subject reference (`Patient/<upid>`), else the subject's
	identifier. The subject is `subject`, except on a resource that has none and names its patient as
	a participant (see `_SUBJECT_OF`)."""
	subject = _SUBJECT_OF.get(resource.get("resourceType"), _plain_subject)(resource)
	if not isinstance(subject, dict):
		return None
	reference = subject.get("reference")
	if _is_patient_reference(reference) and len(reference) > len(_PATIENT_PREFIX):
		return reference[len(_PATIENT_PREFIX) :]
	identifier = subject.get("identifier")
	value = identifier.get("value") if isinstance(identifier, dict) else None
	return value if isinstance(value, str) and value else None


_PATIENT_PREFIX = "Patient/"


def _is_patient_reference(reference):
	return isinstance(reference, str) and reference.startswith(_PATIENT_PREFIX)


def _plain_subject(resource):
	return resource.get("subject")


def _patient_participant(resource):
	"""An Appointment has no `subject`: its patient is the participant whose actor is a Patient."""
	participants = resource.get("participant")
	for participant in participants if isinstance(participants, list) else []:
		actor = participant.get("actor") if isinstance(participant, dict) else None
		if not isinstance(actor, dict):
			continue
		if _is_patient_reference(actor.get("reference")):
			return actor
		if actor.get("type") == "Patient":
			return actor
	return None


_SUBJECT_OF = {"Appointment": _patient_participant}
