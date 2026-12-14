"""Migrate legacy beneficiary360 payloads to the Agri Stack composite message shape
and update OpenG2P consent defaults on existing sites.

Idempotent: rows that already hold the composite shape (`{"sources": ..., "data": ...}`)
or invalid/empty JSON are left untouched.
"""

import json

import frappe

TARGETS = (
	("A2C Farmer Profile", "farmer_data_json"),
	("A2C Loan Application", "farmer_data_json"),
	("A2C Consent Request", "raw_consent_data"),
)


def _tables_by_mnemonic(register, mnemonic):
	stack = list(register.get("tables") or [])
	while stack:
		table = stack.pop(0)
		if isinstance(table, dict):
			if table.get("tableMnemonic") == mnemonic:
				yield table.get("attributes") or {}
			stack.extend(table.get("tables") or [])


def _with_child_tables(register):
	"""A register's attributes plus every child table, keyed `<mnemonic>_details` (`FARM` -> `farm_details`).

	Crop and livestock scopes such as farm, cluster or animal details arrive as tables under the
	register, not in its attributes, so they would be lost if only the attributes were read.
	The key follows the aggregation layer's own scope naming and is derived from the payload, so a
	new table needs no code change here.

	Each row keeps the registry's `record_status` so a deleted row is not shown as active. The
	parent link (`internalRecordId` / `linkInternalRecordId`) is deliberately not carried over: the
	registry view shows every table flat, with no navigation between rows, and this legacy path is
	temporary, so the link would be unused data.
	"""
	attrs = dict(register.get("attributes") or {})
	stack = list(register.get("tables") or [])
	while stack:
		table = stack.pop(0)
		if not isinstance(table, dict):
			continue
		mnemonic = table.get("tableMnemonic")
		if mnemonic and table.get("attributes"):
			key = f"{str(mnemonic).lower()}_details"
			rows = attrs.get(key)
			if isinstance(rows, dict):
				rows = [rows]
			elif not isinstance(rows, list):
				rows = []
			row = dict(table["attributes"])
			if table.get("recordStatus"):
				row["record_status"] = table["recordStatus"]
			attrs[key] = [*rows, row]
		stack.extend(table.get("tables") or [])
	return attrs


def _convert_legacy_to_composite(legacy: dict) -> dict | None:
	"""Convert a legacy beneficiary360 dict into the composite `message` dict, or None if not legacy."""
	if "data" in legacy and "sources" in legacy:
		return None
	registries = legacy.get("registries")
	if not isinstance(registries, list):
		return None

	farmer_record = {}
	crop_records = []
	livestock_records = []
	crop_farmer_id = None

	for registry in registries:
		if not isinstance(registry, dict):
			continue
		code = registry.get("registryCode")
		registers = [r for r in (registry.get("registers") or []) if isinstance(r, dict)]
		if code == "FARMER_REGISTRY" and registers and not farmer_record:
			reg = registers[0]
			attrs = dict(reg.get("attributes") or {})
			personal = dict(attrs.get("farmer_personal_details") or {})
			identifiers = list(personal.get("member_identifier") or [])

			foundational_id = (legacy.get("beneficiary") or {}).get("foundationalId")
			if foundational_id and not any(
				isinstance(i, dict) and i.get("identifier_type") == "UIN" for i in identifiers
			):
				identifiers.append({"identifier_type": "UIN", "identifier_value": str(foundational_id)})

			legacy_fid = personal.get("farmer_id")
			if legacy_fid and not any(
				isinstance(i, dict) and i.get("identifier_type") == "FARMER_ID" for i in identifiers
			):
				identifiers.append({"identifier_type": "FARMER_ID", "identifier_value": str(legacy_fid)})

			if identifiers:
				personal["member_identifier"] = identifiers
			if personal:
				attrs["farmer_personal_details"] = personal

			households = list(_tables_by_mnemonic(reg, "HOUSEHOLD"))
			if households and "family_details" not in attrs:
				attrs["family_details"] = households[0]

			farms = list(_tables_by_mnemonic(reg, "FARM"))
			if farms and "farm_details" not in attrs:
				attrs["farm_details"] = farms

			farmer_record = attrs
		elif code == "CROPSOWN_REGISTRY":
			for reg in registers:
				attrs = _with_child_tables(reg)
				if attrs:
					crop_records.append(attrs)
				if not crop_farmer_id:
					crop_farmer_id = ((attrs.get("crop_sown_details") or {}).get("farmer_info") or {}).get(
						"farmer_id"
					)
		elif code == "LIVESTOCK_REGISTRY":
			for reg in registers:
				attrs = _with_child_tables(reg)
				if attrs:
					livestock_records.append(attrs)

	if crop_farmer_id and farmer_record:
		personal = farmer_record.setdefault("farmer_personal_details", {})
		identifiers = personal.setdefault("member_identifier", [])
		if not any(isinstance(i, dict) and i.get("identifier_type") == "FARMER_ID" for i in identifiers):
			identifiers.append({"identifier_type": "FARMER_ID", "identifier_value": str(crop_farmer_id)})

	sources = {
		"farmer": {"status": "ok"},
		"crops": {"status": "ok"},
		"livestock": {"status": "ok"},
	}
	for warning in (legacy.get("meta") or {}).get("warnings") or []:
		if isinstance(warning, dict) and warning.get("system"):
			sources[str(warning["system"]).lower()] = {
				"status": warning.get("code") or "warning",
				"message": warning.get("message"),
			}

	return {
		"sources": sources,
		"data": {
			"farmer": {"record": farmer_record},
			"crops": {"records": crop_records},
			"livestock": {"records": livestock_records},
		},
	}


def _migrate_openg2p_settings():
	if not frappe.db.exists("DocType", "A2C OpenG2P Settings"):
		return
	current_subject_type = frappe.db.get_single_value("A2C OpenG2P Settings", "subject_id_type")
	if not current_subject_type or current_subject_type == "FIN":
		frappe.db.set_single_value("A2C OpenG2P Settings", "subject_id_type", "FAYDA_FAN")
	current_use_case = frappe.db.get_single_value("A2C OpenG2P Settings", "use_case")
	if not current_use_case:
		frappe.db.set_single_value("A2C OpenG2P Settings", "use_case", "farmer-profile")


def execute():
	for doctype, fieldname in TARGETS:
		if not frappe.db.exists("DocType", doctype):
			continue
		table = frappe.qb.DocType(doctype)
		col = getattr(table, fieldname)
		rows = frappe.qb.from_(table).select(table.name, col).where(col.isnotnull()).run(as_dict=True)
		for row in rows:
			raw = row.get(fieldname)
			if isinstance(raw, str):
				try:
					parsed = json.loads(raw)
				except ValueError:
					continue
			elif isinstance(raw, dict):
				parsed = raw
			else:
				continue

			if not isinstance(parsed, dict):
				continue

			converted = _convert_legacy_to_composite(parsed)
			if converted is not None:
				frappe.db.set_value(
					doctype, row.name, fieldname, json.dumps(converted), update_modified=False
				)

	_migrate_openg2p_settings()
