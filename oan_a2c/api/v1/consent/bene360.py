"""Read the composite's `farmer-profile` answer into A2C Farmer Profile fields.

What is stored (the consent request's `raw_consent_data`) is the composite response `message`:

	{"sources": {"farmer": {"status": "ok", ...}, "crops": {...}, "livestock": {...}},
	 "data": {"farmer": {"record": <DCI FarmerRecord>, "name", "sex", ...},
	          "crops": {"records": [...]}, "livestock": {"records": [...]}}}

`extract_profile_fields` is the one place that says which farmer-record value feeds which
profile column. A field the record lacks raises, so a changed use case shows up at once.
"""

from oan_a2c.a2c_marketplace.administrative_area import resolve_area
from oan_a2c.a2c_marketplace.farmer_identity import uses_farmer_id


def _record(message):
	return message["data"]["farmer"]["record"]


def _first(value):
	"""Accept a phone sent as a list (`["+2519..."]`) or as a plain string."""
	if isinstance(value, list):
		return next((v for v in value if v not in (None, "")), None)
	return value if value not in (None, "") else None


def _identifier(record, identifier_type) -> str | None:
	personal = record.get("farmer_personal_details") or {}
	for item in personal.get("member_identifier") or []:
		if isinstance(item, dict) and item.get("identifier_type") == identifier_type:
			value = item.get("identifier_value")
			if value not in (None, ""):
				return str(value)
	return None


def extract_identifier(message, identifier_type) -> str | None:
	"""An identifier from the farmer record (`FARMER_ID`, `UIN` = Fayda ID), or None if not present."""
	if not isinstance(message, dict):
		return None
	record = ((message.get("data") or {}).get("farmer") or {}).get("record")
	if not isinstance(record, dict):
		return None
	return _identifier(record, identifier_type)


def extract_farmer_id(message) -> str | None:
	"""The shared farmer-registry id (`FR-...`), or None if not present."""
	typed = extract_identifier(message, "FARMER_ID")
	if typed:
		return typed
	# The composite can send the farmer's own FR- id with no identifier_type.
	record = (((message or {}).get("data") or {}).get("farmer") or {}).get("record") or {}
	for item in (record.get("farmer_personal_details") or {}).get("member_identifier") or []:
		value = str((item or {}).get("identifier_value") or "")
		if value.startswith("FR-"):
			return value
	return None


def extract_location(record) -> list[str]:
	"""The farmer's place names, broadest first, from `demographic_info.place.name`.

	The registry sends it as "kebele, woreda, zone, region" (narrowest first, a missing tier left
	out), so the tiers are not labelled: `resolve_area` places each name by walking the tree.
	"""
	info = (record.get("farmer_personal_details") or {}).get("demographic_info") or {}
	name = str((info.get("place") or {}).get("name") or "")
	return [part.strip() for part in reversed(name.split(",")) if part.strip()]


def extract_profile_fields(message) -> dict:
	"""A2C Farmer Profile columns from the composite message; empty values are left out.

	Requires `name.given_name` and the `UIN` identifier; optional fields are tolerant of
	missing keys or unexpected types so a partial registry record does not block consent."""
	record = _record(message)
	personal = record["farmer_personal_details"]
	info = personal["demographic_info"]
	name = info["name"]
	given_name = name["given_name"]
	if not given_name:
		raise KeyError("given_name")
	uin = _identifier(record, "UIN")
	if not uin:
		raise ValueError("Missing required UIN identifier in farmer record")

	sex = info.get("sex")
	marital_status = personal.get("marital_status")

	fields = {
		"first_name": given_name,
		"last_name": " ".join(p for p in (name.get("second_name"), name.get("surname")) if p),
		"phone_number": _first(info.get("phone_number")),
		"fayda_id": uin,
		"gender": str(sex).capitalize() if sex not in (None, "") else None,
		"marital_status": (str(marital_status).capitalize() if marital_status not in (None, "") else None),
		"education_level": personal.get("education_level"),
	}
	# The area link is the one stored location; the profile's region..kebele names derive from it.
	fields["administrative_area"] = resolve_area(extract_location(record))
	# `fayda_id` holds the ID consents are raised on. A record's Fayda ID must not
	# replace a Farmer ID, or the next consent and the farmer's own checks would fail.
	if uses_farmer_id():
		fields["fayda_id"] = extract_farmer_id(message)
	return {k: v for k, v in fields.items() if v not in (None, "")}
