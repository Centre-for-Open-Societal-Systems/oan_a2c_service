"""Add a unique index on A2C Loan Application (bank, external_id) where external_id is
non-empty, so blank external_id values on A2C-created unbound applications remain allowed.

Supports both Postgres (partial unique index) and MariaDB (unique index over a virtual
column that evaluates to NULL when external_id is blank).
"""

import frappe

INDEX_NAME = "uniq_a2c_loan_app_bank_external_id"
TABLE = "tabA2C Loan Application"
MARIADB_VIRTUAL_COL = "external_id_unique"


def execute():
	if frappe.db.db_type == "postgres":
		frappe.db.sql_ddl(  # nosemgrep: oan-no-raw-sql -- no ORM form for partial unique index
			f"""
			CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME}
			ON "{TABLE}" (bank, external_id)
			WHERE external_id IS NOT NULL AND external_id != ''
			"""
		)
		return

	if frappe.db.db_type == "mariadb":
		if not frappe.db.has_column("A2C Loan Application", MARIADB_VIRTUAL_COL):
			frappe.db.sql_ddl(  # nosemgrep: oan-no-raw-sql -- no ORM form for generated column
				f"""
				ALTER TABLE `{TABLE}`
				ADD COLUMN `{MARIADB_VIRTUAL_COL}` VARCHAR(140)
				GENERATED ALWAYS AS (NULLIF(`external_id`, '')) VIRTUAL
				"""
			)
		if not frappe.db.has_index(TABLE, INDEX_NAME):
			frappe.db.sql_ddl(  # nosemgrep: oan-no-raw-sql -- no ORM form for unique index on generated column
				f"""
				CREATE UNIQUE INDEX `{INDEX_NAME}`
				ON `{TABLE}` (`bank`, `{MARIADB_VIRTUAL_COL}`)
				"""
			)
		return

	frappe.logger().warning(
		f"Skipping unique index {INDEX_NAME} on unsupported db_type: {frappe.db.db_type}"
	)
