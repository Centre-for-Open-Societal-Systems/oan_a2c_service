"""Keep one A2C Credit Information per lead (A2C-561).

A lead now has exactly one credit entry, enforced on save. Leads created before that
may hold several. Keep the most recently created one, which is the row
create_application_from_lead already reads (order_by creation desc, limit 1), and
remove the others.

Rows are removed with frappe.db.delete, not delete_doc: the on_trash hook
(sync_lead_loan_amount) would zero A2C Lead.loan_amount even though a credit row
remains. The lead's loan_amount is re-synced from the kept row instead. Nothing links
to an A2C Credit Information row, so no reference is left dangling.
"""

import frappe


def execute():
	rows = frappe.get_all(
		"A2C Credit Information",
		fields=["name", "lead", "loan_amount"],
		order_by="creation desc, name desc",
	)

	kept: dict[str, dict] = {}
	extra: list[str] = []
	affected_leads: set[str] = set()
	for row in rows:
		if not row.lead:
			continue
		if row.lead in kept:
			extra.append(row.name)
			affected_leads.add(row.lead)
		else:
			kept[row.lead] = row

	if not extra:
		return

	frappe.db.delete("A2C Credit Information", {"name": ("in", extra)})

	for lead in affected_leads:
		if frappe.db.exists("A2C Lead", lead):
			frappe.db.set_value(
				"A2C Lead", lead, "loan_amount", kept[lead].loan_amount or 0, update_modified=False
			)

	frappe.logger().info(f"dedupe_lead_credit_information: removed {len(extra)} extra credit rows")
