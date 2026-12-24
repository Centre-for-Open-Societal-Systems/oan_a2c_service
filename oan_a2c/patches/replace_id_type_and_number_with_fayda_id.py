"""Keep the farmer's Fayda ID in one field, `fayda_id`.

A2C Farmer Profile and A2C Loan Application held it as `id_number` beside an `id_type`
that was always "uid" (the Fayda ID). The ID moves to `fayda_id`, only for rows whose type
was "uid" (the only ones the app ever read as a Fayda ID), and the two old columns go.
"""

import frappe

DOCTYPES = ("A2C Farmer Profile", "A2C Loan Application")


def execute():
	for doctype in DOCTYPES:
		if not frappe.db.has_column(doctype, "id_number"):
			continue
		table = frappe.qb.DocType(doctype)
		(
			frappe.qb.update(table)
			.set(table.fayda_id, table.id_number)
			.where(table.id_type == "uid")
			.where(table.id_number.isnotnull())
			.run()
		)
		for column in ("id_type", "id_number"):
			if frappe.db.has_column(doctype, column):
				# nosemgrep: oan-no-raw-sql -- DDL column drop has no ORM form
				frappe.db.sql_ddl(f"ALTER TABLE `tab{doctype}` DROP COLUMN `{column}`")
