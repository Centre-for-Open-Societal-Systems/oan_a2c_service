"""Add a partial unique index on A2C Loan Application (bank, external_id) where
external_id is non-empty, so blank external_id values on A2C-created unbound
applications remain allowed."""

import frappe


def execute():
	if frappe.db.db_type != "postgres":
		frappe.logger().info(
			"Skipping partial unique index uniq_a2c_loan_app_bank_external_id on non-postgres DB."
		)
		return

	frappe.db.sql_ddl(
		"""
		CREATE UNIQUE INDEX IF NOT EXISTS uniq_a2c_loan_app_bank_external_id
		ON "tabA2C Loan Application" (bank, external_id)
		WHERE external_id IS NOT NULL AND external_id != ''
		"""
	)
