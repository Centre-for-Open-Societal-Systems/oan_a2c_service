"""Move loan applications from the archetype states to the loan workflow's own states.

The A2C Loan Application Workflow is reinstalled with Draft, Submitted, In Review,
Approved, Rejected and Disbursed (loan_workflow.py); saving it rebuilds the lead workflow
with one "Loan <state>" status per state after the draft. Existing records are remapped:

  bank stages   by label when it names a new state, else
                In Transition -> In Review, Completed -> Disbursed, Rejected / Cancelled -> Rejected
  applications  Active -> Draft; In Transition -> its stage's new state (else Submitted);
                Completed -> Disbursed; Rejected / Cancelled -> Rejected
  leads         on a loan status -> "Loan <its latest application's state>", else
                Loan Application In Review -> Loan In Review

Idempotent: rows already on a new state are left alone.
"""

import frappe

from oan_a2c.a2c_marketplace.lead_status import lead_status_for_loan
from oan_a2c.a2c_marketplace.loan_workflow import install_loan_workflow, pipeline_states, terminal_states
from oan_a2c.a2c_marketplace.stages import invalidate_stage_map_cache

STAGE_STATE = {
	"In Transition": "In Review",
	"Completed": "Disbursed",
	"Rejected": "Rejected",
	"Cancelled": "Rejected",
}
APPLICATION_STATE = {
	"Active": "Draft",
	"Completed": "Disbursed",
	"Rejected": "Rejected",
	"Cancelled": "Rejected",
}
OLD_LEAD_LOAN_STATUSES = ("Loan Application In Review", "Loan Approved", "Loan Rejected", "Loan Disbursed")


def execute():
	install_loan_workflow()
	pipeline = pipeline_states()
	terminal = terminal_states()

	stage_states = {}
	for stage in frappe.get_all(
		"A2C Loan Status Stage", fields=["name", "stage_id", "label", "archetype_state"]
	):  # bank-scope-exempt: migration over every bank
		if stage.archetype_state in pipeline:
			state = stage.archetype_state
		elif stage.label in pipeline:
			state = stage.label
		else:
			state = STAGE_STATE.get(stage.archetype_state, "In Review")
		stage_states[stage.stage_id] = state
		if state != stage.archetype_state:
			frappe.db.set_value(
				"A2C Loan Status Stage", stage.name, "archetype_state", state, update_modified=False
			)
	invalidate_stage_map_cache()

	application_states = {}
	for app in frappe.get_all(
		"A2C Loan Application",
		fields=["name", "status", "stage_id", "stage_label", "docstatus", "lead_id", "creation"],
		order_by="creation asc",
	):  # bank-scope-exempt: migration over every bank
		if app.status in pipeline or app.status == "Draft":
			state = app.status
		elif app.status == "In Transition":
			state = stage_states.get(app.stage_id) or (
				app.stage_label if app.stage_label in pipeline else "Submitted"
			)
			# A submitted-but-undecided application cannot sit on a decided state.
			if state in terminal and app.docstatus == 0:
				state = "In Review"
		else:
			state = APPLICATION_STATE.get(app.status, "Draft")
		frappe.db.set_value(
			"A2C Loan Application",
			app.name,
			{"status": state, "workflow_state": state},
			update_modified=False,
		)
		if app.lead_id and state in pipeline:
			# Ordered by creation, so the latest application wins.
			application_states[app.lead_id] = state

	for lead in frappe.get_all(
		"A2C Lead", filters={"status": ("in", OLD_LEAD_LOAN_STATUSES)}, fields=["name", "status"]
	):
		if lead.name in application_states:
			status = lead_status_for_loan(application_states[lead.name])
		elif lead.status == "Loan Application In Review":
			status = lead_status_for_loan("In Review")
		else:
			status = lead.status
		frappe.db.set_value(
			"A2C Lead", lead.name, {"status": status, "workflow_state": status}, update_modified=False
		)
