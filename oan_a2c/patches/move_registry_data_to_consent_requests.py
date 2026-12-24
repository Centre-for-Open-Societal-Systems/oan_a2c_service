"""Make the consent request the one owner of the farmer's registry data.

The record fetched under a consent used to be copied into A2C Farmer Profile.farmer_data_json
and A2C Loan Application.farmer_data_json as well as the consent request's
raw_consent_data. Now only the consent request keeps it: a profile reads its farmer's newest
consent with data, and an application reads through its own `consent_id`.

For each profile, a consent request must hold the same record, the profile's own
`consent_id` first. A record no consent request holds is written onto the
profile's `consent_id` request when that has none. The old columns are dropped only when
every profile's record found a home, so nothing is lost.
"""

import json

import frappe


def _parse(value):
	if isinstance(value, str):
		try:
			return json.loads(value)
		except ValueError:
			return None
	return value


def _key(value) -> str | None:
	parsed = _parse(value)
	return json.dumps(parsed, sort_keys=True) if parsed else None


def execute():
	by_record: dict[str, list[str]] = {}
	has_record = set()
	consent_table = frappe.qb.DocType("A2C Consent Request")
	for row in (
		frappe.qb.from_(consent_table)
		.select(consent_table.name, consent_table.raw_consent_data)
		.where(consent_table.raw_consent_data.isnotnull())
		.run(as_dict=True)
	):
		key = _key(row.raw_consent_data)
		if key:
			by_record.setdefault(key, []).append(row.name)
			has_record.add(row.name)

	def attach(consent, record):
		"""Write `record` onto `consent` when it holds none."""
		if consent and consent not in has_record and frappe.db.exists("A2C Consent Request", consent):
			# Postgres returns a JSON column already parsed, and cannot bind a dict.
			parsed = _parse(record)
			frappe.db.set_value(
				"A2C Consent Request",
				consent,
				"raw_consent_data",
				json.dumps(parsed) if parsed is not None else record,
				update_modified=False,
			)
			has_record.add(consent)
			return True
		return False

	left_behind = 0
	# The column is no longer in the doctype's metadata, so it is read from the table.
	profile_table = frappe.qb.DocType("A2C Farmer Profile")
	for profile in (
		frappe.qb.from_(profile_table)
		.select(profile_table.name, profile_table.consent_id, profile_table.farmer_data_json)
		.where(profile_table.farmer_data_json.isnotnull())
		.run(as_dict=True)
	):
		key = _key(profile.farmer_data_json)
		if not key:
			continue
		holders = by_record.get(key, [])
		consent = profile.consent_id if profile.consent_id in holders else (holders[0] if holders else None)
		if not consent and attach(profile.consent_id, profile.farmer_data_json):
			consent = profile.consent_id
		if not consent:
			left_behind += 1

	# An application's own copy is redundant once its consent holds the record; one whose
	# consent holds none donates it.
	app_table = frappe.qb.DocType("A2C Loan Application")
	for app in (
		frappe.qb.from_(app_table)
		.select(app_table.consent_id, app_table.farmer_data_json)
		.where(app_table.farmer_data_json.isnotnull() & app_table.consent_id.isnotnull())
		.run(as_dict=True)
	):
		attach(app.consent_id, app.farmer_data_json)

	if left_behind:
		frappe.log_error(
			title="Registry data not moved",
			message=f"{left_behind} farmer profile(s) hold a registry record that no consent request "
			"holds and none could take; farmer_data_json was left in place.",
		)
		return
	for doctype in ("A2C Farmer Profile", "A2C Loan Application"):
		if frappe.db.has_column(doctype, "farmer_data_json"):
			# nosemgrep: oan-no-raw-sql -- DDL column drop has no ORM form
			frappe.db.sql_ddl(f"ALTER TABLE `tab{doctype}` DROP COLUMN `farmer_data_json`")
