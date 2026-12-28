"""Location fields from a Participant Registry record's geo hierarchy."""

import json

LEVELS = ("region", "zone", "woreda", "kebele")
NAME_KEYS = ("level_value_display_name", "level_value_name", "display_name", "level_value_mnemonic")


def _hierarchy(value):
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except (TypeError, ValueError):
			return []
	if not isinstance(value, dict):
		return []
	hierarchy = value.get("hierarchy")
	return hierarchy if isinstance(hierarchy, list) else []


def _code(level_value_id):
	value = str(level_value_id or "").strip()
	if not value:
		return None
	return value.split("-", 1)[-1] or None


def location_fields(record: dict) -> dict:
	"""Return region/zone/woreda/kebele names and codes from hierarchy, or legacy columns.

	The registry can return the hierarchy as decoded JSON or JSON text. If it has no
	levels, old flat name and code fields remain the compatibility source.
	"""
	record = record or {}
	hierarchy = _hierarchy(record.get("geo_code_hierarchy_json"))
	if not hierarchy:
		return {
			f"{level}_{kind}": record.get(f"{level}_{kind}")
			for level in LEVELS
			for kind in ("name", "code")
		}

	values = {f"{level}_{kind}": None for level in LEVELS for kind in ("name", "code")}
	for entry in hierarchy:
		if not isinstance(entry, dict):
			continue
		level = str(entry.get("level_mnemonic") or entry.get("level") or "").strip().lower()
		if level not in LEVELS:
			continue
		values[f"{level}_name"] = next(
			(entry.get(key) for key in NAME_KEYS if str(entry.get(key) or "").strip()), None
		)
		values[f"{level}_code"] = _code(entry.get("level_value_id"))
	return values
