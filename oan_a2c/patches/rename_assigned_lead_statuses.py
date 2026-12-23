"""Rename the Assigned lead statuses: "Assigned - to X" becomes "Assigned to X".

The A2C Lead Workflow is rebuilt from the status constants (lead_workflow.py), so
reinstalling it creates the new Workflow States and moves; leads are then moved over and
the old states removed. It also removes the Workflow States of statuses retired earlier
(simplify_lead_statuses, rename_loan_statuses), which moved the leads off them but left the
records, so the status field still accepted them. Idempotent.
"""

import frappe

from oan_a2c.a2c_marketplace.lead_status import ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT
from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow

RENAMED = {
	"Assigned - to Bank Agent": ASSIGNED_BANK_AGENT,
	"Assigned - to Development Agent": ASSIGNED_DEVELOPMENT_AGENT,
}

# Retired lead statuses, removed once nothing uses them.
RETIRED = ("Processed", "Granted", "Dormant", "Loan Application In Review")


def execute():
	install_lead_workflow()

	for old, new in RENAMED.items():
		frappe.db.set_value("A2C Lead", {"status": old}, "status", new, update_modified=False)
	if frappe.db.has_column("A2C Lead", "workflow_state"):
		leads = frappe.qb.DocType("A2C Lead")
		frappe.qb.update(leads).set(leads.workflow_state, leads.status).run()

	for old in RENAMED:
		if frappe.db.exists("Workflow State", old):
			frappe.delete_doc("Workflow State", old, ignore_permissions=True, force=True)

	for state in RETIRED:
		in_use = frappe.db.exists("Workflow Document State", {"state": state}) or frappe.db.exists(
			"A2C Lead", {"status": state}
		)
		if frappe.db.exists("Workflow State", state) and not in_use:
			frappe.delete_doc("Workflow State", state, ignore_permissions=True, force=True)
