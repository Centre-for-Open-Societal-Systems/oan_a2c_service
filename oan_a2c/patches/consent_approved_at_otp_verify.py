"""Move consent requests to the Consent Manager's meaning of "Approved".

The consent is granted when the farmer's OTP is verified, so that is now when a
request becomes Approved. Fetching the farmer's registry data under it is a
separate step, recorded in `data_fetched_at`. Before this, "Approved" meant the
data had been fetched and "OTP Verified" meant granted but not yet fetched.
"""

import frappe
from frappe.query_builder.functions import Coalesce

DOCTYPE = "A2C Consent Request"


def execute():
	"""Idempotent: only rows still in the old shape are touched."""
	table = frappe.qb.DocType(DOCTYPE)

	# Old "Approved" rows had their data fetched; the exact time was not kept.
	(
		frappe.qb.update(table)
		.set(table.data_fetched_at, Coalesce(table.otp_verified_at, table.modified))
		.where(table.status == "Approved")
		.where(table.data_fetched_at.isnull())
		.run()
	)

	# Old "OTP Verified" rows hold a granted consent whose data was never fetched.
	frappe.qb.update(table).set(table.status, "Approved").where(table.status == "OTP Verified").run()
