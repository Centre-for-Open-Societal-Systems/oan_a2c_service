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


def _identifier(record, identifier_type):
	return next(
		i["identifier_value"]
		for i in record["farmer_personal_details"]["member_identifier"]
		if i["identifier_type"] == identifier_type
	)


def extract_farmer_id(message) -> str:
	"""The shared farmer-registry id (`FR-...`)."""
	return _identifier(_record(message), "FARMER_ID")


def extract_profile_fields(message) -> dict:
	"""A2C Farmer Profile columns from the composite message; empty values are left out."""
	record = _record(message)
	personal = record["farmer_personal_details"]
	info = personal["demographic_info"]
	name = info["name"]
	farms = record["farm_details"]
	hectares = sum(
		f["land_size"] * (ACRE_TO_HECTARE if f["measurement"].lower().startswith("acre") else 1)
		for f in farms
	)
	fields = {
		"first_name": name["given_name"],
		"last_name": " ".join(p for p in (name["second_name"], name["surname"]) if p),
		"phone_number": next(iter(info["phone_number"]), None),
		"id_type": "uid",
		"id_number": _identifier(record, "UIN"),
		"gender": info["sex"].capitalize(),
		"date_of_birth": info["birth_date"],
		"marital_status": personal["marital_status"].capitalize(),
		"education_level": personal["education_level"],
		"size_of_family": cint(record["family_details"]["group_size"]),
		"land_ownership_status": next((f["land_tenure"] for f in farms if f["land_tenure"]), None),
		"kebele": next((f["place"]["name"] for f in farms if f["place"]["name"]), None),
		"farmland_size_hectares": round(hectares, 4) if farms else None,
	}
	return {k: v for k, v in fields.items() if v not in (None, "")}
