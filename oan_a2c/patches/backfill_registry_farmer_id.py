"""Store the shared farmer-registry id (`FR-...`) as `farmer_id` on existing records.

The consent webhook used to keep the registry record id (a UUID or a plain number) as
`farmer_id`. It now keeps the `FR-` id carried in the stored beneficiary360 / composite record,
so rows captured before that change are rewritten from their own `farmer_data_json`.

Idempotent: rows already holding an `FR-` id, and rows whose record carries none, are
left alone.
"""

import json

import frappe

from oan_a2c.api.v1.consent.bene360 import extract_farmer_id

DOCTYPES = ("A2C Farmer Profile", "A2C Loan Application")


def _legacy_farmer_id(record) -> str | None:
	"""Fallback for pre-composite beneficiary360 rows if this patch runs before migration."""
	for registry in (record or {}).get("registries") or []:
		code = registry.get("registryCode")
		for reg in registry.get("registers") or []:
			attrs = reg.get("attributes") or {}
			if code == "FARMER_REGISTRY":
				val = (attrs.get("farmer_personal_details") or {}).get("farmer_id")
			elif code == "CROPSOWN_REGISTRY":
				val = ((attrs.get("crop_sown_details") or {}).get("farmer_info") or {}).get("farmer_id")
			else:
				val = None
			if val not in (None, "", False):
				return str(val)
	return None


def execute():
	for doctype in DOCTYPES:
		table = frappe.qb.DocType(doctype)
		rows = (
			frappe.qb.from_(table)
			.select(table.name, table.farmer_id, table.farmer_data_json)
			.where(table.farmer_data_json.isnotnull())
			.run(as_dict=True)
		)
		for row in rows:
			if str(row.farmer_id or "").startswith("FR-"):
				continue
			record = row.farmer_data_json
			if isinstance(record, str):
				try:
					record = json.loads(record)
				except ValueError:
					continue
			if not isinstance(record, dict):
				continue
			farmer_id = extract_farmer_id(record) or _legacy_farmer_id(record)
			if farmer_id:
				frappe.db.set_value(doctype, row.name, "farmer_id", farmer_id, update_modified=False)
