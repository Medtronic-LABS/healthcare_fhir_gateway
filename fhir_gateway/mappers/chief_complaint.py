"""`healthcare` `Patient Encounter` symptoms -> one FHIR `Observation` (LOINC 33747-0, category
`survey`). Push-only (outbound sync); not registered in router.SUPPORTED_RESOURCES.

Symptoms are child rows on the encounter (Link -> `Complaint`, whose `name` is the complaint text),
so like the Condition mapper this rides on the encounter's own submit. FHIR has no resource for
"the chief complaint"; ebuzima's convention -- followed here -- is one survey Observation per
encounter whose `valueString` holds every complaint, one per line."""

from fhir_gateway.mappers._shared import LOINC_SYSTEM, OBSERVATION_CATEGORY_SYSTEM, combine_date_time

RESOURCE_TYPE = "Observation"
_CODE = {"coding": [{"system": LOINC_SYSTEM, "code": "33747-0", "display": "Chief complaint"}]}
_CATEGORY = [{"coding": [{"system": OBSERVATION_CATEGORY_SYSTEM, "code": "survey", "display": "Survey"}]}]


def complaint_text(encounter):
	"""The encounter's complaints, one per line; empty when none were recorded."""
	return "\n".join(row.complaint for row in encounter.symptoms or [] if row.complaint)


def to_fhir(encounter):
	"""None when the encounter has no complaints -- there is nothing to send."""
	text = complaint_text(encounter)
	if not text:
		return None
	resource = {
		"resourceType": RESOURCE_TYPE,
		"id": f"{encounter.name}-chief-complaint",
		"status": "final",
		"category": _CATEGORY,
		"code": _CODE,
		"subject": {"reference": f"Patient/{encounter.patient}"},
		"encounter": {"reference": f"Encounter/{encounter.name}"},
		"valueString": text,
	}
	effective = combine_date_time(encounter.encounter_date, encounter.encounter_time)
	if effective:
		resource["effectiveDateTime"] = effective
	if encounter.practitioner:
		performer = {"reference": f"Practitioner/{encounter.practitioner}"}
		if encounter.practitioner_name:
			performer["display"] = encounter.practitioner_name
		resource["performer"] = [performer]
	return resource
