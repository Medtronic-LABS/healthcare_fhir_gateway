"""Where the codings an app chose (see `policy.annotations`) go in an outbound payload.

`tag` goes to `meta.tag`, `type` to an Encounter's `type`, `category` is appended as a CodeableConcept and `code`
joins `code.coding`. Nothing the mapper wrote is removed, and annotating twice changes nothing. Pure functions."""

KINDS = ("tag", "type", "category", "code")
ENCOUNTER = "Encounter"


def _same(a, b):
	return a.get("system") == b.get("system") and a.get("code") == b.get("code")


def _added(codings, new):
	out = list(codings)
	for coding in new:
		if not any(_same(existing, coding) for existing in out):
			out.append({key: coding[key] for key in ("system", "code", "display") if coding.get(key)})
	return out


def apply(payload, resource_type, annotation):
	out = dict(payload)
	if tags := annotation.get("tag"):
		meta = dict(out.get("meta") or {})
		meta["tag"] = _added(meta.get("tag") or [], tags)
		out["meta"] = meta
	if (types := annotation.get("type")) and resource_type == ENCOUNTER:
		kinds = list(out.get("type") or [{}])
		kinds[0] = {**kinds[0], "coding": _added(kinds[0].get("coding") or [], types)}
		out["type"] = kinds
	if categories := annotation.get("category"):
		concepts = list(out.get("category") or [])
		present = [c for concept in concepts for c in concept.get("coding") or []]
		concepts += [{"coding": [c]} for c in categories if not any(_same(p, c) for p in present)]
		out["category"] = concepts
	if codes := annotation.get("code"):
		concept = dict(out.get("code") or {})
		concept["coding"] = _added(concept.get("coding") or [], codes)
		out["code"] = concept
	return out
