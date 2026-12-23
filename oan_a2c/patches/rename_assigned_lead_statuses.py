"""Rename the Assigned lead statuses: "Assigned - to X" becomes "Assigned to X".

The A2C Lead Workflow is rebuilt from the status constants (lead_workflow.py), so
reinstalling it creates the new Workflow States and moves; leads are then moved over and
the old states removed. Idempotent.
"""

import frappe

from oan_a2c.a2c_marketplace.lead_status import ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT
from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow

RENAMED = {
	"Assigned - to Bank Agent": ASSIGNED_BANK_AGENT,
	"Assigned - to Development Agent": ASSIGNED_DEVELOPMENT_AGENT,
}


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
