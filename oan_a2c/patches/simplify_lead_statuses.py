"""Move leads to the system-driven status list and reinstall the A2C Lead Workflow.

Agents no longer write leads: a helpdesk assigns or rejects them and the system moves the
rest (assignment, consent, loan application), all through the A2C Lead Workflow
(a2c_marketplace/lead_workflow.py). Existing leads are remapped:

  Processed -> Loan Application In Review
  Granted   -> Loan Disbursed
  Dormant   -> Active
  Verified, assigned to someone -> Assigned - to Bank Agent / Development Agent, by whether
                                 the assignee is bound to a bank

An Active lead keeps its status, whoever holds it: verification moves it on. Verified and
Rejected keep their names. The workflow is replaced with the new states and
moves, and each lead's workflow state is set to its status.
"""

import frappe

from oan_a2c.a2c_marketplace.lead_status import (
	ACTIVE,
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	VERIFIED,
)
from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow

# The loan statuses' names at the time; rename_loan_statuses moves them on.
RENAMED = {"Processed": "Loan Application In Review", "Granted": "Loan Disbursed", "Dormant": ACTIVE}


def execute():
	for old, new in RENAMED.items():
		frappe.db.set_value("A2C Lead", {"status": old}, "status", new, update_modified=False)

	assignees = frappe.get_all(
		"A2C Lead",
		filters={"status": VERIFIED, "assigned_to": ["is", "set"]},
		pluck="assigned_to",
		distinct=True,
	)
	bank_users = set(
		frappe.get_all(
			"User Permission",
			filters={"allow": "A2C Participating Bank", "user": ["in", assignees]},
			pluck="user",
		)
		if assignees
		else []
	)
	for user in assignees:
		status = ASSIGNED_BANK_AGENT if user in bank_users else ASSIGNED_DEVELOPMENT_AGENT
		frappe.db.set_value(
			"A2C Lead", {"status": VERIFIED, "assigned_to": user}, "status", status, update_modified=False
		)

	install_lead_workflow()

	# Installing the workflow adds the workflow_state column when it is missing; each lead's
	# state is its status.
	if frappe.db.has_column("A2C Lead", "workflow_state"):
		leads = frappe.qb.DocType("A2C Lead")
		frappe.qb.update(leads).set(leads.workflow_state, leads.status).run()
