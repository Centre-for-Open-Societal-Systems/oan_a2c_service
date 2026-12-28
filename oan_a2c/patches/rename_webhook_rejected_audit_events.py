"""Rename webhook audit events added in #322 from Rejected to Invalid."""

import frappe


def execute():
	if not frappe.db.table_exists("A2C Loan Application Audit Event"):
		return

	audit = frappe.qb.DocType("A2C Loan Application Audit Event")
	(frappe.qb.update(audit).set(audit.event_type, "Invalid").where(audit.event_type == "Rejected").run())
	(frappe.qb.update(audit).set(audit.outcome, "invalid").where(audit.outcome == "rejected").run())
	(
		frappe.qb.update(audit)
		.set(audit.event_title, "Invalid update from bank")
		.where(audit.event_title == "Webhook Rejected")
		.run()
	)
