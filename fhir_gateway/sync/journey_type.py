"""Where a journey type (a Coding an app chose, see `policy.journey_type`) goes in an outbound payload.

An Encounter carries it in `type`, the field a receiver reads an encounter's kind from; every other
resource carries it as a `meta.tag`, with the same system and code. Pure functions: no database."""

ENCOUNTER = "Encounter"


def _coding(coding):
	return {key: coding[key] for key in ("system", "code", "display") if coding.get(key)}


def _same(a, b):
	return a.get("system") == b.get("system") and a.get("code") == b.get("code")


def apply(payload, resource_type, coding):
	"""`payload` typed with `coding`, without touching what is already there (an Encounter's `type.text`,
	a resource's `meta.versionId`); typing twice changes nothing."""
	coding = _coding(coding)
	if resource_type == ENCOUNTER:
		kinds = list(payload.get("type") or [{}])
		first = dict(kinds[0])
		codings = list(first.get("coding") or [])
		if not any(_same(c, coding) for c in codings):
			first["coding"] = [coding, *codings]
		return {**payload, "type": [first, *kinds[1:]]}
	meta = dict(payload.get("meta") or {})
	tags = list(meta.get("tag") or [])
	if not any(_same(t, coding) for t in tags):
		tags.append(coding)
	return {**payload, "meta": {**meta, "tag": tags}}
