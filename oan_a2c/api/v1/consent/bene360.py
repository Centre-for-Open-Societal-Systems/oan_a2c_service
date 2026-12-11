"""Read the composite's `farmer-profile` answer into A2C Farmer Profile fields.

What is stored (`farmer_data_json`, `raw_consent_data`) is the composite response `message`:

	{"sources": {"farmer": {"status": "ok", ...}, "crops": {...}, "livestock": {...}},
	 "data": {"farmer": {"record": <DCI FarmerRecord>, "name", "sex", ...},
	          "crops": {"records": [...]}, "livestock": {"records": [...]}}}

`extract_profile_fields` is the one place that says which farmer-record value feeds which
profile column. A field the record lacks raises, so a changed use case shows up at once.
"""

from frappe.utils import cint

ACRE_TO_HECTARE = 0.40468564224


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


def _farmland_hectares(farms) -> float:
	hectares = 0.0
	for farm in farms:
		if not isinstance(farm, dict):
			continue
		try:
			size = float(farm.get("land_size") or 0)
		except (TypeError, ValueError):
			continue
		is_acre = str(farm.get("measurement") or "").lower().startswith("acre")
		hectares += size * ACRE_TO_HECTARE if is_acre else size
	return round(hectares, 4)


def _identifier_or_none(message, identifier_type) -> str | None:
	"""An identifier from the farmer record, or None if the message has none."""
	if not isinstance(message, dict):
		return None
	record = ((message.get("data") or {}).get("farmer") or {}).get("record")
	if not isinstance(record, dict):
		return None
	return _identifier(record, identifier_type)


def extract_farmer_id(message) -> str | None:
	"""The shared farmer-registry id (`FR-...`), or None if not present."""
	return _identifier_or_none(message, "FARMER_ID")


def extract_uin(message) -> str | None:
	"""The farmer's Fayda ID (the `UIN` identifier), or None if not present."""
	return _identifier_or_none(message, "UIN")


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
	family_details = record.get("family_details")
	group_size = family_details.get("group_size") if isinstance(family_details, dict) else None
	raw_farms = record.get("farm_details")
	farms = [f for f in raw_farms if isinstance(f, dict)] if isinstance(raw_farms, list) else []

	fields = {
		"first_name": given_name,
		"last_name": " ".join(p for p in (name.get("second_name"), name.get("surname")) if p),
		"phone_number": _first(info.get("phone_number")),
		"id_type": "uid",
		"id_number": uin,
		"gender": str(sex).capitalize() if sex not in (None, "") else None,
		"date_of_birth": info.get("birth_date"),
		"marital_status": (str(marital_status).capitalize() if marital_status not in (None, "") else None),
		"education_level": personal.get("education_level"),
		"size_of_family": cint(group_size) if group_size not in (None, "") else None,
		"land_ownership_status": next((f.get("land_tenure") for f in farms if f.get("land_tenure")), None),
		"kebele": next(
			(
				f["place"].get("name")
				for f in farms
				if isinstance(f.get("place"), dict) and f["place"].get("name")
			),
			None,
		),
		"farmland_size_hectares": _farmland_hectares(farms) if farms else None,
	}
	return {k: v for k, v in fields.items() if v not in (None, "")}
