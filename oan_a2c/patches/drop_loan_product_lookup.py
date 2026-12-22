import frappe


def execute():
	"""Drop A2C Loan Product Lookup: a mirror of the product that nothing read."""
	frappe.delete_doc("DocType", "A2C Loan Product Lookup", force=True, ignore_missing=True)
	# nosemgrep: oan-no-raw-sql -- DDL table drop has no ORM form
	frappe.db.sql_ddl("drop table if exists `tabA2C Loan Product Lookup`")
