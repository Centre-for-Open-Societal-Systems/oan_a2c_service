"""Move the hand-overs held in A2C Pending Lead Assignment onto the leads, then drop the doctype."""

import frappe


def execute():
	if frappe.db.table_exists("A2C Pending Lead Assignment"):
		for row in frappe.get_all(
			"A2C Pending Lead Assignment",
			fields=["lead", "kind", "agent_id", "agent_email"],
			ignore_permissions=True,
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
