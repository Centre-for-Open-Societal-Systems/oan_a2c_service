"""The A2C Lead Workflow: the lead's states and the moves between them, as data.

People take two kinds of action on a lead, and only the helpdesks and platform admins may:
assigning it (once verified, to a bank's agent or to a Development Agent) and rejecting it. Every other
move is the system's, made as it follows consent (Verify) and the loan application
(the loan statuses); those are allowed to System Manager and made through
api.utils.set_lead_status, which acts as Administrator.

`LEAD_STATUSES` (lead_status.py) is the list of states. Change the moves here, then run
`install_lead_workflow` (the migration does) or re-export the fixture.
"""

import frappe

from oan_a2c.a2c_marketplace.lead_status import (
	ACTIVE,
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	ASSIGNED_STATUSES,
	LEAD_STATUSES,
	LOAN_APPROVED,
	LOAN_DISBURSED,
	LOAN_IN_REVIEW,
	LOAN_REJECTED,
	REJECTED,
	VERIFIED,
	VERIFIED_STATUSES,
)

WORKFLOW_NAME = "A2C Lead Workflow"
SYSTEM_ROLE = "System Manager"
# Who may assign or reject a lead: whoever holds write on it.
HELPDESK_ROLES = ("A2C Bank Helpdesk", "A2C ATI Helpdesk", "A2C Administrator", SYSTEM_ROLE)

STATE_STYLES = {
	ACTIVE: "Primary",
	ASSIGNED_BANK_AGENT: "Info",
	ASSIGNED_DEVELOPMENT_AGENT: "Info",
	VERIFIED: "Info",
	REJECTED: "Danger",
	LOAN_IN_REVIEW: "Warning",
	LOAN_APPROVED: "Success",
	LOAN_REJECTED: "Danger",
	LOAN_DISBURSED: "Success",
}

_ON_A_LOAN = (*VERIFIED_STATUSES, LOAN_IN_REVIEW, LOAN_APPROVED)

# (from states, action, to state, roles allowed to take it)
_MOVES = (
	(
		(VERIFIED, ASSIGNED_DEVELOPMENT_AGENT),
		"Assign to Bank Agent",
		ASSIGNED_BANK_AGENT,
		HELPDESK_ROLES,
	),
	(
		(VERIFIED, ASSIGNED_BANK_AGENT),
		"Assign to Development Agent",
		ASSIGNED_DEVELOPMENT_AGENT,
		HELPDESK_ROLES,
	),
	(ASSIGNED_STATUSES, "Unassign", VERIFIED, HELPDESK_ROLES),
	((ACTIVE, *VERIFIED_STATUSES), "Reject", REJECTED, HELPDESK_ROLES),
	((ACTIVE,), "Verify", VERIFIED, (SYSTEM_ROLE,)),
	(VERIFIED_STATUSES, "Start Loan Review", LOAN_IN_REVIEW, (SYSTEM_ROLE,)),
	((LOAN_IN_REVIEW,), "Approve Loan", LOAN_APPROVED, (SYSTEM_ROLE,)),
	(_ON_A_LOAN, "Disburse Loan", LOAN_DISBURSED, (SYSTEM_ROLE,)),
	(_ON_A_LOAN, "Reject Loan", LOAN_REJECTED, (SYSTEM_ROLE,)),
)

ACTIONS = tuple(dict.fromkeys(action for _states, action, _to, _roles in _MOVES))


def workflow_states() -> list[dict]:
	"""The Workflow Document State rows: nobody edits a lead by hand, only the platform."""
	return [{"state": state, "doc_status": "0", "allow_edit": "A2C Administrator"} for state in LEAD_STATUSES]


def workflow_transitions() -> list[dict]:
	"""The Workflow Transition rows, one per (state, action, allowed role)."""
	return [
		{"state": state, "action": action, "next_state": to_state, "allowed": role}
		for states, action, to_state, roles in _MOVES
		for state in states
		for role in roles
	]


def install_lead_workflow() -> None:
	"""Create or replace the A2C Lead Workflow, with the states and actions it names."""
	for state in LEAD_STATUSES:
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc(
				{"doctype": "Workflow State", "workflow_state_name": state, "style": STATE_STYLES[state]}
			).insert(ignore_permissions=True)
	for action in ACTIONS:
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
				ignore_permissions=True
			)

	if frappe.db.exists("Workflow", WORKFLOW_NAME):
		frappe.delete_doc("Workflow", WORKFLOW_NAME, ignore_permissions=True, force=True)

	workflow = frappe.new_doc("Workflow")
	workflow.workflow_name = WORKFLOW_NAME
	workflow.document_type = "A2C Lead"
	workflow.is_active = 1
	workflow.workflow_state_field = "workflow_state"
	workflow.send_email_alert = 0
	for row in workflow_states():
		workflow.append("states", row)
	for row in workflow_transitions():
		workflow.append("transitions", row)
	workflow.insert(ignore_permissions=True)
