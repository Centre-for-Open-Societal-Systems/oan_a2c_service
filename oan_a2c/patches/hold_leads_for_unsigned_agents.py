"""Move the hand-overs held in A2C Pending Lead Assignment onto the leads, then drop the doctype."""

import frappe


def execute():
	if frappe.db.table_exists("A2C Pending Lead Assignment"):
		# The DocType record may already be gone after a rollback, so read the table directly.
		pending = frappe.qb.DocType("A2C Pending Lead Assignment")
		for row in (
			frappe.qb.from_(pending)
			.select(pending.lead, pending.kind, pending.agent_id, pending.agent_email)
			.run(as_dict=True)
		):
			if not frappe.db.exists("A2C Lead", row.lead):
				continue
			ref = row.agent_id if row.kind == "da" else (row.agent_email or "").strip().lower()
			# The registry name is not kept; the ID stands in until the agent signs in.
			frappe.db.set_value(
				"A2C Lead",
				row.lead,
				{"assignee_kind": row.kind, "assignee_ref": ref, "assignee_name": ref},
			)
	if frappe.db.exists("DocType", "A2C Pending Lead Assignment"):
		frappe.delete_doc("DocType", "A2C Pending Lead Assignment", force=True, ignore_permissions=True)
	# nosemgrep: oan-no-raw-sql -- DDL table drop has no ORM form
	frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabA2C Pending Lead Assignment`")
